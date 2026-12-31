from __future__ import annotations

import atexit
import logging
import os
import re
import signal
import subprocess
import sys
import threading
from typing import Any, BinaryIO

from flask import Flask, Response, abort, jsonify, redirect, request
from waitress import create_server

from iptv_proxy.auth import AdminAuthManager

from iptv_proxy.config import (
    Config,
    DEFAULT_EPG_URL,
    DEFAULT_LOGO_URL_TEMPLATE,
    DEFAULT_M3U_CANDIDATES,
    LOG_DATEFMT,
    LOG_FORMAT,
    PLAYBACK_PROFILES,
    SUPPORTED_SCHEMES,
    VALID_CODEC_MODES,
    VALID_HWACCEL_MODES,
    VALID_HWDECODE_MODES,
    VALID_PLAYBACK_PROFILES,
    env_bool as _env_bool,
    env_choice as _env_choice,
    env_float as _env_float,
    env_int as _env_int,
    env_str as _env_str,
    log,
)
from iptv_proxy.epg import EPGCache
from iptv_proxy.m3u import (
    channel_match_key,
    classify_channel_group,
    generate_proxy_m3u,
    normalize_channel_name,
    parse_m3u,
    resolve_channel_metadata,
)
from iptv_proxy.manager import (
    LogBufferHandler,
    ProxyManager,
    _StreamSession,
    rewrite_playlist_for_continuity,
)
from iptv_proxy.transcoder import (
    ProbeResult,
    _keyframe_expr,
    build_ffmpeg_cmd,
    derive_vaapi_bitrate,
    is_vaapi_available,
    mask_url_secrets,
    probe_stream,
)
from iptv_proxy.webui import render_dashboard_html, render_login_html

_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SEGMENT_RE = re.compile(r"^seg_(?:\d+_)?\d+\.ts$")
_FORWARDED_PROTO_RE = re.compile(r"(?:^|[;,\s])proto=(https?)(?:[;,\s]|$)", re.IGNORECASE)
_SESSION_COOKIE_NAME = "iptv_admin_session"

__all__ = [
    "AdminAuthManager",
    "Config",
    "DEFAULT_EPG_URL",
    "DEFAULT_LOGO_URL_TEMPLATE",
    "DEFAULT_M3U_CANDIDATES",
    "EPGCache",
    "LOG_DATEFMT",
    "LOG_FORMAT",
    "LogBufferHandler",
    "PLAYBACK_PROFILES",
    "ProbeResult",
    "ProxyManager",
    "SUPPORTED_SCHEMES",
    "VALID_CODEC_MODES",
    "VALID_HWACCEL_MODES",
    "VALID_HWDECODE_MODES",
    "VALID_PLAYBACK_PROFILES",
    "build_ffmpeg_cmd",
    "channel_match_key",
    "classify_channel_group",
    "create_app",
    "derive_vaapi_bitrate",
    "generate_proxy_m3u",
    "get_base_url",
    "is_vaapi_available",
    "log",
    "main",
    "mask_url_secrets",
    "normalize_channel_name",
    "os",
    "parse_m3u",
    "probe_stream",
    "resolve_channel_metadata",
    "rewrite_playlist_for_continuity",
    "signal",
    "subprocess",
    "sys",
    "_StreamSession",
    "_configure_logging",
    "_env_bool",
    "_env_choice",
    "_env_float",
    "_env_int",
    "_env_str",
    "_keyframe_expr",
]


def _first_header_token(raw: str | None) -> str:
    if not raw:
        return ""
    for part in raw.split(","):
        token = part.strip()
        if token and "\r" not in token and "\n" not in token:
            return token
    return ""


def get_client_ip() -> str:
    """Resolve real client IP from reverse proxy headers or remote_addr."""
    for header in ("X-Forwarded-For", "X-Real-IP"):
        token = _first_header_token(request.headers.get(header))
        if token and len(token) <= 64 and not any(ch.isspace() for ch in token):
            return token
    return (request.remote_addr or "").strip()


def get_base_url(cfg: Config) -> str:
    if cfg.public_base_url:
        return cfg.public_base_url

    proto = ""
    for header in ("X-Forwarded-Proto", "X-Forwarded-Scheme", "X-Scheme"):
        candidate = _first_header_token(request.headers.get(header)).lower()
        if candidate in {"http", "https"}:
            proto = candidate
            break
    if not proto:
        fwd = request.headers.get("Forwarded") or ""
        m_fwd = _FORWARDED_PROTO_RE.search(fwd)
        if m_fwd:
            proto = m_fwd.group(1).lower()
    if proto not in {"http", "https"}:
        proto = request.scheme

    host = _first_header_token(request.headers.get("X-Forwarded-Host"))
    if not host or "/" in host or any(ch.isspace() for ch in host):
        host = request.host

    return f"{proto}://{host}"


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
    auth = AdminAuthManager(
        mgr.cfg.admin_password,
        session_ttl=mgr.cfg.admin_session_ttl,
        max_attempts=mgr.cfg.admin_max_attempts,
        lockout_seconds=mgr.cfg.admin_lockout_seconds,
    )
    flask_app = Flask(__name__)
    flask_app.config["PROXY_MANAGER"] = mgr
    flask_app.config["ADMIN_AUTH"] = auth

    def _is_authenticated() -> bool:
        if not auth.enabled:
            return True
        return auth.verify_session(request.cookies.get(_SESSION_COOKIE_NAME))

    @flask_app.before_request
    def _enforce_admin_auth() -> Response | None:
        if not auth.enabled:
            return None
        path = request.path
        if path in {"/api/login", "/api/logout", "/api/auth/status"}:
            return None
        if path.startswith("/api/"):
            if not _is_authenticated():
                return Response(
                    jsonify({"ok": False, "error": "Authentication required", "auth_required": True}).get_data(),
                    status=401,
                    mimetype="application/json",
                    headers={"Cache-Control": "no-store"},
                )
        return None

    @flask_app.route("/<slug>/<filename>", methods=["GET", "HEAD", "OPTIONS"])
    def serve_file(slug: str, filename: str) -> Response:
        if request.method == "OPTIONS":
            return Response(
                "",
                status=204,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                    "Access-Control-Allow-Headers": "*",
                },
            )

        if not _SLUG_RE.fullmatch(slug):
            abort(404)

        is_playlist = filename == "index.m3u8"
        is_segment = bool(_SEGMENT_RE.fullmatch(filename))
        if not (is_playlist or is_segment):
            abort(404)

        mgr.reload_if_changed(force=is_playlist)
        client_ip = get_client_ip()
        is_head = request.method == "HEAD"

        if is_playlist:
            session, err = mgr.ensure_stream(slug, client_ip=client_ip)
            if err is not None or session is None:
                return Response(
                    f"Stream unavailable ({err or 502})\n",
                    status=err or 502,
                    mimetype="text/plain",
                    headers=_no_cache_headers(),
                )
            content, status = mgr.wait_for_playlist(session, count_bytes=not is_head)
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

        opened = mgr.open_segment(slug, filename, client_ip=client_ip, count_bytes=not is_head)
        if opened is None:
            log.warning("Segment not found for %s: %s", slug, filename)
            abort(404)
        fh, size = opened
        if is_head:
            fh.close()
            return Response(
                (),
                status=200,
                mimetype="video/mp2t",
                direct_passthrough=True,
                headers={
                    "Content-Length": str(size),
                    "Cache-Control": "public, max-age=30, immutable",
                    "Access-Control-Allow-Origin": "*",
                },
            )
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

    @flask_app.route("/epg.xml")
    def serve_epg() -> Response:
        if not mgr.cfg.epg_proxy:
            abort(404)
        mgr.reload_if_changed(force=False)
        accept_enc = (request.headers.get("Accept-Encoding") or "").lower()
        payload, is_gz = mgr.epg.get_payload(accept_gzip="gzip" in accept_enc)
        if payload is None:
            return Response(
                "EPG unavailable\n",
                status=503,
                mimetype="text/plain",
                headers=_no_cache_headers(),
            )
        headers = {
            "Content-Type": "application/xml; charset=utf-8",
            "Content-Length": str(len(payload)),
            "Cache-Control": "public, max-age=1800",
            "Access-Control-Allow-Origin": "*",
            "Vary": "Accept-Encoding",
        }
        if is_gz:
            headers["Content-Encoding"] = "gzip"
        return Response(payload, status=200, headers=headers)

    @flask_app.route("/health")
    def health() -> Response:
        if auth.enabled and not _is_authenticated():
            return jsonify({"status": "ok"})
        return jsonify(mgr.health_status())

    @flask_app.route("/login")
    def login_page() -> Response:
        if not auth.enabled or _is_authenticated():
            return redirect("/", code=302)
        lock_info = auth.lockout_status(get_client_ip())
        html_body = render_login_html(
            lock_info,
            max_attempts=auth.max_attempts,
            lockout_minutes=max(1, int(round(auth.lockout_seconds / 60.0))),
        )
        return Response(
            html_body,
            status=200,
            mimetype="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @flask_app.route("/api/auth/status")
    def api_auth_status() -> Response:
        lock_info = auth.lockout_status(get_client_ip()) if auth.enabled else {
            "locked": False,
            "retry_after": 0,
            "attempts_remaining": auth.max_attempts,
            "lockout_level": 0,
        }
        return jsonify({
            "auth_enabled": auth.enabled,
            "authenticated": _is_authenticated(),
            **lock_info,
        })

    @flask_app.route("/api/login", methods=["POST"])
    def api_login() -> Response:
        if not auth.enabled:
            return jsonify({"ok": True, "auth_enabled": False})

        payload = request.get_json(silent=True)
        if isinstance(payload, dict):
            password = payload.get("password", "")
        else:
            password = request.form.get("password", "")
        if not isinstance(password, str):
            password = ""

        client_ip = get_client_ip()
        res = auth.authenticate(password, client_ip)
        if res["ok"]:
            log.info("Admin login succeeded from %s", client_ip or "unknown")
            resp = jsonify({"ok": True})
            resp.headers["Cache-Control"] = "no-store"
            is_https = get_base_url(mgr.cfg).startswith("https://")
            resp.set_cookie(
                _SESSION_COOKIE_NAME,
                res["token"],
                max_age=res["max_age"],
                httponly=True,
                secure=is_https,
                samesite="Lax",
                path="/",
            )
            return resp

        status_code = int(res["status_code"])
        if status_code == 429:
            log.warning(
                "Admin login locked for %s (level=%d, retry_after=%ds)",
                client_ip or "unknown",
                res["lockout_level"],
                res["retry_after"],
            )
        else:
            log.warning(
                "Admin login failed from %s (%d attempt(s) remaining)",
                client_ip or "unknown",
                res["attempts_remaining"],
            )
        resp = jsonify({
            "ok": False,
            "error": res["error"],
            "locked": res["locked"],
            "retry_after": res["retry_after"],
            "attempts_remaining": res["attempts_remaining"],
            "lockout_level": res["lockout_level"],
        })
        resp.status_code = status_code
        resp.headers["Cache-Control"] = "no-store"
        if res["retry_after"] > 0:
            resp.headers["Retry-After"] = str(res["retry_after"])
        return resp

    @flask_app.route("/api/logout", methods=["POST"])
    def api_logout() -> Response:
        auth.revoke_session(request.cookies.get(_SESSION_COOKIE_NAME))
        resp = jsonify({"ok": True})
        resp.headers["Cache-Control"] = "no-store"
        resp.set_cookie(
            _SESSION_COOKIE_NAME,
            "",
            max_age=0,
            httponly=True,
            secure=get_base_url(mgr.cfg).startswith("https://"),
            samesite="Lax",
            path="/",
        )
        return resp

    @flask_app.route("/api/status")
    def api_status() -> Response:
        mgr.reload_if_changed(force=False)
        st = mgr.health_status()
        st["effective_base_url"] = get_base_url(mgr.cfg)
        return jsonify(st)

    @flask_app.route("/api/history")
    def api_history() -> Response:
        raw_limit = request.args.get("limit", "50")
        try:
            limit = int(raw_limit)
        except ValueError:
            limit = 50
        return jsonify({"entries": mgr.get_history(limit=limit)})

    @flask_app.route("/api/history/clear", methods=["POST"])
    def api_history_clear() -> Response:
        mgr.clear_history()
        return jsonify({"ok": True})

    @flask_app.route("/api/channels")
    def api_channels() -> Response:
        mgr.reload_if_changed(force=False)
        base_url = get_base_url(mgr.cfg)
        return jsonify({"channels": mgr.enriched_channels(base_url)})

    @flask_app.route("/api/streams/<slug>/stop", methods=["POST"])
    def api_stop_stream(slug: str) -> Response:
        if not _SLUG_RE.fullmatch(slug):
            abort(404)
        stopped = mgr.stop_stream(slug, reason="manual stop")
        return jsonify({"slug": slug, "stopped": stopped})

    @flask_app.route("/api/reload", methods=["POST"])
    def api_reload() -> Response:
        mgr.reload_if_changed(force=True)
        return jsonify({"ok": True, "channels": len(mgr.snapshot_channels())})

    @flask_app.route("/api/epg/refresh", methods=["POST"])
    def api_epg_refresh() -> Response:
        ok = mgr.epg.refresh(force=True)
        return jsonify({"ok": ok, "epg": mgr.epg.status()})

    @flask_app.route("/api/settings", methods=["POST"])
    def api_settings() -> Response:
        payload = request.get_json(silent=True) or {}
        restarted_streams = 0
        persisted: bool | None = None

        if "epg_optimize_tvg_name" in payload:
            raw_val = payload["epg_optimize_tvg_name"]
            if isinstance(raw_val, str):
                parsed_val = raw_val.strip().lower() in {"1", "true", "yes", "on"}
            else:
                parsed_val = bool(raw_val)
            mgr.set_epg_optimize_tvg_name(parsed_val)
            persisted = mgr.settings_storage_status()["persisted"]

        if "playback_profile" in payload:
            raw_prof = payload["playback_profile"]
            if not isinstance(raw_prof, str):
                return jsonify({"ok": False, "error": "Invalid playback_profile"}), 400
            try:
                res = mgr.set_playback_profile(raw_prof)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            restarted_streams = res["restarted_streams"]
            persisted = res["persisted"]

        storage = mgr.settings_storage_status()
        return jsonify({
            "ok": True,
            "epg_optimize_tvg_name": mgr.epg_optimize_tvg_name,
            "playback_profile": mgr.playback_profile,
            "restarted_streams": restarted_streams,
            "persisted": storage["persisted"] if persisted is None else persisted,
            "settings_storage": storage,
        })

    @flask_app.route("/api/probe", methods=["POST"])
    def api_probe() -> Response:
        payload = request.get_json(silent=True) or {}
        raw_slugs = payload.get("slugs")
        slugs: list[str] | None = None
        if isinstance(raw_slugs, list):
            slugs = [str(s) for s in raw_slugs if isinstance(s, str) and _SLUG_RE.fullmatch(s)]
        return jsonify(mgr.start_probe_job(slugs))

    @flask_app.route("/api/probe/cancel", methods=["POST"])
    def api_probe_cancel() -> Response:
        return jsonify(mgr.cancel_probe_job())

    @flask_app.route("/api/logs")
    def api_logs() -> Response:
        level = request.args.get("level", "ALL")
        raw_limit = request.args.get("limit", "200")
        try:
            limit = int(raw_limit)
        except ValueError:
            limit = 200
        return jsonify({"entries": mgr.log_buffer.get_entries(level=level, limit=limit)})

    @flask_app.route("/")
    def index() -> Response:
        if auth.enabled and not _is_authenticated():
            resp = redirect("/login", code=302)
            resp.headers["Cache-Control"] = "no-store"
            return resp
        mgr.reload_if_changed(force=True)
        status = mgr.health_status()
        return Response(
            render_dashboard_html(status, auth_enabled=auth.enabled),
            status=200,
            mimetype="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"} if auth.enabled else None,
        )

    return flask_app


def _configure_logging(level_name: str, *, log_buffer: LogBufferHandler | None = None) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_buffer is not None:
        handlers.append(log_buffer)
    logging.basicConfig(
        level=level,
        format=LOG_FORMAT,
        datefmt=LOG_DATEFMT,
        handlers=handlers,
        force=True,
    )


def main() -> None:
    log_buf_size = _env_int("LOG_BUFFER_SIZE", 300, min_value=50, max_value=5000)
    log_buffer = LogBufferHandler(maxlen=log_buf_size)
    _configure_logging(_env_str("LOG_LEVEL", "INFO") or "INFO", log_buffer=log_buffer)

    cfg = Config.from_env()
    manager = ProxyManager(cfg, log_buffer=log_buffer)
    manager.prepare_hls_dir()
    manager.reload_if_changed(force=True)
    manager.start_background_cleanup()
    manager.epg.start_background_refresh()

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
    eff_cfg = manager.effective_config()
    log.info(
        "Starting IPTV Proxy — %d channels (profile=%s, admin_auth=%s, max_concurrent=%d, idle_timeout=%.0fs, threads=%d, "
        "hwaccel=%s, max_height=%d, hls=%ds/%ds/ready=%d, stall=%.0fs, video=%s, audio=%s, "
        "epg_proxy=%s, auto_group=%s, auto_logo=%s)",
        channels_count,
        manager.playback_profile,
        "enabled" if cfg.admin_password else "disabled",
        cfg.max_concurrent,
        cfg.idle_timeout,
        cfg.waitress_threads,
        manager._active_hwaccel_label(),
        eff_cfg.ffmpeg_max_height,
        eff_cfg.hls_init_time,
        eff_cfg.hls_time,
        eff_cfg.hls_ready_segments,
        eff_cfg.stall_timeout,
        cfg.ffmpeg_video_mode,
        cfg.ffmpeg_audio_mode,
        cfg.epg_proxy,
        cfg.auto_group,
        cfg.auto_logo,
    )
    log.info("Listening on http://%s:%d", cfg.host, cfg.port)
    log.info("M3U endpoint: http://NAS_IP:%d/iptv.m3u", cfg.port)
    if cfg.epg_proxy:
        log.info("EPG endpoint: http://NAS_IP:%d/epg.xml", cfg.port)

    try:
        server.run()
    finally:
        _cleanup_resources()


if __name__ == "__main__":
    main()
