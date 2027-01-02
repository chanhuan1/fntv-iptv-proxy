from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import io
import logging
import re
import secrets
import time
from typing import Any, Iterator
from urllib.parse import quote, urljoin, urlsplit
import urllib.error
import urllib.request

from .metrics import BandwidthMeter
from .transcoder import mask_url_secrets

log = logging.getLogger("iptv")

_MAX_PLAYLIST_BYTES = 2 * 1024 * 1024  # 2 MiB cap for relayed HLS manifests
_SIGNED_URL_TTL = 21600  # 6 hours validity for signed sub-playlist / segment links
_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
_M3U8_CONTENT_TYPES = (
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
)


def _b64u_encode(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _b64u_decode(token: str) -> str:
    padded = token + "=" * (-len(token) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")


def _clean_header(val: str) -> str:
    return (val or "").replace("\r", "").replace("\n", "").strip()


class HTTPRelay:
    """Lightweight HTTP/HTTPS stream & HLS manifest relay without spawning FFmpeg.

    Security model:
      - Only registered channel slugs can initiate relay requests.
      - Rewritten HLS sub-playlist / segment / key URLs are bound to the channel slug
        and authenticated with an HMAC-SHA256 signature + expiration timestamp, so
        /relay/<slug>/part can never be abused as an open proxy.
    """

    def __init__(self, *, secret_key: bytes | None = None) -> None:
        self._secret = secret_key or secrets.token_bytes(32)

    def sign_sub_url(self, slug: str, target_url: str, *, ttl: int = _SIGNED_URL_TTL) -> tuple[str, str, str]:
        exp = str(int(time.time()) + max(60, ttl))
        u_enc = _b64u_encode(target_url)
        msg = f"{slug}|{exp}|{target_url}".encode("utf-8")
        sig = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:32]
        return u_enc, exp, sig

    def verify_sub_url(self, slug: str, u_enc: str, exp_str: str, sig: str) -> str | None:
        if not slug or not u_enc or not exp_str or not sig:
            return None
        try:
            exp = int(exp_str)
            if exp < int(time.time()):
                return None
            target_url = _b64u_decode(u_enc)
        except Exception:
            return None
        scheme = urlsplit(target_url).scheme.lower()
        if scheme not in {"http", "https"}:
            return None
        expected = hmac.new(
            self._secret,
            f"{slug}|{exp_str}|{target_url}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected):
            return None
        return target_url

    def _build_part_path(self, slug: str, resolved_url: str, *, token: str = "") -> str:
        u_enc, exp, sig = self.sign_sub_url(slug, resolved_url)
        path = f"/relay/{quote(slug, safe='')}/part?u={quote(u_enc, safe='')}&e={exp}&s={sig}"
        if token:
            path += f"&token={quote(token, safe='')}"
        return path

    def rewrite_hls_manifest(
        self,
        slug: str,
        raw_text: str,
        base_upstream_url: str,
        *,
        token: str = "",
    ) -> bytes:
        """Rewrite all relative/absolute URLs inside an upstream HLS manifest to signed relay part URLs."""
        out_lines: list[str] = []
        for raw_line in raw_text.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                out_lines.append(raw_line)
                continue
            if stripped.startswith("#"):
                if 'URI="' in raw_line:
                    def _repl(m: re.Match[str]) -> str:
                        orig = m.group(1).strip()
                        resolved = urljoin(base_upstream_url, orig)
                        if urlsplit(resolved).scheme.lower() not in {"http", "https"}:
                            return m.group(0)
                        return f'URI="{self._build_part_path(slug, resolved, token=token)}"'

                    out_lines.append(_URI_ATTR_RE.sub(_repl, raw_line))
                else:
                    out_lines.append(raw_line)
                continue

            resolved = urljoin(base_upstream_url, stripped)
            if urlsplit(resolved).scheme.lower() in {"http", "https"}:
                out_lines.append(self._build_part_path(slug, resolved, token=token))
            else:
                out_lines.append(raw_line)

        trailing = "\n" if raw_text.endswith("\n") else ""
        return ("\n".join(out_lines) + trailing).encode("utf-8")

    def open_upstream(
        self,
        slug: str,
        target_url: str,
        *,
        user_agent: str = "",
        referer: str = "",
        range_header: str = "",
        timeout: float = 10.0,
        method: str = "GET",
        token: str = "",
        bandwidth: BandwidthMeter | None = None,
        count_bytes: bool = True,
    ) -> dict[str, Any]:
        """Fetch upstream HTTP(S) resource and return a descriptor for Flask Response creation.

        Returns a dict with:
          - status: int
          - mimetype: str
          - headers: dict[str, str]
          - body: bytes | Iterator[bytes]
          - error: str (optional, when status >= 400)
        """
        scheme = urlsplit(target_url).scheme.lower()
        if scheme not in {"http", "https"}:
            return {
                "status": 400,
                "mimetype": "text/plain",
                "headers": {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
                "body": b"HTTP relay only supports http:// and https:// stream URLs\n",
            }

        req_headers = {
            "User-Agent": _clean_header(user_agent) or "fntv-iptv-proxy/1.0",
            "Accept": "*/*",
        }
        clean_ref = _clean_header(referer)
        if clean_ref:
            req_headers["Referer"] = clean_ref
        clean_range = _clean_header(range_header)
        if clean_range:
            req_headers["Range"] = clean_range

        req_method = "HEAD" if method.upper() == "HEAD" else "GET"
        req = urllib.request.Request(target_url, headers=req_headers, method=req_method)

        try:
            resp = urllib.request.urlopen(req, timeout=max(2.0, float(timeout)))
        except urllib.error.HTTPError as exc:
            status = exc.code if 400 <= exc.code < 600 else 502
            try:
                exc.close()
            except Exception:
                pass
            log.warning("HTTP relay upstream error %s for %s (%s)", status, slug, mask_url_secrets(target_url))
            return {
                "status": status,
                "mimetype": "text/plain",
                "headers": {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
                "body": f"Upstream HTTP error ({status})\n".encode("utf-8"),
            }
        except Exception as exc:
            log.warning("HTTP relay failed for %s (%s): %s", slug, mask_url_secrets(target_url), mask_url_secrets(str(exc)))
            return {
                "status": 502,
                "mimetype": "text/plain",
                "headers": {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
                "body": b"Upstream connection failed\n",
            }

        final_url = resp.geturl() or target_url
        if urlsplit(final_url).scheme.lower() not in {"http", "https"}:
            try:
                resp.close()
            except Exception:
                pass
            log.warning("HTTP relay blocked unsafe redirect scheme for %s", slug)
            return {
                "status": 502,
                "mimetype": "text/plain",
                "headers": {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
                "body": b"Blocked unsupported upstream redirect\n",
            }

        upstream_status = int(getattr(resp, "status", 200) or 200)
        if upstream_status not in {200, 206}:
            upstream_status = 200
        ctype = (resp.headers.get("Content-Type") or "application/octet-stream").split(";", 1)[0].strip().lower()
        content_len = resp.headers.get("Content-Length")
        content_range = resp.headers.get("Content-Range")
        accept_ranges = resp.headers.get("Accept-Ranges")

        if req_method == "HEAD":
            try:
                resp.close()
            except Exception:
                pass
            out_headers = {
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Access-Control-Allow-Origin": "*",
            }
            if content_len:
                out_headers["Content-Length"] = content_len
            return {
                "status": 200,
                "mimetype": ctype or "application/octet-stream",
                "headers": out_headers,
                "body": b"",
            }

        is_m3u8 = (
            ctype in _M3U8_CONTENT_TYPES
            or urlsplit(final_url).path.lower().endswith(".m3u8")
        )

        # Peek first chunk to detect HLS playlists served with text/plain or octet-stream
        first_chunk = b""
        if not is_m3u8 and ctype in {"text/plain", "application/octet-stream", ""}:
            try:
                first_chunk = resp.read(4096)
            except Exception:
                first_chunk = b""
            if first_chunk.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U"):
                is_m3u8 = True

        if is_m3u8:
            try:
                chunks = [first_chunk] if first_chunk else []
                total = len(first_chunk)
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_PLAYLIST_BYTES:
                        raise ValueError("Relayed playlist too large")
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
            except Exception as exc:
                log.warning("HTTP relay playlist read error for %s: %s", slug, exc)
                return {
                    "status": 502,
                    "mimetype": "text/plain",
                    "headers": {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
                    "body": b"Failed to read upstream playlist\n",
                }
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

            if raw_bytes[:2] == b"\x1f\x8b":
                try:
                    decomp_chunks: list[bytes] = []
                    decomp_total = 0
                    with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode="rb") as gz:
                        while True:
                            dc = gz.read(65536)
                            if not dc:
                                break
                            decomp_total += len(dc)
                            if decomp_total > _MAX_PLAYLIST_BYTES:
                                raise ValueError("Decompressed relayed playlist too large")
                            decomp_chunks.append(dc)
                    raw_bytes = b"".join(decomp_chunks)
                except Exception as exc:
                    log.warning("HTTP relay gunzip error for %s: %s", slug, exc)
                    return {
                        "status": 502,
                        "mimetype": "text/plain",
                        "headers": {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
                        "body": b"Failed to decompress upstream playlist\n",
                    }

            text = raw_bytes.decode("utf-8-sig", errors="replace")
            rewritten = self.rewrite_hls_manifest(slug, text, final_url, token=token)
            if count_bytes and bandwidth is not None:
                bandwidth.record(len(rewritten))
            return {
                "status": 200,
                "mimetype": "application/vnd.apple.mpegurl",
                "headers": {
                    "Content-Length": str(len(rewritten)),
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Access-Control-Allow-Origin": "*",
                },
                "body": rewritten,
            }

        def _stream_chunks() -> Iterator[bytes]:
            try:
                if first_chunk:
                    if count_bytes and bandwidth is not None:
                        bandwidth.record(len(first_chunk))
                    yield first_chunk
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    if count_bytes and bandwidth is not None:
                        bandwidth.record(len(chunk))
                    yield chunk
            except Exception:
                pass
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

        out_headers = {
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Access-Control-Allow-Origin": "*",
        }
        if content_len:
            out_headers["Content-Length"] = content_len
        if content_range:
            out_headers["Content-Range"] = content_range
        if accept_ranges:
            out_headers["Accept-Ranges"] = accept_ranges

        return {
            "status": upstream_status,
            "mimetype": ctype or "video/mp2t",
            "headers": out_headers,
            "body": _stream_chunks(),
        }
