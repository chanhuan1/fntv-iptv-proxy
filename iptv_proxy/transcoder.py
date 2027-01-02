from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

from .config import Config

_SECRET_QUERY_RE = re.compile(
    r"([?&](?:authinfo|auth|token|access_token|password|passwd|pwd|secret|key|sign)=)([^&\s'\"]+)",
    re.IGNORECASE,
)
_INLINE_AUTH_RE = re.compile(
    r"((?:rtsps?|https?|rtp|udp)://[^/\s:@'\"]+:)([^/\s@'\"]+)(@)",
    re.IGNORECASE,
)
_BITRATE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kKmM]?)$")


def _parse_bitrate_kbps(spec: str) -> float | None:
    m = _BITRATE_RE.fullmatch(spec.strip())
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    kbps = val * 1000.0 if unit == "m" else (val if unit == "k" else val / 1000.0)
    return kbps if kbps > 0 else None


def derive_vaapi_bitrate(maxrate: str, explicit_bitrate: str = "") -> str:
    """Compute a smooth VAAPI VBR target average bitrate (~60% of maxrate when unset)."""
    max_spec = maxrate.strip()
    max_kbps = _parse_bitrate_kbps(max_spec)
    exp_spec = explicit_bitrate.strip()
    if exp_spec:
        exp_kbps = _parse_bitrate_kbps(exp_spec)
        if exp_kbps is not None and max_kbps is not None and exp_kbps > max_kbps:
            return max_spec
        return exp_spec
    if max_kbps is None:
        return max_spec
    target_kbps = min(int(round(max_kbps)), max(300, int(round(max_kbps * 0.6))))
    return f"{target_kbps}k"


def mask_url_secrets(text: str) -> str:
    """Mask sensitive query parameters and inline basic-auth passwords in URLs/log lines."""
    masked = _SECRET_QUERY_RE.sub(r"\1***", text)
    return _INLINE_AUTH_RE.sub(r"\1***\3", masked)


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
    ok: bool = True
    video_codec: str = ""
    audio_codec: str = ""
    width: int = 0
    height: int = 0
    pix_fmt: str = ""
    latency_ms: int = 0
    error: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "width": self.width,
            "height": self.height,
            "pix_fmt": self.pix_fmt,
            "can_copy_video": self.can_copy_video,
            "can_copy_audio": self.can_copy_audio,
            "latency_ms": self.latency_ms,
            "error": self.error,
            "probed_at": round(self.probed_at, 1),
        }


def _sanitize_header_val(val: str) -> str:
    return (val or "").replace("\r", "").replace("\n", "").strip()


def probe_stream(
    url: str,
    cfg: Config,
    *,
    timeout_override: float | None = None,
    user_agent: str = "",
    referer: str = "",
) -> ProbeResult:
    """Inspect stream codecs/resolution via ffprobe for stream-copy eligibility & health checks."""
    started = time.monotonic()
    scheme = urlsplit(url).scheme.lower()
    effective_timeout = timeout_override if timeout_override is not None else min(cfg.ffmpeg_timeout, 3.0)
    timeout_us = str(int(max(1.0, effective_timeout) * 1_000_000))

    cmd = [
        "ffprobe",
        "-v", "error",
        "-fflags", "+nobuffer",
    ]
    if scheme in {"rtsp", "rtsps"}:
        cmd.extend(["-rtsp_transport", "tcp", "-timeout", timeout_us])
    else:
        cmd.extend(["-rw_timeout", timeout_us])
        if scheme in {"http", "https"}:
            ua = _sanitize_header_val(user_agent)
            ref = _sanitize_header_val(referer)
            if ua:
                cmd.extend(["-user_agent", ua])
            if ref:
                cmd.extend(["-headers", f"Referer: {ref}\r\n"])

    cmd.extend([
        "-analyzeduration", cfg.ffmpeg_analyzeduration,
        "-probesize", cfg.ffmpeg_probesize,
        "-show_entries", "stream=codec_type,codec_name,pix_fmt,field_order,channels,width,height",
        "-of", "json",
        url,
    ])

    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=max(1.5, effective_timeout + 1.0),
            check=False,
        )
    except subprocess.TimeoutExpired:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return ProbeResult(
            can_copy_video=False,
            can_copy_audio=False,
            probed_at=time.monotonic(),
            ok=False,
            latency_ms=elapsed_ms,
            error="Probe timeout",
        )
    except OSError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return ProbeResult(
            can_copy_video=False,
            can_copy_audio=False,
            probed_at=time.monotonic(),
            ok=False,
            latency_ms=elapsed_ms,
            error=str(exc),
        )

    elapsed_ms = int((time.monotonic() - started) * 1000)
    now = time.monotonic()

    if res.returncode != 0 or not res.stdout:
        stderr_raw = (res.stderr or b"").decode("utf-8", errors="replace").strip()
        last_line = stderr_raw.splitlines()[-1] if stderr_raw else f"ffprobe exit {res.returncode}"
        return ProbeResult(
            can_copy_video=False,
            can_copy_audio=False,
            probed_at=now,
            ok=False,
            latency_ms=elapsed_ms,
            error=mask_url_secrets(last_line)[:200],
        )

    try:
        payload = json.loads(res.stdout.decode("utf-8", errors="replace"))
    except ValueError:
        return ProbeResult(
            can_copy_video=False,
            can_copy_audio=False,
            probed_at=now,
            ok=False,
            latency_ms=elapsed_ms,
            error="Invalid ffprobe JSON",
        )

    streams = payload.get("streams") or []
    can_copy_video = False
    can_copy_audio = False
    video_codec = ""
    audio_codec = ""
    width = 0
    height = 0
    pix_fmt = ""

    for st in streams:
        ctype = (st.get("codec_type") or "").lower()
        cname = (st.get("codec_name") or "").lower()
        if ctype == "video" and not video_codec:
            video_codec = cname
            pix_fmt = (st.get("pix_fmt") or "").lower()
            width = int(st.get("width") or 0)
            height = int(st.get("height") or 0)
            field_order = (st.get("field_order") or "").lower()
            progressive = field_order in {"", "progressive", "unknown"}
            within_height = cfg.ffmpeg_max_height <= 0 or height <= 0 or height <= cfg.ffmpeg_max_height
            if cname == "h264" and pix_fmt == "yuv420p" and progressive and not cfg.ffmpeg_scale and within_height:
                can_copy_video = True
        elif ctype == "audio" and not audio_codec:
            audio_codec = cname
            channels = st.get("channels")
            if cname == "aac" and channels in {1, 2}:
                can_copy_audio = True

    has_media = bool(video_codec or audio_codec)
    return ProbeResult(
        can_copy_video=can_copy_video,
        can_copy_audio=can_copy_audio,
        probed_at=now,
        ok=has_media,
        video_codec=video_codec,
        audio_codec=audio_codec,
        width=width,
        height=height,
        pix_fmt=pix_fmt,
        latency_ms=elapsed_ms,
        error="" if has_media else "No audio/video streams found",
    )


def _build_cpu_scale_filter(cfg: Config) -> str | None:
    if cfg.ffmpeg_scale:
        return f"scale={cfg.ffmpeg_scale}"
    if cfg.ffmpeg_max_height > 0:
        return f"scale=-2:'min(ih,{cfg.ffmpeg_max_height})'"
    return None


def _build_vaapi_scale_filter(cfg: Config) -> str:
    if cfg.ffmpeg_scale:
        if ":" in cfg.ffmpeg_scale:
            w, h = cfg.ffmpeg_scale.split(":", 1)
            return f"scale_vaapi=w={w}:h={h}:format=nv12"
        return f"scale_vaapi={cfg.ffmpeg_scale}:format=nv12"
    if cfg.ffmpeg_max_height > 0:
        return f"scale_vaapi=w=-2:h='min(ih,{cfg.ffmpeg_max_height})':format=nv12"
    return "scale_vaapi=format=nv12"


def build_ffmpeg_cmd(
    url: str,
    out_dir: Path,
    cfg: Config,
    *,
    video_backend: str = "software",
    copy_audio: bool = False,
    session_gen: int = 0,
    start_number: int = 0,
    user_agent: str = "",
    referer: str = "",
) -> list[str]:
    """Build protocol-aware, low-latency FFmpeg command for HLS transcoding.

    video_backend:
      - 'copy': stream-copy video without transcoding
      - 'vaapi_full': VAAPI hardware decode + hardware deinterlace + scale_vaapi (nv12) + h264_vaapi
      - 'vaapi_nodeint': VAAPI hardware decode + scale_vaapi (nv12, no deinterlace_vaapi) + h264_vaapi
      - 'vaapi': CPU decode + CPU bwdif/scale + format=nv12,hwupload + h264_vaapi
      - 'software': CPU decode + CPU bwdif/scale + libx264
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
        "-nostats",
        "-progress", "pipe:1",
    ]

    if video_backend in {"vaapi_full", "vaapi_nodeint"}:
        cmd.extend([
            "-hwaccel", "vaapi",
            "-hwaccel_device", cfg.ffmpeg_vaapi_device,
            "-hwaccel_output_format", "vaapi",
        ])
    elif video_backend == "vaapi":
        cmd.extend(["-vaapi_device", cfg.ffmpeg_vaapi_device])

    # Input resilience: tolerate occasional corrupted transport packets & enlarge demux queue
    # (intentionally omits +nobuffer to preserve clean PTS/DTS on initial HLS segments)
    cmd.extend(["-fflags", "+discardcorrupt", "-thread_queue_size", "512"])

    if scheme in {"rtsp", "rtsps"}:
        cmd.extend(["-rtsp_transport", "tcp", "-timeout", timeout_us])
    elif scheme in {"http", "https"}:
        cmd.extend([
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_on_network_error", "1",
            "-reconnect_on_http_error", "429,5xx",
            "-reconnect_delay_max", "2",
            "-rw_timeout", timeout_us,
        ])
        ua = _sanitize_header_val(user_agent)
        ref = _sanitize_header_val(referer)
        if ua:
            cmd.extend(["-user_agent", ua])
        if ref:
            cmd.extend(["-headers", f"Referer: {ref}\r\n"])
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
    elif video_backend in {"vaapi_full", "vaapi_nodeint"}:
        vf_parts: list[str] = []
        if video_backend == "vaapi_full" and cfg.ffmpeg_deinterlace:
            vf_parts.append("deinterlace_vaapi=auto=1")
        vf_parts.append(_build_vaapi_scale_filter(cfg))

        cmd.extend([
            "-vf", ",".join(vf_parts),
            "-c:v", "h264_vaapi",
            "-bf", "0",
            "-async_depth", "1",
        ])
        if cfg.ffmpeg_maxrate:
            target_br = derive_vaapi_bitrate(cfg.ffmpeg_maxrate, cfg.ffmpeg_vaapi_bitrate)
            cmd.extend(["-rc_mode", "VBR", "-b:v", target_br, "-maxrate", cfg.ffmpeg_maxrate])
            if cfg.ffmpeg_bufsize:
                cmd.extend(["-bufsize", cfg.ffmpeg_bufsize])
        else:
            cmd.extend(["-qp", str(cfg.ffmpeg_crf)])
        if cfg.ffmpeg_gop > 0:
            cmd.extend(["-g", str(cfg.ffmpeg_gop)])
        cmd.extend(["-force_key_frames", kf_expr])
    elif video_backend == "vaapi":
        vf_parts = []
        if cfg.ffmpeg_deinterlace:
            vf_parts.append("bwdif=mode=send_frame:parity=auto:deint=interlaced")
        scale_filter = _build_cpu_scale_filter(cfg)
        if scale_filter:
            vf_parts.append(scale_filter)
        vf_parts.extend(["format=nv12", "hwupload"])

        cmd.extend([
            "-vf", ",".join(vf_parts),
            "-c:v", "h264_vaapi",
            "-bf", "0",
            "-async_depth", "1",
        ])
        if cfg.ffmpeg_maxrate:
            target_br = derive_vaapi_bitrate(cfg.ffmpeg_maxrate, cfg.ffmpeg_vaapi_bitrate)
            cmd.extend(["-rc_mode", "VBR", "-b:v", target_br, "-maxrate", cfg.ffmpeg_maxrate])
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
        scale_filter = _build_cpu_scale_filter(cfg)
        if scale_filter:
            vf_parts.append(scale_filter)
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
        "-avoid_negative_ts", "make_non_negative",
        "-f", "hls",
        "-hls_time", str(cfg.hls_time),
        "-hls_init_time", str(cfg.hls_init_time),
        "-hls_list_size", str(cfg.hls_list_size),
        "-hls_flags", "delete_segments+omit_endlist+temp_file+independent_segments",
    ])
    if start_number > 0:
        cmd.extend(["-start_number", str(start_number)])
    cmd.extend([
        "-hls_segment_filename", str(out_dir / seg_pattern),
        str(out_dir / "index.m3u8"),
    ])
    return cmd
