from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import gzip
import io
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
from urllib.parse import quote, urlsplit
import urllib.request

from .config import (
    Config,
    DEFAULT_EPG_URL,
    DEFAULT_M3U_CANDIDATES,
    LOG_DATEFMT,
    PLAYBACK_PROFILES,
    PLAYBACK_TUNING_KEYS,
    SUPPORTED_SCHEMES,
    VALID_CODEC_MODES,
    VALID_HWACCEL_MODES,
    VALID_HWDECODE_MODES,
    VALID_PLAYBACK_PROFILES,
    VALID_PRESETS,
    VALID_PROXY_MODES,
    VALID_SOURCE_TYPES,
    parse_bool_value,
    sanitize_bitrate,
    sanitize_public_base_url,
    sanitize_scale,
)
from .epg import EPGCache
from .m3u import (
    channel_match_key,
    classify_channel_group,
    generate_proxy_m3u,
    generate_proxy_txt,
    make_channel_slug,
    parse_m3u,
    parse_playlist_text,
    resolve_channel_metadata,
)
from .metrics import BandwidthMeter, SystemMetricsCollector
from .relay import HTTPRelay
from .store import BUILTIN_LOCAL_SOURCE_ID, BUILTIN_MANUAL_SOURCE_ID, IPTVStore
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
_MAX_REMOTE_SOURCE_BYTES = 20 * 1024 * 1024  # 20 MiB safety cap
_REMOTE_FETCH_TIMEOUT = 20.0
_SCHEDULER_TICK_S = 30.0
_MEDIA_SEQ_RE = re.compile(rb"#EXT-X-MEDIA-SEQUENCE:(\d+)")
_EXTINF_DUR_RE = re.compile(rb"#EXTINF:([0-9]+(?:\.[0-9]+)?)")
_EXTINF_SEG_RE = re.compile(rb"#EXTINF:([0-9]+(?:\.[0-9]+)?)[^\n]*\r?\n\s*([^\s#][^\r\n]*)")
_SEGMENT_GEN_RE = re.compile(r"^seg_(\d+)_\d+\.ts$")
_SEG_LINE_RE = re.compile(rb"^(seg_(?:\d+_)?\d+\.ts)\s*$")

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

_RESTART_TRIGGER_SETTINGS = frozenset({
    "playback_profile",
    "ffmpeg_hwaccel",
    "ffmpeg_hwdecode",
    "ffmpeg_video_mode",
    "ffmpeg_audio_mode",
    "ffmpeg_preset",
    "ffmpeg_crf",
    "ffmpeg_max_height",
    "ffmpeg_maxrate",
    "ffmpeg_vaapi_bitrate",
    "ffmpeg_bufsize",
    "ffmpeg_threads",
    "ffmpeg_deinterlace",
    "ffmpeg_low_latency",
    "ffmpeg_audio_bitrate",
    "ffmpeg_scale",
    "ffmpeg_gop",
    "hls_time",
    "hls_init_time",
    "hls_list_size",
    "hls_ready_segments",
    "stall_timeout",
})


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


def _decode_playlist_bytes(raw: bytes) -> str:
    """Decode UTF-8 (with optional BOM) or Chinese GB18030 playlists cleanly."""
    if raw[:2] == b"\x1f\x8b":
        chunks: list[bytes] = []
        total = 0
        with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as gz:
            while True:
                c = gz.read(65536)
                if not c:
                    break
                total += len(c)
                if total > _MAX_REMOTE_SOURCE_BYTES * 2:
                    raise ValueError("解压后的播放列表体积超过限制")
                chunks.append(c)
        raw = b"".join(chunks)
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def rewrite_playlist_with_token(content: bytes, token: str) -> bytes:
    """Append ?token=<token> to relative segment lines inside an HLS playlist when stream token is enabled."""
    if not token:
        return content
    qtok = quote(token, safe="").encode("ascii")
    out: list[bytes] = []
    for line in content.splitlines():
        m = _SEG_LINE_RE.match(line.strip())
        if m:
            out.append(m.group(1) + b"?token=" + qtok)
        else:
            out.append(line)
    trailing = b"\n" if content.endswith(b"\n") else b""
    return b"\n".join(out) + trailing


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
    user_agent: str = ""
    referer: str = ""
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


def _match_filter_rule(rule: dict[str, Any], *, name: str, group: str, url: str) -> bool:
    pat = (rule.get("pattern") or "").strip()
    if not pat:
        return False
    field_name = (rule.get("match_field") or "any").lower()
    targets: list[str] = []
    if field_name == "name":
        targets = [name]
    elif field_name == "group":
        targets = [group]
    elif field_name == "url":
        targets = [url]
    else:
        targets = [name, group]
    hay = " ".join(targets)
    if rule.get("is_regex"):
        try:
            return bool(re.search(pat, hay, re.IGNORECASE))
        except re.error:
            return False
    return pat.lower() in hay.lower()


class ProxyManager:
    """Thread-safe lifecycle manager for multi-source IPTV aggregation, EPG, probes, relay, and FFmpeg sessions."""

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
        self._catalog_loaded = False
        self._catalog_version = 0

        # Published (visible) channels for playback & default subscription
        self._channels: list[dict[str, Any]] = []
        self._channels_by_slug: dict[str, dict[str, Any]] = {}
        self._rtsp: dict[str, str] = {}
        # All channels from enabled sources (including hidden/filtered) for Web management & preview
        self._all_channels: list[dict[str, Any]] = []
        self._all_channels_by_slug: dict[str, dict[str, Any]] = {}
        self._source_epg_url: str | None = None
        self._m3u_render_cache: dict[tuple[Any, ...], bytes] = {}

        self._procs: dict[str, _StreamSession] = {}
        self._retired_dirs: dict[tuple[str, int], tuple[Path, float]] = {}
        self._stall_restart_times: dict[str, deque[float]] = {}
        self._fail_until: dict[str, float] = {}
        self._probe_cache: dict[str, ProbeResult] = {}
        self._probe_meta: dict[str, dict[str, Any]] = {}
        self._probe_inflight: dict[str, threading.Event] = {}
        self._hwdecode_fallback: dict[str, str] = {}
        self._next_media_seq: dict[str, int] = {}
        self._discontinuity_seq: dict[str, int] = {}
        self._vaapi_disabled = False
        self._gen = 0

        self._epg_optimize_tvg_name = self.cfg.epg_optimize_tvg_name
        self._playback_profile = self.cfg.playback_profile
        self._web_settings: dict[str, Any] = {}
        self._settings_persisted = False
        self._settings_persist_error: str | None = None
        self._settings_ro_warned = False
        self._history: deque[dict[str, Any]] = deque(maxlen=100)
        self.bandwidth = BandwidthMeter(window_s=5.0)
        self.metrics = SystemMetricsCollector()
        self.relay = HTTPRelay()

        # Remote refresh tracking & scheduled auto-probe
        self._refresh_inflight: set[str] = set()
        self._last_scheduler_tick = 0.0
        self._last_auto_probe_wall = 0.0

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

        # Open SQLite persistence store
        self.store = IPTVStore(self._resolve_db_path())
        self._load_store_state()
        self._load_persisted_settings()

        eff_init = self.effective_config()
        self.epg = EPGCache(
            self.upstream_epg_url,
            ttl=eff_init.epg_cache_ttl,
            enabled=eff_init.epg_proxy,
        )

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
        if self.cfg.m3u_path:
            return Path(os.path.abspath(self.cfg.m3u_path)).parent / "settings.json"
        if Path("/config").is_dir():
            return Path("/config/settings.json")
        return Path("settings.json")

    def _resolve_db_path(self) -> Path:
        if self.cfg.db_path:
            return Path(self.cfg.db_path)
        if self.cfg.settings_path:
            return Path(os.path.abspath(self.cfg.settings_path)).parent / "iptv.db"
        m3u = self._resolve_m3u_path()
        if m3u:
            return Path(os.path.abspath(m3u)).parent / "iptv.db"
        if self.cfg.m3u_path:
            return Path(os.path.abspath(self.cfg.m3u_path)).parent / "iptv.db"
        if Path("/config").is_dir():
            return Path("/config/iptv.db")
        return Path("iptv.db")

    def _load_store_state(self) -> None:
        """Load persisted Web settings, probe states, and watch history from SQLite."""
        saved = self.store.get_all_settings()
        with self._lock:
            self._web_settings = dict(saved)
            if "epg_optimize_tvg_name" in saved and isinstance(saved["epg_optimize_tvg_name"], bool):
                self._epg_optimize_tvg_name = saved["epg_optimize_tvg_name"]
            raw_prof = saved.get("playback_profile")
            if isinstance(raw_prof, str) and raw_prof.strip().lower() in VALID_PLAYBACK_PROFILES:
                norm_prof = raw_prof.strip().lower()
                if norm_prof == "env" and not self.cfg.has_custom_playback_env:
                    norm_prof = "balanced"
                self._playback_profile = norm_prof
            if saved:
                self._settings_persisted = self.store.writable
            self._last_auto_probe_wall = float(saved.get("last_auto_probe_wall") or 0.0)

        # Hydrate probe cache from SQLite (use monotonic baseline in the past if older, or fresh TTL)
        probe_rows = self.store.get_all_probe_states()
        now_mono = time.monotonic()
        now_wall = time.time()
        with self._lock:
            for url, ps in probe_rows.items():
                age = max(0.0, now_wall - float(ps.get("probed_at_wall") or now_wall))
                self._probe_cache[url] = ProbeResult(
                    can_copy_video=bool(ps["can_copy_video"]),
                    can_copy_audio=bool(ps["can_copy_audio"]),
                    probed_at=now_mono - age,
                    ok=bool(ps["ok"]),
                    video_codec=ps["video_codec"],
                    audio_codec=ps["audio_codec"],
                    width=int(ps["width"]),
                    height=int(ps["height"]),
                    pix_fmt=ps["pix_fmt"],
                    latency_ms=int(ps["latency_ms"]),
                    error=ps["error"],
                )
                self._probe_meta[url] = {
                    "consecutive_failures": int(ps["consecutive_failures"]),
                    "auto_hidden": bool(ps["auto_hidden"]),
                    "probed_at_wall": float(ps["probed_at_wall"]),
                }

        # Hydrate watch history (oldest -> newest in deque)
        hist_rows = self.store.list_history(limit=100)
        with self._lock:
            for item in reversed(hist_rows):
                self._history.append(item)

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
        """Load & migrate legacy settings.json into memory/SQLite if present."""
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
        to_migrate: dict[str, Any] = {}
        with self._lock:
            if (
                "epg_optimize_tvg_name" not in self._web_settings
                and "epg_optimize_tvg_name" in data
                and isinstance(data["epg_optimize_tvg_name"], bool)
            ):
                self._epg_optimize_tvg_name = data["epg_optimize_tvg_name"]
                self._web_settings["epg_optimize_tvg_name"] = data["epg_optimize_tvg_name"]
                to_migrate["epg_optimize_tvg_name"] = data["epg_optimize_tvg_name"]
                loaded_keys.append(f"epg_optimize_tvg_name={self._epg_optimize_tvg_name}")
            raw_prof = data.get("playback_profile")
            if "playback_profile" not in self._web_settings and isinstance(raw_prof, str):
                norm_prof = raw_prof.strip().lower()
                if norm_prof in VALID_PLAYBACK_PROFILES:
                    if norm_prof == "env" and not self.cfg.has_custom_playback_env:
                        norm_prof = "balanced"
                    self._playback_profile = norm_prof
                    self._web_settings["playback_profile"] = norm_prof
                    to_migrate["playback_profile"] = norm_prof
                    loaded_keys.append(f"playback_profile={norm_prof}")
            self._settings_persisted = True
        if to_migrate and self.store.writable:
            try:
                self.store.set_settings(to_migrate)
            except Exception:
                pass
        if loaded_keys:
            log.info("Loaded persisted settings from %s (%s)", target, ", ".join(loaded_keys))

    def _save_persisted_settings(self, extra_db_values: dict[str, Any] | None = None) -> bool:
        target = self._resolve_settings_path()
        db_target = self._resolve_db_path()
        same_storage_dir = target.parent.resolve() == db_target.parent.resolve()
        with self._lock:
            payload = {
                "version": 1,
                "playback_profile": self._playback_profile,
                "epg_optimize_tvg_name": self._epg_optimize_tvg_name,
            }
        encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        tmp_path = target.parent / f".settings.{os.getpid()}.{threading.get_ident()}.tmp"
        settings_json_ok = True
        settings_json_err: str | None = None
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
            settings_json_ok = False
            settings_json_err = str(exc)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            if same_storage_dir or not self.store.writable:
                with self._lock:
                    self._settings_persisted = False
                    self._settings_persist_error = settings_json_err
                    warn = not self._settings_ro_warned
                    self._settings_ro_warned = True
                if warn:
                    log.warning(
                        "Cannot persist settings to %s (%s); keeping changes in memory only. "
                        "Remove ':ro' from /config mount or set SETTINGS_PATH / DB_PATH to enable persistence.",
                        target,
                        exc,
                    )
                return False

        db_patch = {
            "playback_profile": payload["playback_profile"],
            "epg_optimize_tvg_name": payload["epg_optimize_tvg_name"],
        }
        if extra_db_values:
            db_patch.update(extra_db_values)
        try:
            self.store.set_settings(db_patch)
        except Exception as exc:
            log.warning("Failed to persist settings to SQLite: %s", exc)
            with self._lock:
                self._settings_persisted = False
                self._settings_persist_error = str(exc)
            return False

        persisted_ok = self.store.writable and (settings_json_ok or not same_storage_dir)
        with self._lock:
            self._settings_persisted = persisted_ok
            self._settings_persist_error = None if persisted_ok else (self.store.storage_error or settings_json_err)
            if persisted_ok:
                self._settings_ro_warned = False
        return persisted_ok

    def settings_storage_status(self) -> dict[str, Any]:
        target = self._resolve_settings_path()
        writable, probe_err = self._probe_settings_writable(target)
        db_st = self.store.storage_status()
        with self._lock:
            persisted = self._settings_persisted
            last_err = self._settings_persist_error
        if last_err or not db_st["writable"]:
            writable = False
        return {
            "path": str(target),
            "db_path": db_st["path"],
            "writable": writable,
            "persisted": persisted and db_st["writable"],
            "error": last_err or db_st["error"] or probe_err,
        }

    def _effective_cfg_locked(self) -> Config:
        # 1. Start from env baseline + non-profile Web overrides
        overrides: dict[str, Any] = {}
        for k, v in self._web_settings.items():
            if k in {"playback_profile", "admin_password_hash", "setup_completed", "last_auto_probe_wall"}:
                continue
            if k in PLAYBACK_TUNING_KEYS and self._playback_profile != "custom":
                continue
            if hasattr(self.cfg, k):
                overrides[k] = v
        overrides["epg_optimize_tvg_name"] = self._epg_optimize_tvg_name
        base = self.cfg.with_overrides(overrides)
        if self._playback_profile in PLAYBACK_PROFILES:
            return base.with_playback_profile(self._playback_profile)
        return base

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

    def get_web_password_hash(self) -> str:
        val = self.store.get_setting("admin_password_hash", "")
        return val if isinstance(val, str) else ""

    def save_web_password_hash(self, pw_hash: str) -> None:
        with self._lock:
            if pw_hash:
                self._web_settings["admin_password_hash"] = pw_hash
            else:
                self._web_settings.pop("admin_password_hash", None)
        self.store.set_settings({"admin_password_hash": pw_hash or None})

    def needs_setup_wizard(self) -> bool:
        with self._lock:
            if self._web_settings.get("setup_completed"):
                return False
            has_channels = len(self._all_channels) > 0
        if has_channels:
            return False
        sources = self.store.list_sources()
        non_empty = any(s["channel_count"] > 0 or s["source_type"] != "local" for s in sources)
        return not non_empty

    def mark_setup_completed(self) -> None:
        with self._lock:
            self._web_settings["setup_completed"] = True
        self.store.set_settings({"setup_completed": True})

    def get_all_settings(self) -> dict[str, Any]:
        eff = self.effective_config()
        with self._lock:
            profile = self._playback_profile
            overridden_keys = sorted(
                k for k in self._web_settings
                if k not in {"admin_password_hash", "last_auto_probe_wall"}
            )
            setup_completed = bool(self._web_settings.get("setup_completed"))
        return {
            "playback_profile": profile,
            "has_custom_playback_env": self.cfg.has_custom_playback_env,
            "playback_profiles": self.playback_profiles_info(),
            "setup_completed": setup_completed,
            "needs_setup": self.needs_setup_wizard(),
            "overridden_keys": overridden_keys,
            "storage": self.settings_storage_status(),
            "values": {
                "epg_url": eff.epg_url if eff.epg_url is not None else "",
                "epg_proxy": eff.epg_proxy,
                "epg_optimize_tvg_name": eff.epg_optimize_tvg_name,
                "epg_cache_ttl": int(eff.epg_cache_ttl),
                "auto_group": eff.auto_group,
                "auto_logo": eff.auto_logo,
                "logo_url_template": eff.logo_url_template,
                "public_base_url": eff.public_base_url,
                "max_concurrent": eff.max_concurrent,
                "idle_timeout": int(eff.idle_timeout),
                "wait_playlist_timeout": float(eff.wait_playlist_timeout),
                "dead_source_cooldown": float(eff.dead_source_cooldown),
                "stall_timeout": float(eff.stall_timeout),
                "segment_retention_s": float(eff.segment_retention_s),
                "http_proxy_timeout": float(eff.http_proxy_timeout),
                "ffmpeg_hwaccel": eff.ffmpeg_hwaccel,
                "ffmpeg_hwdecode": eff.ffmpeg_hwdecode,
                "ffmpeg_video_mode": eff.ffmpeg_video_mode,
                "ffmpeg_audio_mode": eff.ffmpeg_audio_mode,
                "ffmpeg_preset": eff.ffmpeg_preset,
                "ffmpeg_crf": eff.ffmpeg_crf,
                "ffmpeg_max_height": eff.ffmpeg_max_height,
                "ffmpeg_maxrate": eff.ffmpeg_maxrate,
                "ffmpeg_vaapi_bitrate": eff.ffmpeg_vaapi_bitrate,
                "ffmpeg_bufsize": eff.ffmpeg_bufsize,
                "ffmpeg_threads": eff.ffmpeg_threads,
                "ffmpeg_deinterlace": eff.ffmpeg_deinterlace,
                "ffmpeg_low_latency": eff.ffmpeg_low_latency,
                "ffmpeg_audio_bitrate": eff.ffmpeg_audio_bitrate,
                "ffmpeg_timeout": float(eff.ffmpeg_timeout),
                "ffmpeg_scale": eff.ffmpeg_scale,
                "ffmpeg_gop": eff.ffmpeg_gop,
                "hls_time": eff.hls_time,
                "hls_init_time": eff.hls_init_time,
                "hls_list_size": eff.hls_list_size,
                "hls_ready_segments": eff.hls_ready_segments,
                "probe_concurrency": eff.probe_concurrency,
                "auto_probe_enabled": eff.auto_probe_enabled,
                "auto_probe_interval_hours": eff.auto_probe_interval_hours,
                "auto_hide_fail_threshold": eff.auto_hide_fail_threshold,
                "auto_restore_on_probe_ok": eff.auto_restore_on_probe_ok,
                "sort_lines_by_health": eff.sort_lines_by_health,
                "stream_token": eff.stream_token,
            },
        }

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Validate, apply, and persist any subset of Web-managed runtime settings."""
        if not isinstance(patch, dict):
            raise ValueError("Invalid settings payload")

        validated: dict[str, Any] = {}
        new_profile: str | None = None
        touched_tuning = False

        if "playback_profile" in patch:
            raw_prof = patch["playback_profile"]
            if not isinstance(raw_prof, str):
                raise ValueError("Invalid playback_profile")
            norm = raw_prof.strip().lower()
            if norm not in VALID_PLAYBACK_PROFILES:
                raise ValueError(f"Invalid playback profile: {raw_prof!r}")
            new_profile = "balanced" if (norm == "env" and not self.cfg.has_custom_playback_env) else norm

        bool_keys = (
            "epg_optimize_tvg_name",
            "epg_proxy",
            "auto_group",
            "auto_logo",
            "ffmpeg_deinterlace",
            "ffmpeg_low_latency",
            "auto_probe_enabled",
            "auto_restore_on_probe_ok",
            "sort_lines_by_health",
            "setup_completed",
        )
        for k in bool_keys:
            if k in patch:
                validated[k] = parse_bool_value(patch[k])

        int_bounds: dict[str, tuple[int, int]] = {
            "max_concurrent": (1, 32),
            "ffmpeg_crf": (0, 51),
            "ffmpeg_threads": (0, 64),
            "ffmpeg_max_height": (0, 4320),
            "ffmpeg_gop": (0, 600),
            "hls_time": (1, 30),
            "hls_init_time": (1, 30),
            "hls_list_size": (3, 60),
            "hls_ready_segments": (1, 5),
            "probe_concurrency": (1, 8),
            "auto_probe_interval_hours": (1, 168),
            "auto_hide_fail_threshold": (0, 20),
        }
        for k, (lo, hi) in int_bounds.items():
            if k in patch and patch[k] is not None and patch[k] != "":
                try:
                    iv = int(patch[k])
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid integer for {k}") from exc
                if k == "ffmpeg_max_height" and 0 < iv < 240:
                    iv = 240
                validated[k] = max(lo, min(hi, iv))
                if k in PLAYBACK_TUNING_KEYS:
                    touched_tuning = True

        float_bounds: dict[str, tuple[float, float]] = {
            "idle_timeout": (5.0, 3600.0),
            "wait_playlist_timeout": (2.0, 60.0),
            "dead_source_cooldown": (0.0, 300.0),
            "stall_timeout": (0.0, 120.0),
            "segment_retention_s": (0.0, 120.0),
            "http_proxy_timeout": (2.0, 60.0),
            "epg_cache_ttl": (300.0, 86400.0),
            "ffmpeg_timeout": (1.0, 60.0),
        }
        for k, (lo, hi) in float_bounds.items():
            if k in patch and patch[k] is not None and patch[k] != "":
                try:
                    fv = float(patch[k])
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid number for {k}") from exc
                if k == "stall_timeout" and 0.0 < fv < 4.0:
                    fv = 4.0
                validated[k] = max(lo, min(hi, fv))
                if k in PLAYBACK_TUNING_KEYS:
                    touched_tuning = True

        choice_fields: dict[str, tuple[str, ...]] = {
            "ffmpeg_hwaccel": VALID_HWACCEL_MODES,
            "ffmpeg_hwdecode": VALID_HWDECODE_MODES,
            "ffmpeg_video_mode": VALID_CODEC_MODES,
            "ffmpeg_audio_mode": VALID_CODEC_MODES,
            "ffmpeg_preset": VALID_PRESETS,
        }
        for k, choices in choice_fields.items():
            if k in patch and patch[k] is not None:
                val = str(patch[k]).strip().lower()
                if val not in choices:
                    raise ValueError(f"Invalid value for {k}: {val!r}")
                validated[k] = val

        for k in ("ffmpeg_maxrate", "ffmpeg_vaapi_bitrate", "ffmpeg_bufsize", "ffmpeg_audio_bitrate"):
            if k in patch and patch[k] is not None:
                validated[k] = sanitize_bitrate(str(patch[k]))
                if k in PLAYBACK_TUNING_KEYS:
                    touched_tuning = True

        if "ffmpeg_scale" in patch and patch["ffmpeg_scale"] is not None:
            validated["ffmpeg_scale"] = sanitize_scale(str(patch["ffmpeg_scale"]))
            touched_tuning = True

        if "epg_url" in patch:
            raw_epg = patch["epg_url"]
            if raw_epg is None:
                validated["epg_url"] = None
            else:
                s_epg = str(raw_epg).strip()
                if s_epg and urlsplit(s_epg).scheme.lower() not in {"http", "https"}:
                    raise ValueError("EPG URL 必须以 http:// 或 https:// 开头（或留空使用默认）")
                validated["epg_url"] = s_epg if s_epg else None

        if "logo_url_template" in patch and patch["logo_url_template"] is not None:
            lt = str(patch["logo_url_template"]).strip()
            if lt and "{name}" not in lt:
                raise ValueError("台标 URL 模板必须包含 {name} 占位符，或留空关闭")
            validated["logo_url_template"] = lt

        if "public_base_url" in patch and patch["public_base_url"] is not None:
            raw_pub = str(patch["public_base_url"]).strip()
            if raw_pub:
                clean_pub = sanitize_public_base_url(raw_pub)
                if not clean_pub:
                    raise ValueError("对外访问地址格式无效（应如 https://tv.example.com）")
                validated["public_base_url"] = clean_pub
            else:
                validated["public_base_url"] = ""

        if "stream_token" in patch and patch["stream_token"] is not None:
            tok = str(patch["stream_token"]).strip()
            if len(tok) > 128 or any(ch.isspace() for ch in tok):
                raise ValueError("订阅 Token 不能包含空白字符且长度不超过 128 位")
            validated["stream_token"] = tok

        # If tuning keys were edited directly without choosing a named preset, switch profile to 'custom'
        if touched_tuning and new_profile is None:
            new_profile = "custom"

        old_eff = self.effective_config()
        need_catalog_rebuild = False

        with self._lock:
            if "epg_optimize_tvg_name" in validated:
                self._epg_optimize_tvg_name = bool(validated["epg_optimize_tvg_name"])
            if new_profile is not None:
                self._playback_profile = new_profile
                self._web_settings["playback_profile"] = new_profile
                if new_profile in PLAYBACK_PROFILES or new_profile == "env":
                    for tk in PLAYBACK_TUNING_KEYS:
                        self._web_settings.pop(tk, None)
            for k, v in validated.items():
                if v is None:
                    self._web_settings.pop(k, None)
                else:
                    self._web_settings[k] = v
            if "ffmpeg_hwaccel" in validated or "ffmpeg_hwdecode" in validated:
                self._vaapi_disabled = False
                self._hwdecode_fallback.clear()
            if any(k in validated for k in ("auto_group", "sort_lines_by_health", "auto_hide_fail_threshold")):
                need_catalog_rebuild = True
            self._m3u_render_cache.clear()
            new_eff = self._effective_cfg_locked()

        # Persist atomically (settings.json + SQLite). If settings.json fails on RO mount, keep changes in memory only.
        db_extra: dict[str, Any] = {}
        if new_profile is not None:
            db_extra["playback_profile"] = new_profile
            if new_profile in PLAYBACK_PROFILES or new_profile == "env":
                for tk in PLAYBACK_TUNING_KEYS:
                    db_extra[tk] = None
        for k, v in validated.items():
            db_extra[k] = v
        persisted = self._save_persisted_settings(db_extra)

        # Apply live side-effects
        if (
            old_eff.epg_proxy != new_eff.epg_proxy
            or old_eff.epg_cache_ttl != new_eff.epg_cache_ttl
            or old_eff.epg_url != new_eff.epg_url
        ):
            self.epg.configure(enabled=new_eff.epg_proxy, ttl=new_eff.epg_cache_ttl)

        if need_catalog_rebuild:
            self.rebuild_catalog()

        restarted = 0
        if old_eff != new_eff and (
            new_profile is not None or any(k in _RESTART_TRIGGER_SETTINGS for k in validated)
        ):
            log.info(
                "Transcoding/playback settings updated (profile=%s, max_height=%d, maxrate=%s, hls=%ds/%ds)",
                self.playback_profile,
                new_eff.ffmpeg_max_height,
                new_eff.ffmpeg_maxrate or "unlimited",
                new_eff.hls_init_time,
                new_eff.hls_time,
            )
            restarted = self.restart_active_streams(reason="playback profile changed")

        storage = self.settings_storage_status()
        return {
            "ok": True,
            "epg_optimize_tvg_name": self.epg_optimize_tvg_name,
            "playback_profile": self.playback_profile,
            "restarted_streams": restarted,
            "persisted": persisted,
            "settings_storage": storage,
            "settings": self.get_all_settings(),
        }

    # ------------------------------------------------------------------
    # Local M3U hot-reload & Multi-source Catalog Aggregation
    # ------------------------------------------------------------------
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
                if self._catalog_loaded and (now - self._last_stat_check) < _RELOAD_STAT_INTERVAL:
                    return
                self._last_stat_check = now

        path = self._resolve_m3u_path()
        local_changed = False

        def _clear_local_source_if_present(err_msg: str) -> bool:
            local_src = self.store.get_source(BUILTIN_LOCAL_SOURCE_ID)
            if local_src is not None and (local_src["channel_count"] > 0 or local_src.get("last_error") != err_msg):
                self.store.replace_source_channels(BUILTIN_LOCAL_SOURCE_ID, [], last_error=err_msg)
                with self._lock:
                    self._m3u_sig = None
                return True
            return False

        if path is None:
            has_other_sources = any(s["source_type"] != "local" for s in self.store.list_sources())
            if not has_other_sources:
                self._log_m3u_error_once(
                    "No M3U file found (checked %s). Mount a directory with iptv_channels.m3u, set M3U_PATH, or add a source in Web UI.",
                    ", ".join(DEFAULT_M3U_CANDIDATES),
                )
            cleared = _clear_local_source_if_present("本地 M3U 文件不存在")
            with self._lock:
                self._last_stat_check = now
                need_init = not self._catalog_loaded
            if cleared or need_init:
                self.rebuild_catalog()
            return

        try:
            st = os.stat(path)
        except OSError as exc:
            has_other_sources = any(s["source_type"] != "local" for s in self.store.list_sources())
            if not has_other_sources:
                self._log_m3u_error_once("Cannot stat M3U file %s: %s", path, exc)
            cleared = _clear_local_source_if_present(f"无法读取本地 M3U 文件: {exc}")
            with self._lock:
                self._last_stat_check = now
                need_init = not self._catalog_loaded
            if cleared or need_init:
                self.rebuild_catalog()
            return

        if not stat.S_ISREG(st.st_mode):
            self._log_m3u_error_once(
                "M3U path %s is not a regular file (possibly a directory created by a missing Docker bind mount). "
                "Mount the parent directory (e.g. ./config:/config) or create the file before starting.",
                path,
            )
            cleared = _clear_local_source_if_present(f"M3U 路径不是常规文件: {path}")
            with self._lock:
                self._last_stat_check = now
                need_init = not self._catalog_loaded
            if cleared or need_init:
                self.rebuild_catalog()
            return

        sig = (os.path.abspath(path), st.st_mtime_ns, st.st_size, st.st_ino)
        with self._lock:
            self._last_stat_check = now
            sig_same = (sig == self._m3u_sig)
            need_init = not self._catalog_loaded

        if not sig_same:
            try:
                channels, source_epg_url = parse_m3u(path)
            except OSError as exc:
                self._log_m3u_error_once("Failed to read M3U file %s: %s", path, exc)
                if need_init:
                    self.rebuild_catalog()
                return

            self.store.ensure_builtin_source(
                BUILTIN_LOCAL_SOURCE_ID,
                name="本地 M3U 文件",
                source_type="local",
                priority=10,
                url=os.path.abspath(path),
            )
            self.store.replace_source_channels(
                BUILTIN_LOCAL_SOURCE_ID,
                channels,
                epg_url=source_epg_url or "",
            )
            with self._lock:
                self._m3u_sig = sig
                self._last_m3u_error = None
                self._source_epg_url = source_epg_url
            local_changed = True
            log.info("M3U loaded from %s: %d channels", path, len(channels))

        if local_changed or need_init:
            self.rebuild_catalog()

    def rebuild_catalog(self) -> None:
        """Aggregate all enabled sources, apply overrides/groups/filters/probes, and reconcile active streams."""
        eff_cfg = self.effective_config()
        raw_channels = self.store.list_enabled_source_channels()
        overrides = self.store.get_all_overrides()
        groups_list = self.store.list_groups()
        groups_cfg = {g["name"]: g for g in groups_list}
        filter_rules = [r for r in self.store.list_filter_rules() if r["enabled"]]
        probe_states = self.store.get_all_probe_states()
        sources_list = self.store.list_sources()

        # First non-empty EPG URL from enabled sources by priority
        source_epg = ""
        for src in sources_list:
            if src["enabled"] and src.get("epg_url"):
                source_epg = src["epg_url"]
                break

        used_slugs: set[str] = set()
        seen_urls: set[str] = set()
        all_channels: list[dict[str, Any]] = []
        published_candidates: list[dict[str, Any]] = []
        has_custom_ordering = bool(groups_cfg)

        for idx, raw in enumerate(raw_channels):
            url = raw["url"]
            if url in seen_urls:
                continue
            seen_urls.add(url)

            slug = make_channel_slug(url, used_slugs)
            ov = overrides.get(url)
            name = (ov["custom_name"] if ov and ov.get("custom_name") else raw["name"]) or slug
            extras = dict(raw.get("extras") or {})
            if ov:
                if ov.get("custom_tvg_id"):
                    extras["tvg-id"] = ov["custom_tvg_id"]
                if ov.get("custom_tvg_name"):
                    extras["tvg-name"] = ov["custom_tvg_name"]
                if ov.get("custom_logo"):
                    extras["tvg-logo"] = ov["custom_logo"]
                if ov.get("custom_group"):
                    extras["group-title"] = ov["custom_group"]

            # Effective group resolution with chained rename/merge mapping & ungrouped ("未分组") support
            if ov and ov.get("custom_group"):
                base_group = ov["custom_group"]
            elif eff_cfg.auto_group:
                base_group = classify_channel_group(name, extras.get("group-title", ""))
            else:
                base_group = extras.get("group-title", "")

            lookup_start = base_group if base_group else ("未分组" if "未分组" in groups_cfg else "")
            effective_group = lookup_start
            group_enabled = True
            group_sort_order: int | None = None
            visited_groups: set[str] = set()
            cur_g = lookup_start
            for _ in range(6):
                if not cur_g or cur_g in visited_groups:
                    break
                visited_groups.add(cur_g)
                g_row = groups_cfg.get(cur_g)
                if g_row is None:
                    break
                if not g_row["enabled"]:
                    group_enabled = False
                group_sort_order = int(g_row["sort_order"])
                nxt = (g_row.get("display_name") or "").strip()
                if nxt and nxt != cur_g:
                    effective_group = nxt
                    cur_g = nxt
                else:
                    break

            if effective_group:
                extras["group-title"] = effective_group
            else:
                extras.pop("group-title", None)

            raw_proxy_mode = (ov["proxy_mode"] if ov and ov.get("proxy_mode") else raw["source_proxy_mode"]) or "ffmpeg"
            if raw_proxy_mode not in VALID_PROXY_MODES:
                raw_proxy_mode = "ffmpeg"
            scheme = urlsplit(url).scheme.lower()
            effective_proxy_mode = raw_proxy_mode
            if effective_proxy_mode == "http_proxy" and scheme not in {"http", "https"}:
                effective_proxy_mode = "ffmpeg"

            pinned = bool(ov["pinned"]) if ov else False
            custom_sort_order = ov["sort_order"] if ov else None
            if pinned or custom_sort_order is not None:
                has_custom_ordering = True

            ps = probe_states.get(url)
            auto_hidden = bool(ps["auto_hidden"]) if ps else False
            consecutive_failures = int(ps["consecutive_failures"]) if ps else 0

            hide_reasons: list[str] = []
            manual_en = ov["enabled"] if ov else None
            if manual_en is False:
                hide_reasons.append("manual_disabled")
            if not group_enabled:
                hide_reasons.append("group_disabled")
            if manual_en is not True:
                if auto_hidden:
                    hide_reasons.append("auto_hidden_dead")
                for rule in filter_rules:
                    if _match_filter_rule(rule, name=name, group=effective_group, url=url):
                        hide_reasons.append("filter_rule")
                        break

            visible = len(hide_reasons) == 0
            ch_entry: dict[str, Any] = {
                "slug": slug,
                "name": name,
                "raw_name": raw["name"],
                "url": url,
                "scheme": scheme,
                "extras": extras,
                "raw_extras": dict(raw.get("extras") or {}),
                "group": effective_group,
                "base_group": base_group,
                "group_resolved": True,
                "source_id": raw["source_id"],
                "source_name": raw["source_name"],
                "source_type": raw["source_type"],
                "source_priority": int(raw["source_priority"]),
                "source_video_mode": raw.get("source_video_mode") or "",
                "source_audio_mode": raw.get("source_audio_mode") or "",
                "proxy_mode": raw_proxy_mode,
                "effective_proxy_mode": effective_proxy_mode,
                "user_agent": raw.get("user_agent") or "",
                "referer": raw.get("referer") or "",
                "pinned": pinned,
                "sort_order": custom_sort_order,
                "group_sort_order": group_sort_order,
                "visible": visible,
                "hide_reasons": hide_reasons,
                "has_override": ov is not None,
                "override": ov,
                "auto_hidden": auto_hidden,
                "consecutive_failures": consecutive_failures,
                "_orig_idx": idx,
            }
            all_channels.append(ch_entry)
            if visible:
                published_candidates.append(ch_entry)

        # Multi-line health/latency sorting among sibling channels with identical normalized key
        if eff_cfg.sort_lines_by_health and len(published_candidates) > 1:
            with self._lock:
                probe_snap = dict(self._probe_cache)
            buckets: dict[tuple[str, str], list[int]] = {}
            for pos, ch in enumerate(published_candidates):
                mkey = channel_match_key(ch["name"])
                if not mkey:
                    continue
                bkey = (ch["group"], mkey)
                buckets.setdefault(bkey, []).append(pos)
            for indices in buckets.values():
                if len(indices) <= 1:
                    continue
                items = [published_candidates[i] for i in indices]

                def _line_rank(c: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
                    pr = probe_snap.get(c["url"])
                    if pr is None:
                        health_rank, lat = 1, 10**9
                    elif pr.ok:
                        health_rank, lat = 0, int(pr.latency_ms or 0)
                    else:
                        health_rank, lat = 2, 10**9
                    return (
                        0 if c["pinned"] else 1,
                        c["sort_order"] if c["sort_order"] is not None else 10**9,
                        health_rank,
                        c["source_priority"],
                        lat,
                        c["_orig_idx"],
                    )

                items.sort(key=_line_rank)
                for target_idx, sorted_ch in zip(indices, items):
                    published_candidates[target_idx] = sorted_ch

        # Apply custom group ordering / pinning / explicit sort_order only when configured
        if has_custom_ordering and published_candidates:
            first_group_pos: dict[str, int] = {}
            for pos, ch in enumerate(published_candidates):
                if ch["group"] not in first_group_pos:
                    first_group_pos[ch["group"]] = pos

            if groups_cfg:
                published_candidates.sort(
                    key=lambda c: (
                        0 if c["pinned"] else 1,
                        c["group_sort_order"] if c["group_sort_order"] is not None else 100000 + first_group_pos.get(c["group"], 0),
                        first_group_pos.get(c["group"], 0),
                        c["sort_order"] if c["sort_order"] is not None else 10**9,
                        c["_orig_idx"],
                    )
                )
            else:
                published_candidates.sort(
                    key=lambda c: (
                        0 if c["pinned"] else 1,
                        c["sort_order"] if c["sort_order"] is not None else 10**9,
                        c["_orig_idx"],
                    )
                )

        new_rtsp = {ch["slug"]: ch["url"] for ch in published_candidates}
        new_by_slug = {ch["slug"]: ch for ch in published_candidates}
        all_by_slug = {ch["slug"]: ch for ch in all_channels}
        valid_urls = {ch["url"] for ch in all_channels}

        to_terminate: list[_StreamSession] = []
        retired_to_delete: list[Path] = []

        with self._lock:
            self._channels = published_candidates
            self._channels_by_slug = new_by_slug
            self._all_channels = all_channels
            self._all_channels_by_slug = all_by_slug
            self._rtsp = new_rtsp
            if source_epg:
                self._source_epg_url = source_epg
            elif not any(s["enabled"] for s in sources_list):
                self._source_epg_url = None
            self._catalog_loaded = True
            self._catalog_version += 1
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

        for session in to_terminate:
            self._terminate_session(session, reason="channel removed or updated")
        for old_dir in retired_to_delete:
            shutil.rmtree(old_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Sources Management API Helpers
    # ------------------------------------------------------------------
    def list_sources(self) -> list[dict[str, Any]]:
        sources = self.store.list_sources(include_raw=False)
        for s in sources:
            if s["source_type"] == "remote" and s.get("url"):
                s["url_masked"] = mask_url_secrets(s["url"])
            else:
                s["url_masked"] = s.get("url") or ""
            s["refreshing"] = s["id"] in self._refresh_inflight
        return sources

    def get_source(self, source_id: str, *, include_raw: bool = True) -> dict[str, Any] | None:
        src = self.store.get_source(source_id, include_raw=include_raw)
        if src is None:
            return None
        src["refreshing"] = source_id in self._refresh_inflight
        return src

    def create_source(
        self,
        *,
        name: str,
        source_type: str,
        enabled: bool = True,
        priority: int | None = None,
        proxy_mode: str = "ffmpeg",
        url: str = "",
        refresh_interval_hours: int = 0,
        user_agent: str = "",
        referer: str = "",
        video_mode: str = "",
        audio_mode: str = "",
        raw_content: str = "",
        fetch_now: bool = True,
    ) -> dict[str, Any]:
        stype = (source_type or "").strip().lower()
        if stype not in {"upload", "remote", "manual"}:
            raise ValueError(f"不支持的播放源类型: {source_type!r}")
        pmode = (proxy_mode or "ffmpeg").strip().lower()
        if pmode not in VALID_PROXY_MODES:
            raise ValueError(f"不支持的转发模式: {proxy_mode!r}")
        vmode = (video_mode or "").strip().lower()
        if vmode and vmode not in VALID_CODEC_MODES:
            raise ValueError(f"无效的视频模式: {video_mode!r}")
        amode = (audio_mode or "").strip().lower()
        if amode and amode not in VALID_CODEC_MODES:
            raise ValueError(f"无效的音频模式: {audio_mode!r}")

        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("请输入播放源名称")

        clean_url = (url or "").strip()
        if stype == "remote":
            if urlsplit(clean_url).scheme.lower() not in {"http", "https"}:
                raise ValueError("远程订阅地址必须以 http:// 或 https:// 开头")

        parsed_channels: list[dict[str, Any]] = []
        parsed_epg = ""
        if stype in {"upload", "manual"} and raw_content.strip():
            parsed_channels, epg = parse_playlist_text(
                raw_content,
                fmt="auto",
                allow_bare_urls=(stype == "manual"),
            )
            parsed_epg = epg or ""
            if stype == "upload" and not parsed_channels:
                raise ValueError("未能从上传内容中解析出有效频道，请检查 M3U 或 TXT 格式")

        src = self.store.create_source(
            name=clean_name,
            source_type=stype,
            enabled=enabled,
            priority=priority,
            proxy_mode=pmode,
            url=clean_url,
            refresh_interval_hours=max(0, int(refresh_interval_hours or 0)) if stype == "remote" else 0,
            user_agent=(user_agent or "").strip(),
            referer=(referer or "").strip(),
            video_mode=vmode,
            audio_mode=amode,
            raw_content=raw_content if stype == "upload" else "",
            epg_url=parsed_epg,
        )

        if stype in {"upload", "manual"} and parsed_channels:
            self.store.replace_source_channels(
                src["id"],
                parsed_channels,
                epg_url=parsed_epg,
                raw_content=raw_content if stype == "upload" else None,
            )
            self.rebuild_catalog()
            return self.store.get_source(src["id"]) or src

        if stype == "remote" and fetch_now:
            self.fetch_remote_source(src["id"])
            return self.store.get_source(src["id"]) or src

        self.rebuild_catalog()
        return self.store.get_source(src["id"]) or src

    def update_source(self, source_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.store.get_source(source_id)
        if existing is None:
            return None

        updates: dict[str, Any] = {}
        if "name" in patch and str(patch["name"]).strip():
            updates["name"] = str(patch["name"]).strip()
        if "enabled" in patch:
            updates["enabled"] = parse_bool_value(patch["enabled"])
        if "priority" in patch and patch["priority"] is not None and patch["priority"] != "":
            updates["priority"] = int(patch["priority"])
        if "proxy_mode" in patch:
            pm = str(patch["proxy_mode"]).strip().lower()
            if pm not in VALID_PROXY_MODES:
                raise ValueError(f"不支持的转发模式: {pm!r}")
            updates["proxy_mode"] = pm
        if "url" in patch and existing["source_type"] == "remote":
            u = str(patch["url"]).strip()
            if urlsplit(u).scheme.lower() not in {"http", "https"}:
                raise ValueError("远程订阅地址必须以 http:// 或 https:// 开头")
            updates["url"] = u
        if "refresh_interval_hours" in patch and existing["source_type"] == "remote":
            updates["refresh_interval_hours"] = max(0, min(720, int(patch["refresh_interval_hours"] or 0)))
        if "user_agent" in patch:
            updates["user_agent"] = str(patch["user_agent"] or "").strip()
        if "referer" in patch:
            updates["referer"] = str(patch["referer"] or "").strip()
        if "video_mode" in patch:
            vm = str(patch["video_mode"] or "").strip().lower()
            if vm and vm not in VALID_CODEC_MODES:
                raise ValueError(f"无效的视频模式: {vm!r}")
            updates["video_mode"] = vm
        if "audio_mode" in patch:
            am = str(patch["audio_mode"] or "").strip().lower()
            if am and am not in VALID_CODEC_MODES:
                raise ValueError(f"无效的音频模式: {am!r}")
            updates["audio_mode"] = am

        updated = self.store.update_source(source_id, updates)
        if "raw_content" in patch and existing["source_type"] == "upload":
            raw_text = str(patch["raw_content"] or "")
            parsed, epg = parse_playlist_text(raw_text, fmt="auto")
            if not parsed:
                raise ValueError("未能从上传内容中解析出有效频道")
            self.store.replace_source_channels(source_id, parsed, epg_url=epg or "", raw_content=raw_text)

        self.rebuild_catalog()
        return self.store.get_source(source_id) or updated

    def delete_source(self, source_id: str) -> bool:
        src = self.store.get_source(source_id)
        if src is None:
            return False
        if source_id == BUILTIN_LOCAL_SOURCE_ID and self._resolve_m3u_path() is not None:
            raise ValueError("本地挂载 M3U 源无法删除，如需停用请关闭启用开关")
        ok = self.store.delete_source(source_id)
        if ok:
            self.rebuild_catalog()
        return ok

    def reorder_sources(self, source_ids: list[str]) -> list[dict[str, Any]]:
        self.store.reorder_sources(source_ids)
        self.rebuild_catalog()
        return self.list_sources()

    def fetch_remote_source(self, source_id: str) -> dict[str, Any]:
        src = self.store.get_source(source_id)
        if src is None:
            raise ValueError("播放源不存在")
        if src["source_type"] == "local":
            self.reload_if_changed(force=True)
            return {"ok": True, "source": self.store.get_source(source_id)}
        if src["source_type"] != "remote":
            raise ValueError("仅远程订阅源支持拉取更新")

        target_url = (src.get("url") or "").strip()
        if urlsplit(target_url).scheme.lower() not in {"http", "https"}:
            raise ValueError("无效的远程订阅 URL")

        with self._lock:
            if source_id in self._refresh_inflight:
                return {"ok": False, "error": "该播放源正在刷新中", "source": src}
            self._refresh_inflight.add(source_id)

        try:
            headers = {
                "User-Agent": (src.get("user_agent") or "").strip() or "fntv-iptv-proxy/1.0",
                "Accept-Encoding": "gzip",
            }
            if (src.get("referer") or "").strip():
                headers["Referer"] = src["referer"].strip()
            req = urllib.request.Request(target_url, headers=headers)
            with urllib.request.urlopen(req, timeout=_REMOTE_FETCH_TIMEOUT) as resp:
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_REMOTE_SOURCE_BYTES:
                        raise ValueError(f"远程订阅内容超过 {_MAX_REMOTE_SOURCE_BYTES // (1024 * 1024)} MB 限制")
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)

            text = _decode_playlist_bytes(raw_bytes)
            channels, epg_url = parse_playlist_text(text, fmt="auto")
            if not channels:
                raise ValueError("未能从远程地址解析出任何有效频道")

            self.store.replace_source_channels(
                source_id,
                channels,
                epg_url=epg_url or "",
                raw_content=text[:2_000_000],
                last_error="",
            )
            self.rebuild_catalog()
            log.info(
                "Remote source '%s' (%s) synced: %d channels",
                src["name"],
                mask_url_secrets(target_url),
                len(channels),
            )
            return {"ok": True, "channels": len(channels), "source": self.store.get_source(source_id)}
        except Exception as exc:
            err_msg = mask_url_secrets(str(exc))[:300]
            log.warning("Failed to refresh remote source '%s': %s", src["name"], err_msg)
            self.store.update_source(source_id, {"last_error": err_msg})
            return {"ok": False, "error": err_msg, "source": self.store.get_source(source_id)}
        finally:
            with self._lock:
                self._refresh_inflight.discard(source_id)

    # ------------------------------------------------------------------
    # Channels, Groups & Filter Rules Management API Helpers
    # ------------------------------------------------------------------
    def add_manual_channels(
        self,
        *,
        name: str = "",
        url: str = "",
        group: str = "",
        tvg_name: str = "",
        tvg_logo: str = "",
        tvg_id: str = "",
        user_agent: str = "",
        referer: str = "",
        proxy_mode: str = "",
        raw_text: str = "",
        source_id: str | None = None,
    ) -> dict[str, Any]:
        target_sid = source_id or BUILTIN_MANUAL_SOURCE_ID
        src = self.store.get_source(target_sid)
        if src is None:
            src = self.store.ensure_builtin_source(
                BUILTIN_MANUAL_SOURCE_ID,
                name="手动添加频道",
                source_type="manual",
                priority=5,
            )
            target_sid = src["id"]
        elif src["source_type"] != "manual":
            raise ValueError("只能向手动类型的播放源添加频道")

        to_add: list[dict[str, Any]] = []
        if raw_text and raw_text.strip():
            parsed, _ = parse_playlist_text(raw_text, fmt="auto", allow_bare_urls=True)
            if not parsed:
                raise ValueError("未能从文本中解析出有效频道（支持 M3U、频道名,URL 或直接粘贴流地址）")
            for ch in parsed:
                if group and not (ch.get("extras") or {}).get("group-title"):
                    ch.setdefault("extras", {})["group-title"] = group
                if user_agent and not ch.get("user_agent"):
                    ch["user_agent"] = user_agent
                if referer and not ch.get("referer"):
                    ch["referer"] = referer
                to_add.append(ch)
        else:
            clean_url = (url or "").strip()
            if not clean_url.lower().startswith(SUPPORTED_SCHEMES):
                raise ValueError(f"流地址协议不受支持（支持: {', '.join(SUPPORTED_SCHEMES)}）")
            extras: dict[str, str] = {}
            if group.strip():
                extras["group-title"] = group.strip()
            if tvg_name.strip():
                extras["tvg-name"] = tvg_name.strip()
            if tvg_logo.strip():
                extras["tvg-logo"] = tvg_logo.strip()
            if tvg_id.strip():
                extras["tvg-id"] = tvg_id.strip()
            to_add.append({
                "name": (name or "").strip() or make_channel_slug(clean_url),
                "url": clean_url,
                "extras": extras,
                "user_agent": user_agent.strip(),
                "referer": referer.strip(),
            })

        clean_pm = (proxy_mode or "").strip().lower()
        if clean_pm and clean_pm not in VALID_PROXY_MODES:
            raise ValueError(f"不支持的转发模式: {proxy_mode!r}")

        added = self.store.append_source_channels(target_sid, to_add)
        if clean_pm:
            for ch in to_add:
                self.store.upsert_override(ch["url"], {"proxy_mode": clean_pm})
        self.rebuild_catalog()
        return {"ok": True, "added": added, "source_id": target_sid}

    def get_channel_detail(self, slug: str, base_url: str) -> dict[str, Any] | None:
        with self._lock:
            ch = self._all_channels_by_slug.get(slug)
            probe = self._probe_cache.get(ch["url"]) if ch else None
            optimize_tvg_name = self._epg_optimize_tvg_name
        if ch is None:
            return None
        eff = self.effective_config()
        epg_lookup = self.epg.lookup_channel if eff.epg_proxy else None
        meta = resolve_channel_metadata(
            ch,
            auto_group=False,
            auto_logo=eff.auto_logo,
            logo_url_template=eff.logo_url_template,
            epg_lookup=epg_lookup,
            optimize_tvg_name=optimize_tvg_name,
        )
        return {
            "slug": ch["slug"],
            "name": ch["name"],
            "raw_name": ch["raw_name"],
            "group": ch["group"],
            "base_group": ch["base_group"],
            "tvg_id": meta.get("tvg-id", ""),
            "tvg_name": meta.get("tvg-name", ""),
            "tvg_logo": meta.get("tvg-logo", ""),
            "source_id": ch["source_id"],
            "source_name": ch["source_name"],
            "source_type": ch["source_type"],
            "scheme": ch["scheme"],
            "url": ch["url"] if ch["source_type"] == "manual" else mask_url_secrets(ch["url"]),
            "editable_url": ch["source_type"] == "manual",
            "user_agent": ch["user_agent"],
            "referer": ch["referer"],
            "proxy_mode": ch["proxy_mode"],
            "effective_proxy_mode": ch["effective_proxy_mode"],
            "visible": ch["visible"],
            "hide_reasons": ch["hide_reasons"],
            "pinned": ch["pinned"],
            "sort_order": ch["sort_order"],
            "override": ch["override"],
            "probe": probe.to_dict() if probe else None,
            "hls_url": f"{base_url}/{ch['slug']}/index.m3u8",
            "relay_url": f"{base_url}/relay/{ch['slug']}",
        }

    def update_channel(self, slug: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            ch = self._all_channels_by_slug.get(slug)
        if ch is None:
            return None
        url = ch["url"]

        # If manual channel and URL/headers edited, update source_channels directly
        new_url = url
        if ch["source_type"] == "manual":
            manual_fields: dict[str, Any] = {}
            if "url" in patch and str(patch["url"]).strip():
                cand = str(patch["url"]).strip()
                if not cand.lower().startswith(SUPPORTED_SCHEMES):
                    raise ValueError(f"流地址协议不受支持（支持: {', '.join(SUPPORTED_SCHEMES)}）")
                new_url = cand
            if "user_agent" in patch:
                manual_fields["user_agent"] = str(patch["user_agent"] or "").strip()
            if "referer" in patch:
                manual_fields["referer"] = str(patch["referer"] or "").strip()
            if new_url != url or manual_fields:
                self.store.update_manual_channel_by_url(url, new_url=new_url, fields=manual_fields)

        ov_patch: dict[str, Any] = {}
        mapping = {
            "name": "custom_name",
            "custom_name": "custom_name",
            "group": "custom_group",
            "custom_group": "custom_group",
            "tvg_logo": "custom_logo",
            "custom_logo": "custom_logo",
            "tvg_name": "custom_tvg_name",
            "custom_tvg_name": "custom_tvg_name",
            "tvg_id": "custom_tvg_id",
            "custom_tvg_id": "custom_tvg_id",
        }
        for src_k, dst_k in mapping.items():
            if src_k in patch:
                ov_patch[dst_k] = patch[src_k]

        if "proxy_mode" in patch:
            pm = str(patch["proxy_mode"] or "").strip().lower()
            if pm and pm not in VALID_PROXY_MODES:
                raise ValueError(f"不支持的转发模式: {pm!r}")
            ov_patch["proxy_mode"] = pm or None

        if "enabled" in patch:
            ov_patch["enabled"] = None if patch["enabled"] is None else parse_bool_value(patch["enabled"])
            # Explicitly enabling also clears auto_hidden state
            if ov_patch["enabled"] is True:
                self.store.clear_auto_hidden([new_url])
                with self._lock:
                    if new_url in self._probe_meta:
                        self._probe_meta[new_url]["auto_hidden"] = False
                        self._probe_meta[new_url]["consecutive_failures"] = 0

        if "pinned" in patch:
            ov_patch["pinned"] = parse_bool_value(patch["pinned"])
        if "sort_order" in patch:
            ov_patch["sort_order"] = patch["sort_order"]

        if ov_patch:
            self.store.upsert_override(new_url, ov_patch)

        self.rebuild_catalog()
        new_slug = make_channel_slug(new_url)
        with self._lock:
            updated = self._all_channels_by_slug.get(new_slug) or self._all_channels_by_slug.get(slug)
        return {"ok": True, "slug": updated["slug"] if updated else slug}

    def delete_channel(self, slug: str) -> dict[str, Any]:
        with self._lock:
            ch = self._all_channels_by_slug.get(slug)
        if ch is None:
            return {"ok": False, "error": "频道不存在"}
        url = ch["url"]
        if ch["source_type"] == "manual":
            self.store.delete_manual_channels_by_urls([url])
            self.store.delete_overrides([url])
            self.rebuild_catalog()
            return {"ok": True, "action": "deleted"}
        # For non-manual sources, reset override if any, or hide channel
        if ch["has_override"]:
            self.store.delete_overrides([url])
            self.rebuild_catalog()
            return {"ok": True, "action": "override_reset"}
        self.store.upsert_override(url, {"enabled": False})
        self.rebuild_catalog()
        return {"ok": True, "action": "hidden"}

    def batch_update_channels(
        self,
        action: str,
        slugs: list[str] | None = None,
        *,
        group: str = "",
        proxy_mode: str = "",
    ) -> dict[str, Any]:
        act = (action or "").strip().lower()
        with self._lock:
            all_by_slug = dict(self._all_channels_by_slug)
            all_list = list(self._all_channels)
            probe_snap = dict(self._probe_cache)

        targets: list[dict[str, Any]] = []
        if slugs:
            for s in slugs:
                if s in all_by_slug:
                    targets.append(all_by_slug[s])

        affected = 0
        if act == "hide_failed":
            pool = targets if slugs else all_list
            for ch in pool:
                pr = probe_snap.get(ch["url"])
                if pr is not None and not pr.ok:
                    self.store.upsert_override(ch["url"], {"enabled": False})
                    affected += 1
        elif act == "restore_auto_hidden":
            pool = targets if slugs else all_list
            urls = [ch["url"] for ch in pool if ch.get("auto_hidden")]
            if urls:
                self.store.clear_auto_hidden(urls)
                with self._lock:
                    for u in urls:
                        if u in self._probe_meta:
                            self._probe_meta[u]["auto_hidden"] = False
                            self._probe_meta[u]["consecutive_failures"] = 0
                affected = len(urls)
        elif act == "enable":
            urls = [ch["url"] for ch in targets]
            for u in urls:
                self.store.upsert_override(u, {"enabled": True})
            if urls:
                self.store.clear_auto_hidden(urls)
            affected = len(urls)
        elif act == "disable":
            for ch in targets:
                self.store.upsert_override(ch["url"], {"enabled": False})
                affected += 1
        elif act == "set_group":
            clean_grp = (group or "").strip()
            if not clean_grp:
                raise ValueError("请指定目标分组名称")
            for ch in targets:
                self.store.upsert_override(ch["url"], {"custom_group": clean_grp})
                affected += 1
        elif act == "set_proxy_mode":
            pm = (proxy_mode or "").strip().lower()
            if pm and pm not in VALID_PROXY_MODES:
                raise ValueError(f"不支持的转发模式: {pm!r}")
            for ch in targets:
                self.store.upsert_override(ch["url"], {"proxy_mode": pm or None})
                affected += 1
        elif act == "reset_override":
            urls = [ch["url"] for ch in targets]
            affected = self.store.delete_overrides(urls)
        elif act == "delete_manual":
            urls = [ch["url"] for ch in targets if ch["source_type"] == "manual"]
            affected = self.store.delete_manual_channels_by_urls(urls)
            if urls:
                self.store.delete_overrides(urls)
        else:
            raise ValueError(f"不支持的批量操作: {action!r}")

        self.rebuild_catalog()
        return {"ok": True, "action": act, "affected": affected}

    def reorder_channels(self, slugs: list[str]) -> dict[str, Any]:
        with self._lock:
            all_by_slug = dict(self._all_channels_by_slug)
        count = 0
        for idx, s in enumerate(slugs):
            ch = all_by_slug.get(s)
            if ch is None:
                continue
            self.store.upsert_override(ch["url"], {"sort_order": (idx + 1) * 10})
            count += 1
        self.rebuild_catalog()
        return {"ok": True, "updated": count}

    def list_groups_with_stats(self) -> list[dict[str, Any]]:
        stored = {g["name"]: g for g in self.store.list_groups()}
        counts: dict[str, dict[str, int]] = {}
        order_seen: list[str] = []
        with self._lock:
            all_ch = list(self._all_channels)
        for ch in all_ch:
            g = ch["group"] or "未分组"
            if g not in counts:
                counts[g] = {"total": 0, "visible": 0, "hidden": 0}
                order_seen.append(g)
            counts[g]["total"] += 1
            if ch["visible"]:
                counts[g]["visible"] += 1
            else:
                counts[g]["hidden"] += 1

        # Include custom groups that may currently have 0 channels or rename mappings
        for gname in stored:
            if gname not in counts:
                counts[gname] = {"total": 0, "visible": 0, "hidden": 0}
                order_seen.append(gname)

        result: list[dict[str, Any]] = []
        for idx, gname in enumerate(order_seen):
            cfg_row = stored.get(gname)
            st_cnt = counts[gname]
            result.append({
                "name": gname,
                "display_name": cfg_row["display_name"] if cfg_row else "",
                "sort_order": cfg_row["sort_order"] if cfg_row else (10000 + idx * 10),
                "enabled": cfg_row["enabled"] if cfg_row else True,
                "is_custom": cfg_row is not None,
                "total": st_cnt["total"],
                "visible": st_cnt["visible"],
                "hidden": st_cnt["hidden"],
            })
        result.sort(key=lambda item: (item["sort_order"], item["name"]))
        return result

    def create_group(self, name: str, *, display_name: str = "", enabled: bool = True) -> dict[str, Any]:
        clean = (name or "").strip()
        if not clean:
            raise ValueError("分组名称不能为空")
        row = self.store.upsert_group(clean, display_name=display_name, enabled=enabled)
        self.rebuild_catalog()
        return row

    def update_group(self, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        clean = (name or "").strip()
        if not clean:
            raise ValueError("分组名称不能为空")
        disp = patch["display_name"] if "display_name" in patch else None
        order = int(patch["sort_order"]) if ("sort_order" in patch and patch["sort_order"] is not None) else None
        en = parse_bool_value(patch["enabled"]) if "enabled" in patch else None
        row = self.store.upsert_group(clean, display_name=disp, sort_order=order, enabled=en)
        self.rebuild_catalog()
        return row

    def reorder_groups(self, names: list[str]) -> list[dict[str, Any]]:
        self.store.reorder_groups(names)
        self.rebuild_catalog()
        return self.list_groups_with_stats()

    def delete_group(self, name: str) -> bool:
        ok = self.store.delete_group(name)
        self.rebuild_catalog()
        return ok

    def list_filter_rules(self) -> list[dict[str, Any]]:
        return self.store.list_filter_rules()

    def create_filter_rule(
        self,
        *,
        pattern: str,
        match_field: str = "any",
        is_regex: bool = False,
        enabled: bool = True,
    ) -> dict[str, Any]:
        pat = (pattern or "").strip()
        if not pat:
            raise ValueError("过滤关键词不能为空")
        mf = (match_field or "any").strip().lower()
        if mf not in {"any", "name", "group", "url"}:
            raise ValueError(f"无效的匹配字段: {mf!r}")
        if is_regex:
            try:
                re.compile(pat)
            except re.error as exc:
                raise ValueError(f"无效的正则表达式: {exc}") from exc
        row = self.store.create_filter_rule(pattern=pat, match_field=mf, is_regex=is_regex, enabled=enabled)
        self.rebuild_catalog()
        return row

    def update_filter_rule(self, rule_id: int, patch: dict[str, Any]) -> dict[str, Any] | None:
        if patch.get("is_regex") and "pattern" in patch:
            try:
                re.compile(str(patch["pattern"]))
            except re.error as exc:
                raise ValueError(f"无效的正则表达式: {exc}") from exc
        row = self.store.update_filter_rule(rule_id, patch)
        if row is not None:
            self.rebuild_catalog()
        return row

    def delete_filter_rule(self, rule_id: int) -> bool:
        ok = self.store.delete_filter_rule(rule_id)
        if ok:
            self.rebuild_catalog()
        return ok

    # ------------------------------------------------------------------
    # Subscriptions Management & Rendering
    # ------------------------------------------------------------------
    def _build_channel_stream_url(
        self,
        ch: dict[str, Any],
        base_url: str,
        *,
        proxy_mode_override: str = "",
        token: str = "",
    ) -> str:
        mode = proxy_mode_override if proxy_mode_override in VALID_PROXY_MODES else ch.get("effective_proxy_mode", "ffmpeg")
        if mode == "http_proxy" and ch.get("scheme") not in {"http", "https"}:
            mode = "ffmpeg"
        if mode == "direct":
            return ch["url"]
        suffix = f"?token={quote(token, safe='')}" if token else ""
        if mode == "http_proxy":
            return f"{base_url}/relay/{ch['slug']}{suffix}"
        return f"{base_url}/{ch['slug']}/index.m3u8{suffix}"

    def list_subscriptions(self, base_url: str) -> list[dict[str, Any]]:
        eff = self.effective_config()
        tok = eff.stream_token
        suffix = f"?token={quote(tok, safe='')}" if tok else ""
        subs = self.store.list_subscriptions()
        for s in subs:
            s["m3u_url"] = f"{base_url}/sub/{s['slug']}.m3u{suffix}"
            s["txt_url"] = f"{base_url}/sub/{s['slug']}.txt{suffix}"
        return subs

    def create_subscription(self, payload: dict[str, Any]) -> dict[str, Any]:
        pm = str(payload.get("proxy_mode_override") or "").strip().lower()
        if pm and pm not in VALID_PROXY_MODES:
            raise ValueError(f"不支持的转发模式: {pm!r}")
        merge_raw = payload.get("merge_lines")
        merge_val = None if merge_raw is None or merge_raw == "" else parse_bool_value(merge_raw)
        sub = self.store.create_subscription(
            name=str(payload.get("name") or "").strip(),
            slug=str(payload.get("slug") or "").strip(),
            enabled=parse_bool_value(payload.get("enabled", True), True),
            source_ids=[str(x) for x in (payload.get("source_ids") or [])],
            groups=[str(x) for x in (payload.get("groups") or [])],
            exclude_groups=[str(x) for x in (payload.get("exclude_groups") or [])],
            proxy_mode_override=pm,
            only_healthy=parse_bool_value(payload.get("only_healthy", False)),
            merge_lines=merge_val,
        )
        with self._lock:
            self._m3u_render_cache.clear()
        return sub

    def update_subscription(self, sub_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        fields = dict(payload)
        if "proxy_mode_override" in fields:
            pm = str(fields["proxy_mode_override"] or "").strip().lower()
            if pm and pm not in VALID_PROXY_MODES:
                raise ValueError(f"不支持的转发模式: {pm!r}")
            fields["proxy_mode_override"] = pm
        if "merge_lines" in fields:
            v = fields["merge_lines"]
            fields["merge_lines"] = None if v is None or v == "" else parse_bool_value(v)
        sub = self.store.update_subscription(sub_id, fields)
        if sub is not None:
            with self._lock:
                self._m3u_render_cache.clear()
        return sub

    def delete_subscription(self, sub_id: str) -> bool:
        ok = self.store.delete_subscription(sub_id)
        if ok:
            with self._lock:
                self._m3u_render_cache.clear()
        return ok

    # ------------------------------------------------------------------
    # EPG & Playlist Rendering
    # ------------------------------------------------------------------
    def upstream_epg_url(self) -> str:
        eff = self.effective_config()
        with self._lock:
            source_epg = self._source_epg_url
        if eff.epg_url is not None:
            return eff.epg_url
        if source_epg:
            return source_epg
        return DEFAULT_EPG_URL

    def effective_epg_url(self, base_url: str = "", *, token: str = "") -> str:
        eff = self.effective_config()
        upstream = self.upstream_epg_url()
        if not upstream:
            return ""
        if eff.epg_proxy and base_url:
            suffix = f"?token={quote(token, safe='')}" if token else ""
            return f"{base_url}/epg.xml{suffix}"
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
            self._web_settings["epg_optimize_tvg_name"] = val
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
            self._web_settings["playback_profile"] = target_profile
            if target_profile in PLAYBACK_PROFILES or target_profile == "env":
                for tk in PLAYBACK_TUNING_KEYS:
                    self._web_settings.pop(tk, None)
            new_eff = self._effective_cfg_locked()
        extra_clear = {tk: None for tk in PLAYBACK_TUNING_KEYS} if target_profile in PLAYBACK_PROFILES or target_profile == "env" else None
        persisted = self._save_persisted_settings(extra_clear)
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

    def render_proxy_m3u_bytes(
        self,
        base_url: str,
        *,
        group_filter: str = "",
        source_filter: str = "",
        fmt: str = "m3u",
        sub_config: dict[str, Any] | None = None,
    ) -> bytes:
        eff = self.effective_config()
        token = eff.stream_token
        epg_url = self.effective_epg_url(base_url, token=token)
        epg_ver = self.epg.version
        with self._lock:
            optimize_tvg_name = self._epg_optimize_tvg_name
            if sub_config and sub_config.get("merge_lines") is not None:
                optimize_tvg_name = bool(sub_config["merge_lines"])
            sub_sig = json.dumps(sub_config, sort_keys=True) if sub_config else ""
            cache_key = (
                self._catalog_version,
                self._m3u_sig,
                base_url,
                epg_url,
                epg_ver,
                optimize_tvg_name,
                group_filter,
                source_filter,
                fmt,
                token,
                sub_sig,
            )
            cached = self._m3u_render_cache.get(cache_key)
            if cached is not None:
                return cached
            channels = list(self._channels)
            probe_snap = dict(self._probe_cache)

        # Apply optional subscription or query filters
        selected: list[dict[str, Any]] = []
        sub_sources = set(sub_config.get("source_ids") or []) if sub_config else set()
        sub_groups = set(sub_config.get("groups") or []) if sub_config else set()
        sub_exclude = set(sub_config.get("exclude_groups") or []) if sub_config else set()
        only_healthy = bool(sub_config.get("only_healthy")) if sub_config else False
        pm_override = str(sub_config.get("proxy_mode_override") or "") if sub_config else ""

        for ch in channels:
            if source_filter and ch.get("source_id") != source_filter:
                continue
            if group_filter and ch.get("group") != group_filter:
                continue
            if sub_sources and ch.get("source_id") not in sub_sources:
                continue
            if sub_groups and ch.get("group") not in sub_groups:
                continue
            if sub_exclude and ch.get("group") in sub_exclude:
                continue
            if only_healthy:
                pr = probe_snap.get(ch["url"])
                if pr is not None and not pr.ok:
                    continue
            copy_ch = dict(ch)
            copy_ch["stream_url"] = self._build_channel_stream_url(
                ch,
                base_url,
                proxy_mode_override=pm_override,
                token=token,
            )
            selected.append(copy_ch)

        epg_lookup = self.epg.lookup_channel if eff.epg_proxy else None
        if fmt == "txt":
            rendered = generate_proxy_txt(
                selected,
                base_url,
                auto_group=eff.auto_group,
                epg_lookup=epg_lookup,
                optimize_tvg_name=optimize_tvg_name,
            ).encode("utf-8")
        else:
            rendered = generate_proxy_m3u(
                selected,
                base_url,
                epg_url,
                auto_group=eff.auto_group,
                auto_logo=eff.auto_logo,
                logo_url_template=eff.logo_url_template,
                epg_lookup=epg_lookup,
                optimize_tvg_name=optimize_tvg_name,
            ).encode("utf-8")

        with self._lock:
            if len(self._m3u_render_cache) >= 64:
                self._m3u_render_cache.clear()
            self._m3u_render_cache[cache_key] = rendered
        return rendered

    def snapshot_channels(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._channels)

    def enriched_channels(
        self,
        base_url: str,
        *,
        include_hidden: bool = False,
        source_id: str = "",
    ) -> list[dict[str, Any]]:
        """Return safe channel metadata (without raw upstream URLs/credentials) for the Web UI."""
        eff = self.effective_config()
        token = eff.stream_token
        with self._lock:
            channels = list(self._all_channels if include_hidden else self._channels)
            active_slugs = set(self._procs.keys())
            probes = dict(self._probe_cache)
            optimize_tvg_name = self._epg_optimize_tvg_name

        epg_lookup = self.epg.lookup_channel if eff.epg_proxy else None
        result: list[dict[str, Any]] = []
        for ch in channels:
            if source_id and ch.get("source_id") != source_id:
                continue
            meta = resolve_channel_metadata(
                ch,
                auto_group=False,
                auto_logo=eff.auto_logo,
                logo_url_template=eff.logo_url_template,
                epg_lookup=epg_lookup,
                optimize_tvg_name=optimize_tvg_name,
            )
            probe = probes.get(ch["url"])
            tok_q = f"?token={quote(token, safe='')}" if token else ""
            hls_url = f"{base_url}/{ch['slug']}/index.m3u8{tok_q}"
            relay_url = f"{base_url}/relay/{ch['slug']}{tok_q}"
            eff_mode = ch.get("effective_proxy_mode", "ffmpeg")
            play_url = relay_url if eff_mode == "http_proxy" else hls_url
            result.append({
                "slug": ch["slug"],
                "name": ch["name"],
                "raw_name": ch.get("raw_name", ch["name"]),
                "group": ch.get("group") or meta.get("group-title", ""),
                "original_group": (ch.get("raw_extras") or {}).get("group-title", ""),
                "tvg_id": meta.get("tvg-id", ""),
                "tvg_name": meta.get("tvg-name", ""),
                "tvg_logo": meta.get("tvg-logo", ""),
                "source_id": ch.get("source_id", ""),
                "source_name": ch.get("source_name", ""),
                "source_type": ch.get("source_type", ""),
                "scheme": ch.get("scheme", ""),
                "proxy_mode": ch.get("proxy_mode", "ffmpeg"),
                "effective_proxy_mode": eff_mode,
                "visible": ch.get("visible", True),
                "hide_reasons": list(ch.get("hide_reasons") or []),
                "pinned": bool(ch.get("pinned")),
                "sort_order": ch.get("sort_order"),
                "has_override": bool(ch.get("has_override")),
                "auto_hidden": bool(ch.get("auto_hidden")),
                "consecutive_failures": int(ch.get("consecutive_failures") or 0),
                "hls_url": hls_url,
                "play_url": play_url,
                "preview_url": f"/{ch['slug']}/index.m3u8?preview=1{('&token=' + quote(token, safe='')) if token else ''}",
                "active": ch["slug"] in active_slugs,
                "probe": probe.to_dict() if probe is not None else None,
            })
        return result

    def get_relay_target(self, slug: str, *, allow_hidden: bool = False) -> dict[str, Any] | None:
        with self._lock:
            ch = self._all_channels_by_slug.get(slug) if allow_hidden else self._channels_by_slug.get(slug)
        if ch is None:
            return None
        return {
            "slug": ch["slug"],
            "name": ch["name"],
            "url": ch["url"],
            "scheme": ch["scheme"],
            "user_agent": ch.get("user_agent") or "",
            "referer": ch.get("referer") or "",
        }

    # ------------------------------------------------------------------
    # Backup & Restore
    # ------------------------------------------------------------------
    def export_backup(self) -> dict[str, Any]:
        return self.store.export_backup()

    def import_backup(self, data: dict[str, Any]) -> dict[str, Any]:
        summary = self.store.import_backup(data)
        self._load_store_state()
        eff = self.effective_config()
        self.epg.configure(enabled=eff.epg_proxy, ttl=eff.epg_cache_ttl)
        # Re-sync local M3U if present
        with self._lock:
            self._m3u_sig = None
        self.reload_if_changed(force=True)
        self.rebuild_catalog()
        return {"ok": True, "imported": summary}

    # ------------------------------------------------------------------
    # FFmpeg Transcoding, Probing & Stream Session Lifecycle
    # ------------------------------------------------------------------
    def _active_hwaccel_label(self) -> str:
        eff = self.effective_config()
        with self._lock:
            disabled = self._vaapi_disabled
        if not disabled and is_vaapi_available(eff):
            if eff.ffmpeg_hwdecode != "none":
                return "vaapi_full"
            return "vaapi"
        return "software"

    def _record_probe_result(self, url: str, probe_res: ProbeResult) -> None:
        eff = self.effective_config()
        threshold = int(eff.auto_hide_fail_threshold)
        auto_restore = bool(eff.auto_restore_on_probe_ok)
        now_wall = time.time()
        changed_visibility = False

        with self._lock:
            self._probe_cache[url] = probe_res
            prev_meta = self._probe_meta.get(url) or {"consecutive_failures": 0, "auto_hidden": False}
            prev_hidden = bool(prev_meta.get("auto_hidden"))
            if probe_res.ok:
                consec = 0
                auto_hidden = False if auto_restore else prev_hidden
            else:
                consec = int(prev_meta.get("consecutive_failures") or 0) + 1
                auto_hidden = prev_hidden or (threshold > 0 and consec >= threshold)
            self._probe_meta[url] = {
                "consecutive_failures": consec,
                "auto_hidden": auto_hidden,
                "probed_at_wall": now_wall,
            }
            if auto_hidden != prev_hidden:
                changed_visibility = True
            self._m3u_render_cache.clear()

        try:
            self.store.upsert_probe_state(
                url,
                {
                    "ok": probe_res.ok,
                    "consecutive_failures": consec,
                    "auto_hidden": auto_hidden,
                    "video_codec": probe_res.video_codec,
                    "audio_codec": probe_res.audio_codec,
                    "width": probe_res.width,
                    "height": probe_res.height,
                    "pix_fmt": probe_res.pix_fmt,
                    "can_copy_video": probe_res.can_copy_video,
                    "can_copy_audio": probe_res.can_copy_audio,
                    "latency_ms": probe_res.latency_ms,
                    "error": probe_res.error,
                    "probed_at_wall": now_wall,
                },
            )
        except Exception:
            pass

        if changed_visibility:
            if auto_hidden:
                log.info("Auto-hiding dead stream after %d consecutive probe failures: %s", consec, mask_url_secrets(url))
            else:
                log.info("Auto-restoring recovered stream after successful probe: %s", mask_url_secrets(url))
            self.rebuild_catalog()

    def _get_or_probe(
        self,
        url: str,
        *,
        force: bool = False,
        user_agent: str = "",
        referer: str = "",
    ) -> ProbeResult:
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

        eff = self.effective_config()
        if not is_owner and event is not None:
            event.wait(timeout=max(2.0, eff.ffmpeg_timeout + 1.5))
            with self._lock:
                cached = self._probe_cache.get(url)
                if cached is not None:
                    return cached
            return ProbeResult(can_copy_video=False, can_copy_audio=False, probed_at=time.monotonic(), ok=False)

        try:
            if user_agent or referer:
                probe_res = probe_stream(url, eff, user_agent=user_agent, referer=referer)
            else:
                probe_res = probe_stream(url, eff)
            self._record_probe_result(url, probe_res)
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
        source_video_mode: str = "",
        source_audio_mode: str = "",
        user_agent: str = "",
        referer: str = "",
    ) -> tuple[str, bool]:
        """Resolve (video_backend, copy_audio) for a stream URL."""
        eff_cfg = cfg or self.effective_config()
        video_mode = source_video_mode if source_video_mode in VALID_CODEC_MODES else eff_cfg.ffmpeg_video_mode
        audio_mode = source_audio_mode if source_audio_mode in VALID_CODEC_MODES else eff_cfg.ffmpeg_audio_mode
        need_probe = video_mode == "auto" or audio_mode == "auto"
        probe_res: ProbeResult | None = None

        if need_probe:
            probe_res = self._get_or_probe(url, user_agent=user_agent, referer=referer)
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
        elif (not source_video_mode and eff_cfg.ffmpeg_copy_video) or video_mode == "copy":
            video_backend = "copy"
        elif video_mode == "auto" and can_copy_video:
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
                    video_backend = "vaapi_nodeint"
                else:
                    video_backend = "vaapi_full"
            elif hw_label == "vaapi":
                video_backend = "vaapi"
            else:
                video_backend = "software"

        if audio_mode == "copy":
            copy_audio = True
        elif audio_mode == "auto" and probe_res is not None and probe_res.can_copy_audio:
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
        user_agent: str = "",
        referer: str = "",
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
            user_agent=user_agent,
            referer=referer,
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
        eff = self.effective_config()
        with self._lock:
            ch = self._all_channels_by_slug.get(session.slug)
            optimize_tvg_name = self._epg_optimize_tvg_name
        group = ""
        if ch is not None:
            group = ch.get("group") or ""
            if not group:
                meta = resolve_channel_metadata(
                    ch,
                    auto_group=eff.auto_group,
                    auto_logo=False,
                    epg_lookup=self.epg.lookup_channel if eff.epg_proxy else None,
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
        try:
            self.store.append_history(entry)
        except Exception:
            pass

    def get_history(self, *, limit: int = 50) -> list[dict[str, Any]]:
        capped = max(1, min(limit, 200))
        with self._lock:
            items = list(self._history)
        items.reverse()
        return items[:capped]

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()
        try:
            self.store.clear_history()
        except Exception:
            pass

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
        with self._lock:
            ch_info = self._all_channels_by_slug.get(slug)
        video_backend, copy_audio = self._choose_codecs(
            expected_session.url,
            cfg=eff_cfg,
            source_video_mode=(ch_info.get("source_video_mode") or "") if ch_info else "",
            source_audio_mode=(ch_info.get("source_audio_mode") or "") if ch_info else "",
            user_agent=expected_session.user_agent,
            referer=expected_session.referer,
        )
        now = time.monotonic()

        with self._lock:
            if self._stopping or self._procs.get(slug) is not expected_session:
                return False
            current_url = self._rtsp.get(slug) or (
                self._all_channels_by_slug[slug]["url"] if slug in self._all_channels_by_slug else None
            )
            if current_url is None:
                return False
            ch_info = self._all_channels_by_slug.get(slug)
            ch_name = ch_info["name"] if ch_info else expected_session.name
            ua = (ch_info.get("user_agent") or "") if ch_info else expected_session.user_agent
            ref = (ch_info.get("referer") or "") if ch_info else expected_session.referer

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
                    user_agent=ua,
                    referer=ref,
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
                user_agent=ua,
                referer=ref,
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
            retain_segments_s=eff_cfg.segment_retention_s,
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
        allow_hidden: bool = False,
    ) -> tuple[_StreamSession | None, int | None]:
        """Ensure an active FFmpeg session for slug. Returns (session, error_status)."""
        now = time.monotonic()
        eff_cfg = self.effective_config()
        dead_to_terminate: list[_StreamSession] = []
        evicted_to_terminate: list[_StreamSession] = []
        early_result: tuple[_StreamSession | None, int | None] | None = None
        url: str | None = None
        ch_meta: dict[str, Any] | None = None
        bypass_cooldown = force_software or (backend_override is not None)

        with self._lock:
            dead_to_terminate.extend(self._reap_dead_locked())
            ch_meta = self._all_channels_by_slug.get(slug) if allow_hidden else self._channels_by_slug.get(slug)
            url = ch_meta["url"] if ch_meta is not None else None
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
            self._terminate_session(old, reason="dead", retain_segments_s=eff_cfg.segment_retention_s)
        dead_to_terminate.clear()

        if early_result is not None:
            return early_result
        assert url is not None and ch_meta is not None

        ua = ch_meta.get("user_agent") or ""
        ref = ch_meta.get("referer") or ""
        video_backend, copy_audio = self._choose_codecs(
            url,
            cfg=eff_cfg,
            force_software=force_software,
            backend_override=backend_override,
            source_video_mode=ch_meta.get("source_video_mode") or "",
            source_audio_mode=ch_meta.get("source_audio_mode") or "",
            user_agent=ua,
            referer=ref,
        )

        session: _StreamSession | None = None
        error_status: int | None = None
        now = time.monotonic()

        with self._lock:
            dead_to_terminate.extend(self._reap_dead_locked())
            ch_info = self._all_channels_by_slug.get(slug) if allow_hidden else self._channels_by_slug.get(slug)
            current_url = ch_info["url"] if ch_info is not None else None
            if current_url is None:
                error_status = 404
            else:
                ch_name = ch_info["name"] if ch_info else slug
                ua = (ch_info.get("user_agent") or "") if ch_info else ""
                ref = (ch_info.get("referer") or "") if ch_info else ""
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
                        while len(self._procs) >= eff_cfg.max_concurrent:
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
                                user_agent=ua,
                                referer=ref,
                                stderr_tail=stderr_tail,
                                stderr_lock=stderr_lock,
                            )
                        except OSError as exc:
                            log.error("Failed to launch ffmpeg for %s: %s", label, exc)
                            shutil.rmtree(out_dir, ignore_errors=True)
                            if eff_cfg.dead_source_cooldown > 0:
                                self._fail_until[slug] = now + eff_cfg.dead_source_cooldown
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
                                user_agent=ua,
                                referer=ref,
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
            self._terminate_session(old, reason="dead", retain_segments_s=eff_cfg.segment_retention_s)
        for old in evicted_to_terminate:
            self._terminate_session(old, reason="evicted")

        return session, error_status

    def _next_vaapi_fallback(self, session: _StreamSession, stderr_text: str) -> str | None:
        """Decide the next fallback video backend if a VAAPI startup failed, or None."""
        eff = self.effective_config()
        if eff.ffmpeg_hwaccel != "auto":
            return None
        if any(k in stderr_text for k in _NETWORK_ERR_KEYWORDS):
            return None

        vaapi_error = (not stderr_text) or any(k in stderr_text for k in _VAAPI_ERR_KEYWORDS)
        if not vaapi_error:
            return None

        if session.video_backend == "vaapi_full":
            if eff.ffmpeg_deinterlace and any(k in stderr_text for k in _VAAPI_DEINT_ERR_KEYWORDS):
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
        token: str = "",
    ) -> bytes:
        rewritten, next_seq = rewrite_playlist_for_continuity(raw_content, session)
        if token:
            rewritten = rewrite_playlist_with_token(rewritten, token)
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
        token: str = "",
        allow_hidden: bool = False,
    ) -> tuple[bytes | None, int]:
        """Wait until the session produces a non-empty HLS playlist or fails."""
        playlist = session.out_dir / "index.m3u8"

        if session.ready:
            try:
                content = playlist.read_bytes()
            except OSError:
                content = b""
            if b"#EXTINF:" in content and b".ts" in content:
                return self._serve_playlist_bytes(session, content, count_bytes=count_bytes, token=token), 200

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
                    return self._serve_playlist_bytes(session, content, count_bytes=count_bytes, token=token), 200

            rc = session.proc.poll()
            if rc is not None:
                if session.video_backend in {"vaapi_full", "vaapi_nodeint", "vaapi"}:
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
                            session.fallback_done.wait(timeout=eff_cfg.wait_playlist_timeout)
                            fb_other = session.fallback_session
                            if fb_other is not None:
                                return self.wait_for_playlist(
                                    fb_other,
                                    count_bytes=count_bytes,
                                    token=token,
                                    allow_hidden=allow_hidden,
                                )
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
                                allow_hidden=allow_hidden,
                            )
                            session.fallback_session = fb_session
                        finally:
                            session.fallback_done.set()

                        if fb_err is not None or fb_session is None:
                            return None, fb_err or 502
                        fb_content, fb_status = self.wait_for_playlist(
                            fb_session,
                            count_bytes=count_bytes,
                            token=token,
                            allow_hidden=allow_hidden,
                        )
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
                    return self.wait_for_playlist(
                        replacement,
                        count_bytes=count_bytes,
                        token=token,
                        allow_hidden=allow_hidden,
                    )
                if fb_in_progress:
                    session.fallback_done.wait(timeout=eff_cfg.wait_playlist_timeout)
                    fb_other = session.fallback_session
                    if fb_other is not None:
                        return self.wait_for_playlist(
                            fb_other,
                            count_bytes=count_bytes,
                            token=token,
                            allow_hidden=allow_hidden,
                        )
                    return None, 502
                return None, 503

            if time.monotonic() >= deadline:
                log.warning(
                    "Timed out waiting for playlist for %s after %.1fs",
                    session.label,
                    eff_cfg.wait_playlist_timeout,
                )
                self._fail_session(session)
                return None, 504

            time.sleep(0.05)

    def _fail_session(self, session: _StreamSession) -> None:
        now = time.monotonic()
        eff = self.effective_config()
        detached = False
        with self._lock:
            if self._procs.get(session.slug) is session:
                self._procs.pop(session.slug, None)
                detached = True
            if eff.dead_source_cooldown > 0:
                self._fail_until[session.slug] = now + eff.dead_source_cooldown
        if detached or session.out_dir.exists():
            self._terminate_session(session, reason="startup failed or timed out")

    def open_segment(
        self,
        slug: str,
        filename: str,
        *,
        client_ip: str = "",
        count_bytes: bool = True,
        allow_hidden: bool = False,
    ) -> tuple[BinaryIO, int] | None:
        """Open a TS segment for zero-copy streaming without spawning a new ffmpeg."""
        now = time.monotonic()
        m_gen = _SEGMENT_GEN_RE.fullmatch(filename)
        req_gen = int(m_gen.group(1)) if m_gen else None
        candidates: list[Path] = []

        with self._lock:
            valid_slug = slug in (self._all_channels_by_slug if allow_hidden else self._rtsp)
            if not valid_slug:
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
            if (now - session.last_access) >= eff_cfg.idle_timeout:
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
                    self._fail_until[slug] = now + max(eff_cfg.dead_source_cooldown, 10.0)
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
        eff = self.effective_config()
        client_window = min(max(eff.idle_timeout, 15.0), 30.0)
        dead_to_terminate: list[_StreamSession] = []
        idle_to_terminate: list[_StreamSession] = []
        expired_dirs: list[Path] = []
        with self._lock:
            dead_to_terminate.extend(self._reap_dead_locked())
            for slug in list(self._procs):
                session = self._procs[slug]
                if now - session.last_access > eff.idle_timeout:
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
            self._terminate_session(session, reason="dead", retain_segments_s=eff.segment_retention_s)
        for session in idle_to_terminate:
            self._terminate_session(session, reason="idle timeout")
        for old_dir in expired_dirs:
            shutil.rmtree(old_dir, ignore_errors=True)

    def run_scheduled_tasks(self) -> None:
        """Check for due remote source refreshes and scheduled auto-probe runs."""
        if self._stopping:
            return
        now_mono = time.monotonic()
        if (now_mono - self._last_scheduler_tick) < _SCHEDULER_TICK_S:
            return
        self._last_scheduler_tick = now_mono
        now_wall = time.time()

        # 1. Remote source scheduled refresh
        for src in self.store.list_sources():
            if not src["enabled"] or src["source_type"] != "remote":
                continue
            interval_h = int(src.get("refresh_interval_hours") or 0)
            if interval_h <= 0:
                continue
            last_upd = float(src.get("last_updated_at") or 0.0)
            if (now_wall - last_upd) < (interval_h * 3600.0):
                continue
            sid = src["id"]
            if sid in self._refresh_inflight:
                continue
            threading.Thread(
                target=self.fetch_remote_source,
                args=(sid,),
                daemon=True,
                name=f"src-refresh-{sid}",
            ).start()

        # 2. Scheduled auto-probe
        eff = self.effective_config()
        if eff.auto_probe_enabled:
            interval_s = max(3600.0, float(eff.auto_probe_interval_hours) * 3600.0)
            if (now_wall - self._last_auto_probe_wall) >= interval_s and not self.probe_status()["running"]:
                self._last_auto_probe_wall = now_wall
                try:
                    self.store.set_settings({"last_auto_probe_wall": now_wall})
                except Exception:
                    pass
                log.info("Scheduled auto-probe triggered (interval=%dh)", eff.auto_probe_interval_hours)
                self.start_probe_job(include_hidden=True)

    def start_probe_job(
        self,
        slugs: list[str] | None = None,
        *,
        include_hidden: bool = False,
    ) -> dict[str, Any]:
        """Start a low-concurrency background ffprobe health check over selected or all channels."""
        eff = self.effective_config()
        with self._lock:
            if slugs:
                targets = [
                    (
                        s,
                        self._all_channels_by_slug[s]["name"],
                        self._all_channels_by_slug[s]["url"],
                        self._all_channels_by_slug[s].get("user_agent") or "",
                        self._all_channels_by_slug[s].get("referer") or "",
                    )
                    for s in slugs
                    if s in self._all_channels_by_slug
                ]
            else:
                pool = self._all_channels if include_hidden else self._channels
                targets = [
                    (ch["slug"], ch["name"], ch["url"], ch.get("user_agent") or "", ch.get("referer") or "")
                    for ch in pool
                ]

        if not targets:
            return {**self.probe_status(), "started": False}

        concurrency = eff.probe_concurrency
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
                log.info("Starting channel probe job for %d channel(s) (concurrency=%d)", len(targets), concurrency)
                try:
                    def _probe_one(item: tuple[str, str, str, str, str]) -> None:
                        _slug, _name, url, ua, ref = item
                        if self._probe_cancel_event.is_set() or self._stop_event.is_set():
                            return
                        res = self._get_or_probe(url, force=True, user_agent=ua, referer=ref)
                        with self._probe_job_lock:
                            self._probe_job["completed"] += 1
                            if res.ok:
                                self._probe_job["ok"] += 1
                            else:
                                self._probe_job["failed"] += 1

                    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="ch-probe") as pool:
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
                    if self.effective_config().sort_lines_by_health:
                        try:
                            self.rebuild_catalog()
                        except Exception:
                            log.exception("Failed to rebuild catalog after probe job")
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
        eff_cfg = self.effective_config()
        epg_lookup = self.epg.lookup_channel if eff_cfg.epg_proxy else None
        client_window = min(max(eff_cfg.idle_timeout, 15.0), 30.0)
        with self._lock:
            dead.extend(self._reap_dead_locked())
            active = len(self._procs)
            total_channels = len(self._channels)
            all_channels_count = len(self._all_channels)
            sessions_snapshot = list(self._procs.items())
            channels_by_slug = dict(self._all_channels_by_slug)
            optimize_tvg_name = self._epg_optimize_tvg_name
            active_profile = self._playback_profile

        for session in dead:
            self._sync_next_media_seq_from_disk(session)
            self._terminate_session(session, reason="dead", retain_segments_s=eff_cfg.segment_retention_s)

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
                group = ch.get("group") or ""
                if not group:
                    meta = resolve_channel_metadata(
                        ch,
                        auto_group=eff_cfg.auto_group,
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
        sources = self.store.list_sources()
        enabled_sources = sum(1 for src in sources if src["enabled"])
        return {
            "status": "ok",
            "active_streams": active,
            "max_concurrent": eff_cfg.max_concurrent,
            "channels": total_channels,
            "total_channels_all": all_channels_count,
            "hidden_channels": max(0, all_channels_count - total_channels),
            "sources_total": len(sources),
            "sources_enabled": enabled_sources,
            "needs_setup": self.needs_setup_wizard(),
            "stream_token_enabled": bool(eff_cfg.stream_token),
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
                    self.run_scheduled_tasks()
                except Exception:
                    log.exception("Unexpected error in idle cleanup / scheduler loop")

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
        self.store.close()
