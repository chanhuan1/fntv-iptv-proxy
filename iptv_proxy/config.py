from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

log = logging.getLogger("iptv")

DEFAULT_EPG_URL = "http://epg.51zmt.top:8000/e.xml"
DEFAULT_LOGO_URL_TEMPLATE = "https://gcore.jsdelivr.net/gh/fanmingming/live@main/tv/{name}.png"
DEFAULT_M3U_CANDIDATES = ("/config/iptv_channels.m3u", "iptv_channels.m3u")
SUPPORTED_SCHEMES = ("rtsp://", "rtsps://", "http://", "https://", "rtp://", "udp://")
VALID_HWACCEL_MODES = ("auto", "vaapi", "none")
VALID_HWDECODE_MODES = ("auto", "vaapi", "none")
VALID_CODEC_MODES = ("transcode", "copy", "auto")

LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

_SAFE_SCALE_RE = re.compile(r"^[0-9:-]+$")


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


@dataclass(frozen=True)
class Config:
    m3u_path: str | None = None
    hls_dir: Path = Path("/tmp/hls")
    host: str = "0.0.0.0"
    port: int = 18888
    idle_timeout: float = 30.0
    max_concurrent: int = 3
    waitress_threads: int = 32
    wait_playlist_timeout: float = 12.0
    dead_source_cooldown: float = 5.0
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
    hls_time: int = 2
    hls_init_time: int = 1
    hls_list_size: int = 10
    hls_ready_segments: int = 2
    probe_concurrency: int = 2
    log_buffer_size: int = 300
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> Config:
        raw_m3u = os.getenv("M3U_PATH")
        m3u_path = raw_m3u.strip() if raw_m3u and raw_m3u.strip() else None

        raw_epg = os.getenv("EPG_URL")
        epg_url = raw_epg.strip() if raw_epg is not None else None

        hls_dir = Path(env_str("HLS_DIR", "/tmp/hls") or "/tmp/hls")
        public_base = env_str("PUBLIC_BASE_URL", "").rstrip("/")
        if public_base:
            parsed_pub = urlsplit(public_base)
            if parsed_pub.scheme.lower() not in {"http", "https"} or not parsed_pub.netloc:
                log.warning(
                    "Invalid PUBLIC_BASE_URL=%r (expected http(s)://host[:port]); ignoring",
                    public_base,
                )
                public_base = ""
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

        max_height = env_int("FFMPEG_MAX_HEIGHT", 1080, min_value=0, max_value=4320)
        if 0 < max_height < 240:
            log.warning("FFMPEG_MAX_HEIGHT=%d below minimum 240; clamping to 240", max_height)
            max_height = 240

        hls_time = env_int("HLS_TIME", 2, min_value=1)
        hls_init_time = env_int("HLS_INIT_TIME", 1, min_value=1, max_value=hls_time)
        hls_list_size = env_int("HLS_LIST_SIZE", 10, min_value=3)
        hls_ready_segments = env_int("HLS_READY_SEGMENTS", 2, min_value=1, max_value=min(5, hls_list_size))

        logo_template = env_str("LOGO_URL_TEMPLATE", DEFAULT_LOGO_URL_TEMPLATE)
        if logo_template and "{name}" not in logo_template:
            log.warning("LOGO_URL_TEMPLATE=%r missing '{name}' placeholder; ignoring", logo_template)
            logo_template = ""

        return cls(
            m3u_path=m3u_path,
            hls_dir=hls_dir,
            host=env_str("HOST", "0.0.0.0") or "0.0.0.0",
            port=env_int("PORT", 18888, min_value=1, max_value=65535),
            idle_timeout=env_float("IDLE_TIMEOUT", 30.0, min_value=5.0),
            max_concurrent=env_int("MAX_CONCURRENT", 3, min_value=1),
            waitress_threads=env_int("WAITRESS_THREADS", 32, min_value=4),
            wait_playlist_timeout=env_float("WAIT_PLAYLIST_TIMEOUT", 12.0, min_value=1.0),
            dead_source_cooldown=env_float("DEAD_SOURCE_COOLDOWN", 5.0, min_value=0.0),
            epg_url=epg_url,
            epg_proxy=env_bool("EPG_PROXY", True),
            epg_optimize_tvg_name=env_bool("EPG_OPTIMIZE_TVG_NAME", True),
            epg_cache_ttl=env_float("EPG_CACHE_TTL", 21600.0, min_value=300.0),
            auto_group=env_bool("AUTO_GROUP", True),
            auto_logo=env_bool("AUTO_LOGO", True),
            logo_url_template=logo_template,
            public_base_url=public_base,
            ffmpeg_preset=preset,
            ffmpeg_crf=env_int("FFMPEG_CRF", 20, min_value=0, max_value=51),
            ffmpeg_maxrate=env_str("FFMPEG_MAXRATE", "6000k"),
            ffmpeg_bufsize=env_str("FFMPEG_BUFSIZE", "12000k"),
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
            log_buffer_size=env_int("LOG_BUFFER_SIZE", 300, min_value=50, max_value=5000),
            log_level=(env_str("LOG_LEVEL", "INFO") or "INFO").upper(),
        )
