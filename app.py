from __future__ import annotations

import atexit
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import threading
from typing import Any, BinaryIO
from urllib.parse import quote

from flask import Flask, Response, abort, jsonify, redirect, request, send_from_directory
from waitress import create_server

from iptv_proxy.auth import AdminAuthManager, verify_stream_token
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
    VALID_PROXY_MODES,
    env_bool as _env_bool,
    env_choice as _env_choice,
    env_float as _env_float,
    env_int as _env_int,
    env_str as _env_str,
    log,
    parse_bool_value,
)
from iptv_proxy.epg import EPGCache
from iptv_proxy.m3u import (
    channel_match_key,
    classify_channel_group,
    generate_proxy_m3u,
    generate_proxy_txt,
    normalize_channel_name,
    parse_m3u,
    parse_playlist_text,
    resolve_channel_metadata,
)
from iptv_proxy.manager import (
    LogBufferHandler,
    ProxyManager,
    _StreamSession,
    _decode_playlist_bytes,
    rewrite_playlist_for_continuity,
    rewrite_playlist_with_token,
)
from iptv_proxy.relay import HTTPRelay
from iptv_proxy.store import IPTVStore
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
_STATIC_DIR = str(Path(__file__).resolve().parent / "iptv_proxy" / "static")
_ICONS_DIR = str(Path(__file__).resolve().parent / "iptv_proxy" / "static" / "icons")

# Ensure Alpine/minimal containers serve Web App Manifest and SVG with standard MIME types
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("image/svg+xml", ".svg")

__all__ = [
    "AdminAuthManager",
    "Config",
    "DEFAULT_EPG_URL",
    "DEFAULT_LOGO_URL_TEMPLATE",
    "DEFAULT_M3U_CANDIDATES",
    "EPGCache",
    "HTTPRelay",
    "IPTVStore",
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
    "VALID_PROXY_MODES",
    "build_ffmpeg_cmd",
    "channel_match_key",
    "classify_channel_group",
    "create_app",
    "derive_vaapi_bitrate",
    "generate_proxy_m3u",
    "generate_proxy_txt",
    "get_base_url",
    "is_vaapi_available",
    "log",
    "main",
    "mask_url_secrets",
    "normalize_channel_name",
    "os",
    "parse_m3u",
    "parse_playlist_text",
    "probe_stream",
    "resolve_channel_metadata",
    "rewrite_playlist_for_continuity",
    "rewrite_playlist_with_token",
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


def _cors_preflight_response() -> Response:
    return Response(
        "",
        status=204,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
            "Access-Control-Allow-Headers": "*",
        },
    )


def create_app(manager: ProxyManager | None = None) -> Flask:
    mgr = manager or ProxyManager()
    auth = AdminAuthManager(
        mgr.cfg.admin_password,
        password_hash=mgr.get_web_password_hash(),
        session_ttl=mgr.cfg.admin_session_ttl,
        max_attempts=mgr.cfg.admin_max_attempts,
        lockout_seconds=mgr.cfg.admin_lockout_seconds,
    )
    flask_app = Flask(__name__, static_folder=_STATIC_DIR, static_url_path="/static")
    flask_app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20 MiB upload cap
    flask_app.config["PROXY_MANAGER"] = mgr
    flask_app.config["ADMIN_AUTH"] = auth

    def _is_authenticated() -> bool:
        if not auth.enabled:
            return True
        return auth.verify_session(request.cookies.get(_SESSION_COOKIE_NAME))

    def _has_admin_cookie() -> bool:
        return auth.enabled and auth.verify_session(request.cookies.get(_SESSION_COOKIE_NAME))

    def _check_stream_token() -> Response | None:
        expected = mgr.effective_config().stream_token
        if not expected:
            return None
        if _has_admin_cookie():
            return None
        provided = request.args.get("token") or request.headers.get("X-Stream-Token") or ""
        if verify_stream_token(provided, expected):
            return None
        return Response(
            "Forbidden: invalid or missing stream token\n",
            status=403,
            mimetype="text/plain",
            headers=_no_cache_headers(),
        )

    def _allow_hidden_preview() -> bool:
        return request.args.get("preview") == "1" and _is_authenticated()

    def _effective_base_url() -> str:
        return get_base_url(mgr.effective_config())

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

    # ------------------------------------------------------------------
    # Player / Streaming / Relay / Subscription Endpoints
    # ------------------------------------------------------------------
    @flask_app.route("/relay/<slug>", methods=["GET", "HEAD", "OPTIONS"])
    def serve_relay(slug: str) -> Response:
        if request.method == "OPTIONS":
            return _cors_preflight_response()
        tok_err = _check_stream_token()
        if tok_err is not None:
            return tok_err
        if not _SLUG_RE.fullmatch(slug):
            abort(404)
        mgr.reload_if_changed(force=False)
        target = mgr.get_relay_target(slug, allow_hidden=_allow_hidden_preview())
        if target is None:
            abort(404)
        eff = mgr.effective_config()
        res = mgr.relay.open_upstream(
            slug,
            target["url"],
            user_agent=target["user_agent"],
            referer=target["referer"],
            range_header=request.headers.get("Range") or "",
            timeout=eff.http_proxy_timeout,
            method=request.method,
            token=eff.stream_token,
            bandwidth=mgr.bandwidth,
            count_bytes=(request.method != "HEAD"),
        )
        return Response(
            res["body"],
            status=res["status"],
            mimetype=res["mimetype"],
            headers=res["headers"],
        )

    @flask_app.route("/relay/<slug>/part", methods=["GET", "HEAD", "OPTIONS"])
    def serve_relay_part(slug: str) -> Response:
        if request.method == "OPTIONS":
            return _cors_preflight_response()
        tok_err = _check_stream_token()
        if tok_err is not None:
            return tok_err
        if not _SLUG_RE.fullmatch(slug):
            abort(404)
        mgr.reload_if_changed(force=False)
        target = mgr.get_relay_target(slug, allow_hidden=True)
        if target is None:
            abort(404)
        sub_url = mgr.relay.verify_sub_url(
            slug,
            request.args.get("u", ""),
            request.args.get("e", ""),
            request.args.get("s", ""),
        )
        if sub_url is None:
            return Response(
                "Forbidden: invalid or expired relay signature\n",
                status=403,
                mimetype="text/plain",
                headers=_no_cache_headers(),
            )
        eff = mgr.effective_config()
        res = mgr.relay.open_upstream(
            slug,
            sub_url,
            user_agent=target["user_agent"],
            referer=target["referer"],
            range_header=request.headers.get("Range") or "",
            timeout=eff.http_proxy_timeout,
            method=request.method,
            token=eff.stream_token,
            bandwidth=mgr.bandwidth,
            count_bytes=(request.method != "HEAD"),
        )
        return Response(
            res["body"],
            status=res["status"],
            mimetype=res["mimetype"],
            headers=res["headers"],
        )

    @flask_app.route("/<slug>/<filename>", methods=["GET", "HEAD", "OPTIONS"])
    def serve_file(slug: str, filename: str) -> Response:
        if request.method == "OPTIONS":
            return _cors_preflight_response()
        tok_err = _check_stream_token()
        if tok_err is not None:
            return tok_err

        if not _SLUG_RE.fullmatch(slug):
            abort(404)

        is_playlist = filename == "index.m3u8"
        is_segment = bool(_SEGMENT_RE.fullmatch(filename))
        if not (is_playlist or is_segment):
            abort(404)

        mgr.reload_if_changed(force=is_playlist)
        client_ip = get_client_ip()
        is_head = request.method == "HEAD"
        allow_hidden = _allow_hidden_preview()
        eff = mgr.effective_config()
        stream_tok = eff.stream_token

        if is_playlist:
            session, err = mgr.ensure_stream(slug, client_ip=client_ip, allow_hidden=allow_hidden)
            if err is not None or session is None:
                return Response(
                    f"Stream unavailable ({err or 502})\n",
                    status=err or 502,
                    mimetype="text/plain",
                    headers=_no_cache_headers(),
                )
            content, status = mgr.wait_for_playlist(
                session,
                count_bytes=not is_head,
                token=stream_tok,
                allow_hidden=allow_hidden,
            )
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

        opened = mgr.open_segment(
            slug,
            filename,
            client_ip=client_ip,
            count_bytes=not is_head,
            allow_hidden=_is_authenticated(),
        )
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

    def _playlist_response(body: bytes, *, fmt: str, filename: str) -> Response:
        ctype = "text/plain; charset=utf-8" if fmt == "txt" else "audio/x-mpegurl; charset=utf-8"
        headers = {
            "Content-Type": ctype,
            "Content-Length": str(len(body)),
            **_no_cache_headers(),
        }
        if request.args.get("download") in {"1", "true"}:
            headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return Response(body, status=200, headers=headers)

    @flask_app.route("/iptv.m3u")
    def serve_m3u() -> Response:
        tok_err = _check_stream_token()
        if tok_err is not None:
            return tok_err
        mgr.reload_if_changed(force=True)
        base_url = _effective_base_url()
        group_f = (request.args.get("group") or "").strip()
        source_f = (request.args.get("source") or "").strip()
        body = mgr.render_proxy_m3u_bytes(base_url, group_filter=group_f, source_filter=source_f, fmt="m3u")
        return _playlist_response(body, fmt="m3u", filename="iptv.m3u")

    @flask_app.route("/iptv.txt")
    def serve_txt() -> Response:
        tok_err = _check_stream_token()
        if tok_err is not None:
            return tok_err
        mgr.reload_if_changed(force=True)
        base_url = _effective_base_url()
        group_f = (request.args.get("group") or "").strip()
        source_f = (request.args.get("source") or "").strip()
        body = mgr.render_proxy_m3u_bytes(base_url, group_filter=group_f, source_filter=source_f, fmt="txt")
        return _playlist_response(body, fmt="txt", filename="iptv.txt")

    @flask_app.route("/sub/<sub_slug>.<fmt>")
    def serve_custom_subscription(sub_slug: str, fmt: str) -> Response:
        tok_err = _check_stream_token()
        if tok_err is not None:
            return tok_err
        fmt_low = fmt.lower()
        if fmt_low not in {"m3u", "txt"} or not _SLUG_RE.fullmatch(sub_slug):
            abort(404)
        mgr.reload_if_changed(force=True)
        sub = mgr.store.get_subscription_by_slug(sub_slug)
        if sub is None or not sub["enabled"]:
            abort(404)
        base_url = _effective_base_url()
        body = mgr.render_proxy_m3u_bytes(base_url, fmt=fmt_low, sub_config=sub)
        return _playlist_response(body, fmt=fmt_low, filename=f"{sub_slug}.{fmt_low}")

    @flask_app.route("/epg.xml")
    def serve_epg() -> Response:
        tok_err = _check_stream_token()
        if tok_err is not None:
            return tok_err
        if not mgr.effective_config().epg_proxy:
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

    # ------------------------------------------------------------------
    # Admin Authentication & Onboarding Wizard
    # ------------------------------------------------------------------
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
            "auth_source": auth.auth_source,
            "env_managed": auth.env_managed,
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
            is_https = _effective_base_url().startswith("https://")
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
            secure=_effective_base_url().startswith("https://"),
            samesite="Lax",
            path="/",
        )
        return resp

    @flask_app.route("/api/auth/password", methods=["POST"])
    def api_set_password() -> Response:
        payload = request.get_json(silent=True) or {}
        if auth.env_managed:
            return jsonify({
                "ok": False,
                "error": "当前密码由环境变量 ADMIN_PASSWORD 固定管理，请在 docker-compose.yml 中修改或移除该变量",
            }), 400

        current_pw = payload.get("current_password", "")
        new_pw = payload.get("new_password", "")
        if not isinstance(new_pw, str):
            return jsonify({"ok": False, "error": "密码格式无效"}), 400
        if new_pw and not new_pw.strip():
            return jsonify({"ok": False, "error": "密码不能全为空格"}), 400
        if new_pw and len(new_pw) < 4:
            return jsonify({"ok": False, "error": "新密码长度至少 4 位"}), 400
        if auth.enabled:
            if not isinstance(current_pw, str) or not auth.verify_raw_password(current_pw):
                return jsonify({"ok": False, "error": "当前密码不正确"}), 400

        cur_cookie = request.cookies.get(_SESSION_COOKIE_NAME)
        try:
            new_hash = auth.set_web_password(new_pw, keep_token=cur_cookie if new_pw else None)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

        mgr.save_web_password_hash(new_hash)
        log.info("Admin password %s via Web UI", "updated" if new_pw else "cleared")
        resp = jsonify({
            "ok": True,
            "auth_enabled": auth.enabled,
            "auth_source": auth.auth_source,
        })
        resp.headers["Cache-Control"] = "no-store"
        is_https = _effective_base_url().startswith("https://")
        if new_pw and not auth.verify_session(cur_cookie):
            tok, max_age = auth.issue_session(get_client_ip())
            resp.set_cookie(
                _SESSION_COOKIE_NAME,
                tok,
                max_age=max_age,
                httponly=True,
                secure=is_https,
                samesite="Lax",
                path="/",
            )
        elif not new_pw:
            resp.set_cookie(
                _SESSION_COOKIE_NAME,
                "",
                max_age=0,
                httponly=True,
                secure=is_https,
                samesite="Lax",
                path="/",
            )
        return resp

    @flask_app.route("/api/setup/complete", methods=["POST"])
    def api_setup_complete() -> Response:
        mgr.mark_setup_completed()
        return jsonify({"ok": True, "needs_setup": False})

    # ------------------------------------------------------------------
    # Overview / Ops / History / Logs
    # ------------------------------------------------------------------
    @flask_app.route("/api/status")
    def api_status() -> Response:
        mgr.reload_if_changed(force=False)
        st = mgr.health_status()
        st["effective_base_url"] = _effective_base_url()
        st["auth_enabled"] = auth.enabled
        st["auth_source"] = auth.auth_source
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

    @flask_app.route("/api/streams/<slug>/stop", methods=["POST"])
    def api_stop_stream(slug: str) -> Response:
        if not _SLUG_RE.fullmatch(slug):
            abort(404)
        stopped = mgr.stop_stream(slug, reason="manual stop")
        return jsonify({"slug": slug, "stopped": stopped})

    @flask_app.route("/api/reload", methods=["POST"])
    def api_reload() -> Response:
        mgr.reload_if_changed(force=True)
        mgr.rebuild_catalog()
        return jsonify({"ok": True, "channels": len(mgr.snapshot_channels())})

    @flask_app.route("/api/epg/refresh", methods=["POST"])
    def api_epg_refresh() -> Response:
        ok = mgr.epg.refresh(force=True)
        return jsonify({"ok": ok, "epg": mgr.epg.status()})

    @flask_app.route("/api/probe", methods=["POST"])
    def api_probe() -> Response:
        payload = request.get_json(silent=True) or {}
        raw_slugs = payload.get("slugs")
        include_hidden = parse_bool_value(payload.get("include_hidden", False))
        slugs: list[str] | None = None
        if isinstance(raw_slugs, list):
            slugs = [str(s) for s in raw_slugs if isinstance(s, str) and _SLUG_RE.fullmatch(s)]
        return jsonify(mgr.start_probe_job(slugs, include_hidden=include_hidden))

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

    @flask_app.route("/api/logs/clear", methods=["POST"])
    def api_logs_clear() -> Response:
        mgr.log_buffer.clear()
        return jsonify({"ok": True})

    # ------------------------------------------------------------------
    # Sources Management API
    # ------------------------------------------------------------------
    @flask_app.route("/api/sources", methods=["GET", "POST"])
    def api_sources() -> Response:
        mgr.reload_if_changed(force=False)
        if request.method == "GET":
            return jsonify({"sources": mgr.list_sources()})

        # POST: supports both JSON and multipart/form-data file upload
        try:
            if request.content_type and "multipart/form-data" in request.content_type.lower():
                form = request.form
                uploaded = request.files.get("file")
                raw_content = form.get("raw_content", "")
                default_name = ""
                if uploaded and uploaded.filename:
                    raw_bytes = uploaded.read()
                    raw_content = _decode_playlist_bytes(raw_bytes)
                    default_name = Path(uploaded.filename).stem
                raw_pri = (form.get("priority") or "").strip()
                data: dict[str, Any] = {
                    "name": form.get("name") or default_name or "上传播放源",
                    "source_type": form.get("source_type") or "upload",
                    "enabled": parse_bool_value(form.get("enabled", "true"), True),
                    "priority": int(raw_pri) if raw_pri else None,
                    "proxy_mode": form.get("proxy_mode") or "ffmpeg",
                    "url": form.get("url") or "",
                    "refresh_interval_hours": int(form.get("refresh_interval_hours") or 0),
                    "user_agent": form.get("user_agent") or "",
                    "referer": form.get("referer") or "",
                    "video_mode": form.get("video_mode") or "",
                    "audio_mode": form.get("audio_mode") or "",
                    "raw_content": raw_content,
                    "fetch_now": parse_bool_value(form.get("fetch_now", "true"), True),
                }
            else:
                payload = request.get_json(silent=True) or {}
                raw_pri = payload.get("priority")
                data = {
                    "name": payload.get("name", ""),
                    "source_type": payload.get("source_type", "upload"),
                    "enabled": parse_bool_value(payload.get("enabled", True), True),
                    "priority": int(raw_pri) if (raw_pri is not None and str(raw_pri).strip() != "") else None,
                    "proxy_mode": payload.get("proxy_mode", "ffmpeg"),
                    "url": payload.get("url", ""),
                    "refresh_interval_hours": int(payload.get("refresh_interval_hours") or 0),
                    "user_agent": payload.get("user_agent", ""),
                    "referer": payload.get("referer", ""),
                    "video_mode": payload.get("video_mode", ""),
                    "audio_mode": payload.get("audio_mode", ""),
                    "raw_content": payload.get("raw_content", ""),
                    "fetch_now": parse_bool_value(payload.get("fetch_now", True), True),
                }
            src = mgr.create_source(**data)
        except (TypeError, ValueError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "source": src}), 201

    @flask_app.route("/api/sources/reorder", methods=["POST"])
    def api_sources_reorder() -> Response:
        payload = request.get_json(silent=True) or {}
        ids = payload.get("source_ids")
        if not isinstance(ids, list):
            return jsonify({"ok": False, "error": "source_ids must be a list"}), 400
        sources = mgr.reorder_sources([str(x) for x in ids])
        return jsonify({"ok": True, "sources": sources})

    @flask_app.route("/api/sources/<source_id>", methods=["GET", "PUT", "DELETE"])
    def api_source_item(source_id: str) -> Response:
        if not _SLUG_RE.fullmatch(source_id):
            abort(404)
        if request.method == "GET":
            src = mgr.get_source(source_id, include_raw=True)
            if src is None:
                return jsonify({"ok": False, "error": "播放源不存在"}), 404
            return jsonify({"ok": True, "source": src})

        if request.method == "DELETE":
            try:
                deleted = mgr.delete_source(source_id)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            if not deleted:
                return jsonify({"ok": False, "error": "播放源不存在"}), 404
            return jsonify({"ok": True})

        # PUT
        if request.content_type and "multipart/form-data" in request.content_type.lower():
            patch: dict[str, Any] = dict(request.form)
            uploaded = request.files.get("file")
            if uploaded and uploaded.filename:
                patch["raw_content"] = _decode_playlist_bytes(uploaded.read())
        else:
            patch = request.get_json(silent=True) or {}
        try:
            updated = mgr.update_source(source_id, patch)
        except (TypeError, ValueError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if updated is None:
            return jsonify({"ok": False, "error": "播放源不存在"}), 404
        return jsonify({"ok": True, "source": updated})

    @flask_app.route("/api/sources/<source_id>/refresh", methods=["POST"])
    def api_source_refresh(source_id: str) -> Response:
        if not _SLUG_RE.fullmatch(source_id):
            abort(404)
        try:
            res = mgr.fetch_remote_source(source_id)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(res), (200 if res.get("ok") else 502)

    # ------------------------------------------------------------------
    # Channels Management API
    # ------------------------------------------------------------------
    @flask_app.route("/api/channels", methods=["GET", "POST"])
    def api_channels() -> Response:
        mgr.reload_if_changed(force=False)
        if request.method == "GET":
            base_url = _effective_base_url()
            include_hidden = parse_bool_value(request.args.get("include_hidden", "0"))
            source_id = (request.args.get("source_id") or "").strip()
            return jsonify({
                "channels": mgr.enriched_channels(base_url, include_hidden=include_hidden, source_id=source_id)
            })

        payload = request.get_json(silent=True) or {}
        try:
            res = mgr.add_manual_channels(
                name=str(payload.get("name") or ""),
                url=str(payload.get("url") or ""),
                group=str(payload.get("group") or ""),
                tvg_name=str(payload.get("tvg_name") or ""),
                tvg_logo=str(payload.get("tvg_logo") or ""),
                tvg_id=str(payload.get("tvg_id") or ""),
                user_agent=str(payload.get("user_agent") or ""),
                referer=str(payload.get("referer") or ""),
                proxy_mode=str(payload.get("proxy_mode") or ""),
                raw_text=str(payload.get("raw_text") or ""),
                source_id=payload.get("source_id"),
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(res), 201

    @flask_app.route("/api/channels/batch", methods=["POST"])
    def api_channels_batch() -> Response:
        payload = request.get_json(silent=True) or {}
        raw_slugs = payload.get("slugs")
        slugs = [str(s) for s in raw_slugs if isinstance(s, str)] if isinstance(raw_slugs, list) else None
        try:
            res = mgr.batch_update_channels(
                str(payload.get("action") or ""),
                slugs,
                group=str(payload.get("group") or ""),
                proxy_mode=str(payload.get("proxy_mode") or ""),
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(res)

    @flask_app.route("/api/channels/reorder", methods=["POST"])
    def api_channels_reorder() -> Response:
        payload = request.get_json(silent=True) or {}
        slugs = payload.get("slugs")
        if not isinstance(slugs, list):
            return jsonify({"ok": False, "error": "slugs must be a list"}), 400
        return jsonify(mgr.reorder_channels([str(s) for s in slugs]))

    @flask_app.route("/api/channels/<slug>", methods=["GET", "PUT", "DELETE"])
    def api_channel_item(slug: str) -> Response:
        if not _SLUG_RE.fullmatch(slug):
            abort(404)
        mgr.reload_if_changed(force=False)
        if request.method == "GET":
            detail = mgr.get_channel_detail(slug, _effective_base_url())
            if detail is None:
                return jsonify({"ok": False, "error": "频道不存在"}), 404
            return jsonify({"ok": True, "channel": detail})

        if request.method == "DELETE":
            res = mgr.delete_channel(slug)
            return jsonify(res), (200 if res.get("ok") else 404)

        payload = request.get_json(silent=True) or {}
        try:
            res = mgr.update_channel(slug, payload)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if res is None:
            return jsonify({"ok": False, "error": "频道不存在"}), 404
        return jsonify(res)

    # ------------------------------------------------------------------
    # Groups & Filter Rules API
    # ------------------------------------------------------------------
    @flask_app.route("/api/groups", methods=["GET", "POST"])
    def api_groups() -> Response:
        mgr.reload_if_changed(force=False)
        if request.method == "GET":
            return jsonify({"groups": mgr.list_groups_with_stats()})
        payload = request.get_json(silent=True) or {}
        try:
            row = mgr.create_group(
                str(payload.get("name") or ""),
                display_name=str(payload.get("display_name") or ""),
                enabled=parse_bool_value(payload.get("enabled", True), True),
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "group": row}), 201

    @flask_app.route("/api/groups/reorder", methods=["POST"])
    def api_groups_reorder() -> Response:
        payload = request.get_json(silent=True) or {}
        names = payload.get("names")
        if not isinstance(names, list):
            return jsonify({"ok": False, "error": "names must be a list"}), 400
        groups = mgr.reorder_groups([str(x) for x in names])
        return jsonify({"ok": True, "groups": groups})

    @flask_app.route("/api/groups/<path:group_name>", methods=["PUT", "DELETE"])
    def api_group_item(group_name: str) -> Response:
        if request.method == "DELETE":
            ok = mgr.delete_group(group_name)
            return jsonify({"ok": ok})
        payload = request.get_json(silent=True) or {}
        try:
            row = mgr.update_group(group_name, payload)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "group": row})

    @flask_app.route("/api/filters", methods=["GET", "POST"])
    def api_filters() -> Response:
        if request.method == "GET":
            return jsonify({"rules": mgr.list_filter_rules()})
        payload = request.get_json(silent=True) or {}
        try:
            rule = mgr.create_filter_rule(
                pattern=str(payload.get("pattern") or ""),
                match_field=str(payload.get("match_field") or "any"),
                is_regex=parse_bool_value(payload.get("is_regex", False)),
                enabled=parse_bool_value(payload.get("enabled", True), True),
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "rule": rule}), 201

    @flask_app.route("/api/filters/<int:rule_id>", methods=["PUT", "DELETE"])
    def api_filter_item(rule_id: int) -> Response:
        if request.method == "DELETE":
            ok = mgr.delete_filter_rule(rule_id)
            return jsonify({"ok": ok}), (200 if ok else 404)
        payload = request.get_json(silent=True) or {}
        try:
            rule = mgr.update_filter_rule(rule_id, payload)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if rule is None:
            return jsonify({"ok": False, "error": "规则不存在"}), 404
        return jsonify({"ok": True, "rule": rule})

    # ------------------------------------------------------------------
    # Custom Subscriptions API
    # ------------------------------------------------------------------
    @flask_app.route("/api/subscriptions", methods=["GET", "POST"])
    def api_subscriptions() -> Response:
        base_url = _effective_base_url()
        if request.method == "GET":
            eff = mgr.effective_config()
            tok_q = f"?token={quote(eff.stream_token, safe='')}" if eff.stream_token else ""
            return jsonify({
                "main": {
                    "m3u_url": f"{base_url}/iptv.m3u{tok_q}",
                    "txt_url": f"{base_url}/iptv.txt{tok_q}",
                    "epg_url": f"{base_url}/epg.xml{tok_q}" if eff.epg_proxy else mgr.upstream_epg_url(),
                    "token_enabled": bool(eff.stream_token),
                },
                "subscriptions": mgr.list_subscriptions(base_url),
            })
        payload = request.get_json(silent=True) or {}
        try:
            sub = mgr.create_subscription(payload)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "subscription": sub}), 201

    @flask_app.route("/api/subscriptions/<sub_id>", methods=["PUT", "DELETE"])
    def api_subscription_item(sub_id: str) -> Response:
        if not _SLUG_RE.fullmatch(sub_id):
            abort(404)
        if request.method == "DELETE":
            ok = mgr.delete_subscription(sub_id)
            return jsonify({"ok": ok}), (200 if ok else 404)
        payload = request.get_json(silent=True) or {}
        try:
            sub = mgr.update_subscription(sub_id, payload)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if sub is None:
            return jsonify({"ok": False, "error": "订阅方案不存在"}), 404
        return jsonify({"ok": True, "subscription": sub})

    # ------------------------------------------------------------------
    # Settings & Backup API
    # ------------------------------------------------------------------
    @flask_app.route("/api/settings", methods=["GET", "POST"])
    def api_settings() -> Response:
        if request.method == "GET":
            st = mgr.get_all_settings()
            st["auth_enabled"] = auth.enabled
            st["auth_source"] = auth.auth_source
            st["env_managed"] = auth.env_managed
            return jsonify(st)

        payload = request.get_json(silent=True) or {}
        try:
            res = mgr.update_settings(payload)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(res)

    @flask_app.route("/api/settings/token/generate", methods=["POST"])
    def api_generate_stream_token() -> Response:
        tok = secrets.token_urlsafe(18)
        res = mgr.update_settings({"stream_token": tok})
        return jsonify({"ok": True, "stream_token": tok, "persisted": res["persisted"]})

    @flask_app.route("/api/backup/export")
    def api_backup_export() -> Response:
        data = mgr.export_backup()
        body = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        return Response(
            body,
            status=200,
            mimetype="application/json; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="fntv-iptv-backup.json"',
                "Cache-Control": "no-store",
            },
        )

    @flask_app.route("/api/backup/import", methods=["POST"])
    def api_backup_import() -> Response:
        if request.content_type and "multipart/form-data" in request.content_type.lower():
            f = request.files.get("file")
            if f is None:
                return jsonify({"ok": False, "error": "请选择备份 JSON 文件"}), 400
            try:
                data = json.loads(f.read().decode("utf-8-sig"))
            except ValueError as exc:
                return jsonify({"ok": False, "error": f"JSON 解析失败: {exc}"}), 400
        else:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"ok": False, "error": "无效的备份数据"}), 400
        try:
            res = mgr.import_backup(data)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(res)

    # ------------------------------------------------------------------
    # Brand & Web Icon Root Endpoints
    # ------------------------------------------------------------------
    @flask_app.route("/favicon.ico")
    def serve_favicon() -> Response:
        return send_from_directory(
            _ICONS_DIR,
            "favicon.ico",
            mimetype="image/x-icon",
            max_age=86400,
        )

    @flask_app.route("/apple-touch-icon.png")
    def serve_apple_touch_icon() -> Response:
        return send_from_directory(
            _ICONS_DIR,
            "apple-touch-icon.png",
            mimetype="image/png",
            max_age=86400,
        )

    # ------------------------------------------------------------------
    # Web Dashboard Entry
    # ------------------------------------------------------------------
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
    has_auth = bool(cfg.admin_password or manager.get_web_password_hash())
    log.info(
        "Starting IPTV Manager & Proxy — %d channels (profile=%s, admin_auth=%s, stream_token=%s, "
        "max_concurrent=%d, idle_timeout=%.0fs, threads=%d, hwaccel=%s, max_height=%d, "
        "hls=%ds/%ds/ready=%d, stall=%.0fs, video=%s, audio=%s, epg_proxy=%s, auto_group=%s, auto_logo=%s)",
        channels_count,
        manager.playback_profile,
        "enabled" if has_auth else "disabled",
        "enabled" if eff_cfg.stream_token else "disabled",
        eff_cfg.max_concurrent,
        eff_cfg.idle_timeout,
        cfg.waitress_threads,
        manager._active_hwaccel_label(),
        eff_cfg.ffmpeg_max_height,
        eff_cfg.hls_init_time,
        eff_cfg.hls_time,
        eff_cfg.hls_ready_segments,
        eff_cfg.stall_timeout,
        eff_cfg.ffmpeg_video_mode,
        eff_cfg.ffmpeg_audio_mode,
        eff_cfg.epg_proxy,
        eff_cfg.auto_group,
        eff_cfg.auto_logo,
    )
    log.info("Listening on http://%s:%d", cfg.host, cfg.port)
    log.info("M3U endpoint: http://NAS_IP:%d/iptv.m3u", cfg.port)
    if eff_cfg.epg_proxy:
        log.info("EPG endpoint: http://NAS_IP:%d/epg.xml", cfg.port)

    try:
        server.run()
    finally:
        _cleanup_resources()


if __name__ == "__main__":
    main()
