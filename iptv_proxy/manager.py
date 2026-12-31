from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from typing import Any, BinaryIO

from .config import (
    Config,
    DEFAULT_EPG_URL,
    DEFAULT_M3U_CANDIDATES,
    LOG_DATEFMT,
    PLAYBACK_PROFILES,
    VALID_PLAYBACK_PROFILES,
)
from .epg import EPGCache
from .m3u import generate_proxy_m3u, parse_m3u, resolve_channel_metadata
from .metrics import BandwidthMeter, SystemMetricsCollector
from .transcoder import (
    ProbeResult,
    build_ffmpeg_cmd,
    derive_vaapi_bitrate,
    is_vaapi_available,
    mask_url_secrets,
    probe_stream,
)

log = logging.getLogger("iptv")

_PROBE_CACHE_TTL = 3600.0
_RELOAD_STAT_INTERVAL = 0.5
_STALL_WINDOW_S = 120.0
_MAX_STALL_RESTARTS_WINDOW = 3
_MAX_RETIRED_DIRS_PER_SLUG = 3
_MEDIA_SEQ_RE = re.compile(rb"#EXT-X-MEDIA-SEQUENCE:(\d+)")
_EXTINF_DUR_RE = re.compile(rb"#EXTINF:([0-9]+(?:\.[0-9]+)?)")
_EXTINF_SEG_RE = re.compile(rb"#EXTINF:([0-9]+(?:\.[0-9]+)?)[^\n]*\r?\n\s*([^\s#][^\r\n]*)")
_SEGMENT_GEN_RE = re.compile(r"^seg_(\d+)_\d+\.ts$")

_VAAPI_ERR_KEYWORDS = (
    "vaapi",
    "libva",
    "va_open",
    "h264_vaapi",
    "hwupload",
    "hwaccel",
    "/dev/dri",
    "device creation failed",
    "deinterlace_vaapi",
    "scale_vaapi",
    "impossible to convert between the formats",
    "failed to inject frame into filter network",
    "p010",
    "invalid argument",
)
_VAAPI_DEINT_ERR_KEYWORDS = (
    "deinterlace_vaapi",
    "p010",
    "failed to inject frame into filter network",
    "invalid argument",
)
_NETWORK_ERR_KEYWORDS = (
    "connection refused",
    "connection timed out",
    "timed out",
    "no route to host",
    "name or service not known",
    "temporary failure in name resolution",
    "network is unreachable",
    "404 not found",
    "403 forbidden",
    "401 unauthorized",
    "503 service unavailable",
    "server returned",
    "end of file",
    "broken pipe",
    "invalid data found when processing input",
)


class LogBufferHandler(logging.Handler):
    """Thread-safe in-memory ring buffer capturing recent log lines for the Web UI."""

    def __init__(self, maxlen: int = 300) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._entries: deque[dict[str, str]] = deque(maxlen=max(50, maxlen))
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            ts = time.strftime(LOG_DATEFMT, time.localtime(record.created))
            msg = mask_url_secrets(record.getMessage())
            entry = {
                "ts": ts,
                "level": record.levelname,
                "logger": record.name,
                "message": msg[:1000],
            }
            with self._lock:
                self._entries.append(entry)
        except Exception:
            pass

    def get_entries(self, *, level: str = "ALL", limit: int = 200) -> list[dict[str, str]]:
        min_level = 0
        level_up = (level or "ALL").upper()
        if level_up != "ALL":
            min_level = getattr(logging, level_up, 0)
            if not isinstance(min_level, int):
                min_level = 0

        with self._lock:
            items = list(self._entries)

        if min_level > 0:
            items = [e for e in items if getattr(logging, e["level"], 0) >= min_level]

        capped = max(1, min(limit, 1000))
        return items[-capped:]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def _channel_label(slug: str, name: str = "") -> str:
    if name and name != slug:
        return f"{slug} ({name})"
    return slug


@dataclass
class _StreamSession:
    slug: str
    name: str
    url: str
    proc: subprocess.Popen[bytes]
    out_dir: Path
    started_at: float
    last_access: float
    started_wall: float = field(default_factory=time.time)
    session_gen: int = 0
    start_number: int = 0
    discontinuity_seq: int = 0
    video_backend: str = "software"
    copy_audio: bool = False
    ready: bool = False
    first_seg_logged: bool = False
    cleaned: bool = False
    fps: float | None = None
    speed: float | None = None
    drop_frames: int = 0
    bitrate_kbps: float | None = None
    bytes_served: int = 0
    clients: dict[str, float] = field(default_factory=dict)
    seen_clients: list[str] = field(default_factory=list)
    stderr_tail: deque[str] = field(default_factory=lambda: deque(maxlen=20))
    stderr_lock: threading.Lock = field(default_factory=threading.Lock)
    last_progress_marker: tuple[int, str] | None = None
    last_playlist_progress_at: float = 0.0
    stall_restarts: int = 0
    fallback_started: bool = False
    fallback_done: threading.Event = field(default_factory=threading.Event)
    fallback_session: _StreamSession | None = None
    replaced_by: _StreamSession | None = None

    @property
    def label(self) -> str:
        return _channel_label(self.slug, self.name)

    @property
    def first_seg_name(self) -> bytes:
        num = f"{self.start_number:03d}"
        if self.session_gen > 0:
            return f"seg_{self.session_gen}_{num}.ts".encode("ascii")
        return f"seg_{num}.ts".encode("ascii")


def _drain_stderr(
    label: str,
    stream: Any,
    tail: deque[str] | None = None,
    lock: threading.Lock | None = None,
) -> None:
    try:
        for raw_line in iter(stream.readline, b""):
            text = raw_line.decode("utf-8", errors="replace").strip()
            if text:
                clipped = mask_url_secrets(text)[:500]
                if tail is not None:
                    if lock is not None:
                        with lock:
                            tail.append(clipped)
                    else:
                        tail.append(clipped)
                log.warning("[ffmpeg:%s] %s", label, clipped)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _parse_progress_line(session: _StreamSession, line: str) -> None:
    if "=" not in line:
        return
    key, raw_val = line.split("=", 1)
    key = key.strip()
    val = raw_val.strip()
    if not val or val.upper() == "N/A":
        return
    if key == "fps":
        try:
            fps_v = float(val)
            if fps_v >= 0:
                session.fps = round(fps_v, 1)
        except ValueError:
            pass
    elif key == "speed":
        try:
            sp_v = float(val.rstrip("xX"))
            if sp_v >= 0:
                session.speed = round(sp_v, 2)
        except ValueError:
            pass
    elif key == "drop_frames":
        try:
            session.drop_frames = max(0, int(val))
        except ValueError:
            pass
    elif key == "bitrate" and session.bitrate_kbps is None:
        cleaned = val.lower().replace("kbits/s", "").strip()
        try:
            br = float(cleaned)
            if br > 0:
                session.bitrate_kbps = round(br, 1)
        except ValueError:
            pass


def _drain_progress(session: _StreamSession, stream: Any) -> None:
    try:
        for raw_line in iter(stream.readline, b""):
            text = raw_line.decode("utf-8", errors="replace").strip()
            if text:
                _parse_progress_line(session, text)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _compute_hls_bitrate_kbps(out_dir: Path, content: bytes) -> float | None:
    """Compute actual HLS output bitrate (kbps) from current playlist segments on disk."""
    total_bytes = 0
    total_dur = 0.0
    for m in _EXTINF_SEG_RE.finditer(content):
        try:
            dur = float(m.group(1))
            seg_name = m.group(2).decode("ascii", errors="ignore").strip()
        except ValueError:
            continue
        if dur <= 0 or not seg_name or seg_name in {".", ".."} or "/" in seg_name or "\\" in seg_name:
            continue
        try:
            sz = os.path.getsize(out_dir / seg_name)
        except OSError:
            continue
        if sz > 0:
            total_bytes += sz
            total_dur += dur
    if total_bytes <= 0 or total_dur <= 0.1:
        return None
    return round((total_bytes * 8.0) / total_dur / 1000.0, 1)


def _playlist_stats(content: bytes) -> tuple[int, float]:
    """Return (segment_count, total_duration_seconds) from an HLS playlist."""
    durs = [float(m.group(1)) for m in _EXTINF_DUR_RE.finditer(content)]
    return len(durs), sum(durs)


def _playlist_progress_marker(content: bytes) -> tuple[int, str] | None:
    """Return (media_seq, last_segment_name) identifying the latest HLS playlist output."""
    segs = _EXTINF_SEG_RE.findall(content)
    if not segs:
        return None
    m_seq = _MEDIA_SEQ_RE.search(content)
    media_seq = int(m_seq.group(1)) if m_seq else 0
    last_seg = segs[-1][1].decode("ascii", errors="ignore").strip()
    return media_seq, last_seg


def rewrite_playlist_for_continuity(content: bytes, session: _StreamSession) -> tuple[bytes, int]:
    """Ensure RFC 8216 discontinuity headers on restarted sessions and return (content, next_seq)."""
    m_seq = _MEDIA_SEQ_RE.search(content)
    media_seq = int(m_seq.group(1)) if m_seq else session.start_number
    seg_count = content.count(b"#EXTINF:")
    next_seq = media_seq + seg_count

    if session.discontinuity_seq <= 0:
        return content, next_seq

    lines = content.splitlines()
    first_seg = session.first_seg_name
    has_first_seg = first_seg in {ln.strip() for ln in lines}
    dseq_val = session.discontinuity_seq - 1 if has_first_seg else session.discontinuity_seq
    dseq_header = f"#EXT-X-DISCONTINUITY-SEQUENCE:{dseq_val}".encode("ascii")

    out_lines: list[bytes] = []
    inserted_dseq = False
    inserted_disc = False

    i = 0
    while i < len(lines):
        line = lines[i]
        # Avoid duplicating if already present
        if line.startswith(b"#EXT-X-DISCONTINUITY-SEQUENCE:"):
            inserted_dseq = True
            out_lines.append(dseq_header)
            i += 1
            continue

        if has_first_seg and not inserted_disc and line.startswith(b"#EXTINF:") and i + 1 < len(lines):
            if lines[i + 1].strip() == first_seg:
                out_lines.append(b"#EXT-X-DISCONTINUITY")
                inserted_disc = True

        out_lines.append(line)
        if not inserted_dseq and line.startswith(b"#EXT-X-MEDIA-SEQUENCE:"):
            out_lines.append(dseq_header)
            inserted_dseq = True
        i += 1

    if not inserted_dseq and out_lines:
        out_lines.insert(1, dseq_header)

    trailing_nl = b"\n" if content.endswith(b"\n") else b""
    return b"\n".join(out_lines) + trailing_nl, next_seq


class ProxyManager:
    """Thread-safe lifecycle manager for M3U channels, EPG proxy, probes, and FFmpeg sessions."""

    def __init__(self, cfg: Config | None = None, *, log_buffer: LogBufferHandler | None = None) -> None:
        self.cfg = cfg or Config.from_env()
        self.log_buffer = log_buffer or LogBufferHandler(maxlen=self.cfg.log_buffer_size)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._stopping = False
        self._cleanup_thread: threading.Thread | None = None

        self._m3u_sig: tuple[str, int, int, int] | None = None
        self._last_stat_check = 0.0
        self._last_m3u_error: str | None = None
        self._channels: list[dict[str, Any]] = []
        self._channels_by_slug: dict[str, dict[str, Any]] = {}
        self._rtsp: dict[str, str] = {}
        self._source_epg_url: str | None = None
        self._m3u_render_cache: dict[tuple[tuple[str, int, int, int] | None, str, str, int, bool], bytes] = {}

        self._procs: dict[str, _StreamSession] = {}
        self._retired_dirs: dict[tuple[str, int], tuple[Path, float]] = {}
        self._stall_restart_times: dict[str, deque[float]] = {}
        self._fail_until: dict[str, float] = {}
        self._probe_cache: dict[str, ProbeResult] = {}
        self._probe_inflight: dict[str, threading.Event] = {}
        self._hwdecode_fallback: dict[str, str] = {}
        self._next_media_seq: dict[str, int] = {}
        self._discontinuity_seq: dict[str, int] = {}
        self._vaapi_disabled = False
        self._gen = 0
        self._epg_optimize_tvg_name = self.cfg.epg_optimize_tvg_name
        self._playback_profile = self.cfg.playback_profile
        self._settings_persisted = False
        self._settings_persist_error: str | None = None
        self._settings_ro_warned = False
        self._history: deque[dict[str, Any]] = deque(maxlen=100)
        self.bandwidth = BandwidthMeter(window_s=5.0)
        self.metrics = SystemMetricsCollector()

        # Background low-concurrency probe job state
        self._probe_job_lock = threading.Lock()
        self._probe_cancel_event = threading.Event()
        self._probe_thread: threading.Thread | None = None
        self._probe_job: dict[str, Any] = {
            "running": False,
            "total": 0,
            "completed": 0,
            "ok": 0,
            "failed": 0,
            "cancelled": False,
            "started_at": None,
            "finished_at": None,
        }

        self.epg = EPGCache(
            self.upstream_epg_url,
            ttl=self.cfg.epg_cache_ttl,
            enabled=self.cfg.epg_proxy,
        )
        self._load_persisted_settings()

    def _resolve_m3u_path(self) -> str | None:
        if self.cfg.m3u_path:
            return self.cfg.m3u_path
        for candidate in DEFAULT_M3U_CANDIDATES:
            if os.path.exists(candidate):
                return candidate
        return None

    def _resolve_settings_path(self) -> Path:
        if self.cfg.settings_path:
            return Path(self.cfg.settings_path)
        m3u = self._resolve_m3u_path()
        if m3u:
            return Path(os.path.abspath(m3u)).parent / "settings.json"
        if Path("/config").is_dir():
            return Path("/config/settings.json")
        return Path("settings.json")

    def _probe_settings_writable(self, target: Path) -> tuple[bool, str | None]:
        parent = target.parent
        if not parent.exists():
            return False, f"Directory does not exist: {parent}"
        if hasattr(os, "statvfs"):
            try:
                st_vfs = os.statvfs(parent)
                if st_vfs.f_flag & getattr(os, "ST_RDONLY", 1):
                    return False, "Read-only filesystem (:ro mount)"
            except OSError as exc:
                return False, str(exc)
        if target.exists():
            if not os.access(target, os.W_OK):
                return False, "No write permission for settings file"
        elif not os.access(parent, os.W_OK):
            return False, "No write permission for config directory"
        return True, None

    def _load_persisted_settings(self) -> None:
        target = self._resolve_settings_path()
        if not target.is_file():
            return
        try:
            raw = target.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError) as exc:
            log.warning("Failed to load persisted settings from %s: %s", target, exc)
            return
        if not isinstance(data, dict):
            return

        loaded_keys: list[str] = []
        with self._lock:
            if "epg_optimize_tvg_name" in data and isinstance(data["epg_optimize_tvg_name"], bool):
                self._epg_optimize_tvg_name = data["epg_optimize_tvg_name"]
                loaded_keys.append(f"epg_optimize_tvg_name={self._epg_optimize_tvg_name}")
            raw_prof = data.get("playback_profile")
            if isinstance(raw_prof, str):
                norm_prof = raw_prof.strip().lower()
                if norm_prof in VALID_PLAYBACK_PROFILES:
                    if norm_prof == "env" and not self.cfg.has_custom_playback_env:
                        norm_prof = "balanced"
                    self._playback_profile = norm_prof
                    loaded_keys.append(f"playback_profile={norm_prof}")
            self._settings_persisted = True
        if loaded_keys:
            log.info("Loaded persisted settings from %s (%s)", target, ", ".join(loaded_keys))

    def _save_persisted_settings(self) -> bool:
        target = self._resolve_settings_path()
        with self._lock:
            payload = {
                "version": 1,
                "playback_profile": self._playback_profile,
                "epg_optimize_tvg_name": self._epg_optimize_tvg_name,
            }
        encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        tmp_path = target.parent / f".settings.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(encoded)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, target)
        except OSError as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            with self._lock:
                self._settings_persisted = False
                self._settings_persist_error = str(exc)
                warn = not self._settings_ro_warned
                self._settings_ro_warned = True
            if warn:
                log.warning(
                    "Cannot persist settings to %s (%s); keeping changes in memory only. "
                    "Remove ':ro' from /config mount or set SETTINGS_PATH to enable persistence.",
                    target,
                    exc,
                )
            return False

        with self._lock:
            self._settings_persisted = True
            self._settings_persist_error = None
            self._settings_ro_warned = False
        return True

    def settings_storage_status(self) -> dict[str, Any]:
        target = self._resolve_settings_path()
        writable, probe_err = self._probe_settings_writable(target)
        with self._lock:
            persisted = self._settings_persisted
            last_err = self._settings_persist_error
        if last_err:
            writable = False
        return {
            "path": str(target),
            "writable": writable,
            "persisted": persisted,
            "error": last_err or probe_err,
        }

    def _effective_cfg_locked(self) -> Config:
        return self.cfg.with_playback_profile(self._playback_profile)

    def effective_config(self) -> Config:
        with self._lock:
            return self._effective_cfg_locked()

    @property
    def playback_profile(self) -> str:
        with self._lock:
            return self._playback_profile

    def playback_profiles_info(self) -> list[dict[str, Any]]:
        return [
            {
                "id": p["id"],
                "label": p["label"],
                "desc": p["desc"],
                "max_height": p["ffmpeg_max_height"],
                "maxrate": p["ffmpeg_maxrate"],
                "vaapi_bitrate": p["ffmpeg_vaapi_bitrate"],
                "hls_time": p["hls_time"],
                "hls_init_time": p["hls_init_time"],
                "hls_ready_segments": p["hls_ready_segments"],
                "stall_timeout": p["stall_timeout"],
            }
            for p in PLAYBACK_PROFILES.values()
        ]

    def _log_m3u_error_once(self, msg: str, *args: Any) -> None:
        rendered = msg % args if args else msg
        with self._lock:
            if rendered == self._last_m3u_error:
                return
            self._last_m3u_error = rendered
        log.error("%s", rendered)

    def reload_if_changed(self, *, force: bool = True) -> None:
        now = time.monotonic()
        if not force:
            with self._lock:
                if self._m3u_sig is not None and (now - self._last_stat_check) < _RELOAD_STAT_INTERVAL:
                    return
                self._last_stat_check = now

        path = self._resolve_m3u_path()
        if path is None:
            self._log_m3u_error_once(
                "No M3U file found (checked %s). Mount a directory with iptv_channels.m3u or set M3U_PATH.",
                ", ".join(DEFAULT_M3U_CANDIDATES),
            )
            return

        try:
            st = os.stat(path)
        except OSError as exc:
            self._log_m3u_error_once("Cannot stat M3U file %s: %s", path, exc)
            return

        if not stat.S_ISREG(st.st_mode):
            self._log_m3u_error_once(
                "M3U path %s is not a regular file (possibly a directory created by a missing Docker bind mount). "
                "Mount the parent directory (e.g. ./config:/config:ro) or create the file before starting.",
                path,
            )
            return

        sig = (os.path.abspath(path), st.st_mtime_ns, st.st_size, st.st_ino)
        with self._lock:
            self._last_stat_check = now
            if sig == self._m3u_sig:
                return

        try:
            channels, source_epg_url = parse_m3u(path)
        except OSError as exc:
            self._log_m3u_error_once("Failed to read M3U file %s: %s", path, exc)
            return

        new_rtsp = {ch["slug"]: ch["url"] for ch in channels}
        new_by_slug = {ch["slug"]: ch for ch in channels}
        valid_urls = set(new_rtsp.values())
        to_terminate: list[_StreamSession] = []
        retired_to_delete: list[Path] = []

        with self._lock:
            if sig == self._m3u_sig:
                return
            self._channels = channels
            self._channels_by_slug = new_by_slug
            self._rtsp = new_rtsp
            self._source_epg_url = source_epg_url
            self._m3u_sig = sig
            self._last_m3u_error = None
            self._m3u_render_cache.clear()

            for slug in list(self._procs):
                session = self._procs[slug]
                if slug not in new_rtsp or new_rtsp[slug] != session.url:
                    to_terminate.append(self._procs.pop(slug))
                    retired_to_delete.extend(self._pop_retired_for_slug_locked(slug))
                else:
                    session.name = new_by_slug[slug]["name"]

            for key in list(self._retired_dirs):
                if key[0] not in new_rtsp:
                    retired_to_delete.append(self._retired_dirs.pop(key)[0])

            for slug in list(self._fail_until):
                if slug not in new_rtsp:
                    self._fail_until.pop(slug, None)

            for slug in list(self._stall_restart_times):
                if slug not in new_rtsp:
                    self._stall_restart_times.pop(slug, None)

            for slug in list(self._next_media_seq):
                if slug not in new_rtsp:
                    self._next_media_seq.pop(slug, None)
                    self._discontinuity_seq.pop(slug, None)

            for cached_url in list(self._probe_cache):
                if cached_url not in valid_urls:
                    self._probe_cache.pop(cached_url, None)

            for cached_url in list(self._hwdecode_fallback):
                if cached_url not in valid_urls:
                    self._hwdecode_fallback.pop(cached_url, None)

        log.info("M3U loaded from %s: %d channels", path, len(channels))
        for session in to_terminate:
            self._terminate_session(session, reason="channel removed or updated")
        for old_dir in retired_to_delete:
            shutil.rmtree(old_dir, ignore_errors=True)

    def upstream_epg_url(self) -> str:
        with self._lock:
            source_epg = self._source_epg_url
        if self.cfg.epg_url is not None:
            return self.cfg.epg_url
        if source_epg:
            return source_epg
        return DEFAULT_EPG_URL

    def effective_epg_url(self, base_url: str = "") -> str:
        upstream = self.upstream_epg_url()
        if not upstream:
            return ""
        if self.cfg.epg_proxy and base_url:
            return f"{base_url}/epg.xml"
        return upstream

    @property
    def epg_optimize_tvg_name(self) -> bool:
        with self._lock:
            return self._epg_optimize_tvg_name

    def set_epg_optimize_tvg_name(self, enabled: bool) -> bool:
        """Toggle EPG tvg-name normalization (channel line merging in fnTV) at runtime."""
        val = bool(enabled)
        with self._lock:
            changed = self._epg_optimize_tvg_name != val
            self._epg_optimize_tvg_name = val
            if changed:
                self._m3u_render_cache.clear()
        if changed:
            log.info("Channel line merge (EPG tvg-name optimization) set to %s", val)
        self._save_persisted_settings()
        return val

    def set_playback_profile(self, profile: str) -> dict[str, Any]:
        """Switch active playback preset, persist if writable, and seamlessly restart live streams."""
        normalized = (profile or "").strip().lower()
        if normalized not in VALID_PLAYBACK_PROFILES:
            raise ValueError(f"Invalid playback profile: {profile!r}")
        target_profile = (
            "balanced"
            if (normalized == "env" and not self.cfg.has_custom_playback_env)
            else normalized
        )
        with self._lock:
            old_eff = self._effective_cfg_locked()
            changed = self._playback_profile != target_profile
            self._playback_profile = target_profile
            new_eff = self._effective_cfg_locked()
        persisted = self._save_persisted_settings()
        restarted = 0
        if old_eff != new_eff:
            log.info(
                "Playback profile changed to %s (max_height=%d, maxrate=%s, vaapi_br=%s, "
                "hls_time=%ds, ready=%d, stall=%.0fs)",
                target_profile,
                new_eff.ffmpeg_max_height,
                new_eff.ffmpeg_maxrate or "unlimited",
                derive_vaapi_bitrate(new_eff.ffmpeg_maxrate, new_eff.ffmpeg_vaapi_bitrate)
                if new_eff.ffmpeg_maxrate
                else "qp",
                new_eff.hls_time,
                new_eff.hls_ready_segments,
                new_eff.stall_timeout,
            )
            restarted = self.restart_active_streams(reason="playback profile changed")
        elif changed:
            log.info("Playback profile set to %s", target_profile)
        return {
            "playback_profile": target_profile,
            "restarted_streams": restarted,
            "persisted": persisted,
            "settings_storage": self.settings_storage_status(),
        }

    def render_proxy_m3u_bytes(self, base_url: str) -> bytes:
        epg_url = self.effective_epg_url(base_url)
        epg_ver = self.epg.version
        with self._lock:
            optimize_tvg_name = self._epg_optimize_tvg_name
            cache_key = (self._m3u_sig, base_url, epg_url, epg_ver, optimize_tvg_name)
            cached = self._m3u_render_cache.get(cache_key)
            if cached is not None:
                return cached
            channels = list(self._channels)

        rendered = generate_proxy_m3u(
            channels,
            base_url,
            epg_url,
            auto_group=self.cfg.auto_group,
            auto_logo=self.cfg.auto_logo,
            logo_url_template=self.cfg.logo_url_template,
            epg_lookup=self.epg.lookup_channel if self.cfg.epg_proxy else None,
            optimize_tvg_name=optimize_tvg_name,
        ).encode("utf-8")
        with self._lock:
            if len(self._m3u_render_cache) >= 32:
                self._m3u_render_cache.clear()
            self._m3u_render_cache[cache_key] = rendered
        return rendered

    def snapshot_channels(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._channels)

    def enriched_channels(self, base_url: str) -> list[dict[str, Any]]:
        """Return safe channel metadata (without raw upstream URLs/credentials) for the Web UI."""
        with self._lock:
            channels = list(self._channels)
            active_slugs = set(self._procs.keys())
            probes = dict(self._probe_cache)
            optimize_tvg_name = self._epg_optimize_tvg_name

        epg_lookup = self.epg.lookup_channel if self.cfg.epg_proxy else None
        result: list[dict[str, Any]] = []
        for ch in channels:
            meta = resolve_channel_metadata(
                ch,
                auto_group=self.cfg.auto_group,
                auto_logo=self.cfg.auto_logo,
                logo_url_template=self.cfg.logo_url_template,
                epg_lookup=epg_lookup,
                optimize_tvg_name=optimize_tvg_name,
            )
            probe = probes.get(ch["url"])
            result.append({
                "slug": ch["slug"],
                "name": ch["name"],
                "group": meta.get("group-title", ""),
                "original_group": (ch.get("extras") or {}).get("group-title", ""),
                "tvg_id": meta.get("tvg-id", ""),
                "tvg_name": meta.get("tvg-name", ""),
                "tvg_logo": meta.get("tvg-logo", ""),
                "hls_url": f"{base_url}/{ch['slug']}/index.m3u8",
                "active": ch["slug"] in active_slugs,
                "probe": probe.to_dict() if probe is not None else None,
            })
        return result

    def _active_hwaccel_label(self) -> str:
        with self._lock:
            disabled = self._vaapi_disabled
        if not disabled and is_vaapi_available(self.cfg):
            if self.cfg.ffmpeg_hwdecode != "none":
                return "vaapi_full"
            return "vaapi"
        return "software"

    def _get_or_probe(self, url: str, *, force: bool = False) -> ProbeResult:
        """Return cached ProbeResult or run ffprobe with per-URL deduplication."""
        now = time.monotonic()
        event: threading.Event | None = None
        is_owner = False

        with self._lock:
            if not force:
                cached = self._probe_cache.get(url)
                if cached is not None and (now - cached.probed_at) < _PROBE_CACHE_TTL:
                    return cached
            existing_event = self._probe_inflight.get(url)
            if existing_event is not None:
                event = existing_event
            else:
                event = threading.Event()
                self._probe_inflight[url] = event
                is_owner = True

        if not is_owner and event is not None:
            event.wait(timeout=max(2.0, self.cfg.ffmpeg_timeout + 1.5))
            with self._lock:
                cached = self._probe_cache.get(url)
                if cached is not None:
                    return cached
            return ProbeResult(can_copy_video=False, can_copy_audio=False, probed_at=time.monotonic(), ok=False)

        try:
            probe_res = probe_stream(url, self.effective_config())
            with self._lock:
                self._probe_cache[url] = probe_res
            return probe_res
        finally:
            with self._lock:
                self._probe_inflight.pop(url, None)
            if event is not None:
                event.set()

    def _choose_codecs(
        self,
        url: str,
        *,
        cfg: Config | None = None,
        force_software: bool = False,
        backend_override: str | None = None,
    ) -> tuple[str, bool]:
        """Resolve (video_backend, copy_audio) for a stream URL."""
        eff_cfg = cfg or self.effective_config()
        need_probe = eff_cfg.ffmpeg_video_mode == "auto" or eff_cfg.ffmpeg_audio_mode == "auto"
        probe_res: ProbeResult | None = None

        if need_probe:
            probe_res = self._get_or_probe(url)
        else:
            with self._lock:
                cached = self._probe_cache.get(url)
            if cached is not None and (time.monotonic() - cached.probed_at) < _PROBE_CACHE_TTL:
                probe_res = cached

        can_copy_video = False
        if probe_res is not None and probe_res.can_copy_video and not eff_cfg.ffmpeg_scale:
            within_height = (
                eff_cfg.ffmpeg_max_height <= 0
                or probe_res.height <= 0
                or probe_res.height <= eff_cfg.ffmpeg_max_height
            )
            can_copy_video = within_height

        if backend_override is not None:
            video_backend = backend_override
        elif force_software:
            video_backend = "software"
        elif eff_cfg.ffmpeg_copy_video or eff_cfg.ffmpeg_video_mode == "copy":
            video_backend = "copy"
        elif eff_cfg.ffmpeg_video_mode == "auto" and can_copy_video:
            video_backend = "copy"
        else:
            hw_label = self._active_hwaccel_label()
            if hw_label == "vaapi_full":
                with self._lock:
                    per_url_fb = self._hwdecode_fallback.get(url)
                if per_url_fb:
                    video_backend = per_url_fb
                elif (
                    probe_res is not None
                    and probe_res.ok
                    and ("10" in probe_res.pix_fmt or probe_res.height >= 2160)
                ):
                    # 4K / 10-bit live streams are progressive; skip deinterlace_vaapi to avoid P010 VPP issues
                    video_backend = "vaapi_nodeint"
                else:
                    video_backend = "vaapi_full"
            elif hw_label == "vaapi":
                video_backend = "vaapi"
            else:
                video_backend = "software"

        if eff_cfg.ffmpeg_audio_mode == "copy":
            copy_audio = True
        elif eff_cfg.ffmpeg_audio_mode == "auto" and probe_res is not None and probe_res.can_copy_audio:
            copy_audio = True
        else:
            copy_audio = False

        return video_backend, copy_audio

    def _spawn_ffmpeg(
        self,
        label: str,
        url: str,
        out_dir: Path,
        *,
        cfg: Config | None = None,
        video_backend: str,
        copy_audio: bool,
        session_gen: int,
        start_number: int = 0,
        stderr_tail: deque[str] | None = None,
        stderr_lock: threading.Lock | None = None,
    ) -> subprocess.Popen[bytes]:
        eff_cfg = cfg or self.effective_config()
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = build_ffmpeg_cmd(
            url,
            out_dir,
            eff_cfg,
            video_backend=video_backend,
            copy_audio=copy_audio,
            session_gen=session_gen,
            start_number=start_number,
        )
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name == "posix":
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **kwargs)
        if proc.stderr is not None:
            threading.Thread(
                target=_drain_stderr,
                args=(label, proc.stderr, stderr_tail, stderr_lock),
                daemon=True,
                name=f"ffmpeg-stderr-{session_gen}",
            ).start()
        return proc

    def _reap_dead_locked(self) -> list[_StreamSession]:
        dead: list[_StreamSession] = []
        for slug in list(self._procs):
            session = self._procs[slug]
            rc = session.proc.poll()
            if rc is not None:
                self._procs.pop(slug, None)
                dead.append(session)
                log.warning("ffmpeg for %s exited unexpectedly (rc=%s)", session.label, rc)
        return dead

    def _record_history(self, session: _StreamSession, reason: str) -> None:
        duration_s = round(max(0.0, time.monotonic() - session.started_at), 1)
        if not session.ready and duration_s < 1.0:
            return
        with self._lock:
            ch = self._channels_by_slug.get(session.slug)
            optimize_tvg_name = self._epg_optimize_tvg_name
        group = ""
        if ch is not None:
            meta = resolve_channel_metadata(
                ch,
                auto_group=self.cfg.auto_group,
                auto_logo=False,
                epg_lookup=self.epg.lookup_channel if self.cfg.epg_proxy else None,
                optimize_tvg_name=optimize_tvg_name,
            )
            group = meta.get("group-title", "")
        entry = {
            "slug": session.slug,
            "name": session.name,
            "group": group,
            "video": session.video_backend,
            "audio": "copy" if session.copy_audio else "aac",
            "started_at": round(session.started_wall, 1),
            "ended_at": round(time.time(), 1),
            "duration_s": duration_s,
            "clients": list(session.seen_clients),
            "bitrate_kbps": session.bitrate_kbps,
            "bytes_served_mb": round(session.bytes_served / (1024.0 * 1024.0), 2),
            "stall_restarts": session.stall_restarts,
            "reason": reason,
        }
        with self._lock:
            self._history.append(entry)

    def get_history(self, *, limit: int = 50) -> list[dict[str, Any]]:
        capped = max(1, min(limit, 200))
        with self._lock:
            items = list(self._history)
        items.reverse()
        return items[:capped]

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    def _pop_retired_for_slug_locked(self, slug: str) -> list[Path]:
        dirs: list[Path] = []
        for key in [k for k in self._retired_dirs if k[0] == slug]:
            dirs.append(self._retired_dirs.pop(key)[0])
        return dirs

    def _retain_dir_locked(self, slug: str, session_gen: int, out_dir: Path, retain_s: float) -> list[Path]:
        expire = time.monotonic() + retain_s
        self._retired_dirs[(slug, session_gen)] = (out_dir, expire)
        same_slug = sorted(
            ((k, v) for k, v in self._retired_dirs.items() if k[0] == slug),
            key=lambda item: item[0][1],
        )
        evicted: list[Path] = []
        while len(same_slug) > _MAX_RETIRED_DIRS_PER_SLUG:
            old_key, (old_dir, _) = same_slug.pop(0)
            self._retired_dirs.pop(old_key, None)
            evicted.append(old_dir)
        return evicted

    def _sync_next_media_seq_from_disk(self, session: _StreamSession) -> None:
        """Advance _next_media_seq from session's latest playlist on disk before replacing it."""
        try:
            raw = (session.out_dir / "index.m3u8").read_bytes()
        except OSError:
            return
        if b"#EXTINF:" not in raw:
            return
        m_seq = _MEDIA_SEQ_RE.search(raw)
        media_seq = int(m_seq.group(1)) if m_seq else session.start_number
        next_seq = media_seq + raw.count(b"#EXTINF:")
        with self._lock:
            if next_seq > self._next_media_seq.get(session.slug, 0):
                self._next_media_seq[session.slug] = next_seq

    def _terminate_session(
        self,
        session: _StreamSession,
        *,
        reason: str = "stopped",
        record_history: bool = True,
        retain_segments_s: float = 0.0,
    ) -> None:
        with self._lock:
            if session.cleaned:
                return
            session.cleaned = True

        if record_history:
            self._record_history(session, reason)
        proc = session.proc
        if proc.poll() is None:
            log.info("Stopping ffmpeg for %s (%s)", session.label, reason)
            self._signal_proc(proc, force=False)
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                if proc.poll() is None:
                    self._signal_proc(proc, force=True)
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        log.warning("ffmpeg for %s did not exit after SIGKILL", session.label)

        should_retain = retain_segments_s > 0 and session.ready and session.session_gen > 0 and session.out_dir.exists()
        if should_retain:
            with self._lock:
                if not self._stopping:
                    evicted = self._retain_dir_locked(session.slug, session.session_gen, session.out_dir, retain_segments_s)
                else:
                    evicted = [session.out_dir]
            for old_dir in evicted:
                shutil.rmtree(old_dir, ignore_errors=True)
        else:
            shutil.rmtree(session.out_dir, ignore_errors=True)

    @staticmethod
    def _signal_proc(proc: subprocess.Popen[bytes], *, force: bool) -> None:
        if proc.poll() is not None:
            return
        try:
            if os.name == "posix":
                sig = signal.SIGKILL if force else signal.SIGTERM
                os.killpg(proc.pid, sig)
            else:
                if force:
                    proc.kill()
                else:
                    proc.terminate()
        except OSError:
            pass

    def stop_stream(self, slug: str, *, reason: str = "manual stop") -> bool:
        """Manually stop an active stream session."""
        with self._lock:
            session = self._procs.pop(slug, None)
            self._fail_until.pop(slug, None)
            self._stall_restart_times.pop(slug, None)
            retired = self._pop_retired_for_slug_locked(slug)
        for old_dir in retired:
            shutil.rmtree(old_dir, ignore_errors=True)
        if session is None:
            return False
        self._terminate_session(session, reason=reason)
        return True

    def _seamless_restart_session(
        self,
        slug: str,
        *,
        expected_session: _StreamSession,
        reason: str,
        is_stall: bool = False,
    ) -> bool:
        """Replace an active session seamlessly while retaining old segments during transition."""
        self._sync_next_media_seq_from_disk(expected_session)
        eff_cfg = self.effective_config()
        video_backend, copy_audio = self._choose_codecs(expected_session.url, cfg=eff_cfg)
        now = time.monotonic()

        with self._lock:
            if self._stopping or self._procs.get(slug) is not expected_session:
                return False
            current_url = self._rtsp.get(slug)
            if current_url is None:
                return False
            ch_info = self._channels_by_slug.get(slug)
            ch_name = ch_info["name"] if ch_info else expected_session.name

            self._gen += 1
            session_gen = self._gen
            start_number = self._next_media_seq.get(slug, 0)
            if start_number > 0:
                dseq = self._discontinuity_seq.get(slug, 0) + 1
            else:
                dseq = 0

            out_dir = self.cfg.hls_dir / f"{slug}_{session_gen}"
            stderr_tail: deque[str] = deque(maxlen=20)
            stderr_lock = threading.Lock()
            label = _channel_label(slug, ch_name)
            log.info(
                "Restarting ffmpeg for %s (%s; video=%s, audio=%s%s)",
                label,
                reason,
                video_backend,
                "copy" if copy_audio else "aac",
                f", seq={start_number}" if start_number > 0 else "",
            )
            try:
                proc = self._spawn_ffmpeg(
                    label,
                    current_url,
                    out_dir,
                    cfg=eff_cfg,
                    video_backend=video_backend,
                    copy_audio=copy_audio,
                    session_gen=session_gen,
                    start_number=start_number,
                    stderr_tail=stderr_tail,
                    stderr_lock=stderr_lock,
                )
            except OSError as exc:
                log.error("Failed to relaunch ffmpeg for %s: %s", label, exc)
                shutil.rmtree(out_dir, ignore_errors=True)
                return False

            if start_number > 0:
                self._discontinuity_seq[slug] = dseq
            new_session = _StreamSession(
                slug=slug,
                name=ch_name,
                url=current_url,
                proc=proc,
                out_dir=out_dir,
                started_at=now,
                last_access=max(expected_session.last_access, now),
                session_gen=session_gen,
                start_number=start_number,
                discontinuity_seq=dseq,
                video_backend=video_backend,
                copy_audio=copy_audio,
                clients=dict(expected_session.clients),
                seen_clients=list(expected_session.seen_clients),
                stderr_tail=stderr_tail,
                stderr_lock=stderr_lock,
                stall_restarts=expected_session.stall_restarts + (1 if is_stall else 0),
            )
            expected_session.replaced_by = new_session
            self._procs[slug] = new_session
            stdout_stream = getattr(proc, "stdout", None)
            if stdout_stream is not None:
                threading.Thread(
                    target=_drain_progress,
                    args=(new_session, stdout_stream),
                    daemon=True,
                    name=f"ffmpeg-progress-{session_gen}",
                ).start()

        self._terminate_session(
            expected_session,
            reason=reason,
            retain_segments_s=self.cfg.segment_retention_s,
        )
        return True

    def restart_active_streams(self, *, reason: str = "playback profile changed") -> int:
        """Seamlessly restart all live streams so new playback settings take effect immediately."""
        with self._lock:
            targets = list(self._procs.items())
        restarted = 0
        for slug, session in targets:
            if session.proc.poll() is not None:
                continue
            if self._seamless_restart_session(slug, expected_session=session, reason=reason, is_stall=False):
                restarted += 1
        return restarted

    @staticmethod
    def _touch_client_locked(session: _StreamSession, client_ip: str, now: float) -> None:
        if not client_ip:
            return
        if client_ip not in session.clients and len(session.clients) >= 200:
            oldest_ip = min(session.clients, key=lambda ip: session.clients[ip])
            session.clients.pop(oldest_ip, None)
        session.clients[client_ip] = now
        if client_ip not in session.seen_clients and len(session.seen_clients) < 20:
            session.seen_clients.append(client_ip)

    def ensure_stream(
        self,
        slug: str,
        *,
        force_software: bool = False,
        backend_override: str | None = None,
        is_fallback: bool = False,
        client_ip: str = "",
    ) -> tuple[_StreamSession | None, int | None]:
        """Ensure an active FFmpeg session for slug. Returns (session, error_status)."""
        now = time.monotonic()
        dead_to_terminate: list[_StreamSession] = []
        evicted_to_terminate: list[_StreamSession] = []
        early_result: tuple[_StreamSession | None, int | None] | None = None
        url: str | None = None
        bypass_cooldown = force_software or (backend_override is not None)

        # Fast path: reuse live session or reject unknown/cooling-down slug without probing
        with self._lock:
            dead_to_terminate.extend(self._reap_dead_locked())

            url = self._rtsp.get(slug)
            if url is None:
                early_result = (None, 404)
            else:
                existing = self._procs.get(slug)
                if existing is not None and existing.proc.poll() is None:
                    existing.last_access = now
                    self._touch_client_locked(existing, client_ip, now)
                    early_result = (existing, None)
                elif not bypass_cooldown and self._fail_until.get(slug, 0.0) > now:
                    early_result = (None, 502)

        for old in dead_to_terminate:
            self._sync_next_media_seq_from_disk(old)
            self._terminate_session(old, reason="dead", retain_segments_s=self.cfg.segment_retention_s)
        dead_to_terminate.clear()

        if early_result is not None:
            return early_result
        assert url is not None

        eff_cfg = self.effective_config()
        # Codec selection (may run ffprobe outside lock in 'auto' mode)
        video_backend, copy_audio = self._choose_codecs(
            url,
            cfg=eff_cfg,
            force_software=force_software,
            backend_override=backend_override,
        )

        session: _StreamSession | None = None
        error_status: int | None = None
        now = time.monotonic()

        with self._lock:
            dead_to_terminate.extend(self._reap_dead_locked())
            current_url = self._rtsp.get(slug)
            if current_url is None:
                error_status = 404
            else:
                ch_info = self._channels_by_slug.get(slug)
                ch_name = ch_info["name"] if ch_info else slug
                existing = self._procs.get(slug)
                if existing is not None and existing.proc.poll() is None:
                    existing.last_access = now
                    self._touch_client_locked(existing, client_ip, now)
                    session = existing
                else:
                    if existing is not None:
                        self._procs.pop(slug, None)
                        dead_to_terminate.append(existing)

                    if not bypass_cooldown and self._fail_until.get(slug, 0.0) > now:
                        error_status = 502
                    else:
                        while len(self._procs) >= self.cfg.max_concurrent:
                            oldest_slug = min(self._procs, key=lambda s: self._procs[s].last_access)
                            evicted_to_terminate.append(self._procs.pop(oldest_slug))

                        self._gen += 1
                        session_gen = self._gen
                        start_number = self._next_media_seq.get(slug, 0)
                        if start_number > 0:
                            dseq = (
                                self._discontinuity_seq.get(slug, 0)
                                if is_fallback
                                else self._discontinuity_seq.get(slug, 0) + 1
                            )
                        else:
                            dseq = 0

                        out_dir = self.cfg.hls_dir / f"{slug}_{session_gen}"
                        stderr_tail: deque[str] = deque(maxlen=20)
                        stderr_lock = threading.Lock()
                        label = _channel_label(slug, ch_name)
                        log.info(
                            "Starting ffmpeg for %s (video=%s, audio=%s%s%s)",
                            label,
                            video_backend,
                            "copy" if copy_audio else "aac",
                            f", seq={start_number}" if start_number > 0 else "",
                            f", client={client_ip}" if client_ip else "",
                        )
                        try:
                            proc = self._spawn_ffmpeg(
                                label,
                                current_url,
                                out_dir,
                                cfg=eff_cfg,
                                video_backend=video_backend,
                                copy_audio=copy_audio,
                                session_gen=session_gen,
                                start_number=start_number,
                                stderr_tail=stderr_tail,
                                stderr_lock=stderr_lock,
                            )
                        except OSError as exc:
                            log.error("Failed to launch ffmpeg for %s: %s", label, exc)
                            shutil.rmtree(out_dir, ignore_errors=True)
                            if self.cfg.dead_source_cooldown > 0:
                                self._fail_until[slug] = now + self.cfg.dead_source_cooldown
                            error_status = 502
                        else:
                            if start_number > 0 and not is_fallback:
                                self._discontinuity_seq[slug] = dseq
                            session = _StreamSession(
                                slug=slug,
                                name=ch_name,
                                url=current_url,
                                proc=proc,
                                out_dir=out_dir,
                                started_at=now,
                                last_access=now,
                                session_gen=session_gen,
                                start_number=start_number,
                                discontinuity_seq=dseq,
                                video_backend=video_backend,
                                copy_audio=copy_audio,
                                stderr_tail=stderr_tail,
                                stderr_lock=stderr_lock,
                            )
                            self._touch_client_locked(session, client_ip, now)
                            stdout_stream = getattr(proc, "stdout", None)
                            if stdout_stream is not None:
                                threading.Thread(
                                    target=_drain_progress,
                                    args=(session, stdout_stream),
                                    daemon=True,
                                    name=f"ffmpeg-progress-{session_gen}",
                                ).start()
                            self._procs[slug] = session

        for old in dead_to_terminate:
            self._sync_next_media_seq_from_disk(old)
            self._terminate_session(old, reason="dead", retain_segments_s=self.cfg.segment_retention_s)
        for old in evicted_to_terminate:
            self._terminate_session(old, reason="evicted")

        return session, error_status

    def _next_vaapi_fallback(self, session: _StreamSession, stderr_text: str) -> str | None:
        """Decide the next fallback video backend if a VAAPI startup failed, or None."""
        if self.cfg.ffmpeg_hwaccel != "auto":
            return None
        if any(k in stderr_text for k in _NETWORK_ERR_KEYWORDS):
            return None

        vaapi_error = (not stderr_text) or any(k in stderr_text for k in _VAAPI_ERR_KEYWORDS)
        if not vaapi_error:
            return None

        if session.video_backend == "vaapi_full":
            if self.cfg.ffmpeg_deinterlace and any(k in stderr_text for k in _VAAPI_DEINT_ERR_KEYWORDS):
                return "vaapi_nodeint"
            return "vaapi"
        if session.video_backend == "vaapi_nodeint":
            return "vaapi"
        if session.video_backend == "vaapi":
            return "software"
        return None

    @staticmethod
    def _update_playlist_progress_locked(session: _StreamSession, raw_content: bytes, now: float) -> None:
        marker = _playlist_progress_marker(raw_content)
        if marker is not None and marker != session.last_progress_marker:
            session.last_progress_marker = marker
            session.last_playlist_progress_at = now

    def _serve_playlist_bytes(
        self,
        session: _StreamSession,
        raw_content: bytes,
        *,
        count_bytes: bool = True,
    ) -> bytes:
        rewritten, next_seq = rewrite_playlist_for_continuity(raw_content, session)
        br = _compute_hls_bitrate_kbps(session.out_dir, raw_content)
        now = time.monotonic()
        with self._lock:
            self._update_playlist_progress_locked(session, raw_content, now)
            if br is not None:
                session.bitrate_kbps = br
            if self._procs.get(session.slug) is session:
                session.last_access = now
            if next_seq > self._next_media_seq.get(session.slug, 0):
                self._next_media_seq[session.slug] = next_seq
        if count_bytes:
            self.bandwidth.record(len(rewritten))
        return rewritten

    def wait_for_playlist(
        self,
        session: _StreamSession,
        *,
        count_bytes: bool = True,
    ) -> tuple[bytes | None, int]:
        """Wait until the session produces a non-empty HLS playlist or fails.

        Supports transparent multi-tier VAAPI fallback within the same request:
          vaapi_full -> vaapi_nodeint (if deint/P010 error) -> vaapi (CPU decode) -> software (libx264)
        """
        playlist = session.out_dir / "index.m3u8"

        # Fast path for already-ready active streams: single read, zero sleep
        if session.ready:
            try:
                content = playlist.read_bytes()
            except OSError:
                content = b""
            if b"#EXTINF:" in content and b".ts" in content:
                return self._serve_playlist_bytes(session, content, count_bytes=count_bytes), 200

        eff_cfg = self.effective_config()
        wait_started = time.monotonic()
        deadline = wait_started + eff_cfg.wait_playlist_timeout

        min_segments = max(1, eff_cfg.hls_ready_segments)
        min_duration = min(1.5, eff_cfg.hls_time * 0.75) if min_segments >= 2 else 0.0
        copy_single_seg_dur = max(float(eff_cfg.hls_time), 3.0)
        copy_soft_deadline = wait_started + (eff_cfg.wait_playlist_timeout * 0.75)

        while True:
            if self._stopping:
                return None, 503

            try:
                content = playlist.read_bytes()
            except OSError:
                content = b""

            if b".ts" in content:
                seg_count, total_dur = _playlist_stats(content)
                is_ready = seg_count >= min_segments and total_dur >= min_duration
                # Stream-copy mode cannot force keyframes; avoid 504 on upstream channels with long GOPs
                if not is_ready and session.video_backend == "copy" and seg_count >= 1:
                    if total_dur >= copy_single_seg_dur or (
                        total_dur >= 1.0 and time.monotonic() >= copy_soft_deadline
                    ):
                        is_ready = True
                if is_ready:
                    just_ready = False
                    ready_now = time.monotonic()
                    with self._lock:
                        if not session.ready:
                            session.ready = True
                            just_ready = True
                        if session.last_playlist_progress_at <= 0.0:
                            session.last_playlist_progress_at = ready_now
                        self._update_playlist_progress_locked(session, content, ready_now)
                    if just_ready:
                        elapsed = max(0.0, ready_now - session.started_at)
                        log.info(
                            "Playlist ready for %s in %.2fs (%d segments, %.1fs)",
                            session.label,
                            elapsed,
                            seg_count,
                            total_dur,
                        )
                    return self._serve_playlist_bytes(session, content, count_bytes=count_bytes), 200

            rc = session.proc.poll()
            if rc is not None:
                if session.video_backend in {"vaapi_full", "vaapi_nodeint", "vaapi"}:
                    # Give stderr reader a brief moment to capture the error line
                    time.sleep(0.02)
                    with session.stderr_lock:
                        stderr_text = "\n".join(session.stderr_tail).lower()
                    next_backend = self._next_vaapi_fallback(session, stderr_text)
                    if next_backend is not None:
                        is_fallback_owner = False
                        with self._lock:
                            if not session.fallback_started:
                                session.fallback_started = True
                                is_fallback_owner = True
                                if next_backend == "software" and stderr_text:
                                    self._vaapi_disabled = True
                                if self._procs.get(session.slug) is session:
                                    self._procs.pop(session.slug, None)

                        if not is_fallback_owner:
                            session.fallback_done.wait(timeout=self.cfg.wait_playlist_timeout)
                            fb_other = session.fallback_session
                            if fb_other is not None:
                                return self.wait_for_playlist(fb_other, count_bytes=count_bytes)
                            return None, 502

                        log.warning(
                            "VAAPI (%s) ffmpeg failed for %s (rc=%s); retrying with %s",
                            session.video_backend,
                            session.label,
                            rc,
                            next_backend,
                        )
                        fb_session: _StreamSession | None = None
                        fb_err: int | None = None
                        try:
                            self._terminate_session(
                                session,
                                reason=f"{session.video_backend} fallback",
                                record_history=False,
                            )
                            fb_session, fb_err = self.ensure_stream(
                                session.slug,
                                force_software=(next_backend == "software"),
                                backend_override=next_backend,
                                is_fallback=True,
                                client_ip=session.seen_clients[0] if session.seen_clients else "",
                            )
                            session.fallback_session = fb_session
                        finally:
                            session.fallback_done.set()

                        if fb_err is not None or fb_session is None:
                            return None, fb_err or 502
                        fb_content, fb_status = self.wait_for_playlist(fb_session, count_bytes=count_bytes)
                        if fb_status == 200:
                            with self._lock:
                                if next_backend == "software":
                                    self._vaapi_disabled = True
                                else:
                                    self._hwdecode_fallback[session.url] = next_backend
                        return fb_content, fb_status

                log.warning("ffmpeg for %s exited before playlist ready (rc=%s)", session.label, rc)
                self._fail_session(session)
                return None, 502

            with self._lock:
                still_active = self._procs.get(session.slug) is session
                fb_in_progress = session.fallback_started
                replacement = session.replaced_by
            if not still_active:
                if replacement is not None:
                    return self.wait_for_playlist(replacement, count_bytes=count_bytes)
                if fb_in_progress:
                    session.fallback_done.wait(timeout=self.cfg.wait_playlist_timeout)
                    fb_other = session.fallback_session
                    if fb_other is not None:
                        return self.wait_for_playlist(fb_other, count_bytes=count_bytes)
                    return None, 502
                return None, 503

            if time.monotonic() >= deadline:
                log.warning(
                    "Timed out waiting for playlist for %s after %.1fs",
                    session.label,
                    self.cfg.wait_playlist_timeout,
                )
                self._fail_session(session)
                return None, 504

            time.sleep(0.05)

    def _fail_session(self, session: _StreamSession) -> None:
        now = time.monotonic()
        detached = False
        with self._lock:
            if self._procs.get(session.slug) is session:
                self._procs.pop(session.slug, None)
                detached = True
            if self.cfg.dead_source_cooldown > 0:
                self._fail_until[session.slug] = now + self.cfg.dead_source_cooldown
        if detached or session.out_dir.exists():
            self._terminate_session(session, reason="startup failed or timed out")

    def open_segment(
        self,
        slug: str,
        filename: str,
        *,
        client_ip: str = "",
        count_bytes: bool = True,
    ) -> tuple[BinaryIO, int] | None:
        """Open a TS segment for zero-copy streaming without spawning a new ffmpeg.

        Also checks recently retired session directories (matching seg_<gen>_NNN.ts)
        so in-flight segment downloads never 404 during seamless restarts.
        """
        now = time.monotonic()
        m_gen = _SEGMENT_GEN_RE.fullmatch(filename)
        req_gen = int(m_gen.group(1)) if m_gen else None
        candidates: list[Path] = []

        with self._lock:
            if slug not in self._rtsp:
                return None
            session = self._procs.get(slug)
            if session is not None:
                session.last_access = now
                self._touch_client_locked(session, client_ip, now)
                if req_gen is None or req_gen == session.session_gen:
                    candidates.append(session.out_dir / filename)
            if req_gen is not None:
                retired = self._retired_dirs.get((slug, req_gen))
                if retired is not None and retired[1] > now:
                    candidates.append(retired[0] / filename)
            if session is not None and req_gen is not None and req_gen != session.session_gen:
                candidates.append(session.out_dir / filename)

        if not candidates:
            return None

        for seg_path in candidates:
            fh: BinaryIO | None = None
            try:
                fh = open(seg_path, "rb")
                size = os.fstat(fh.fileno()).st_size
                if count_bytes:
                    should_log = False
                    if session is not None:
                        same_gen = req_gen is None or req_gen == session.session_gen
                        with self._lock:
                            session.bytes_served += size
                            if same_gen and not session.first_seg_logged:
                                session.first_seg_logged = True
                                should_log = True
                    self.bandwidth.record(size)
                    if should_log and session is not None:
                        log.info(
                            "First segment served for %s: %s (%.1f KB)",
                            session.label,
                            filename,
                            size / 1024.0,
                        )
                return fh, size
            except OSError:
                if fh is not None:
                    fh.close()
        return None

    def read_segment(self, slug: str, filename: str) -> bytes | None:
        """Convenience wrapper returning segment bytes."""
        opened = self.open_segment(slug, filename)
        if opened is None:
            return None
        fh, _ = opened
        with fh:
            return fh.read()

    def check_stalled_streams(self) -> int:
        """Detect ready active streams whose HLS playlist stopped advancing and seamlessly restart them."""
        eff_cfg = self.effective_config()
        stall_timeout = eff_cfg.stall_timeout
        if stall_timeout <= 0.0 or self._stopping:
            return 0

        now = time.monotonic()
        with self._lock:
            candidates = list(self._procs.items())

        restarted = 0
        for slug, session in candidates:
            if not session.ready or session.proc.poll() is not None:
                continue
            if (now - session.last_access) >= self.cfg.idle_timeout:
                continue

            try:
                raw_pl = (session.out_dir / "index.m3u8").read_bytes()
            except OSError:
                raw_pl = b""

            with self._lock:
                if self._procs.get(slug) is not session:
                    continue
                if raw_pl:
                    self._update_playlist_progress_locked(session, raw_pl, now)
                last_prog = session.last_playlist_progress_at or session.started_at
                stalled_for = now - last_prog

            if stalled_for < stall_timeout:
                continue

            # Enforce sliding-window retry cap so permanently hung sources don't spin forever
            cooldown_stop = False
            attempt_no = 1
            with self._lock:
                if self._procs.get(slug) is not session:
                    continue
                hist = self._stall_restart_times.setdefault(slug, deque())
                while hist and (now - hist[0]) > _STALL_WINDOW_S:
                    hist.popleft()
                if len(hist) >= _MAX_STALL_RESTARTS_WINDOW:
                    self._procs.pop(slug, None)
                    self._fail_until[slug] = now + max(self.cfg.dead_source_cooldown, 10.0)
                    cooldown_stop = True
                else:
                    hist.append(now)
                    attempt_no = len(hist)

            if cooldown_stop:
                log.error(
                    "Stream %s stalled repeatedly (%d times in %.0fs); stopping and entering cooldown",
                    session.label,
                    _MAX_STALL_RESTARTS_WINDOW,
                    _STALL_WINDOW_S,
                )
                self._terminate_session(session, reason="stall limit reached")
                continue

            log.warning(
                "Stream %s stalled for %.1fs without new segments (threshold=%.0fs); "
                "restarting seamlessly (attempt %d/%d)",
                session.label,
                stalled_for,
                stall_timeout,
                attempt_no,
                _MAX_STALL_RESTARTS_WINDOW,
            )
            if self._seamless_restart_session(
                slug,
                expected_session=session,
                reason="stall recovery",
                is_stall=True,
            ):
                restarted += 1

        return restarted

    def cleanup_idle(self) -> None:
        now = time.monotonic()
        client_window = min(max(self.cfg.idle_timeout, 15.0), 30.0)
        dead_to_terminate: list[_StreamSession] = []
        idle_to_terminate: list[_StreamSession] = []
        expired_dirs: list[Path] = []
        with self._lock:
            dead_to_terminate.extend(self._reap_dead_locked())
            for slug in list(self._procs):
                session = self._procs[slug]
                if now - session.last_access > self.cfg.idle_timeout:
                    idle_to_terminate.append(self._procs.pop(slug))
                    self._stall_restart_times.pop(slug, None)
                else:
                    for ip in [k for k, ts in session.clients.items() if (now - ts) > client_window]:
                        session.clients.pop(ip, None)
            for slug in list(self._fail_until):
                if self._fail_until[slug] <= now:
                    self._fail_until.pop(slug, None)
            for key in [k for k, (_, exp) in self._retired_dirs.items() if exp <= now]:
                expired_dirs.append(self._retired_dirs.pop(key)[0])

        for session in dead_to_terminate:
            self._sync_next_media_seq_from_disk(session)
            self._terminate_session(session, reason="dead", retain_segments_s=self.cfg.segment_retention_s)
        for session in idle_to_terminate:
            self._terminate_session(session, reason="idle timeout")
        for old_dir in expired_dirs:
            shutil.rmtree(old_dir, ignore_errors=True)

    def start_probe_job(self, slugs: list[str] | None = None) -> dict[str, Any]:
        """Start a low-concurrency background ffprobe health check over selected or all channels."""
        with self._lock:
            if slugs:
                targets = [
                    (s, self._channels_by_slug[s]["name"], self._rtsp[s])
                    for s in slugs
                    if s in self._rtsp and s in self._channels_by_slug
                ]
            else:
                targets = [(ch["slug"], ch["name"], ch["url"]) for ch in self._channels]

        if not targets:
            return {**self.probe_status(), "started": False}

        with self._probe_job_lock:
            if self._probe_job["running"]:
                return {**dict(self._probe_job), "already_running": True}
            self._probe_cancel_event.clear()
            self._probe_job = {
                "running": True,
                "total": len(targets),
                "completed": 0,
                "ok": 0,
                "failed": 0,
                "cancelled": False,
                "started_at": round(time.time(), 1),
                "finished_at": None,
            }

            def _runner() -> None:
                log.info("Starting channel probe job for %d channel(s) (concurrency=%d)", len(targets), self.cfg.probe_concurrency)
                try:
                    def _probe_one(item: tuple[str, str, str]) -> None:
                        _slug, _name, url = item
                        if self._probe_cancel_event.is_set() or self._stop_event.is_set():
                            return
                        res = self._get_or_probe(url, force=True)
                        with self._probe_job_lock:
                            self._probe_job["completed"] += 1
                            if res.ok:
                                self._probe_job["ok"] += 1
                            else:
                                self._probe_job["failed"] += 1

                    with ThreadPoolExecutor(max_workers=self.cfg.probe_concurrency, thread_name_prefix="ch-probe") as pool:
                        futures = [pool.submit(_probe_one, item) for item in targets]
                        for fut in futures:
                            if self._probe_cancel_event.is_set() or self._stop_event.is_set():
                                for pending_fut in futures:
                                    pending_fut.cancel()
                                break
                            try:
                                fut.result()
                            except Exception:
                                log.exception("Unexpected error probing channel")
                finally:
                    with self._probe_job_lock:
                        self._probe_job["running"] = False
                        self._probe_job["cancelled"] = self._probe_cancel_event.is_set()
                        self._probe_job["finished_at"] = round(time.time(), 1)
                        summary = dict(self._probe_job)
                    log.info(
                        "Channel probe job finished: %d/%d checked (%d ok, %d failed%s)",
                        summary["completed"],
                        summary["total"],
                        summary["ok"],
                        summary["failed"],
                        ", cancelled" if summary["cancelled"] else "",
                    )

            self._probe_thread = threading.Thread(target=_runner, daemon=True, name="channel-probe-job")
            self._probe_thread.start()
            return {**dict(self._probe_job), "started": True}

    def cancel_probe_job(self) -> dict[str, Any]:
        self._probe_cancel_event.set()
        with self._probe_job_lock:
            if self._probe_job["running"]:
                self._probe_job["cancelled"] = True
            return dict(self._probe_job)

    def probe_status(self) -> dict[str, Any]:
        with self._probe_job_lock:
            return dict(self._probe_job)

    def health_status(self) -> dict[str, Any]:
        now = time.monotonic()
        dead: list[_StreamSession] = []
        epg_lookup = self.epg.lookup_channel if self.cfg.epg_proxy else None
        client_window = min(max(self.cfg.idle_timeout, 15.0), 30.0)
        with self._lock:
            dead.extend(self._reap_dead_locked())
            active = len(self._procs)
            total_channels = len(self._channels)
            sessions_snapshot = list(self._procs.items())
            channels_by_slug = dict(self._channels_by_slug)
            optimize_tvg_name = self._epg_optimize_tvg_name
            active_profile = self._playback_profile
            eff_cfg = self._effective_cfg_locked()

        for session in dead:
            self._sync_next_media_seq_from_disk(session)
            self._terminate_session(session, reason="dead", retain_segments_s=self.cfg.segment_retention_s)

        live_pids: list[int] = []
        ff_rss_total = 0.0
        streams_info: dict[str, Any] = {}
        for slug, s in sessions_snapshot:
            pid = getattr(s.proc, "pid", 0) or 0
            if pid > 0:
                live_pids.append(pid)
            pid_stats = self.metrics.sample_pid(pid)
            if pid_stats["mem_mb"] is not None:
                ff_rss_total += pid_stats["mem_mb"]

            # Refresh real HLS bitrate & playlist progress from disk if playlist exists
            if s.ready:
                try:
                    raw_pl = (s.out_dir / "index.m3u8").read_bytes()
                    br = _compute_hls_bitrate_kbps(s.out_dir, raw_pl)
                    if br is not None:
                        s.bitrate_kbps = br
                    with self._lock:
                        self._update_playlist_progress_locked(s, raw_pl, now)
                except OSError:
                    pass

            ch = channels_by_slug.get(slug)
            group = ""
            if ch is not None:
                meta = resolve_channel_metadata(
                    ch,
                    auto_group=self.cfg.auto_group,
                    auto_logo=False,
                    epg_lookup=epg_lookup,
                    optimize_tvg_name=optimize_tvg_name,
                )
                group = meta.get("group-title", "")

            with self._lock:
                for stale_ip in [ip for ip, ts in s.clients.items() if (now - ts) > client_window]:
                    s.clients.pop(stale_ip, None)
                active_clients = [
                    {"ip": ip, "idle_s": round(max(0.0, now - ts), 1)}
                    for ip, ts in sorted(s.clients.items(), key=lambda kv: kv[1], reverse=True)
                ]
                bytes_mb = round(s.bytes_served / (1024.0 * 1024.0), 2)
                last_prog_age = (
                    round(max(0.0, now - s.last_playlist_progress_at), 1)
                    if s.ready and s.last_playlist_progress_at > 0.0
                    else None
                )

            with s.stderr_lock:
                stderr_recent = list(s.stderr_tail)[-5:]

            streams_info[slug] = {
                "name": s.name,
                "group": group,
                "video": s.video_backend,
                "audio": "copy" if s.copy_audio else "aac",
                "ready": s.ready,
                "uptime_s": round(max(0.0, now - s.started_at), 1),
                "idle_s": round(max(0.0, now - s.last_access), 1),
                "fps": s.fps,
                "speed": s.speed,
                "drop_frames": s.drop_frames,
                "bitrate_kbps": s.bitrate_kbps,
                "cpu_pct": pid_stats["cpu_pct"],
                "mem_mb": pid_stats["mem_mb"],
                "bytes_served_mb": bytes_mb,
                "stall_restarts": s.stall_restarts,
                "last_progress_age_s": last_prog_age,
                "clients": active_clients,
                "stderr_tail": stderr_recent,
            }

        self.metrics.prune_pids(set(live_pids))
        sys_metrics = self.metrics.snapshot(
            hls_dir=self.cfg.hls_dir,
            ffmpeg_pids=live_pids,
            bandwidth=self.bandwidth,
            ffmpeg_mem_mb=round(ff_rss_total, 1),
        )
        effective_vaapi_br = (
            derive_vaapi_bitrate(eff_cfg.ffmpeg_maxrate, eff_cfg.ffmpeg_vaapi_bitrate)
            if eff_cfg.ffmpeg_maxrate
            else ""
        )
        return {
            "status": "ok",
            "active_streams": active,
            "max_concurrent": self.cfg.max_concurrent,
            "channels": total_channels,
            "hwaccel": self._active_hwaccel_label(),
            "max_height": eff_cfg.ffmpeg_max_height,
            "epg_optimize_tvg_name": optimize_tvg_name,
            "playback_profile": active_profile,
            "has_custom_playback_env": self.cfg.has_custom_playback_env,
            "playback_profiles": self.playback_profiles_info(),
            "effective_playback": {
                "max_height": eff_cfg.ffmpeg_max_height,
                "crf": eff_cfg.ffmpeg_crf,
                "maxrate": eff_cfg.ffmpeg_maxrate,
                "vaapi_bitrate": effective_vaapi_br,
                "bufsize": eff_cfg.ffmpeg_bufsize,
                "hls_time": eff_cfg.hls_time,
                "hls_init_time": eff_cfg.hls_init_time,
                "hls_ready_segments": eff_cfg.hls_ready_segments,
                "stall_timeout": eff_cfg.stall_timeout,
            },
            "settings_storage": self.settings_storage_status(),
            "system": sys_metrics,
            "epg": self.epg.status(),
            "probe_job": self.probe_status(),
            "streams": streams_info,
        }

    def prepare_hls_dir(self) -> None:
        """Create HLS directory and wipe stale session directories from prior runs."""
        self.cfg.hls_dir.mkdir(parents=True, exist_ok=True)
        for child in self.cfg.hls_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink(missing_ok=True)
                except OSError:
                    pass

    def start_background_cleanup(self) -> None:
        if self._cleanup_thread is not None and self._cleanup_thread.is_alive():
            return
        self._stop_event.clear()
        interval = min(max(self.cfg.idle_timeout / 6.0, 1.5), 2.5)

        def _loop() -> None:
            while not self._stop_event.wait(timeout=interval):
                try:
                    self.cleanup_idle()
                    self.check_stalled_streams()
                except Exception:
                    log.exception("Unexpected error in idle cleanup / stall watchdog loop")

        self._cleanup_thread = threading.Thread(target=_loop, daemon=True, name="hls-cleanup")
        self._cleanup_thread.start()

    def mark_stopping(self) -> None:
        """Lock-free shutdown flag safe to call from OS signal handlers."""
        self._stopping = True

    def shutdown(self) -> None:
        self._stopping = True
        self._stop_event.set()
        self._probe_cancel_event.set()
        self.epg.stop()
        if self._cleanup_thread is not None and self._cleanup_thread.is_alive():
            self._cleanup_thread.join(timeout=2.0)
        if self._probe_thread is not None and self._probe_thread.is_alive():
            self._probe_thread.join(timeout=2.0)

        with self._lock:
            sessions = list(self._procs.values())
            self._procs.clear()
            self._fail_until.clear()
            self._stall_restart_times.clear()
            retired_dirs = [d for d, _ in self._retired_dirs.values()]
            self._retired_dirs.clear()

        for session in sessions:
            self._terminate_session(session, reason="shutdown")
        for old_dir in retired_dirs:
            shutil.rmtree(old_dir, ignore_errors=True)
