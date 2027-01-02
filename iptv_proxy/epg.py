from __future__ import annotations

import gzip
import io
import logging
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import urllib.request
import xml.etree.ElementTree as ET

from .m3u import channel_match_key

log = logging.getLogger("iptv")

_MAX_EPG_BYTES = 64 * 1024 * 1024  # 64 MiB compressed safety cap
_MAX_DECOMPRESSED_EPG_BYTES = 128 * 1024 * 1024  # 128 MiB XML safety cap
_EPG_FETCH_TIMEOUT = 20.0


def _gunzip_bounded(data: bytes, max_bytes: int) -> bytes:
    """Decompress gzipped bytes with an upper size limit to protect NAS memory."""
    chunks: list[bytes] = []
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
        while True:
            chunk = gz.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Decompressed EPG payload exceeds {max_bytes} bytes limit")
            chunks.append(chunk)
    return b"".join(chunks)


def _index_epg_channels(xml_bytes: bytes) -> dict[str, tuple[str, str | None]]:
    """Parse <channel> headers from XMLTV bytes and stop at first <programme>."""
    index: dict[str, tuple[str, str | None]] = {}
    stream = io.BytesIO(xml_bytes)
    try:
        for _event, elem in ET.iterparse(stream, events=("end",)):
            tag = elem.tag.rsplit("}", 1)[-1].lower()
            if tag == "programme":
                break
            if tag != "channel":
                continue

            display_names: list[str] = []
            icon_url: str | None = None
            for child in elem:
                ctag = child.tag.rsplit("}", 1)[-1].lower()
                if ctag == "display-name" and child.text and child.text.strip():
                    display_names.append(child.text.strip())
                elif ctag == "icon" and icon_url is None:
                    src = (child.attrib.get("src") or "").strip()
                    if src.lower().startswith(("http://", "https://")):
                        icon_url = src

            if display_names:
                canonical = display_names[0]
                for dname in display_names:
                    key = channel_match_key(dname)
                    if key and key not in index:
                        index[key] = (canonical, icon_url)
                    raw_key = dname.strip().lower()
                    if raw_key and raw_key not in index:
                        index[raw_key] = (canonical, icon_url)
            elem.clear()
    except ET.ParseError as exc:
        log.warning("EPG XML parse warning while indexing channels: %s", exc)
    return index


class EPGCache:
    """Thread-safe local cache & proxy for upstream XMLTV EPG feeds (.xml / .xml.gz)."""

    def __init__(
        self,
        url_provider: Callable[[], str],
        *,
        ttl: float = 21600.0,
        enabled: bool = True,
    ) -> None:
        self._url_provider = url_provider
        self._ttl = max(300.0, ttl)
        self._enabled = enabled
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._xml_bytes: bytes | None = None
        self._gz_bytes: bytes | None = None
        self._channel_index: dict[str, tuple[str, str | None]] = {}
        self._source_url: str = ""
        self._updated_at: float = 0.0
        self._updated_wall: float = 0.0
        self._last_error: str | None = None
        self._version: int = 0

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def configure(self, *, enabled: bool | None = None, ttl: float | None = None) -> None:
        """Update EPG proxy runtime enabled/TTL settings without restarting."""
        start_bg = False
        with self._lock:
            if enabled is not None:
                prev = self._enabled
                self._enabled = bool(enabled)
                if self._enabled and not prev:
                    start_bg = True
            if ttl is not None:
                self._ttl = max(300.0, float(ttl))
        if start_bg:
            self.start_background_refresh()

    def _is_stale_locked(self, now: float, target_url: str) -> bool:
        if not target_url:
            return False
        if self._xml_bytes is None or self._source_url != target_url:
            return True
        return (now - self._updated_at) >= self._ttl

    def refresh(self, *, force: bool = False) -> bool:
        """Fetch upstream EPG XML, decompress if gzipped, and rebuild channel index."""
        if not self._enabled:
            return False

        target_url = self._url_provider().strip()
        if not target_url:
            return False

        scheme = urlsplit(target_url).scheme.lower()
        if scheme not in {"http", "https"}:
            with self._lock:
                self._last_error = f"Unsupported EPG URL scheme: {scheme or 'empty'}"
            return False

        now = time.monotonic()
        with self._lock:
            if not force and not self._is_stale_locked(now, target_url):
                return True

        with self._refresh_lock:
            now = time.monotonic()
            with self._lock:
                if not force and not self._is_stale_locked(now, target_url):
                    return True

            req = urllib.request.Request(
                target_url,
                headers={
                    "User-Agent": "fntv-iptv-proxy/1.0",
                    "Accept-Encoding": "gzip",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=_EPG_FETCH_TIMEOUT) as resp:
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > _MAX_EPG_BYTES:
                            raise ValueError(f"EPG payload exceeds {_MAX_EPG_BYTES} bytes limit")
                        chunks.append(chunk)
                    raw_bytes = b"".join(chunks)
            except Exception as exc:
                msg = f"Failed to fetch EPG from {target_url}: {exc}"
                log.warning("%s", msg)
                with self._lock:
                    self._last_error = msg
                return False

            try:
                # Rely on RFC 1952 gzip magic bytes instead of Content-Encoding alone,
                # so plain XML served with a stale/incorrect Content-Encoding header still succeeds.
                if raw_bytes[:2] == b"\x1f\x8b":
                    xml_bytes = _gunzip_bounded(raw_bytes, _MAX_DECOMPRESSED_EPG_BYTES)
                    gz_bytes = raw_bytes
                else:
                    xml_bytes = raw_bytes
                    gz_bytes = gzip.compress(xml_bytes, compresslevel=5)

                if b"<tv" not in xml_bytes[:16384].lower():
                    raise ValueError("Response does not appear to be valid XMLTV (<tv> tag missing)")

                ch_index = _index_epg_channels(xml_bytes)
            except Exception as exc:
                msg = f"Invalid EPG content from {target_url}: {exc}"
                log.warning("%s", msg)
                with self._lock:
                    self._last_error = msg
                return False

            finished_mono = time.monotonic()
            finished_wall = time.time()
            with self._lock:
                self._xml_bytes = xml_bytes
                self._gz_bytes = gz_bytes
                self._channel_index = ch_index
                self._source_url = target_url
                self._updated_at = finished_mono
                self._updated_wall = finished_wall
                self._last_error = None
                self._version += 1

            log.info(
                "EPG cached from %s: %d channel aliases (%.1f KB xml / %.1f KB gz)",
                target_url,
                len(ch_index),
                len(xml_bytes) / 1024.0,
                len(gz_bytes) / 1024.0,
            )
            return True

    def get_payload(self, *, accept_gzip: bool = False) -> tuple[bytes | None, bool]:
        """Return (payload_bytes, is_gzipped), triggering an initial fetch if cache is empty."""
        if not self._enabled:
            return None, False

        target_url = self._url_provider().strip()
        if not target_url:
            return None, False

        with self._lock:
            has_cache = self._xml_bytes is not None and self._source_url == target_url
            if has_cache:
                if accept_gzip and self._gz_bytes is not None:
                    return self._gz_bytes, True
                return self._xml_bytes, False

        self.refresh(force=False)
        with self._lock:
            if self._xml_bytes is None:
                return None, False
            if accept_gzip and self._gz_bytes is not None:
                return self._gz_bytes, True
            return self._xml_bytes, False

    def lookup_channel(self, raw_tvg_name: str, display_name: str) -> tuple[str | None, str | None]:
        """Match a channel against the cached EPG index -> (canonical_tvg_name, icon_url)."""
        with self._lock:
            index = self._channel_index
        if not index:
            return None, None

        candidates = [
            raw_tvg_name.strip().lower(),
            display_name.strip().lower(),
            channel_match_key(raw_tvg_name),
            channel_match_key(display_name),
        ]
        for key in candidates:
            if key and key in index:
                return index[key]
        return None, None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "source_url": self._source_url or self._url_provider().strip(),
                "cached": self._xml_bytes is not None,
                "channels_indexed": len(self._channel_index),
                "size_kb": round(len(self._xml_bytes) / 1024.0, 1) if self._xml_bytes else 0.0,
                "updated_at": round(self._updated_wall, 1) if self._updated_wall else None,
                "error": self._last_error,
            }

    def start_background_refresh(self) -> None:
        if not self._enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            # Initial warm-up shortly after startup without blocking HTTP boot
            self.refresh(force=False)
            check_interval = min(max(self._ttl / 6.0, 60.0), 1800.0)
            while not self._stop_event.wait(timeout=check_interval):
                try:
                    self.refresh(force=False)
                except Exception:
                    log.exception("Unexpected error in EPG refresh loop")

        self._thread = threading.Thread(target=_loop, daemon=True, name="epg-refresh")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
