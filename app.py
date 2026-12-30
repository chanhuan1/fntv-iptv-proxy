from __future__ import annotations

import atexit
from collections import deque
from dataclasses import dataclass, field
import hashlib
import html
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from typing import Any, BinaryIO
from urllib.parse import urlsplit

from flask import Flask, Response, abort, jsonify, request
from waitress import create_server

log = logging.getLogger("iptv")

DEFAULT_EPG_URL = "http://epg.51zmt.top:8000/e.xml"
DEFAULT_M3U_CANDIDATES = ("/config/iptv_channels.m3u", "iptv_channels.m3u")
SUPPORTED_SCHEMES = ("rtsp://", "rtsps://", "http://", "https://", "rtp://", "udp://")
VALID_HWACCEL_MODES = ("auto", "vaapi", "none")
VALID_CODEC_MODES = ("transcode", "copy", "auto")

_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SEGMENT_RE = re.compile(r"^seg_(?:\d+_)?\d+\.ts$")
_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*"([^"]*)"')
_EXTM3U_EPG_RE = re.compile(r'(?:x-tvg-url|url-tvg)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', re.IGNORECASE)
_SAFE_SCALE_RE = re.compile(r"^[0-9:-]+$")

_PROBE_CACHE_TTL = 3600.0
_RELOAD_STAT_INTERVAL = 0.5


def _env_int(name: str, default: int, *, min_value: int | None = None, max_value: int | None = None) -> int:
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


def _env_float(name: str, default: float, *, min_value: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        log.warning("Invalid float for %s=%r; using default %s", name, raw, default)
        return default
    if min_value is not None and val < min_value:
        log.warning("%s=%s below minimum %s; clamping to %s", name, val, min_value, min_value)
        return min_value
    return val


def _env_bool(name: str, default: bool) -> bool:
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


def _env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip()


def _env_choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    val = _env_str(name, default).lower()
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
    ffmpeg_vaapi_device: str = "/dev/dri/renderD128"
    ffmpeg_scale: str = ""
    ffmpeg_timeout: float = 5.0
    ffmpeg_analyzeduration: str = "1000000"
    ffmpeg_probesize: str = "1000000"
    ffmpeg_gop: int = 50
    hls_time: int = 2
    hls_init_time: int = 1
    hls_list_size: int = 10
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> Config:
        raw_m3u = os.getenv("M3U_PATH")
        m3u_path = raw_m3u.strip() if raw_m3u and raw_m3u.strip() else None

        raw_epg = os.getenv("EPG_URL")
        epg_url = raw_epg.strip() if raw_epg is not None else None

        hls_dir = Path(_env_str("HLS_DIR", "/tmp/hls") or "/tmp/hls")
        public_base = _env_str("PUBLIC_BASE_URL", "").rstrip("/")
        preset = _env_str("FFMPEG_PRESET", "superfast") or "superfast"
        audio_bitrate = _env_str("FFMPEG_AUDIO_BITRATE", "128k") or "128k"
        analyzeduration = _env_str("FFMPEG_ANALYZEDURATION", "1000000") or "1000000"
        probesize = _env_str("FFMPEG_PROBESIZE", "1000000") or "1000000"

        copy_video = _env_bool("FFMPEG_COPY_VIDEO", False)
        video_mode = _env_choice(
            "FFMPEG_VIDEO_MODE",
            "copy" if copy_video else "transcode",
            VALID_CODEC_MODES,
        )
        audio_mode = _env_choice("FFMPEG_AUDIO_MODE", "transcode", VALID_CODEC_MODES)
        hwaccel = _env_choice("FFMPEG_HWACCEL", "auto", VALID_HWACCEL_MODES)
        vaapi_device = _env_str("FFMPEG_VAAPI_DEVICE", "/dev/dri/renderD128") or "/dev/dri/renderD128"

        scale = _env_str("FFMPEG_SCALE", "")
        if scale and not _SAFE_SCALE_RE.fullmatch(scale):
            log.warning("Invalid FFMPEG_SCALE=%r (expected e.g. '1280:-2'); ignoring", scale)
            scale = ""

        hls_time = _env_int("HLS_TIME", 2, min_value=1)
        hls_init_time = _env_int("HLS_INIT_TIME", 1, min_value=1, max_value=hls_time)

        return cls(
            m3u_path=m3u_path,
            hls_dir=hls_dir,
            host=_env_str("HOST", "0.0.0.0") or "0.0.0.0",
            port=_env_int("PORT", 18888, min_value=1, max_value=65535),
            idle_timeout=_env_float("IDLE_TIMEOUT", 30.0, min_value=5.0),
            max_concurrent=_env_int("MAX_CONCURRENT", 3, min_value=1),
            waitress_threads=_env_int("WAITRESS_THREADS", 32, min_value=4),
            wait_playlist_timeout=_env_float("WAIT_PLAYLIST_TIMEOUT", 12.0, min_value=1.0),
            dead_source_cooldown=_env_float("DEAD_SOURCE_COOLDOWN", 5.0, min_value=0.0),
            epg_url=epg_url,
            public_base_url=public_base,
            ffmpeg_preset=preset,
            ffmpeg_crf=_env_int("FFMPEG_CRF", 20, min_value=0, max_value=51),
            ffmpeg_maxrate=_env_str("FFMPEG_MAXRATE", "6000k"),
            ffmpeg_bufsize=_env_str("FFMPEG_BUFSIZE", "12000k"),
            ffmpeg_threads=_env_int("FFMPEG_THREADS", 2, min_value=0),
            ffmpeg_audio_bitrate=audio_bitrate,
            ffmpeg_deinterlace=_env_bool("FFMPEG_DEINTERLACE", True),
            ffmpeg_low_latency=_env_bool("FFMPEG_LOW_LATENCY", True),
            ffmpeg_copy_video=copy_video or (video_mode == "copy"),
            ffmpeg_video_mode=video_mode,
            ffmpeg_audio_mode=audio_mode,
            ffmpeg_hwaccel=hwaccel,
            ffmpeg_vaapi_device=vaapi_device,
            ffmpeg_scale=scale,
            ffmpeg_timeout=_env_float("FFMPEG_TIMEOUT", 5.0, min_value=1.0),
            ffmpeg_analyzeduration=analyzeduration,
            ffmpeg_probesize=probesize,
            ffmpeg_gop=_env_int("FFMPEG_GOP", 50, min_value=0),
            hls_time=hls_time,
            hls_init_time=hls_init_time,
            hls_list_size=_env_int("HLS_LIST_SIZE", 10, min_value=3),
            log_level=(_env_str("LOG_LEVEL", "INFO") or "INFO").upper(),
        )


def _split_extinf(line: str) -> tuple[str, str]:
    """Split an #EXTINF line at the first comma outside double quotes."""
    in_quotes = False
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            return line[:idx], line[idx + 1:].strip()
    return line, ""


def _make_channel_slug(url: str, used_slugs: set[str]) -> str:
    """Create a deterministic, filesystem-safe slug based on the source URL."""
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]
    base = f"ch_{digest}"
    slug = base
    suffix = 2
    while slug in used_slugs:
        slug = f"{base}_{suffix}"
        suffix += 1
    used_slugs.add(slug)
    return slug


def parse_m3u(path: str | Path) -> tuple[list[dict[str, Any]], str | None]:
    """Parse an M3U playlist and return (channels, source_epg_url)."""
    channels: list[dict[str, Any]] = []
    source_epg_url: str | None = None
    used_slugs: set[str] = set()
    pending: dict[str, Any] | None = None

    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        lines = f.readlines()

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        upper = line.upper()
        if upper.startswith("#EXTM3U"):
            m = _EXTM3U_EPG_RE.search(line)
            if m:
                extracted = (m.group(1) or m.group(2) or "").strip()
                if extracted:
                    source_epg_url = extracted
            continue

        if upper.startswith("#EXTINF:"):
            meta_part, display = _split_extinf(line)
            extras: dict[str, str] = {}
            for m in _ATTR_RE.finditer(meta_part):
                key = m.group(1).lower()
                val = m.group(2).strip()
                if key in {"tvg-id", "tvg-name", "tvg-logo", "group-title"} and val:
                    extras[key] = val
            pending = {
                "display": display,
                "extras": extras,
            }
            continue

        if upper.startswith("#EXTGRP:"):
            grp = line.split(":", 1)[1].strip()
            if pending is not None and grp and not pending["extras"].get("group-title"):
                pending["extras"]["group-title"] = grp
            continue

        if line.startswith("#"):
            # Skip intervening directives like #EXTVLCOPT:, #KODIPROP:, or comments
            continue

        if pending is None:
            continue

        url = line
        meta = pending
        pending = None

        if not url.lower().startswith(SUPPORTED_SCHEMES):
            log.warning("Skipping unsupported stream URL: %s", url)
            continue

        slug = _make_channel_slug(url, used_slugs)
        name = meta["display"] or meta["extras"].get("tvg-name") or slug
        channels.append({
            "slug": slug,
            "name": name,
            "url": url,
            "extras": meta["extras"],
        })

    return channels, source_epg_url


def _keyframe_expr(hls_init_time: int, hls_time: int) -> str:
    """Build a PTS-offset-safe forced keyframe expression using prev_forced_t.

    Using prev_forced_t (instead of comparing t directly against n_forced*step)
    works safely on live RTSP/MPEG-TS streams whose initial PTS is non-zero,
    while forcing an early keyframe at hls_init_time for faster channel zapping.
    """
    if hls_init_time < hls_time:
        return f"expr:if(isnan(prev_forced_t),1,gte(t,prev_forced_t+if(eq(n_forced,1),{hls_init_time},{hls_time})))"
    return f"expr:if(isnan(prev_forced_t),1,gte(t,prev_forced_t+{hls_time}))"


def is_vaapi_available(cfg: Config) -> bool:
    """Return True if VAAPI is enabled and the render device is R/W accessible."""
    if cfg.ffmpeg_hwaccel == "none" or os.name != "posix":
        return False
    return os.path.exists(cfg.ffmpeg_vaapi_device) and os.access(cfg.ffmpeg_vaapi_device, os.R_OK | os.W_OK)


@dataclass(frozen=True)
class ProbeResult:
    can_copy_video: bool
    can_copy_audio: bool
    probed_at: float


def probe_stream(url: str, cfg: Config) -> ProbeResult:
    """Quickly inspect stream codecs via ffprobe to determine stream-copy eligibility."""
    now = time.monotonic()
    scheme = urlsplit(url).scheme.lower()
    timeout_us = str(int(min(cfg.ffmpeg_timeout, 3.0) * 1_000_000))

    cmd = [
        "ffprobe",
        "-v", "error",
    ]
    if scheme in {"rtsp", "rtsps"}:
        cmd.extend(["-rtsp_transport", "tcp", "-timeout", timeout_us])
    else:
        cmd.extend(["-rw_timeout", timeout_us])

    cmd.extend([
        "-analyzeduration", cfg.ffmpeg_analyzeduration,
        "-probesize", cfg.ffmpeg_probesize,
        "-show_entries", "stream=codec_type,codec_name,pix_fmt,field_order,channels",
        "-of", "json",
        url,
    ])

    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=min(cfg.ffmpeg_timeout + 1.0, 4.0),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ProbeResult(can_copy_video=False, can_copy_audio=False, probed_at=now)

    if res.returncode != 0 or not res.stdout:
        return ProbeResult(can_copy_video=False, can_copy_audio=False, probed_at=now)

    try:
        payload = json.loads(res.stdout.decode("utf-8", errors="replace"))
    except ValueError:
        return ProbeResult(can_copy_video=False, can_copy_audio=False, probed_at=now)

    streams = payload.get("streams") or []
    can_copy_video = False
    can_copy_audio = False

    for st in streams:
        ctype = (st.get("codec_type") or "").lower()
        cname = (st.get("codec_name") or "").lower()
        if ctype == "video" and not can_copy_video:
            pix_fmt = (st.get("pix_fmt") or "").lower()
            field_order = (st.get("field_order") or "").lower()
            progressive = field_order in {"", "progressive", "unknown"}
            if cname == "h264" and pix_fmt == "yuv420p" and progressive and not cfg.ffmpeg_scale:
                can_copy_video = True
        elif ctype == "audio" and not can_copy_audio:
            channels = st.get("channels")
            if cname == "aac" and channels in {1, 2}:
                can_copy_audio = True

    return ProbeResult(can_copy_video=can_copy_video, can_copy_audio=can_copy_audio, probed_at=now)


def build_ffmpeg_cmd(
    url: str,
    out_dir: Path,
    cfg: Config,
    *,
    video_backend: str = "software",
    copy_audio: bool = False,
    session_gen: int = 0,
) -> list[str]:
    """Build protocol-aware, low-latency FFmpeg command for HLS transcoding.

    video_backend: 'copy' | 'vaapi' | 'software'
    """
    scheme = urlsplit(url).scheme.lower()
    timeout_us = str(int(cfg.ffmpeg_timeout * 1_000_000))

    # Backward compatibility: cfg.ffmpeg_copy_video forces copy backend
    if cfg.ffmpeg_copy_video and video_backend == "software":
        video_backend = "copy"

    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel", "error",
        "-fflags", "+nobuffer",
    ]

    if video_backend == "vaapi":
        cmd.extend(["-vaapi_device", cfg.ffmpeg_vaapi_device])

    if scheme in {"rtsp", "rtsps"}:
        cmd.extend(["-rtsp_transport", "tcp", "-timeout", timeout_us])
    else:
        cmd.extend(["-rw_timeout", timeout_us])

    cmd.extend([
        "-analyzeduration", cfg.ffmpeg_analyzeduration,
        "-probesize", cfg.ffmpeg_probesize,
        "-i", url,
        "-map", "0:v:0?",
        "-map", "0:a:0?",
        "-sn",
        "-dn",
    ])

    kf_expr = _keyframe_expr(cfg.hls_init_time, cfg.hls_time)

    if video_backend == "copy":
        cmd.extend(["-c:v", "copy"])
    elif video_backend == "vaapi":
        vf_parts: list[str] = []
        if cfg.ffmpeg_deinterlace:
            vf_parts.append("bwdif=mode=send_frame:parity=auto:deint=interlaced")
        if cfg.ffmpeg_scale:
            vf_parts.append(f"scale={cfg.ffmpeg_scale}")
        vf_parts.extend(["format=nv12", "hwupload"])

        cmd.extend([
            "-vf", ",".join(vf_parts),
            "-c:v", "h264_vaapi",
            "-bf", "0",
        ])
        if cfg.ffmpeg_maxrate:
            cmd.extend(["-rc_mode", "VBR", "-b:v", cfg.ffmpeg_maxrate, "-maxrate", cfg.ffmpeg_maxrate])
            if cfg.ffmpeg_bufsize:
                cmd.extend(["-bufsize", cfg.ffmpeg_bufsize])
        else:
            cmd.extend(["-qp", str(cfg.ffmpeg_crf)])
        if cfg.ffmpeg_gop > 0:
            cmd.extend(["-g", str(cfg.ffmpeg_gop)])
        cmd.extend(["-force_key_frames", kf_expr])
    else:
        vf_parts = []
        if cfg.ffmpeg_deinterlace:
            vf_parts.append("bwdif=mode=send_frame:parity=auto:deint=interlaced")
        if cfg.ffmpeg_scale:
            vf_parts.append(f"scale={cfg.ffmpeg_scale}")
        if vf_parts:
            cmd.extend(["-vf", ",".join(vf_parts)])

        cmd.extend([
            "-c:v", "libx264",
            "-preset", cfg.ffmpeg_preset,
            "-crf", str(cfg.ffmpeg_crf),
            "-pix_fmt", "yuv420p",
            "-threads", str(cfg.ffmpeg_threads),
        ])
        if cfg.ffmpeg_low_latency:
            cmd.extend(["-tune", "zerolatency"])
        if cfg.ffmpeg_gop > 0:
            cmd.extend(["-g", str(cfg.ffmpeg_gop)])
        cmd.extend(["-force_key_frames", kf_expr])
        if cfg.ffmpeg_maxrate:
            cmd.extend(["-maxrate", cfg.ffmpeg_maxrate])
            if cfg.ffmpeg_bufsize:
                cmd.extend(["-bufsize", cfg.ffmpeg_bufsize])

    if copy_audio:
        cmd.extend(["-c:a", "copy"])
    else:
        cmd.extend([
            "-c:a", "aac",
            "-ac", "2",
            "-ar", "48000",
            "-b:a", cfg.ffmpeg_audio_bitrate,
        ])

    seg_pattern = f"seg_{session_gen}_%03d.ts" if session_gen > 0 else "seg_%03d.ts"
    cmd.extend([
        "-muxdelay", "0",
        "-muxpreload", "0",
        "-f", "hls",
        "-hls_time", str(cfg.hls_time),
        "-hls_init_time", str(cfg.hls_init_time),
        "-hls_list_size", str(cfg.hls_list_size),
        "-hls_flags", "delete_segments+omit_endlist",
        "-hls_segment_filename", str(out_dir / seg_pattern),
        str(out_dir / "index.m3u8"),
    ])
    return cmd


def _first_header_token(raw: str | None) -> str:
    if not raw:
        return ""
    for part in raw.split(","):
        token = part.strip()
        if token and "\r" not in token and "\n" not in token:
            return token
    return ""


def get_base_url(cfg: Config) -> str:
    if cfg.public_base_url:
        return cfg.public_base_url

    proto = _first_header_token(request.headers.get("X-Forwarded-Proto")).lower()
    if proto not in {"http", "https"}:
        proto = request.scheme

    host = _first_header_token(request.headers.get("X-Forwarded-Host"))
    if not host or "/" in host or any(ch.isspace() for ch in host):
        host = request.host

    return f"{proto}://{host}"


def generate_proxy_m3u(channels: list[dict[str, Any]], base_url: str, epg_url: str) -> str:
    """Generate a standards-compliant M3U pointing to this proxy's HLS endpoints."""
    if epg_url:
        safe_epg = epg_url.replace('"', "")
        lines = [f'#EXTM3U x-tvg-url="{safe_epg}"']
    else:
        lines = ["#EXTM3U"]

    for ch in channels:
        ext = ch["extras"]
        attrs: list[str] = []
        for key in ("tvg-id", "tvg-name", "tvg-logo", "group-title"):
            val = ext.get(key)
            if val:
                safe_val = val.replace('"', "'")
                attrs.append(f'{key}="{safe_val}"')

        extinf = "#EXTINF:-1"
        if attrs:
            extinf += " " + " ".join(attrs)
        extinf += f",{ch['name']}"

        lines.append(extinf)
        lines.append(f"{base_url}/{ch['slug']}/index.m3u8")
        lines.append("")

    return "\n".join(lines)


@dataclass
class _StreamSession:
    slug: str
    url: str
    proc: subprocess.Popen[bytes]
    out_dir: Path
    started_at: float
    last_access: float
    video_backend: str = "software"
    copy_audio: bool = False
    ready: bool = False
    cleaned: bool = False
    stderr_tail: deque[str] = field(default_factory=lambda: deque(maxlen=15))


_VAAPI_ERR_KEYWORDS = ("vaapi", "libva", "va_open", "h264_vaapi", "hwupload", "/dev/dri", "device creation failed")


def _drain_stderr(slug: str, stream: Any, tail: deque[str] | None = None) -> None:
    try:
        for raw_line in iter(stream.readline, b""):
            text = raw_line.decode("utf-8", errors="replace").strip()
            if text:
                clipped = text[:500]
                if tail is not None:
                    tail.append(clipped)
                log.warning("[ffmpeg:%s] %s", slug, clipped)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


class ProxyManager:
    """Thread-safe lifecycle manager for M3U channels and on-demand FFmpeg sessions."""

    def __init__(self, cfg: Config | None = None) -> None:
        self.cfg = cfg or Config.from_env()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._stopping = False
        self._cleanup_thread: threading.Thread | None = None

        self._m3u_sig: tuple[str, int, int, int] | None = None
        self._last_stat_check = 0.0
        self._last_m3u_error: str | None = None
        self._channels: list[dict[str, Any]] = []
        self._rtsp: dict[str, str] = {}
        self._source_epg_url: str | None = None
        self._m3u_render_cache: dict[tuple[tuple[str, int, int, int] | None, str, str], bytes] = {}

        self._procs: dict[str, _StreamSession] = {}
        self._fail_until: dict[str, float] = {}
        self._probe_cache: dict[str, ProbeResult] = {}
        self._vaapi_disabled = False
        self._gen = 0

    def _resolve_m3u_path(self) -> str | None:
        if self.cfg.m3u_path:
            return self.cfg.m3u_path
        for candidate in DEFAULT_M3U_CANDIDATES:
            if os.path.exists(candidate):
                return candidate
        return None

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
        valid_urls = set(new_rtsp.values())
        to_terminate: list[_StreamSession] = []

        with self._lock:
            if sig == self._m3u_sig:
                return
            self._channels = channels
            self._rtsp = new_rtsp
            self._source_epg_url = source_epg_url
            self._m3u_sig = sig
            self._last_m3u_error = None
            self._m3u_render_cache.clear()

            for slug in list(self._procs):
                session = self._procs[slug]
                if slug not in new_rtsp or new_rtsp[slug] != session.url:
                    to_terminate.append(self._procs.pop(slug))

            for slug in list(self._fail_until):
                if slug not in new_rtsp:
                    self._fail_until.pop(slug, None)

            for cached_url in list(self._probe_cache):
                if cached_url not in valid_urls:
                    self._probe_cache.pop(cached_url, None)

        log.info("M3U loaded from %s: %d channels", path, len(channels))
        for session in to_terminate:
            self._terminate_session(session, reason="channel removed or updated")

    def effective_epg_url(self) -> str:
        with self._lock:
            source_epg = self._source_epg_url
        if self.cfg.epg_url is not None:
            return self.cfg.epg_url
        if source_epg:
            return source_epg
        return DEFAULT_EPG_URL

    def render_proxy_m3u_bytes(self, base_url: str) -> bytes:
        epg_url = self.effective_epg_url()
        with self._lock:
            cache_key = (self._m3u_sig, base_url, epg_url)
            cached = self._m3u_render_cache.get(cache_key)
            if cached is not None:
                return cached
            channels = list(self._channels)

        rendered = generate_proxy_m3u(channels, base_url, epg_url).encode("utf-8")
        with self._lock:
            if len(self._m3u_render_cache) >= 32:
                self._m3u_render_cache.clear()
            self._m3u_render_cache[cache_key] = rendered
        return rendered

    def snapshot_channels(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._channels)

    def _active_hwaccel_label(self) -> str:
        with self._lock:
            disabled = self._vaapi_disabled
        if not disabled and is_vaapi_available(self.cfg):
            return "vaapi"
        return "software"

    def _choose_codecs(self, url: str, *, force_software: bool = False) -> tuple[str, bool]:
        """Resolve (video_backend, copy_audio) for a stream URL."""
        need_probe = self.cfg.ffmpeg_video_mode == "auto" or self.cfg.ffmpeg_audio_mode == "auto"
        probe_res: ProbeResult | None = None

        if need_probe:
            now = time.monotonic()
            with self._lock:
                cached = self._probe_cache.get(url)
            if cached is not None and (now - cached.probed_at) < _PROBE_CACHE_TTL:
                probe_res = cached
            else:
                probe_res = probe_stream(url, self.cfg)
                with self._lock:
                    self._probe_cache[url] = probe_res

        if self.cfg.ffmpeg_copy_video or self.cfg.ffmpeg_video_mode == "copy":
            video_backend = "copy"
        elif self.cfg.ffmpeg_video_mode == "auto" and probe_res is not None and probe_res.can_copy_video:
            video_backend = "copy"
        elif not force_software and self._active_hwaccel_label() == "vaapi":
            video_backend = "vaapi"
        else:
            video_backend = "software"

        if self.cfg.ffmpeg_audio_mode == "copy":
            copy_audio = True
        elif self.cfg.ffmpeg_audio_mode == "auto" and probe_res is not None and probe_res.can_copy_audio:
            copy_audio = True
        else:
            copy_audio = False

        return video_backend, copy_audio

    def _spawn_ffmpeg(
        self,
        slug: str,
        url: str,
        out_dir: Path,
        *,
        video_backend: str,
        copy_audio: bool,
        session_gen: int,
        stderr_tail: deque[str] | None = None,
    ) -> subprocess.Popen[bytes]:
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = build_ffmpeg_cmd(
            url,
            out_dir,
            self.cfg,
            video_backend=video_backend,
            copy_audio=copy_audio,
            session_gen=session_gen,
        )
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.PIPE,
        }
        if os.name == "posix":
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **kwargs)
        if proc.stderr is not None:
            threading.Thread(
                target=_drain_stderr,
                args=(slug, proc.stderr, stderr_tail),
                daemon=True,
                name=f"ffmpeg-stderr-{slug}",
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
                log.warning("ffmpeg for %s exited unexpectedly (rc=%s)", slug, rc)
        return dead

    def _terminate_session(self, session: _StreamSession, *, reason: str = "stopped") -> None:
        with self._lock:
            if session.cleaned:
                return
            session.cleaned = True

        proc = session.proc
        if proc.poll() is None:
            log.info("Stopping ffmpeg for %s (%s)", session.slug, reason)
            self._signal_proc(proc, force=False)
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                if proc.poll() is None:
                    self._signal_proc(proc, force=True)
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        log.warning("ffmpeg for %s did not exit after SIGKILL", session.slug)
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

    def ensure_stream(self, slug: str, *, force_software: bool = False) -> tuple[_StreamSession | None, int | None]:
        """Ensure an active FFmpeg session for slug. Returns (session, error_status)."""
        now = time.monotonic()
        to_terminate: list[_StreamSession] = []
        early_result: tuple[_StreamSession | None, int | None] | None = None
        url: str | None = None

        # Fast path: reuse live session or reject unknown/cooling-down slug without probing
        with self._lock:
            to_terminate.extend(self._reap_dead_locked())

            url = self._rtsp.get(slug)
            if url is None:
                early_result = (None, 404)
            else:
                existing = self._procs.get(slug)
                if existing is not None and existing.proc.poll() is None:
                    existing.last_access = now
                    early_result = (existing, None)
                elif not force_software and self._fail_until.get(slug, 0.0) > now:
                    early_result = (None, 502)

        for old in to_terminate:
            self._terminate_session(old, reason="dead")
        to_terminate.clear()

        if early_result is not None:
            return early_result
        assert url is not None

        # Codec selection (may run ffprobe outside lock in 'auto' mode)
        video_backend, copy_audio = self._choose_codecs(url, force_software=force_software)

        session: _StreamSession | None = None
        error_status: int | None = None
        now = time.monotonic()

        with self._lock:
            to_terminate.extend(self._reap_dead_locked())
            current_url = self._rtsp.get(slug)
            if current_url is None:
                error_status = 404
            else:
                existing = self._procs.get(slug)
                if existing is not None and existing.proc.poll() is None:
                    existing.last_access = now
                    session = existing
                else:
                    if existing is not None:
                        self._procs.pop(slug, None)
                        to_terminate.append(existing)

                    if not force_software and self._fail_until.get(slug, 0.0) > now:
                        error_status = 502
                    else:
                        while len(self._procs) >= self.cfg.max_concurrent:
                            oldest_slug = min(self._procs, key=lambda s: self._procs[s].last_access)
                            to_terminate.append(self._procs.pop(oldest_slug))

                        self._gen += 1
                        session_gen = self._gen
                        out_dir = self.cfg.hls_dir / f"{slug}_{session_gen}"
                        stderr_tail: deque[str] = deque(maxlen=15)
                        log.info(
                            "Starting ffmpeg for %s (video=%s, audio=%s)",
                            slug,
                            video_backend,
                            "copy" if copy_audio else "aac",
                        )
                        try:
                            proc = self._spawn_ffmpeg(
                                slug,
                                current_url,
                                out_dir,
                                video_backend=video_backend,
                                copy_audio=copy_audio,
                                session_gen=session_gen,
                                stderr_tail=stderr_tail,
                            )
                        except OSError as exc:
                            log.error("Failed to launch ffmpeg for %s: %s", slug, exc)
                            shutil.rmtree(out_dir, ignore_errors=True)
                            if self.cfg.dead_source_cooldown > 0:
                                self._fail_until[slug] = now + self.cfg.dead_source_cooldown
                            error_status = 502
                        else:
                            session = _StreamSession(
                                slug=slug,
                                url=current_url,
                                proc=proc,
                                out_dir=out_dir,
                                started_at=now,
                                last_access=now,
                                video_backend=video_backend,
                                copy_audio=copy_audio,
                                stderr_tail=stderr_tail,
                            )
                            self._procs[slug] = session

        for old in to_terminate:
            self._terminate_session(old, reason="evicted or dead")

        return session, error_status

    def wait_for_playlist(self, session: _StreamSession) -> tuple[bytes | None, int]:
        """Wait until the session produces a non-empty HLS playlist or fails.

        If VAAPI was auto-selected and fails on startup, transparently falls back
        to software libx264 within the same request.
        """
        playlist = session.out_dir / "index.m3u8"

        # Fast path for already-ready active streams: single read, zero sleep
        if session.ready:
            try:
                content = playlist.read_bytes()
            except OSError:
                content = b""
            if b"#EXTINF:" in content:
                with self._lock:
                    if self._procs.get(session.slug) is session:
                        session.last_access = time.monotonic()
                return content, 200

        deadline = time.monotonic() + self.cfg.wait_playlist_timeout

        while True:
            if self._stopping:
                return None, 503

            try:
                content = playlist.read_bytes()
            except OSError:
                content = b""

            if b"#EXTINF:" in content:
                session.ready = True
                with self._lock:
                    if self._procs.get(session.slug) is session:
                        session.last_access = time.monotonic()
                return content, 200

            rc = session.proc.poll()
            if rc is not None:
                if session.video_backend == "vaapi" and self.cfg.ffmpeg_hwaccel == "auto":
                    # Give stderr reader a brief moment to capture the error line
                    time.sleep(0.02)
                    stderr_text = "\n".join(session.stderr_tail).lower()
                    vaapi_error = any(k in stderr_text for k in _VAAPI_ERR_KEYWORDS)
                    if vaapi_error or not stderr_text:
                        log.warning(
                            "VAAPI ffmpeg failed for %s (rc=%s); retrying with software libx264",
                            session.slug,
                            rc,
                        )
                        with self._lock:
                            if vaapi_error:
                                self._vaapi_disabled = True
                            if self._procs.get(session.slug) is session:
                                self._procs.pop(session.slug, None)
                        self._terminate_session(session, reason="vaapi fallback")
                        fb_session, fb_err = self.ensure_stream(session.slug, force_software=True)
                        if fb_err is not None or fb_session is None:
                            return None, fb_err or 502
                        fb_content, fb_status = self.wait_for_playlist(fb_session)
                        if fb_status == 200:
                            with self._lock:
                                self._vaapi_disabled = True
                        return fb_content, fb_status

                log.warning("ffmpeg for %s exited before playlist ready (rc=%s)", session.slug, rc)
                self._fail_session(session)
                return None, 502

            with self._lock:
                still_active = self._procs.get(session.slug) is session
            if not still_active:
                return None, 503

            if time.monotonic() >= deadline:
                log.warning(
                    "Timed out waiting for playlist for %s after %.1fs",
                    session.slug,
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

    def open_segment(self, slug: str, filename: str) -> tuple[BinaryIO, int] | None:
        """Open a TS segment for zero-copy streaming without spawning a new ffmpeg."""
        now = time.monotonic()
        with self._lock:
            if slug not in self._rtsp:
                return None
            session = self._procs.get(slug)
            if session is None:
                return None
            session.last_access = now
            seg_path = session.out_dir / filename

        fh: BinaryIO | None = None
        try:
            fh = open(seg_path, "rb")
            size = os.fstat(fh.fileno()).st_size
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

    def cleanup_idle(self) -> None:
        now = time.monotonic()
        to_terminate: list[_StreamSession] = []
        with self._lock:
            to_terminate.extend(self._reap_dead_locked())
            for slug in list(self._procs):
                session = self._procs[slug]
                if now - session.last_access > self.cfg.idle_timeout:
                    to_terminate.append(self._procs.pop(slug))
            for slug in list(self._fail_until):
                if self._fail_until[slug] <= now:
                    self._fail_until.pop(slug, None)

        for session in to_terminate:
            self._terminate_session(session, reason="idle timeout")

    def health_status(self) -> dict[str, Any]:
        now = time.monotonic()
        dead: list[_StreamSession] = []
        with self._lock:
            dead.extend(self._reap_dead_locked())
            active = len(self._procs)
            total_channels = len(self._channels)
            streams_info = {
                slug: {
                    "video": s.video_backend,
                    "audio": "copy" if s.copy_audio else "aac",
                    "ready": s.ready,
                    "uptime_s": round(max(0.0, now - s.started_at), 1),
                    "idle_s": round(max(0.0, now - s.last_access), 1),
                }
                for slug, s in self._procs.items()
            }
        for session in dead:
            self._terminate_session(session, reason="dead")
        return {
            "status": "ok",
            "active_streams": active,
            "channels": total_channels,
            "hwaccel": self._active_hwaccel_label(),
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
        interval = min(max(self.cfg.idle_timeout / 3.0, 2.0), 10.0)

        def _loop() -> None:
            while not self._stop_event.wait(timeout=interval):
                try:
                    self.cleanup_idle()
                except Exception:
                    log.exception("Unexpected error in idle cleanup loop")

        self._cleanup_thread = threading.Thread(target=_loop, daemon=True, name="hls-cleanup")
        self._cleanup_thread.start()

    def mark_stopping(self) -> None:
        """Lock-free shutdown flag safe to call from OS signal handlers."""
        self._stopping = True

    def shutdown(self) -> None:
        self._stopping = True
        self._stop_event.set()
        if self._cleanup_thread is not None and self._cleanup_thread.is_alive():
            self._cleanup_thread.join(timeout=2.0)

        with self._lock:
            sessions = list(self._procs.values())
            self._procs.clear()
            self._fail_until.clear()

        for session in sessions:
            self._terminate_session(session, reason="shutdown")


class _ClosingFileWrapper:
    """Chunked WSGI file iterator that closes the file descriptor on EOF or close()."""

    def __init__(self, fh: BinaryIO, buffer_size: int = 65536) -> None:
        self._fh = fh
        self._buffer_size = buffer_size

    def __iter__(self) -> _ClosingFileWrapper:
        return self

    def __next__(self) -> bytes:
        chunk = self._fh.read(self._buffer_size)
        if chunk:
            return chunk
        self.close()
        raise StopIteration

    def close(self) -> None:
        self._fh.close()


def _stream_file_response(fh: BinaryIO, size: int) -> Response:
    wrapper = request.environ.get("wsgi.file_wrapper")
    body = wrapper(fh, 65536) if callable(wrapper) else _ClosingFileWrapper(fh, 65536)
    return Response(
        body,
        status=200,
        mimetype="video/mp2t",
        direct_passthrough=True,
        headers={
            "Content-Length": str(size),
            "Cache-Control": "public, max-age=30, immutable",
            "Access-Control-Allow-Origin": "*",
        },
    )


def _no_cache_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Access-Control-Allow-Origin": "*",
    }


def create_app(manager: ProxyManager | None = None) -> Flask:
    mgr = manager or ProxyManager()
    flask_app = Flask(__name__)
    flask_app.config["PROXY_MANAGER"] = mgr

    @flask_app.route("/<slug>/<filename>")
    def serve_file(slug: str, filename: str) -> Response:
        if not _SLUG_RE.fullmatch(slug):
            abort(404)

        is_playlist = filename == "index.m3u8"
        is_segment = bool(_SEGMENT_RE.fullmatch(filename))
        if not (is_playlist or is_segment):
            abort(404)

        mgr.reload_if_changed(force=is_playlist)

        if is_playlist:
            session, err = mgr.ensure_stream(slug)
            if err is not None or session is None:
                return Response(
                    f"Stream unavailable ({err or 502})\n",
                    status=err or 502,
                    mimetype="text/plain",
                    headers=_no_cache_headers(),
                )
            content, status = mgr.wait_for_playlist(session)
            if status != 200 or content is None:
                return Response(
                    f"Stream unavailable ({status})\n",
                    status=status,
                    mimetype="text/plain",
                    headers=_no_cache_headers(),
                )
            return Response(
                content,
                status=200,
                mimetype="application/vnd.apple.mpegurl",
                headers=_no_cache_headers(),
            )

        opened = mgr.open_segment(slug, filename)
        if opened is None:
            abort(404)
        fh, size = opened
        return _stream_file_response(fh, size)

    @flask_app.route("/iptv.m3u")
    def serve_m3u() -> Response:
        mgr.reload_if_changed(force=True)
        base_url = get_base_url(mgr.cfg)
        body = mgr.render_proxy_m3u_bytes(base_url)
        return Response(
            body,
            status=200,
            headers={
                "Content-Type": "audio/x-mpegurl; charset=utf-8",
                "Content-Length": str(len(body)),
                **_no_cache_headers(),
            },
        )

    @flask_app.route("/health")
    def health() -> Response:
        return jsonify(mgr.health_status())

    @flask_app.route("/")
    def index() -> Response:
        mgr.reload_if_changed(force=True)
        status = mgr.health_status()
        body = (
            "<!doctype html><meta charset='utf-8'>"
            "<h1>IPTV Proxy</h1>"
            f"<p>{html.escape(str(status['channels']))} channels, "
            f"{html.escape(str(status['active_streams']))} active streams "
            f"(hwaccel: {html.escape(str(status['hwaccel']))})</p>"
            "<p><a href='/iptv.m3u'>/iptv.m3u</a> | <a href='/health'>/health</a></p>"
        )
        return Response(body, status=200, mimetype="text/html")

    return flask_app


LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    logging.basicConfig(
        stream=sys.stdout,
        level=level,
        format=LOG_FORMAT,
        datefmt=LOG_DATEFMT,
        force=True,
    )


def main() -> None:
    _configure_logging(_env_str("LOG_LEVEL", "INFO") or "INFO")
    cfg = Config.from_env()

    manager = ProxyManager(cfg)
    manager.prepare_hls_dir()
    manager.reload_if_changed(force=True)
    manager.start_background_cleanup()

    flask_app = create_app(manager)
    server = create_server(
        flask_app,
        host=cfg.host,
        port=cfg.port,
        threads=cfg.waitress_threads,
        asyncore_use_poll=(os.name == "posix"),
    )

    shutdown_once = threading.Event()

    def _cleanup_resources() -> None:
        if shutdown_once.is_set():
            return
        shutdown_once.set()
        manager.shutdown()
        try:
            server.close()
        except Exception:
            pass

    def _handle_signal(signum: int, _frame: Any) -> None:
        manager.mark_stopping()
        log.info("Received signal %s; shutting down gracefully...", signum)
        raise SystemExit(0)

    atexit.register(_cleanup_resources)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    channels_count = len(manager.snapshot_channels())
    log.info(
        "Starting IPTV Proxy — %d channels (max_concurrent=%d, idle_timeout=%.0fs, threads=%d, hwaccel=%s, video=%s, audio=%s)",
        channels_count,
        cfg.max_concurrent,
        cfg.idle_timeout,
        cfg.waitress_threads,
        manager._active_hwaccel_label(),
        cfg.ffmpeg_video_mode,
        cfg.ffmpeg_audio_mode,
    )
    log.info("Listening on http://%s:%d", cfg.host, cfg.port)
    log.info("M3U endpoint: http://NAS_IP:%d/iptv.m3u", cfg.port)

    try:
        server.run()
    finally:
        _cleanup_resources()


if __name__ == "__main__":
    main()
