from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import math
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger("iptv")

DEFAULT_EPG_URL = "http://epg.51zmt.top:8000/e.xml"
DEFAULT_LOGO_URL_TEMPLATE = "https://gcore.jsdelivr.net/gh/fanmingming/live@main/tv/{name}.png"
DEFAULT_M3U_CANDIDATES = ("/config/iptv_channels.m3u", "iptv_channels.m3u")
SUPPORTED_SCHEMES = ("rtsp://", "rtsps://", "http://", "https://", "rtp://", "udp://")
VALID_HWACCEL_MODES = ("auto", "vaapi", "none")
VALID_HWDECODE_MODES = ("auto", "vaapi", "none")
VALID_CODEC_MODES = ("transcode", "copy", "auto")
VALID_PLAYBACK_PROFILES = ("env", "balanced", "stable_wan", "fast_lan", "custom")
VALID_PROXY_MODES = ("ffmpeg", "http_proxy", "direct")
VALID_SOURCE_TYPES = ("local", "upload", "remote", "manual")
VALID_PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium")

PLAYBACK_PROFILES: dict[str, dict[str, Any]] = {
    "balanced": {
        "id": "balanced",
        "label": "均衡防抖",
        "desc": "1080p · 首片 1s / 常规 3s / 起播 2 片 · 均值 3600k / 峰值 6000k · 假死 12s",
        "ffmpeg_max_height": 1080,
        "ffmpeg_crf": 20,
        "ffmpeg_maxrate": "6000k",
        "ffmpeg_vaapi_bitrate": "3600k",
        "ffmpeg_bufsize": "12000k",
        "hls_time": 3,
        "hls_init_time": 1,
        "hls_ready_segments": 2,
        "stall_timeout": 12.0,
    },
    "stable_wan": {
        "id": "stable_wan",
        "label": "弱网省流",
        "desc": "720p · 首片 1s / 常规 4s / 起播 3 片 · 均值 2000k / 峰值 3000k · 假死 16s",
        "ffmpeg_max_height": 720,
        "ffmpeg_crf": 23,
        "ffmpeg_maxrate": "3000k",
        "ffmpeg_vaapi_bitrate": "2000k",
        "ffmpeg_bufsize": "6000k",
        "hls_time": 4,
        "hls_init_time": 1,
        "hls_ready_segments": 3,
        "stall_timeout": 16.0,
    },
    "fast_lan": {
        "id": "fast_lan",
        "label": "内网极速",
        "desc": "1080p · 首片 1s / 常规 2s / 起播 2 片 · 均值 5000k / 峰值 8000k · 假死 10s",
        "ffmpeg_max_height": 1080,
        "ffmpeg_crf": 19,
        "ffmpeg_maxrate": "8000k",
        "ffmpeg_vaapi_bitrate": "5000k",
        "ffmpeg_bufsize": "16000k",
        "hls_time": 2,
        "hls_init_time": 1,
        "hls_ready_segments": 2,
        "stall_timeout": 10.0,
    },
}

_PLAYBACK_OVERRIDE_ENV_VARS = (
    "FFMPEG_MAX_HEIGHT",
    "FFMPEG_CRF",
    "FFMPEG_MAXRATE",
    "FFMPEG_VAAPI_BITRATE",
    "FFMPEG_BUFSIZE",
    "FFMPEG_SCALE",
    "HLS_TIME",
    "HLS_INIT_TIME",
    "HLS_READY_SEGMENTS",
    "STALL_TIMEOUT",
)

PLAYBACK_TUNING_KEYS = frozenset({
    "ffmpeg_max_height",
    "ffmpeg_crf",
    "ffmpeg_maxrate",
    "ffmpeg_vaapi_bitrate",
    "ffmpeg_bufsize",
    "ffmpeg_scale",
    "hls_time",
    "hls_init_time",
    "hls_ready_segments",
    "stall_timeout",
})

LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

_SAFE_SCALE_RE = re.compile(r"^[0-9:-]+$")
_SAFE_BITRATE_RE = re.compile(r"^\d+(?:\.\d+)?[kKmM]?$")


def env_int(name: str, default: int, *, min_value: int | None = None, max_value: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        log.warning("Invalid integer for %s=%r; using default %d", name, raw, default)
        return default
    if min_value is not None and val < min_value:
        log.warning("%s=%d below minimum %d; clamping to %d", name, val, min_value, min_value)
        return min_value
    if max_value is not None and val > max_value:
        log.warning("%s=%d above maximum %d; clamping to %d", name, val, max_value, max_value)
        return max_value
    return val


def env_float(name: str, default: float, *, min_value: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        log.warning("Invalid float for %s=%r; using default %s", name, raw, default)
        return default
    if not math.isfinite(val):
        log.warning("Non-finite float for %s=%r; using default %s", name, raw, default)
        return default
    if min_value is not None and val < min_value:
        log.warning("%s=%s below minimum %s; clamping to %s", name, val, min_value, min_value)
        return min_value
    return val


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    log.warning("Invalid boolean for %s=%r; using default %s", name, raw, default)
    return default


def env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip()


def env_choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    val = env_str(name, default).lower()
    if val in choices:
        return val
    log.warning("Invalid choice for %s=%r (expected %s); using default %r", name, val, "/".join(choices), default)
    return default


def parse_bool_value(raw: Any, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in {"1", "true", "yes", "on"}:
            return True
        if norm in {"0", "false", "no", "off"}:
            return False
    return default


def sanitize_public_base_url(raw: str) -> str:
    val = (raw or "").strip().rstrip("/")
    if not val:
        return ""
    parsed = urlsplit(val)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return val


def sanitize_bitrate(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if not _SAFE_BITRATE_RE.fullmatch(val):
        raise ValueError(f"Invalid bitrate specification: {raw!r}")
    return val


def sanitize_scale(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if not _SAFE_SCALE_RE.fullmatch(val):
        raise ValueError(f"Invalid scale specification: {raw!r} (expected e.g. '1280:-2')")
    return val


@dataclass(frozen=True)
class Config:
    m3u_path: str | None = None
    settings_path: str | None = None
    db_path: str | None = None
    admin_password: str = ""
    admin_session_ttl: float = 604800.0
    admin_max_attempts: int = 3
    admin_lockout_seconds: float = 600.0
    stream_token: str = ""
    playback_profile: str = "env"
    has_custom_playback_env: bool = False
    hls_dir: Path = Path("/tmp/hls")
    host: str = "0.0.0.0"
    port: int = 18888
    idle_timeout: float = 30.0
    max_concurrent: int = 3
    waitress_threads: int = 32
    wait_playlist_timeout: float = 12.0
    dead_source_cooldown: float = 5.0
    stall_timeout: float = 12.0
    segment_retention_s: float = 20.0
    http_proxy_timeout: float = 10.0
    epg_url: str | None = None
    epg_proxy: bool = True
    epg_optimize_tvg_name: bool = True
    epg_cache_ttl: float = 21600.0
    auto_group: bool = True
    auto_logo: bool = True
    logo_url_template: str = DEFAULT_LOGO_URL_TEMPLATE
    public_base_url: str = ""
    ffmpeg_preset: str = "superfast"
    ffmpeg_crf: int = 20
    ffmpeg_maxrate: str = "6000k"
    ffmpeg_vaapi_bitrate: str = ""
    ffmpeg_bufsize: str = "12000k"
    ffmpeg_threads: int = 2
    ffmpeg_audio_bitrate: str = "128k"
    ffmpeg_deinterlace: bool = True
    ffmpeg_low_latency: bool = True
    ffmpeg_copy_video: bool = False
    ffmpeg_video_mode: str = "transcode"
    ffmpeg_audio_mode: str = "transcode"
    ffmpeg_hwaccel: str = "auto"
    ffmpeg_hwdecode: str = "auto"
    ffmpeg_vaapi_device: str = "/dev/dri/renderD128"
    ffmpeg_scale: str = ""
    ffmpeg_max_height: int = 1080
    ffmpeg_timeout: float = 5.0
    ffmpeg_analyzeduration: str = "500000"
    ffmpeg_probesize: str = "500000"
    ffmpeg_gop: int = 50
    hls_time: int = 3
    hls_init_time: int = 1
    hls_list_size: int = 10
    hls_ready_segments: int = 2
    probe_concurrency: int = 2
    auto_probe_enabled: bool = False
    auto_probe_interval_hours: int = 24
    auto_hide_fail_threshold: int = 3
    auto_restore_on_probe_ok: bool = True
    sort_lines_by_health: bool = True
    log_buffer_size: int = 300
    log_level: str = "INFO"

    def with_playback_profile(self, profile: str) -> Config:
        """Return a Config with the named playback preset applied, or self for 'env'/'custom'."""
        preset = PLAYBACK_PROFILES.get(profile)
        if preset is None:
            return self
        hls_time = int(preset["hls_time"])
        hls_init_time = min(int(preset["hls_init_time"]), hls_time)
        hls_ready = min(int(preset["hls_ready_segments"]), min(5, self.hls_list_size))
        return replace(
            self,
            playback_profile=profile,
            ffmpeg_scale="",
            ffmpeg_max_height=int(preset["ffmpeg_max_height"]),
            ffmpeg_crf=int(preset["ffmpeg_crf"]),
            ffmpeg_maxrate=str(preset["ffmpeg_maxrate"]),
            ffmpeg_vaapi_bitrate=str(preset["ffmpeg_vaapi_bitrate"]),
            ffmpeg_bufsize=str(preset["ffmpeg_bufsize"]),
            hls_time=hls_time,
            hls_init_time=hls_init_time,
            hls_ready_segments=hls_ready,
            stall_timeout=float(preset["stall_timeout"]),
        )

    def with_overrides(self, overrides: dict[str, Any]) -> Config:
        """Return a Config with validated Web-persisted runtime overrides applied."""
        if not overrides:
            return self
        updates: dict[str, Any] = {}
        for key, val in overrides.items():
            if not hasattr(self, key):
                continue
            updates[key] = val
        if not updates:
            return self
        # Keep ffmpeg_copy_video consistent when video_mode is overridden
        if "ffmpeg_video_mode" in updates:
            updates["ffmpeg_copy_video"] = updates["ffmpeg_video_mode"] == "copy"
        cfg = replace(self, **updates)
        # Ensure hls_init_time <= hls_time and hls_ready_segments <= min(5, hls_list_size)
        hls_time = max(1, int(cfg.hls_time))
        hls_init_time = max(1, min(int(cfg.hls_init_time), hls_time))
        hls_list_size = max(3, int(cfg.hls_list_size))
        hls_ready = max(1, min(int(cfg.hls_ready_segments), min(5, hls_list_size)))
        if (
            hls_time != cfg.hls_time
            or hls_init_time != cfg.hls_init_time
            or hls_list_size != cfg.hls_list_size
            or hls_ready != cfg.hls_ready_segments
        ):
            cfg = replace(
                cfg,
                hls_time=hls_time,
                hls_init_time=hls_init_time,
                hls_list_size=hls_list_size,
                hls_ready_segments=hls_ready,
            )
        return cfg

    @classmethod
    def from_env(cls) -> Config:
        raw_m3u = os.getenv("M3U_PATH")
        m3u_path = raw_m3u.strip() if raw_m3u and raw_m3u.strip() else None

        raw_settings = os.getenv("SETTINGS_PATH")
        settings_path = raw_settings.strip() if raw_settings and raw_settings.strip() else None

        raw_db = os.getenv("DB_PATH")
        db_path = raw_db.strip() if raw_db and raw_db.strip() else None

        # Keep exact admin password characters (do not strip intentional leading/trailing spaces unless all whitespace)
        raw_admin_pw = os.getenv("ADMIN_PASSWORD") or ""
        admin_password = raw_admin_pw if raw_admin_pw.strip() else ""
        admin_session_ttl = env_float("ADMIN_SESSION_TTL", 604800.0, min_value=300.0)
        admin_max_attempts = env_int("ADMIN_MAX_ATTEMPTS", 3, min_value=1, max_value=20)
        admin_lockout_seconds = env_float("ADMIN_LOCKOUT_SECONDS", 600.0, min_value=10.0)
        stream_token = env_str("STREAM_TOKEN", "")

        raw_profile = os.getenv("PLAYBACK_PROFILE")
        has_custom_playback_env = any(os.getenv(k) is not None for k in _PLAYBACK_OVERRIDE_ENV_VARS)
        if raw_profile is not None and raw_profile.strip():
            playback_profile = env_choice("PLAYBACK_PROFILE", "balanced", VALID_PLAYBACK_PROFILES)
        else:
            playback_profile = "env" if has_custom_playback_env else "balanced"

        base_preset = PLAYBACK_PROFILES.get(playback_profile, PLAYBACK_PROFILES["balanced"])

        raw_epg = os.getenv("EPG_URL")
        epg_url = raw_epg.strip() if raw_epg is not None else None

        hls_dir = Path(env_str("HLS_DIR", "/tmp/hls") or "/tmp/hls")
        raw_public = env_str("PUBLIC_BASE_URL", "")
        public_base = sanitize_public_base_url(raw_public)
        if raw_public and not public_base:
            log.warning(
                "Invalid PUBLIC_BASE_URL=%r (expected http(s)://host[:port]); ignoring",
                raw_public.rstrip("/"),
            )
        preset = env_str("FFMPEG_PRESET", "superfast") or "superfast"
        audio_bitrate = env_str("FFMPEG_AUDIO_BITRATE", "128k") or "128k"
        analyzeduration = env_str("FFMPEG_ANALYZEDURATION", "500000") or "500000"
        probesize = env_str("FFMPEG_PROBESIZE", "500000") or "500000"

        copy_video = env_bool("FFMPEG_COPY_VIDEO", False)
        video_mode = env_choice(
            "FFMPEG_VIDEO_MODE",
            "copy" if copy_video else "transcode",
            VALID_CODEC_MODES,
        )
        audio_mode = env_choice("FFMPEG_AUDIO_MODE", "transcode", VALID_CODEC_MODES)
        hwaccel = env_choice("FFMPEG_HWACCEL", "auto", VALID_HWACCEL_MODES)
        hwdecode = env_choice("FFMPEG_HWDECODE", "auto", VALID_HWDECODE_MODES)
        vaapi_device = env_str("FFMPEG_VAAPI_DEVICE", "/dev/dri/renderD128") or "/dev/dri/renderD128"

        scale = env_str("FFMPEG_SCALE", "")
        if scale and not _SAFE_SCALE_RE.fullmatch(scale):
            log.warning("Invalid FFMPEG_SCALE=%r (expected e.g. '1280:-2'); ignoring", scale)
            scale = ""

        max_height = env_int("FFMPEG_MAX_HEIGHT", int(base_preset["ffmpeg_max_height"]), min_value=0, max_value=4320)
        if 0 < max_height < 240:
            log.warning("FFMPEG_MAX_HEIGHT=%d below minimum 240; clamping to 240", max_height)
            max_height = 240

        hls_time = env_int("HLS_TIME", int(base_preset["hls_time"]), min_value=1)
        hls_init_time = env_int("HLS_INIT_TIME", int(base_preset["hls_init_time"]), min_value=1, max_value=hls_time)
        hls_list_size = env_int("HLS_LIST_SIZE", 10, min_value=3)
        hls_ready_segments = env_int(
            "HLS_READY_SEGMENTS",
            int(base_preset["hls_ready_segments"]),
            min_value=1,
            max_value=min(5, hls_list_size),
        )

        stall_timeout = env_float("STALL_TIMEOUT", float(base_preset["stall_timeout"]), min_value=0.0)
        if 0.0 < stall_timeout < 4.0:
            log.warning("STALL_TIMEOUT=%s below minimum 4.0s; clamping to 4.0s", stall_timeout)
            stall_timeout = 4.0

        segment_retention_s = env_float("SEGMENT_RETENTION_SECONDS", 20.0, min_value=0.0)
        if segment_retention_s > 120.0:
            log.warning("SEGMENT_RETENTION_SECONDS=%s above maximum 120.0s; clamping to 120.0s", segment_retention_s)
            segment_retention_s = 120.0

        default_vaapi_br = "" if os.getenv("FFMPEG_MAXRATE") is not None else str(base_preset["ffmpeg_vaapi_bitrate"])
        vaapi_bitrate = env_str("FFMPEG_VAAPI_BITRATE", default_vaapi_br)

        logo_template = env_str("LOGO_URL_TEMPLATE", DEFAULT_LOGO_URL_TEMPLATE)
        if logo_template and "{name}" not in logo_template:
            log.warning("LOGO_URL_TEMPLATE=%r missing '{name}' placeholder; ignoring", logo_template)
            logo_template = ""

        return cls(
            m3u_path=m3u_path,
            settings_path=settings_path,
            db_path=db_path,
            admin_password=admin_password,
            admin_session_ttl=admin_session_ttl,
            admin_max_attempts=admin_max_attempts,
            admin_lockout_seconds=admin_lockout_seconds,
            stream_token=stream_token,
            playback_profile=playback_profile,
            has_custom_playback_env=has_custom_playback_env,
            hls_dir=hls_dir,
            host=env_str("HOST", "0.0.0.0") or "0.0.0.0",
            port=env_int("PORT", 18888, min_value=1, max_value=65535),
            idle_timeout=env_float("IDLE_TIMEOUT", 30.0, min_value=5.0),
            max_concurrent=env_int("MAX_CONCURRENT", 3, min_value=1),
            waitress_threads=env_int("WAITRESS_THREADS", 32, min_value=4),
            wait_playlist_timeout=env_float("WAIT_PLAYLIST_TIMEOUT", 12.0, min_value=1.0),
            dead_source_cooldown=env_float("DEAD_SOURCE_COOLDOWN", 5.0, min_value=0.0),
            stall_timeout=stall_timeout,
            segment_retention_s=segment_retention_s,
            http_proxy_timeout=env_float("HTTP_PROXY_TIMEOUT", 10.0, min_value=2.0),
            epg_url=epg_url,
            epg_proxy=env_bool("EPG_PROXY", True),
            epg_optimize_tvg_name=env_bool("EPG_OPTIMIZE_TVG_NAME", True),
            epg_cache_ttl=env_float("EPG_CACHE_TTL", 21600.0, min_value=300.0),
            auto_group=env_bool("AUTO_GROUP", True),
            auto_logo=env_bool("AUTO_LOGO", True),
            logo_url_template=logo_template,
            public_base_url=public_base,
            ffmpeg_preset=preset,
            ffmpeg_crf=env_int("FFMPEG_CRF", int(base_preset["ffmpeg_crf"]), min_value=0, max_value=51),
            ffmpeg_maxrate=env_str("FFMPEG_MAXRATE", str(base_preset["ffmpeg_maxrate"])),
            ffmpeg_vaapi_bitrate=vaapi_bitrate,
            ffmpeg_bufsize=env_str("FFMPEG_BUFSIZE", str(base_preset["ffmpeg_bufsize"])),
            ffmpeg_threads=env_int("FFMPEG_THREADS", 2, min_value=0),
            ffmpeg_audio_bitrate=audio_bitrate,
            ffmpeg_deinterlace=env_bool("FFMPEG_DEINTERLACE", True),
            ffmpeg_low_latency=env_bool("FFMPEG_LOW_LATENCY", True),
            ffmpeg_copy_video=copy_video or (video_mode == "copy"),
            ffmpeg_video_mode=video_mode,
            ffmpeg_audio_mode=audio_mode,
            ffmpeg_hwaccel=hwaccel,
            ffmpeg_hwdecode=hwdecode,
            ffmpeg_vaapi_device=vaapi_device,
            ffmpeg_scale=scale,
            ffmpeg_max_height=max_height,
            ffmpeg_timeout=env_float("FFMPEG_TIMEOUT", 5.0, min_value=1.0),
            ffmpeg_analyzeduration=analyzeduration,
            ffmpeg_probesize=probesize,
            ffmpeg_gop=env_int("FFMPEG_GOP", 50, min_value=0),
            hls_time=hls_time,
            hls_init_time=hls_init_time,
            hls_list_size=hls_list_size,
            hls_ready_segments=hls_ready_segments,
            probe_concurrency=env_int("PROBE_CONCURRENCY", 2, min_value=1, max_value=8),
            auto_probe_enabled=env_bool("AUTO_PROBE_ENABLED", False),
            auto_probe_interval_hours=env_int("AUTO_PROBE_INTERVAL_HOURS", 24, min_value=1, max_value=168),
            auto_hide_fail_threshold=env_int("AUTO_HIDE_FAIL_THRESHOLD", 3, min_value=0, max_value=20),
            auto_restore_on_probe_ok=env_bool("AUTO_RESTORE_ON_PROBE_OK", True),
            sort_lines_by_health=env_bool("SORT_LINES_BY_HEALTH", True),
            log_buffer_size=env_int("LOG_BUFFER_SIZE", 300, min_value=50, max_value=5000),
            log_level=(env_str("LOG_LEVEL", "INFO") or "INFO").upper(),
        )
