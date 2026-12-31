from __future__ import annotations

import io
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as proxy_app  # noqa: E402


class FakePopen:
    """Controllable stand-in for subprocess.Popen."""

    _next_pid = 10000
    _registry: dict[int, FakePopen] = {}

    def __init__(
        self,
        cmd: list[str],
        *,
        exit_code: int | None = None,
        stdout_bytes: bytes = b"",
        stderr_bytes: bytes = b"",
        create_playlist: bool = False,
        playlist_delay: float = 0.0,
        playlist_body: bytes | None = None,
        segments: dict[str, bytes] | None = None,
    ) -> None:
        FakePopen._next_pid += 1
        self.pid = FakePopen._next_pid
        FakePopen._registry[self.pid] = self
        self.cmd = cmd
        self.returncode = exit_code
        self.stdout = io.BytesIO(stdout_bytes)
        self.stderr = io.BytesIO(stderr_bytes)
        self.terminated = False
        self.killed = False
        self.wait_calls = 0

        out_playlist = Path(cmd[-1])
        self.out_dir = out_playlist.parent
        seg_template = Path(cmd[cmd.index("-hls_segment_filename") + 1]).name
        first_seg_name = seg_template.replace("%03d", "000")
        second_seg_name = seg_template.replace("%03d", "001")
        self.first_seg_name = first_seg_name
        if playlist_body is None:
            playlist_body = (
                f"#EXTM3U\n#EXT-X-VERSION:3\n"
                f"#EXTINF:1.0,\n{first_seg_name}\n"
                f"#EXTINF:2.0,\n{second_seg_name}\n"
            ).encode("utf-8")
        if create_playlist:
            def _writer() -> None:
                if playlist_delay > 0:
                    time.sleep(playlist_delay)
                if self.returncode is None:
                    self.out_dir.mkdir(parents=True, exist_ok=True)
                    default_segs = {first_seg_name: b"TSDATA", second_seg_name: b"TSDATA2", "seg_000.ts": b"TSDATA"}
                    for name, payload in (segments or default_segs).items():
                        (self.out_dir / name).write_bytes(payload)
                    out_playlist.write_bytes(playlist_body)

            if playlist_delay > 0:
                threading.Thread(target=_writer, daemon=True).start()
            else:
                _writer()

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        if self.returncode is None:
            self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class TestImportAndConfig(unittest.TestCase):
    def test_import_has_no_cleanup_thread_side_effect(self) -> None:
        names = [t.name for t in threading.enumerate()]
        self.assertNotIn("hls-cleanup", names)

    def test_config_from_env_valid_and_invalid(self) -> None:
        env = {
            "M3U_PATH": "/custom/list.m3u",
            "PORT": "19999",
            "IDLE_TIMEOUT": "45",
            "MAX_CONCURRENT": "5",
            "WAITRESS_THREADS": "16",
            "FFMPEG_PRESET": "veryfast",
            "FFMPEG_CRF": "23",
            "FFMPEG_MAXRATE": "4000k",
            "FFMPEG_BUFSIZE": "8000k",
            "FFMPEG_THREADS": "0",
            "FFMPEG_DEINTERLACE": "false",
            "FFMPEG_LOW_LATENCY": "false",
            "FFMPEG_COPY_VIDEO": "true",
            "FFMPEG_AUDIO_MODE": "auto",
            "FFMPEG_HWACCEL": "none",
            "FFMPEG_HWDECODE": "none",
            "FFMPEG_SCALE": "1280:-2",
            "FFMPEG_MAX_HEIGHT": "720",
            "HLS_TIME": "4",
            "HLS_INIT_TIME": "2",
            "EPG_URL": "",
            "EPG_PROXY": "false",
            "EPG_CACHE_TTL": "3600",
            "AUTO_GROUP": "false",
            "AUTO_LOGO": "false",
            "LOGO_URL_TEMPLATE": "https://img.example/{name}.png",
            "PROBE_CONCURRENCY": "4",
            "LOG_BUFFER_SIZE": "500",
            "PUBLIC_BASE_URL": "https://tv.example.com/",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = proxy_app.Config.from_env()

        self.assertEqual(cfg.m3u_path, "/custom/list.m3u")
        self.assertEqual(cfg.port, 19999)
        self.assertEqual(cfg.idle_timeout, 45.0)
        self.assertEqual(cfg.max_concurrent, 5)
        self.assertEqual(cfg.waitress_threads, 16)
        self.assertEqual(cfg.ffmpeg_preset, "veryfast")
        self.assertEqual(cfg.ffmpeg_crf, 23)
        self.assertEqual(cfg.ffmpeg_maxrate, "4000k")
        self.assertEqual(cfg.ffmpeg_bufsize, "8000k")
        self.assertEqual(cfg.ffmpeg_threads, 0)
        self.assertFalse(cfg.ffmpeg_deinterlace)
        self.assertFalse(cfg.ffmpeg_low_latency)
        self.assertTrue(cfg.ffmpeg_copy_video)
        self.assertEqual(cfg.ffmpeg_video_mode, "copy")
        self.assertEqual(cfg.ffmpeg_audio_mode, "auto")
        self.assertEqual(cfg.ffmpeg_hwaccel, "none")
        self.assertEqual(cfg.ffmpeg_hwdecode, "none")
        self.assertEqual(cfg.ffmpeg_scale, "1280:-2")
        self.assertEqual(cfg.ffmpeg_max_height, 720)
        self.assertEqual(cfg.hls_time, 4)
        self.assertEqual(cfg.hls_init_time, 2)
        self.assertEqual(cfg.epg_url, "")
        self.assertFalse(cfg.epg_proxy)
        self.assertEqual(cfg.epg_cache_ttl, 3600.0)
        self.assertFalse(cfg.auto_group)
        self.assertFalse(cfg.auto_logo)
        self.assertEqual(cfg.logo_url_template, "https://img.example/{name}.png")
        self.assertEqual(cfg.probe_concurrency, 4)
        self.assertEqual(cfg.log_buffer_size, 500)
        self.assertEqual(cfg.public_base_url, "https://tv.example.com")

        bad_env = {
            "PORT": "not-a-number",
            "MAX_CONCURRENT": "0",
            "FFMPEG_CRF": "99",
            "FFMPEG_DEINTERLACE": "maybe",
            "FFMPEG_HWACCEL": "cuda",
            "FFMPEG_HWDECODE": "nvdec",
            "FFMPEG_SCALE": "1280;rm -rf /",
            "FFMPEG_MAX_HEIGHT": "100",
            "LOGO_URL_TEMPLATE": "https://img.example/no-placeholder.png",
            "PROBE_CONCURRENCY": "99",
            "WAITRESS_THREADS": "1",
        }
        with mock.patch.dict(os.environ, bad_env, clear=True):
            cfg2 = proxy_app.Config.from_env()

        self.assertEqual(cfg2.port, 18888)
        self.assertEqual(cfg2.max_concurrent, 1)
        self.assertEqual(cfg2.ffmpeg_crf, 51)
        self.assertTrue(cfg2.ffmpeg_deinterlace)
        self.assertEqual(cfg2.ffmpeg_hwaccel, "auto")
        self.assertEqual(cfg2.ffmpeg_hwdecode, "auto")
        self.assertEqual(cfg2.ffmpeg_scale, "")
        self.assertEqual(cfg2.ffmpeg_max_height, 240)
        self.assertEqual(cfg2.logo_url_template, "")
        self.assertEqual(cfg2.probe_concurrency, 8)
        self.assertEqual(cfg2.waitress_threads, 4)

    def test_configure_logging_includes_date_and_time(self) -> None:
        import logging
        import re

        root = logging.getLogger()
        orig_handlers = list(root.handlers)
        orig_level = root.level
        buf = io.StringIO()
        try:
            for h in orig_handlers:
                root.removeHandler(h)
            with mock.patch.object(proxy_app.sys, "stdout", buf):
                proxy_app._configure_logging("INFO")
                proxy_app.log.info("Listening on http://0.0.0.0:18888")
                logging.getLogger("waitress").info("Serving on http://0.0.0.0:18888")
        finally:
            for h in list(root.handlers):
                root.removeHandler(h)
                h.close()
            for h in orig_handlers:
                root.addHandler(h)
            root.setLevel(orig_level)

        lines = buf.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 2)
        ts_re = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} INFO ")
        self.assertRegex(lines[0], ts_re)
        self.assertIn("Listening on http://0.0.0.0:18888", lines[0])
        self.assertRegex(lines[1], ts_re)
        self.assertIn("Serving on http://0.0.0.0:18888", lines[1])


class TestM3UParserAndGenerator(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_m3u_handles_bom_directives_commas_and_protocols(self) -> None:
        m3u = self.root / "channels.m3u"
        content = (
            '\ufeff#EXTINF:-1 tvg-id="1" tvg-name="CCTV-1" tvg-logo="http://a/1,2.png" group-title="央视",CCTV-1,高清\n'
            "#EXTVLCOPT:network-caching=1000\n"
            "\n"
            "RTSP://10.0.0.1/ch1\n"
            '#EXTINF:-1 tvg-name="NoCommaFallback" tvg-logo="http://a/3,4.png"\n'
            "#EXTGRP:卫视频道\n"
            "https://10.0.0.2/live.m3u8\n"
            "#EXTINF:-1,BadScheme\n"
            "mms://unsupported/stream\n"
            "rtsp://orphan/no-extinf\n"
            "#EXTINF:-1,MulticastRTP\n"
            "#KODIPROP:inputstream=inputstream.adaptive\n"
            "rtp://239.0.0.1:1234\n"
            "#EXTINF:-1,HTTPStream\n"
            "HTTP://10.0.0.3/live.ts\n"
            "#EXTINF:-1,DuplicateURL\n"
            "RTSP://10.0.0.1/ch1\n"
        )
        m3u.write_text(content, encoding="utf-8")

        channels, source_epg = proxy_app.parse_m3u(m3u)
        self.assertIsNone(source_epg)
        self.assertEqual(len(channels), 5)

        ch0 = channels[0]
        self.assertEqual(ch0["name"], "CCTV-1,高清")
        self.assertEqual(ch0["extras"]["tvg-id"], "1")
        self.assertEqual(ch0["extras"]["tvg-logo"], "http://a/1,2.png")
        self.assertEqual(ch0["url"], "RTSP://10.0.0.1/ch1")

        ch1 = channels[1]
        self.assertEqual(ch1["name"], "NoCommaFallback")
        self.assertEqual(ch1["extras"]["group-title"], "卫视频道")
        self.assertEqual(ch1["url"], "https://10.0.0.2/live.m3u8")

        self.assertEqual(channels[2]["name"], "MulticastRTP")
        self.assertEqual(channels[2]["url"], "rtp://239.0.0.1:1234")
        self.assertEqual(channels[3]["url"], "HTTP://10.0.0.3/live.ts")

        # Duplicate URL gets distinct deterministic suffix
        self.assertEqual(channels[4]["slug"], f"{ch0['slug']}_2")

    def test_parse_m3u_extracts_epg_and_keeps_slugs_stable(self) -> None:
        m3u1 = self.root / "v1.m3u"
        m3u1.write_text(
            '#EXTM3U x-tvg-url="http://custom.epg/e.xml"\n'
            "#EXTINF:-1,Ch1\nrtsp://10.0.0.1/1\n"
            "#EXTINF:-1,Ch2\nrtsp://10.0.0.1/2\n",
            encoding="utf-8",
        )
        m3u2 = self.root / "v2.m3u"
        m3u2.write_text(
            "#EXTM3U\n"
            "#EXTINF:-1,Ch2\nrtsp://10.0.0.1/2\n",
            encoding="utf-8",
        )

        ch_v1, epg1 = proxy_app.parse_m3u(m3u1)
        ch_v2, _ = proxy_app.parse_m3u(m3u2)
        self.assertEqual(epg1, "http://custom.epg/e.xml")
        self.assertEqual(ch_v1[1]["slug"], ch_v2[0]["slug"])

    def test_generate_proxy_m3u_formatting_and_tvg_id(self) -> None:
        channels = [
            {
                "slug": "ch_12345678",
                "name": "CCTV-1,高清",
                "url": "rtsp://10.0.0.1/1",
                "extras": {
                    "tvg-id": "1",
                    "tvg-name": "CCTV-1",
                    "tvg-logo": "http://logo/1.png",
                    "group-title": "央视",
                },
            }
        ]
        out = proxy_app.generate_proxy_m3u(channels, "https://tv.example.com", proxy_app.DEFAULT_EPG_URL)
        lines = out.splitlines()
        self.assertEqual(lines[0], '#EXTM3U x-tvg-url="http://epg.51zmt.top:8000/e.xml"')
        self.assertEqual(
            lines[1],
            '#EXTINF:-1 tvg-id="1" tvg-name="CCTV-1" tvg-logo="http://logo/1.png" group-title="央视",CCTV-1,高清',
        )
        self.assertNotIn(" ,", lines[1])
        self.assertEqual(lines[2], "https://tv.example.com/ch_12345678/index.m3u8")

        out_no_epg = proxy_app.generate_proxy_m3u(channels, "http://127.0.0.1:18888", "")
        self.assertEqual(out_no_epg.splitlines()[0], "#EXTM3U")


class TestFFmpegCommandBuilder(unittest.TestCase):
    def test_rtsp_cmd_flags(self) -> None:
        cfg = proxy_app.Config(ffmpeg_scale="1280:-2")
        cmd = proxy_app.build_ffmpeg_cmd("rtsp://10.0.0.1/live", Path("/tmp/hls/s1"), cfg, session_gen=7)
        self.assertIn("-fflags", cmd)
        self.assertEqual(cmd[cmd.index("-fflags") + 1], "+discardcorrupt")
        self.assertNotIn("+nobuffer", cmd)
        self.assertIn("-thread_queue_size", cmd)
        self.assertEqual(cmd[cmd.index("-thread_queue_size") + 1], "512")
        self.assertIn("-rtsp_transport", cmd)
        self.assertIn("-timeout", cmd)
        self.assertNotIn("-rw_timeout", cmd)
        self.assertNotIn("-rtsp_flags", cmd)
        self.assertIn("-pix_fmt", cmd)
        self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], "yuv420p")
        self.assertIn("-tune", cmd)
        self.assertEqual(cmd[cmd.index("-tune") + 1], "zerolatency")
        self.assertIn("-g", cmd)
        self.assertEqual(cmd[cmd.index("-g") + 1], "50")
        self.assertIn("-force_key_frames", cmd)
        self.assertEqual(
            cmd[cmd.index("-force_key_frames") + 1],
            "expr:if(isnan(prev_forced_t),1,gte(t,prev_forced_t+if(eq(n_forced,1),1,3)))",
        )
        self.assertIn("-ac", cmd)
        self.assertEqual(cmd[cmd.index("-ac") + 1], "2")
        self.assertIn("-sn", cmd)
        self.assertIn("-dn", cmd)
        self.assertIn("-vf", cmd)
        self.assertEqual(cmd[cmd.index("-vf") + 1], "bwdif=mode=send_frame:parity=auto:deint=interlaced,scale=1280:-2")
        self.assertIn("-maxrate", cmd)
        self.assertIn("-bufsize", cmd)
        self.assertNotIn("-muxdelay", cmd)
        self.assertNotIn("-muxpreload", cmd)
        self.assertIn("-avoid_negative_ts", cmd)
        self.assertEqual(cmd[cmd.index("-avoid_negative_ts") + 1], "make_non_negative")
        self.assertTrue(cmd[cmd.index("-hls_segment_filename") + 1].endswith("seg_7_%03d.ts"))

        hls_flags = cmd[cmd.index("-hls_flags") + 1]
        self.assertNotIn("append_list", hls_flags)
        self.assertIn("delete_segments", hls_flags)
        self.assertIn("omit_endlist", hls_flags)
        self.assertIn("temp_file", hls_flags)
        self.assertIn("independent_segments", hls_flags)

    def test_vaapi_cmd_flags(self) -> None:
        cfg = proxy_app.Config(ffmpeg_hwaccel="vaapi", ffmpeg_maxrate="5000k", ffmpeg_bufsize="10000k")
        cmd = proxy_app.build_ffmpeg_cmd("rtsp://10.0.0.1/live", Path("/tmp/hls/v1"), cfg, video_backend="vaapi")
        self.assertIn("-vaapi_device", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "h264_vaapi")
        self.assertIn("format=nv12,hwupload", cmd[cmd.index("-vf") + 1])
        self.assertIn("-rc_mode", cmd)
        self.assertEqual(cmd[cmd.index("-rc_mode") + 1], "VBR")
        self.assertEqual(cmd[cmd.index("-b:v") + 1], "3000k")
        self.assertEqual(cmd[cmd.index("-maxrate") + 1], "5000k")
        self.assertIn("-bf", cmd)
        for sw_only in ("-preset", "-crf", "-pix_fmt", "-tune"):
            self.assertNotIn(sw_only, cmd)

        cfg_cqp = proxy_app.Config(ffmpeg_hwaccel="vaapi", ffmpeg_maxrate="", ffmpeg_crf=22)
        cmd_cqp = proxy_app.build_ffmpeg_cmd("rtsp://10.0.0.1/live", Path("/tmp/hls/v2"), cfg_cqp, video_backend="vaapi")
        self.assertIn("-qp", cmd_cqp)
        self.assertEqual(cmd_cqp[cmd_cqp.index("-qp") + 1], "22")
        self.assertNotIn("-rc_mode", cmd_cqp)

    def test_http_https_and_copy_video_cmd(self) -> None:
        cfg = proxy_app.Config(ffmpeg_copy_video=True, ffmpeg_deinterlace=True)
        for url in ("http://10.0.0.1/a.ts", "https://10.0.0.1/a.m3u8", "rtp://239.0.0.1:1234"):
            cmd = proxy_app.build_ffmpeg_cmd(url, Path("/tmp/hls/s2"), cfg, copy_audio=True)
            self.assertNotIn("-rtsp_transport", cmd)
            self.assertNotIn("-timeout", cmd)
            self.assertIn("-rw_timeout", cmd)
            self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
            self.assertEqual(cmd[cmd.index("-c:a") + 1], "copy")
            for forbidden in ("-vf", "-preset", "-crf", "-pix_fmt", "-g", "-force_key_frames", "-maxrate", "-bufsize", "-tune"):
                self.assertNotIn(forbidden, cmd)


class TestProxyManagerAndRoutes(unittest.TestCase):
    def setUp(self) -> None:
        FakePopen._registry.clear()

        def fake_killpg(pgid: int, sig: int) -> None:
            proc = FakePopen._registry.get(pgid)
            if proc is None:
                raise ProcessLookupError(pgid)
            if sig == getattr(proxy_app.signal, "SIGKILL", 9):
                proc.kill()
            else:
                proc.terminate()

        self._killpg_patcher = mock.patch.object(proxy_app.os, "killpg", side_effect=fake_killpg, create=True)
        self._killpg_patcher.start()
        self.addCleanup(self._killpg_patcher.stop)

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.m3u = self.root / "iptv_channels.m3u"
        self.hls = self.root / "hls"
        self.m3u.write_text(
            '#EXTM3U x-tvg-url="http://src.epg/e.xml"\n'
            '#EXTINF:-1 tvg-id="c1" tvg-name="CCTV-1" group-title="央视",CCTV-1\n'
            "rtsp://10.0.0.1/ch1\n"
            '#EXTINF:-1 tvg-id="c2" tvg-name="CCTV-2" group-title="央视",CCTV-2\n'
            "rtsp://10.0.0.1/ch2\n"
            '#EXTINF:-1 tvg-id="c3" tvg-name="CCTV-3" group-title="央视",CCTV-3\n'
            "http://10.0.0.1/ch3.ts\n"
            '#EXTINF:-1 tvg-id="c4" tvg-name="CCTV-4" group-title="央视",CCTV-4\n'
            "rtsp://10.0.0.1/ch4\n",
            encoding="utf-8",
        )
        self.cfg = proxy_app.Config(
            m3u_path=str(self.m3u),
            hls_dir=self.hls,
            idle_timeout=30.0,
            max_concurrent=3,
            wait_playlist_timeout=0.6,
            dead_source_cooldown=5.0,
        )
        self.mgr = proxy_app.ProxyManager(self.cfg)
        self.mgr.reload_if_changed()
        self.slugs = [ch["slug"] for ch in self.mgr.snapshot_channels()]
        self.flask_app = proxy_app.create_app(self.mgr)
        self.client = self.flask_app.test_client()

    def tearDown(self) -> None:
        self.mgr.shutdown()
        self.tmp.cleanup()

    def test_m3u_route_headers_and_forwarded_edge_cases(self) -> None:
        resp = self.client.get(
            "/iptv.m3u",
            headers={
                "X-Forwarded-Proto": "https, http",
                "X-Forwarded-Host": "tv.example.com, 192.168.1.2:18888",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("charset=utf-8", resp.headers["Content-Type"].lower())
        self.assertIn("no-cache", resp.headers["Cache-Control"])
        self.assertEqual(resp.headers["Access-Control-Allow-Origin"], "*")
        text = resp.get_data(as_text=True)
        # Default EPG_PROXY=true points x-tvg-url to local /epg.xml proxy
        self.assertIn('#EXTM3U x-tvg-url="https://tv.example.com/epg.xml"', text)
        self.assertIn(f"https://tv.example.com/{self.slugs[0]}/index.m3u8", text)

        # When EPG_PROXY=false, upstream source EPG URL is passed through verbatim
        mgr_direct_epg = proxy_app.ProxyManager(
            proxy_app.Config(m3u_path=str(self.m3u), hls_dir=self.hls, epg_proxy=False)
        )
        mgr_direct_epg.reload_if_changed()
        try:
            resp_direct = proxy_app.create_app(mgr_direct_epg).test_client().get(
                "/iptv.m3u",
                headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "tv.example.com"},
            )
            self.assertIn('#EXTM3U x-tvg-url="http://src.epg/e.xml"', resp_direct.get_data(as_text=True))
        finally:
            mgr_direct_epg.shutdown()

        # Empty or malformed forwarded headers must fall back cleanly
        for bad_headers in (
            {"X-Forwarded-Proto": "", "X-Forwarded-Host": "   "},
            {"X-Forwarded-Proto": "javascript", "X-Forwarded-Host": "evil.com/inject"},
        ):
            resp_bad = self.client.get("/iptv.m3u", headers=bad_headers)
            text_bad = resp_bad.get_data(as_text=True)
            self.assertNotIn(":///", text_bad)
            self.assertNotIn("evil.com", text_bad)
            self.assertIn(f"http://localhost/{self.slugs[0]}/index.m3u8", text_bad)

    def test_missing_or_directory_m3u_does_not_crash(self) -> None:
        dir_m3u = self.root / "dir_instead_of_file.m3u"
        dir_m3u.mkdir()
        mgr_dir = proxy_app.ProxyManager(proxy_app.Config(m3u_path=str(dir_m3u), hls_dir=self.hls))
        mgr_dir.reload_if_changed()
        self.assertEqual(mgr_dir.snapshot_channels(), [])

        mgr_missing = proxy_app.ProxyManager(
            proxy_app.Config(m3u_path=str(self.root / "missing.m3u"), hls_dir=self.hls)
        )
        mgr_missing.reload_if_changed()
        self.assertEqual(mgr_missing.snapshot_channels(), [])

    def test_serve_file_validation_order_and_path_safety(self) -> None:
        spawned: list[list[str]] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            spawned.append(cmd)
            return FakePopen(cmd, create_playlist=True)

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            # Invalid filenames must 404 BEFORE starting ffmpeg
            for bad in (
                f"/{self.slugs[0]}/nonexistent.txt",
                f"/{self.slugs[0]}/index.m3u8.tmp",
                f"/{self.slugs[0]}/..%5capp.py",
                f"/{self.slugs[0]}/seg_000.ts",  # segment with no active stream must NOT spawn ffmpeg
                "/bad..slug/index.m3u8",
                "/unknown_slug/index.m3u8",
            ):
                r = self.client.get(bad)
                self.assertEqual(r.status_code, 404, msg=f"expected 404 for {bad}")
            self.assertEqual(len(spawned), 0)

            # Requesting valid index.m3u8 spawns once and serves playlist + segment
            r_m3u8 = self.client.get(f"/{self.slugs[0]}/index.m3u8")
            self.assertEqual(r_m3u8.status_code, 200)
            self.assertIn("no-store", r_m3u8.headers["Cache-Control"])
            self.assertEqual(r_m3u8.headers["Access-Control-Allow-Origin"], "*")
            self.assertEqual(len(spawned), 1)

            r_ts = self.client.get(f"/{self.slugs[0]}/seg_1_000.ts")
            self.assertEqual(r_ts.status_code, 200)
            self.assertEqual(r_ts.data, b"TSDATA")
            self.assertEqual(r_ts.headers["Content-Length"], "6")
            self.assertIn("immutable", r_ts.headers["Cache-Control"])
            self.assertEqual(len(spawned), 1)

            # Missing segment returns 404 (not 500) and does not respawn
            r_missing_ts = self.client.get(f"/{self.slugs[0]}/seg_999.ts")
            self.assertEqual(r_missing_ts.status_code, 404)
            self.assertEqual(len(spawned), 1)

    def test_dead_proc_reaped_before_eviction_and_health(self) -> None:
        procs: dict[str, FakePopen] = {}

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            p = FakePopen(cmd, create_playlist=True)
            procs[cmd[cmd.index("-i") + 1]] = p
            return p

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            for slug in self.slugs[:3]:
                self.assertEqual(self.client.get(f"/{slug}/index.m3u8").status_code, 200)

            # Simulate channel 3's ffmpeg exiting unexpectedly
            dead_proc = procs["http://10.0.0.1/ch3.ts"]
            dead_proc.returncode = 1

            # /health must reap the dead process and report 2, not 3
            h = self.client.get("/health").get_json()
            self.assertEqual(h["active_streams"], 2)
            self.assertEqual(h["channels"], 4)
            # Dead proc must NOT receive kill/terminate signal (PID reuse protection)
            self.assertFalse(dead_proc.terminated)
            self.assertFalse(dead_proc.killed)

            # Starting channel 4 must NOT evict live channel 1 or 2
            self.assertEqual(self.client.get(f"/{self.slugs[3]}/index.m3u8").status_code, 200)
            self.assertFalse(procs["rtsp://10.0.0.1/ch1"].terminated)
            self.assertFalse(procs["rtsp://10.0.0.1/ch2"].terminated)

    def test_hot_reload_stops_removed_channel_and_preserves_other_channels(self) -> None:
        procs: dict[str, FakePopen] = {}

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            p = FakePopen(cmd, create_playlist=True)
            procs[cmd[cmd.index("-i") + 1]] = p
            return p

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            self.assertEqual(self.client.get(f"/{self.slugs[0]}/index.m3u8").status_code, 200)
            self.assertEqual(self.client.get(f"/{self.slugs[1]}/index.m3u8").status_code, 200)
            out_dir_ch1 = procs["rtsp://10.0.0.1/ch1"].out_dir
            self.assertTrue(out_dir_ch1.exists())

            # Atomic replace removing ch1 (also tests inode change detection)
            tmp_m3u = self.root / "iptv_channels.m3u.new"
            tmp_m3u.write_text(
                "#EXTM3U\n"
                "#EXTINF:-1,CCTV-2\n"
                "rtsp://10.0.0.1/ch2\n",
                encoding="utf-8",
            )
            os.replace(tmp_m3u, self.m3u)

            # ch2 stays alive without restart or cross-talk; ch1 is terminated and cleaned up
            self.assertEqual(self.client.get(f"/{self.slugs[1]}/index.m3u8").status_code, 200)
            self.assertTrue(procs["rtsp://10.0.0.1/ch1"].terminated)
            self.assertFalse(procs["rtsp://10.0.0.1/ch2"].terminated)
            self.assertFalse(out_dir_ch1.exists())
            self.assertEqual(self.client.get(f"/{self.slugs[0]}/index.m3u8").status_code, 404)

    def test_dead_source_returns_502_with_cooldown_and_stderr_logging(self) -> None:
        spawn_count = 0

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            nonlocal spawn_count
            spawn_count += 1
            return FakePopen(cmd, exit_code=1, stderr_bytes=b"Connection refused\n", create_playlist=False)

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            with self.assertLogs("iptv", level="WARNING") as cm:
                r1 = self.client.get(f"/{self.slugs[0]}/index.m3u8")
            self.assertEqual(r1.status_code, 502)
            self.assertEqual(spawn_count, 1)
            self.assertTrue(any("Connection refused" in line for line in cm.output))

            # Immediate retry during cooldown returns 502 without respawning ffmpeg
            r2 = self.client.get(f"/{self.slugs[0]}/index.m3u8")
            self.assertEqual(r2.status_code, 502)
            self.assertEqual(spawn_count, 1)

    def test_timeout_returns_504_and_cleans_up_dir(self) -> None:
        created: list[FakePopen] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            p = FakePopen(cmd, create_playlist=False)
            created.append(p)
            return p

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            r = self.client.get(f"/{self.slugs[0]}/index.m3u8")
            self.assertEqual(r.status_code, 504)
            self.assertTrue(created[0].terminated)
            self.assertFalse(created[0].out_dir.exists())

    def test_evicted_waiter_returns_503_immediately(self) -> None:
        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            # Never writes playlist; stays alive
            return FakePopen(cmd, create_playlist=False)

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            session, err = self.mgr.ensure_stream(self.slugs[0])
            self.assertIsNone(err)
            assert session is not None

            def evict_soon() -> None:
                time.sleep(0.1)
                with self.mgr._lock:
                    self.mgr._procs.pop(self.slugs[0], None)

            t = threading.Thread(target=evict_soon, daemon=True)
            t.start()
            t0 = time.monotonic()
            content, status = self.mgr.wait_for_playlist(session)
            elapsed = time.monotonic() - t0
            t.join(timeout=1.0)

            self.assertIsNone(content)
            self.assertEqual(status, 503)
            self.assertLess(elapsed, 0.5)

    def test_idle_cleanup_removes_session_dir_and_late_ts_does_not_respawn(self) -> None:
        created: list[FakePopen] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            p = FakePopen(cmd, create_playlist=True)
            created.append(p)
            return p

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            self.assertEqual(self.client.get(f"/{self.slugs[0]}/index.m3u8").status_code, 200)
            session = self.mgr._procs[self.slugs[0]]
            # Even if idle_timeout just elapsed before cleanup loop ran, fetching seg_000.ts refreshes access
            session.last_access = time.monotonic() - 35.0
            r_ts = self.client.get(f"/{self.slugs[0]}/seg_000.ts")
            self.assertEqual(r_ts.status_code, 200)
            self.assertEqual(r_ts.data, b"TSDATA")
            self.assertEqual(len(created), 1)

            # After genuine idle cleanup, dir is gone and subsequent .ts returns 404 without spawning
            session.last_access = time.monotonic() - 35.0
            self.mgr.cleanup_idle()
            self.assertTrue(created[0].terminated)
            self.assertFalse(created[0].out_dir.exists())

            r_ts2 = self.client.get(f"/{self.slugs[0]}/seg_000.ts")
            self.assertEqual(r_ts2.status_code, 404)
            self.assertEqual(len(created), 1)

    def test_concurrent_reload_and_requests_no_500(self) -> None:
        errors: list[Exception] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            return FakePopen(cmd, create_playlist=True)

        def reloader() -> None:
            for i in range(15):
                try:
                    tmp_file = self.root / f"m3u_{i}.tmp"
                    if i % 2 == 0:
                        tmp_file.write_text("#EXTM3U\n#EXTINF:-1,C1\nrtsp://10.0.0.1/ch1\n", encoding="utf-8")
                    else:
                        tmp_file.write_text("#EXTM3U\n#EXTINF:-1,C2\nrtsp://10.0.0.1/ch2\n", encoding="utf-8")
                    for _attempt in range(5):
                        try:
                            os.replace(tmp_file, self.m3u)
                            break
                        except PermissionError:
                            time.sleep(0.01)
                    self.mgr.reload_if_changed()
                except Exception as exc:
                    errors.append(exc)

        def requester(slug: str) -> None:
            local_client = self.flask_app.test_client()
            for _ in range(20):
                try:
                    r = local_client.get(f"/{slug}/index.m3u8")
                    self.assertIn(r.status_code, {200, 404, 502, 503})
                except Exception as exc:
                    errors.append(exc)

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            threads = [
                threading.Thread(target=reloader),
                threading.Thread(target=requester, args=(self.slugs[0],)),
                threading.Thread(target=requester, args=(self.slugs[1],)),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

        self.assertEqual(errors, [])

    def test_mark_stopping_unblocks_wait_and_cleanup_is_idempotent(self) -> None:
        created: list[FakePopen] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            p = FakePopen(cmd, create_playlist=False)
            created.append(p)
            return p

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            session, err = self.mgr.ensure_stream(self.slugs[0])
            self.assertIsNone(err)
            assert session is not None

            def trigger_stop() -> None:
                time.sleep(0.08)
                self.mgr.mark_stopping()

            t = threading.Thread(target=trigger_stop, daemon=True)
            t.start()
            t0 = time.monotonic()
            content, status = self.mgr.wait_for_playlist(session)
            elapsed = time.monotonic() - t0
            t.join(timeout=1.0)

            self.assertIsNone(content)
            self.assertEqual(status, 503)
            self.assertLess(elapsed, 0.4)

            self.mgr.shutdown()
            self.mgr._terminate_session(session, reason="second call")
            self.assertEqual(created[0].wait_calls, 1)
            self.assertFalse(created[0].out_dir.exists())

    def test_posix_signal_proc_uses_killpg_only_when_alive(self) -> None:
        alive = FakePopen(["ffmpeg", "-i", "rtsp://x", "-hls_segment_filename", "/tmp/seg_%03d.ts", "/tmp/index.m3u8"])
        dead = FakePopen(
            ["ffmpeg", "-i", "rtsp://x", "-hls_segment_filename", "/tmp/seg_%03d.ts", "/tmp/index.m3u8"],
            exit_code=1,
        )
        with mock.patch.object(proxy_app.os, "name", "posix"):
            proxy_app.ProxyManager._signal_proc(alive, force=False)
            proxy_app.ProxyManager._signal_proc(dead, force=False)
        self.assertTrue(alive.terminated)
        self.assertFalse(dead.terminated)
        self.assertFalse(dead.killed)

    def test_prepare_hls_dir_cleans_stale_entries(self) -> None:
        stale_dir = self.hls / "old_session"
        stale_dir.mkdir(parents=True)
        (stale_dir / "seg_000.ts").write_bytes(b"stale")
        stale_file = self.hls / "stray.tmp"
        stale_file.write_bytes(b"x")

        self.mgr.prepare_hls_dir()
        self.assertTrue(self.hls.exists())
        self.assertEqual(list(self.hls.iterdir()), [])

    def test_vaapi_auto_fallback_and_preserve_on_dead_source(self) -> None:
        # Case A: VAAPI device error -> vaapi_full -> vaapi -> software libx264 in same request
        seen_attempts: list[tuple[str, bool]] = []

        def fake_popen_vaapi_fail(cmd: list[str], **_kwargs: object) -> FakePopen:
            vcodec = cmd[cmd.index("-c:v") + 1]
            has_hwdec = "-hwaccel" in cmd
            seen_attempts.append((vcodec, has_hwdec))
            if vcodec == "h264_vaapi":
                return FakePopen(cmd, exit_code=1, stderr_bytes=b"Failed to create a VAAPI device\n", create_playlist=False)
            return FakePopen(cmd, create_playlist=True)

        with mock.patch("iptv_proxy.manager.is_vaapi_available", return_value=True), \
             mock.patch("app.subprocess.Popen", side_effect=fake_popen_vaapi_fail):
            r = self.client.get(f"/{self.slugs[0]}/index.m3u8")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(seen_attempts, [("h264_vaapi", True), ("h264_vaapi", False), ("libx264", False)])
            self.assertTrue(self.mgr._vaapi_disabled)
            self.assertEqual(self.client.get("/health").get_json()["hwaccel"], "software")

        # Case B: Per-channel P010 / deinterlace_vaapi error -> retries vaapi_nodeint (keeps VAAPI enabled!)
        mgr_p010 = proxy_app.ProxyManager(self.cfg)
        mgr_p010.reload_if_changed()
        client_p010 = proxy_app.create_app(mgr_p010).test_client()
        seen_vf: list[str] = []

        def fake_popen_p010(cmd: list[str], **_kwargs: object) -> FakePopen:
            vf = cmd[cmd.index("-vf") + 1]
            seen_vf.append(vf)
            if "deinterlace_vaapi" in vf:
                return FakePopen(
                    cmd,
                    exit_code=1,
                    stderr_bytes=b"deinterlace_vaapi: Failed to inject frame into filter network: Invalid argument\n",
                    create_playlist=False,
                )
            return FakePopen(cmd, create_playlist=True)

        try:
            with mock.patch("iptv_proxy.manager.is_vaapi_available", return_value=True), \
                 mock.patch("app.subprocess.Popen", side_effect=fake_popen_p010):
                r_p010 = client_p010.get(f"/{self.slugs[0]}/index.m3u8")
                self.assertEqual(r_p010.status_code, 200)
                self.assertEqual(len(seen_vf), 2)
                self.assertIn("deinterlace_vaapi", seen_vf[0])
                self.assertNotIn("deinterlace_vaapi", seen_vf[1])
                self.assertIn("scale_vaapi=", seen_vf[1])
                self.assertFalse(mgr_p010._vaapi_disabled)
                self.assertEqual(mgr_p010._hwdecode_fallback.get("rtsp://10.0.0.1/ch1"), "vaapi_nodeint")
        finally:
            mgr_p010.shutdown()

        # Case C: Dead RTSP source while VAAPI works -> returns 502 without disabling VAAPI
        mgr2 = proxy_app.ProxyManager(self.cfg)
        mgr2.reload_if_changed()
        client2 = proxy_app.create_app(mgr2).test_client()
        seen2: list[str] = []

        def fake_popen_dead_rtsp(cmd: list[str], **_kwargs: object) -> FakePopen:
            seen2.append(cmd[cmd.index("-c:v") + 1])
            return FakePopen(cmd, exit_code=1, stderr_bytes=b"rtsp://10.0.0.1/ch1: Connection refused\n", create_playlist=False)

        try:
            with mock.patch("iptv_proxy.manager.is_vaapi_available", return_value=True), \
                 mock.patch("app.subprocess.Popen", side_effect=fake_popen_dead_rtsp):
                r2 = client2.get(f"/{self.slugs[0]}/index.m3u8")
                self.assertEqual(r2.status_code, 502)
                self.assertEqual(seen2, ["h264_vaapi"])
                self.assertFalse(mgr2._vaapi_disabled)
        finally:
            mgr2.shutdown()

    def test_auto_codec_probe_caching_and_passthrough(self) -> None:
        auto_cfg = proxy_app.Config(
            m3u_path=str(self.m3u),
            hls_dir=self.hls / "auto",
            ffmpeg_video_mode="auto",
            ffmpeg_audio_mode="auto",
            ffmpeg_hwaccel="none",
            wait_playlist_timeout=0.6,
        )
        mgr = proxy_app.ProxyManager(auto_cfg)
        mgr.reload_if_changed()
        client = proxy_app.create_app(mgr).test_client()
        spawned: list[list[str]] = []
        probe_calls: list[str] = []

        def fake_probe(url: str, _cfg: proxy_app.Config) -> proxy_app.ProbeResult:
            probe_calls.append(url)
            if url.endswith("/ch1"):
                return proxy_app.ProbeResult(can_copy_video=True, can_copy_audio=True, probed_at=time.monotonic())
            return proxy_app.ProbeResult(can_copy_video=False, can_copy_audio=False, probed_at=time.monotonic())

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            spawned.append(cmd)
            return FakePopen(cmd, create_playlist=True)

        try:
            with mock.patch("iptv_proxy.manager.probe_stream", side_effect=fake_probe), \
                 mock.patch("app.subprocess.Popen", side_effect=fake_popen):
                self.assertEqual(client.get(f"/{self.slugs[0]}/index.m3u8").status_code, 200)
                self.assertEqual(spawned[0][spawned[0].index("-c:v") + 1], "copy")
                self.assertEqual(spawned[0][spawned[0].index("-c:a") + 1], "copy")

                self.assertEqual(client.get(f"/{self.slugs[1]}/index.m3u8").status_code, 200)
                self.assertEqual(spawned[1][spawned[1].index("-c:v") + 1], "libx264")
                self.assertEqual(spawned[1][spawned[1].index("-c:a") + 1], "aac")

                # Stop ch1 and restart it: probe cache must prevent re-probing
                mgr._procs[self.slugs[0]].last_access = time.monotonic() - 60.0
                mgr.cleanup_idle()
                self.assertEqual(client.get(f"/{self.slugs[0]}/index.m3u8").status_code, 200)
                self.assertEqual(probe_calls.count("rtsp://10.0.0.1/ch1"), 1)
        finally:
            mgr.shutdown()

    def test_m3u_render_cache_and_invalidation(self) -> None:
        with mock.patch("iptv_proxy.manager.generate_proxy_m3u", wraps=proxy_app.generate_proxy_m3u) as spy:
            r1 = self.client.get("/iptv.m3u")
            r2 = self.client.get("/iptv.m3u")
            self.assertEqual(r1.data, r2.data)
            self.assertEqual(spy.call_count, 1)

            # Update M3U -> cache must invalidate immediately
            tmp_m3u = self.root / "m3u_cache_inv.tmp"
            tmp_m3u.write_text("#EXTM3U\n#EXTINF:-1,NewCh\nrtsp://10.0.0.9/new\n", encoding="utf-8")
            os.replace(tmp_m3u, self.m3u)
            r3 = self.client.get("/iptv.m3u")
            self.assertIn(b"NewCh", r3.data)
            self.assertEqual(spy.call_count, 2)

    def test_ensure_stream_reaps_dead_proc_without_deadlock_on_early_return(self) -> None:
        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            return FakePopen(cmd, create_playlist=True)

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            self.assertEqual(self.client.get(f"/{self.slugs[0]}/index.m3u8").status_code, 200)
            self.mgr._procs[self.slugs[0]].proc.returncode = 1
            # Request unknown slug while dead proc exists in _procs: must reap without deadlocking
            r = self.client.get("/nonexistent_slug/index.m3u8")
            self.assertEqual(r.status_code, 404)
            self.assertEqual(self.client.get("/health").get_json()["active_streams"], 0)

    def test_real_waitress_server_http_and_close(self) -> None:
        import http.client
        from waitress import create_server

        server = create_server(self.flask_app, host="127.0.0.1", port=0, threads=8)
        port = server.effective_port
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b'"active_streams":0', resp.read().replace(b" ", b""))

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b"4 channels", resp.read())

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/iptv.m3u", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("charset=utf-8", resp.headers["Content-Type"].lower())
                body = resp.read().decode("utf-8")
                self.assertIn(f"http://127.0.0.1:{port}/{self.slugs[0]}/index.m3u8", body)

            # Verify zero-copy wsgi.file_wrapper TS streaming over real Waitress TCP server
            ts_payload = b"G" * (128 * 1024)
            with mock.patch(
                "app.subprocess.Popen",
                side_effect=lambda cmd, **_kw: FakePopen(
                    cmd,
                    create_playlist=True,
                    segments={"seg_1_000.ts": ts_payload},
                ),
            ):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/{self.slugs[0]}/index.m3u8", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"seg_1_000.ts", resp.read())

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/{self.slugs[0]}/seg_1_000.ts", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers["Content-Length"], str(len(ts_payload)))
                    self.assertIn("immutable", resp.headers["Cache-Control"])
                    self.assertEqual(resp.read(), ts_payload)

                head_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/{self.slugs[0]}/seg_1_000.ts",
                    method="HEAD",
                )
                with urllib.request.urlopen(head_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers["Content-Length"], str(len(ts_payload)))
                    self.assertEqual(resp.read(), b"")

            # Raw HTTP path-traversal probes must never 500
            for raw_path in (f"/{self.slugs[0]}/..", f"/{self.slugs[0]}/.", f"/{self.slugs[0]}/..%2fapp.py"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("GET", raw_path)
                r = conn.getresponse()
                r.read()
                conn.close()
                self.assertEqual(r.status, 404, msg=f"expected 404 for {raw_path}")
        finally:
            server.close()
            t.join(timeout=3.0)
        self.assertFalse(t.is_alive())


class TestEnhancementsAndOpsAPIs(unittest.TestCase):
    def setUp(self) -> None:
        FakePopen._registry.clear()

        def fake_killpg(pgid: int, sig: int) -> None:
            proc = FakePopen._registry.get(pgid)
            if proc is None:
                raise ProcessLookupError(pgid)
            if sig == getattr(proxy_app.signal, "SIGKILL", 9):
                proc.kill()
            else:
                proc.terminate()

        self._killpg_patcher = mock.patch.object(proxy_app.os, "killpg", side_effect=fake_killpg, create=True)
        self._killpg_patcher.start()
        self.addCleanup(self._killpg_patcher.stop)

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.m3u = self.root / "iptv_channels.m3u"
        self.m3u.write_text(
            "#EXTM3U\n"
            '#EXTINF:-1 tvg-id="1" tvg-name="CCTV-1高清" tvg-logo="" group-title="IPTV",CCTV-1高清\n'
            "rtsp://10.0.0.1/ch1?AuthInfo=SUPERSECRET&userid=gf001\n"
            '#EXTINF:-1 tvg-id="2" tvg-name="东方卫视4K" tvg-logo="" group-title="IPTV",东方卫视4K\n'
            "rtsp://10.0.0.1/ch2?AuthInfo=SECRET2\n"
            '#EXTINF:-1 tvg-id="3" tvg-name="重庆新闻高清" tvg-logo="" group-title="IPTV",重庆新闻高清\n'
            "rtsp://10.0.0.1/ch3\n"
            '#EXTINF:-1 tvg-id="4" tvg-name="爱电影(轮播频道)" tvg-logo="" group-title="我的收藏",爱电影(轮播频道)\n'
            "http://10.0.0.1/ch4.ts\n",
            encoding="utf-8",
        )
        self.cfg = proxy_app.Config(
            m3u_path=str(self.m3u),
            hls_dir=self.root / "hls",
            ffmpeg_hwaccel="none",
            wait_playlist_timeout=0.6,
        )
        self.log_buf = proxy_app.LogBufferHandler(maxlen=100)
        self.mgr = proxy_app.ProxyManager(self.cfg, log_buffer=self.log_buf)
        self.mgr.reload_if_changed()
        self.slugs = [ch["slug"] for ch in self.mgr.snapshot_channels()]
        self.client = proxy_app.create_app(self.mgr).test_client()

    def tearDown(self) -> None:
        self.mgr.shutdown()
        self.tmp.cleanup()

    def test_vaapi_full_and_4k_downscale_and_http_reconnect_cmds(self) -> None:
        cfg_default = proxy_app.Config()
        cmd_full = proxy_app.build_ffmpeg_cmd(
            "rtsp://10.0.0.1/4k",
            Path("/tmp/hls/s1"),
            cfg_default,
            video_backend="vaapi_full",
            session_gen=2,
            start_number=42,
        )
        self.assertIn("-hwaccel", cmd_full)
        self.assertEqual(cmd_full[cmd_full.index("-hwaccel") + 1], "vaapi")
        self.assertEqual(cmd_full[cmd_full.index("-hwaccel_output_format") + 1], "vaapi")
        self.assertEqual(
            cmd_full[cmd_full.index("-vf") + 1],
            "deinterlace_vaapi=auto=1,scale_vaapi=w=-2:h='min(ih,1080)':format=nv12",
        )
        self.assertEqual(cmd_full[cmd_full.index("-start_number") + 1], "42")

        cmd_nodeint = proxy_app.build_ffmpeg_cmd(
            "rtsp://10.0.0.1/4k",
            Path("/tmp/hls/s2"),
            cfg_default,
            video_backend="vaapi_nodeint",
        )
        self.assertEqual(
            cmd_nodeint[cmd_nodeint.index("-vf") + 1],
            "scale_vaapi=w=-2:h='min(ih,1080)':format=nv12",
        )

        # Software path also caps 4K -> 1080p by default, and HTTP includes reconnect flags
        cmd_http = proxy_app.build_ffmpeg_cmd(
            "http://10.0.0.1/live.ts",
            Path("/tmp/hls/s3"),
            cfg_default,
            video_backend="software",
        )
        self.assertIn("-reconnect", cmd_http)
        self.assertIn("-reconnect_streamed", cmd_http)
        self.assertIn("-reconnect_on_network_error", cmd_http)
        self.assertEqual(cmd_http[cmd_http.index("-reconnect_on_network_error") + 1], "1")
        self.assertIn("-reconnect_on_http_error", cmd_http)
        self.assertEqual(cmd_http[cmd_http.index("-reconnect_on_http_error") + 1], "429,5xx")
        self.assertIn("scale=-2:'min(ih,1080)'", cmd_http[cmd_http.index("-vf") + 1])

        # FFMPEG_MAX_HEIGHT=0 keeps original resolution
        cfg_orig = proxy_app.Config(ffmpeg_max_height=0, ffmpeg_deinterlace=False)
        cmd_orig = proxy_app.build_ffmpeg_cmd("rtsp://10.0.0.1/4k", Path("/tmp/hls/s4"), cfg_orig, video_backend="vaapi_full")
        self.assertEqual(cmd_orig[cmd_orig.index("-vf") + 1], "scale_vaapi=format=nv12")

    def test_channel_normalization_auto_group_and_logo_metadata(self) -> None:
        self.assertEqual(proxy_app.normalize_channel_name("CCTV-1高清"), "CCTV1")
        self.assertEqual(proxy_app.normalize_channel_name("CCTV5+高清"), "CCTV5+")
        self.assertEqual(proxy_app.normalize_channel_name("CCTV-14少儿高清"), "CCTV14")
        self.assertEqual(proxy_app.normalize_channel_name("东方卫视4K"), "东方卫视")
        self.assertEqual(proxy_app.normalize_channel_name("都市剧场HD"), "都市剧场")
        self.assertEqual(proxy_app.normalize_channel_name("爱上4K(轮播频道)"), "爱上4K")

        self.assertEqual(proxy_app.classify_channel_group("CCTV-1高清", "IPTV"), "央视频道")
        self.assertEqual(proxy_app.classify_channel_group("东方卫视4K", "IPTV"), "4K频道")
        self.assertEqual(proxy_app.classify_channel_group("重庆卫视高清", "IPTV"), "卫视频道")
        self.assertEqual(proxy_app.classify_channel_group("重庆新闻高清", "IPTV"), "地方频道")
        self.assertEqual(proxy_app.classify_channel_group("卡酷动画", ""), "少儿教育")
        self.assertEqual(proxy_app.classify_channel_group("CHC家庭影院", "IPTV"), "影视特色")
        self.assertEqual(proxy_app.classify_channel_group("爱电影(轮播频道)", "IPTV"), "轮播频道")
        # Custom user groups are preserved untouched
        self.assertEqual(proxy_app.classify_channel_group("爱电影(轮播频道)", "我的收藏"), "我的收藏")

        # Verify generated /iptv.m3u applies auto-group and auto-logo
        m3u_text = self.client.get("/iptv.m3u").get_data(as_text=True)
        self.assertIn('group-title="央视频道"', m3u_text)
        self.assertIn('group-title="4K频道"', m3u_text)
        self.assertIn('group-title="地方频道"', m3u_text)
        self.assertIn('group-title="我的收藏"', m3u_text)
        self.assertIn('tvg-logo="https://gcore.jsdelivr.net/gh/fanmingming/live@main/tv/CCTV1.png"', m3u_text)

    def test_epg_proxy_caches_gzip_xml_and_enhances_m3u_tvg_name_and_icon(self) -> None:
        import gzip

        sample_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<tv>\n"
            '  <channel id="101">'
            "<display-name>CCTV1</display-name>"
            '<icon src="https://epg.example/icons/cctv1.png"/>'
            "</channel>\n"
            '  <channel id="102"><display-name>东方卫视</display-name></channel>\n'
            '  <programme channel="101" start="20261230120000 +0800" stop="20261230130000 +0800">'
            "<title>新闻30分</title></programme>\n"
            "</tv>\n"
        ).encode("utf-8")
        sample_gz = gzip.compress(sample_xml)

        class FakeHTTPResponse:
            headers = {"Content-Encoding": "gzip"}

            def __init__(self, data: bytes) -> None:
                self._bio = io.BytesIO(data)

            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)

            def __enter__(self) -> FakeHTTPResponse:
                return self

            def __exit__(self, *_args: object) -> None:
                pass

        with mock.patch("urllib.request.urlopen", return_value=FakeHTTPResponse(sample_gz)):
            r_plain = self.client.get("/epg.xml")
            self.assertEqual(r_plain.status_code, 200)
            self.assertNotIn("Content-Encoding", r_plain.headers)
            self.assertIn(b"<title>\xe6\x96\xb0\xe9\x97\xbb30\xe5\x88\x86</title>", r_plain.data)

            r_gz = self.client.get("/epg.xml", headers={"Accept-Encoding": "gzip, deflate"})
            self.assertEqual(r_gz.status_code, 200)
            self.assertEqual(r_gz.headers.get("Content-Encoding"), "gzip")
            self.assertEqual(gzip.decompress(r_gz.data), sample_xml)

        # Now /iptv.m3u picks up canonical EPG tvg-name ("CCTV1") and EPG icon while keeping display title "CCTV-1高清"
        m3u_text = self.client.get("/iptv.m3u").get_data(as_text=True)
        self.assertIn('tvg-name="CCTV1"', m3u_text)
        self.assertIn('tvg-logo="https://epg.example/icons/cctv1.png"', m3u_text)
        self.assertIn(",CCTV-1高清", m3u_text)
        self.assertIn('tvg-name="东方卫视"', m3u_text)

        # When EPG_OPTIMIZE_TVG_NAME=false, original tvg-name is preserved while EPG icon still applies
        meta_no_opt = proxy_app.resolve_channel_metadata(
            {"name": "CCTV-1高清", "extras": {"tvg-id": "1", "tvg-name": "CCTV-1高清"}},
            epg_lookup=self.mgr.epg.lookup_channel,
            optimize_tvg_name=False,
        )
        self.assertEqual(meta_no_opt["tvg-name"], "CCTV-1高清")
        self.assertEqual(meta_no_opt["tvg-logo"], "https://epg.example/icons/cctv1.png")

        # Runtime toggle via POST /api/settings immediately invalidates M3U cache
        r_set = self.client.post("/api/settings", json={"epg_optimize_tvg_name": False})
        self.assertEqual(r_set.status_code, 200)
        self.assertFalse(r_set.get_json()["epg_optimize_tvg_name"])
        self.assertFalse(self.client.get("/api/status").get_json()["epg_optimize_tvg_name"])
        m3u_unmerged = self.client.get("/iptv.m3u").get_data(as_text=True)
        self.assertIn('tvg-name="CCTV-1高清"', m3u_unmerged)
        self.assertIn('tvg-logo="https://epg.example/icons/cctv1.png"', m3u_unmerged)

    def test_seamless_hls_continuity_and_channel_name_in_logs(self) -> None:
        spawned_cmds: list[list[str]] = []
        created_procs: list[FakePopen] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            spawned_cmds.append(cmd)
            start_num = int(cmd[cmd.index("-start_number") + 1]) if "-start_number" in cmd else 0
            seg_tpl = Path(cmd[cmd.index("-hls_segment_filename") + 1]).name
            seg0 = seg_tpl.replace("%03d", f"{start_num:03d}")
            seg1 = seg_tpl.replace("%03d", f"{start_num + 1:03d}")
            body = (
                f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n"
                f"#EXT-X-MEDIA-SEQUENCE:{start_num}\n"
                f"#EXTINF:2.0,\n{seg0}\n"
                f"#EXTINF:2.0,\n{seg1}\n"
            ).encode("utf-8")
            p = FakePopen(cmd, create_playlist=True, playlist_body=body, segments={seg0: b"A", seg1: b"B"})
            created_procs.append(p)
            return p

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            with self.assertLogs("iptv", level="INFO") as cm:
                r1 = self.client.get(f"/{self.slugs[0]}/index.m3u8")
            self.assertEqual(r1.status_code, 200)
            self.assertNotIn(b"#EXT-X-DISCONTINUITY", r1.data)
            self.assertNotIn("-start_number", spawned_cmds[0])
            # Log includes human-readable channel name
            self.assertTrue(any("CCTV-1高清" in line for line in cm.output))

            # Simulate upstream RTSP drop mid-stream
            created_procs[0].returncode = 1

            # Next playlist request seamlessly restarts with monotonic start_number=2 and #EXT-X-DISCONTINUITY
            r2 = self.client.get(f"/{self.slugs[0]}/index.m3u8")
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(spawned_cmds[1][spawned_cmds[1].index("-start_number") + 1], "2")
            self.assertIn(b"#EXT-X-MEDIA-SEQUENCE:2", r2.data)
            self.assertIn(b"#EXT-X-DISCONTINUITY-SEQUENCE:0", r2.data)
            self.assertIn(b"#EXT-X-DISCONTINUITY\n#EXTINF:2.0,\nseg_2_002.ts", r2.data)

            # Once seg_2_002.ts rolls off the sliding window, discontinuity-sequence increments to 1
            playlist_path = created_procs[1].out_dir / "index.m3u8"
            playlist_path.write_bytes(
                b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n"
                b"#EXT-X-MEDIA-SEQUENCE:3\n#EXTINF:2.0,\nseg_2_003.ts\n"
            )
            r3 = self.client.get(f"/{self.slugs[0]}/index.m3u8")
            self.assertEqual(r3.status_code, 200)
            self.assertIn(b"#EXT-X-DISCONTINUITY-SEQUENCE:1", r3.data)
            self.assertNotIn(b"#EXT-X-DISCONTINUITY\n", r3.data)

    def test_web_dashboard_and_ops_apis_never_leak_upstream_secrets(self) -> None:
        # 1. Dashboard HTML is self-contained (zero external script/css CDN links)
        r_dash = self.client.get("/")
        self.assertEqual(r_dash.status_code, 200)
        dash_html = r_dash.get_data(as_text=True)
        self.assertIn("IPTV Proxy", dash_html)
        self.assertNotIn("cdn.", dash_html.lower())
        self.assertNotIn("SUPERSECRET", dash_html)

        # 2. /api/channels never leaks raw upstream RTSP URL or AuthInfo
        ch_json = self.client.get("/api/channels").get_json()
        self.assertEqual(len(ch_json["channels"]), 4)
        self.assertNotIn("SUPERSECRET", str(ch_json))
        self.assertNotIn("rtsp://", str(ch_json))
        self.assertEqual(ch_json["channels"][0]["group"], "央视频道")

        # 3. Manual stop stream via POST /api/streams/<slug>/stop
        with mock.patch("app.subprocess.Popen", side_effect=lambda cmd, **_kw: FakePopen(cmd, create_playlist=True)):
            self.assertEqual(self.client.get(f"/{self.slugs[0]}/index.m3u8").status_code, 200)
            st = self.client.get("/api/status").get_json()
            self.assertEqual(st["streams"][self.slugs[0]]["name"], "CCTV-1高清")
            self.assertEqual(st["streams"][self.slugs[0]]["group"], "央视频道")

            stop_resp = self.client.post(f"/api/streams/{self.slugs[0]}/stop").get_json()
            self.assertTrue(stop_resp["stopped"])
            self.assertEqual(self.client.get("/api/status").get_json()["active_streams"], 0)

        # 4. Probe API updates channel probe metadata
        def fake_probe(url: str, _cfg: proxy_app.Config) -> proxy_app.ProbeResult:
            if "ch1" in url:
                return proxy_app.ProbeResult(
                    can_copy_video=True,
                    can_copy_audio=True,
                    probed_at=time.monotonic(),
                    ok=True,
                    video_codec="h264",
                    audio_codec="aac",
                    width=1920,
                    height=1080,
                    latency_ms=120,
                )
            return proxy_app.ProbeResult(
                can_copy_video=False,
                can_copy_audio=False,
                probed_at=time.monotonic(),
                ok=False,
                latency_ms=500,
                error="Connection refused",
            )

        with mock.patch("iptv_proxy.manager.probe_stream", side_effect=fake_probe):
            r_probe = self.client.post("/api/probe", json={"slugs": self.slugs[:2]})
            self.assertEqual(r_probe.status_code, 200)
            # Wait briefly for background probe thread to finish
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not self.mgr.probe_status()["running"]:
                    break
                time.sleep(0.02)
            job = self.mgr.probe_status()
            self.assertEqual(job["completed"], 2)
            self.assertEqual(job["ok"], 1)
            self.assertEqual(job["failed"], 1)

            chs_after = self.client.get("/api/channels").get_json()["channels"]
            self.assertTrue(chs_after[0]["probe"]["ok"])
            self.assertEqual(chs_after[0]["probe"]["height"], 1080)
            self.assertFalse(chs_after[1]["probe"]["ok"])

        # 5. Log buffer API masks secrets and filters by level
        import logging

        rec_info = logging.LogRecord("iptv", logging.INFO, "", 0, "Fetching rtsp://x/1?AuthInfo=MYSECRET&userid=u", (), None)
        rec_warn = logging.LogRecord("iptv", logging.WARNING, "", 0, "Slow upstream response", (), None)
        self.log_buf.emit(rec_info)
        self.log_buf.emit(rec_warn)

        logs_all = self.client.get("/api/logs?level=ALL&limit=50").get_json()["entries"]
        self.assertEqual(len(logs_all), 2)
        self.assertNotIn("MYSECRET", logs_all[0]["message"])
        self.assertIn("AuthInfo=***", logs_all[0]["message"])

        logs_warn = self.client.get("/api/logs?level=WARNING&limit=50").get_json()["entries"]
        self.assertEqual(len(logs_warn), 1)
        self.assertEqual(logs_warn[0]["level"], "WARNING")

    def test_wait_for_playlist_waits_for_min_ready_segments(self) -> None:
        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            p = FakePopen(cmd, create_playlist=False)
            p.out_dir.mkdir(parents=True, exist_ok=True)
            pl = p.out_dir / "index.m3u8"
            # Initially write only 1 tiny 0.5s segment
            (p.out_dir / "seg_1_000.ts").write_bytes(b"A")
            pl.write_bytes(b"#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:0.5,\nseg_1_000.ts\n")

            def _append_second() -> None:
                time.sleep(0.12)
                (p.out_dir / "seg_1_001.ts").write_bytes(b"B")
                pl.write_bytes(
                    b"#EXTM3U\n#EXT-X-VERSION:3\n"
                    b"#EXTINF:0.5,\nseg_1_000.ts\n"
                    b"#EXTINF:2.0,\nseg_1_001.ts\n"
                )

            threading.Thread(target=_append_second, daemon=True).start()
            return p

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            t0 = time.monotonic()
            r = self.client.get(f"/{self.slugs[0]}/index.m3u8")
            elapsed = time.monotonic() - t0
            self.assertEqual(r.status_code, 200)
            self.assertGreaterEqual(elapsed, 0.1)
            self.assertIn(b"seg_1_001.ts", r.data)

    def test_metrics_parsers_and_bandwidth_meter(self) -> None:
        from iptv_proxy import metrics as m

        self.assertEqual(m._parse_proc_stat_cpu("cpu  100 20 30 400 50 0 0 0\ncpu0 1 2 3 4\n"), (450, 600))
        self.assertEqual(
            m._parse_pid_stat_ticks("1234 (ff mpeg) S 1 2 3 4 5 6 7 8 9 10 250 75 0 0 20 0 1 0 100"),
            325,
        )
        self.assertEqual(m._parse_pid_rss_kb("Name:\tffmpeg\nVmRSS:\t   65536 kB\n"), 65536)
        self.assertEqual(
            m._parse_meminfo_mb("MemTotal:       4096000 kB\nMemAvailable:   3072000 kB\n"),
            (1000.0, 4000.0),
        )

        bw = m.BandwidthMeter(window_s=2.0)
        bw.record(500_000)
        snap = bw.snapshot()
        self.assertEqual(snap["egress_kbps"], 2000.0)
        self.assertEqual(snap["egress_mbps"], 2.0)
        self.assertGreater(snap["total_sent_mb"], 0.4)

    def test_stream_progress_bitrate_clients_and_watch_history(self) -> None:
        progress_bytes = b"fps=25.0\nspeed=1.03x\ndrop_frames=2\nprogress=continue\n"
        seg0_payload = b"A" * 200_000
        seg1_payload = b"B" * 400_000

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            self.assertIn("-progress", cmd)
            self.assertEqual(cmd[cmd.index("-progress") + 1], "pipe:1")
            return FakePopen(
                cmd,
                stdout_bytes=progress_bytes,
                create_playlist=True,
                segments={"seg_1_000.ts": seg0_payload, "seg_1_001.ts": seg1_payload},
            )

        with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
            headers = {"X-Forwarded-For": "192.168.1.50, 10.0.0.1", "X-Forwarded-Scheme": "https"}
            r_pl = self.client.get(f"/{self.slugs[0]}/index.m3u8", headers=headers)
            self.assertEqual(r_pl.status_code, 200)
            r_seg = self.client.get(f"/{self.slugs[0]}/seg_1_000.ts", headers=headers)
            self.assertEqual(r_seg.status_code, 200)
            self.assertEqual(len(r_seg.data), len(seg0_payload))
            r_seg.close()
            # Let progress reader thread consume stdout_bytes
            time.sleep(0.05)

            st = self.client.get("/api/status", headers={"Forwarded": "proto=https", "Host": "tv.example.com"}).get_json()
            self.assertEqual(st["effective_base_url"], "https://tv.example.com")
            self.assertIn("system", st)
            self.assertGreater(st["system"]["egress_kbps"], 0)

            s_info = st["streams"][self.slugs[0]]
            self.assertEqual(s_info["fps"], 25.0)
            self.assertEqual(s_info["speed"], 1.03)
            self.assertEqual(s_info["drop_frames"], 2)
            # (200_000 + 400_000) * 8 / 3.0s / 1000 = 1600.0 kbps
            self.assertEqual(s_info["bitrate_kbps"], 1600.0)
            self.assertEqual([c["ip"] for c in s_info["clients"]], ["192.168.1.50"])
            self.assertGreater(s_info["bytes_served_mb"], 0.1)

            # Stopping stream records watch history
            self.assertTrue(self.client.post(f"/api/streams/{self.slugs[0]}/stop").get_json()["stopped"])
            hist = self.client.get("/api/history").get_json()["entries"]
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["name"], "CCTV-1高清")
            self.assertEqual(hist[0]["clients"], ["192.168.1.50"])
            self.assertEqual(hist[0]["bitrate_kbps"], 1600.0)
            self.assertEqual(hist[0]["reason"], "manual stop")

            # Clearing history works
            self.assertTrue(self.client.post("/api/history/clear").get_json()["ok"])
            self.assertEqual(self.client.get("/api/history").get_json()["entries"], [])

    def test_config_rejects_non_finite_float_and_invalid_public_base_url(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "IDLE_TIMEOUT": "nan",
                "WAIT_PLAYLIST_TIMEOUT": "inf",
                "PUBLIC_BASE_URL": "iptv.example.com:8000",
            },
            clear=True,
        ):
            cfg = proxy_app.Config.from_env()
        self.assertEqual(cfg.idle_timeout, 30.0)
        self.assertEqual(cfg.wait_playlist_timeout, 12.0)
        self.assertEqual(cfg.public_base_url, "")

        with mock.patch.dict(os.environ, {"PUBLIC_BASE_URL": "javascript:alert(1)"}, clear=True):
            cfg2 = proxy_app.Config.from_env()
        self.assertEqual(cfg2.public_base_url, "")

    def test_cctv_4k_8k_normalization_multi_epg_url_and_inline_secret_masking(self) -> None:
        self.assertEqual(proxy_app.normalize_channel_name("CCTV-4K"), "CCTV4K")
        self.assertEqual(proxy_app.normalize_channel_name("CCTV-4K超高清"), "CCTV4K")
        self.assertEqual(proxy_app.normalize_channel_name("CCTV8K超高清"), "CCTV8K")
        self.assertEqual(proxy_app.normalize_channel_name("CCTV-4高清"), "CCTV4")

        multi_epg_m3u = self.root / "multi_epg.m3u"
        multi_epg_m3u.write_text(
            '#EXTM3U x-tvg-url="http://epg1.example/e.xml, https://epg2.example/e.xml"\n'
            "#EXTINF:-1,CCTV-4K超高清\nrtsp://10.0.0.1/4k\n",
            encoding="utf-8",
        )
        chs, epg_url = proxy_app.parse_m3u(multi_epg_m3u)
        self.assertEqual(epg_url, "http://epg1.example/e.xml")
        self.assertEqual(len(chs), 1)

        masked = proxy_app.mask_url_secrets("rtsp://admin:superpass@10.0.0.1:554/live?AuthInfo=tok123&u=1")
        self.assertNotIn("superpass", masked)
        self.assertNotIn("tok123", masked)
        self.assertIn("rtsp://admin:***@10.0.0.1:554/live?AuthInfo=***&u=1", masked)

    def test_head_requests_do_not_inflate_bandwidth_or_bytes_served(self) -> None:
        seg_payload = b"X" * 300_000
        with mock.patch(
            "app.subprocess.Popen",
            side_effect=lambda cmd, **_kw: FakePopen(
                cmd,
                create_playlist=True,
                segments={"seg_1_000.ts": seg_payload, "seg_1_001.ts": b"Y" * 1000},
            ),
        ):
            r_get_pl = self.client.get(f"/{self.slugs[0]}/index.m3u8")
            self.assertEqual(r_get_pl.status_code, 200)
            bw_after_pl = self.mgr.bandwidth.snapshot()["total_sent_mb"]

            r_head_seg = self.client.head(f"/{self.slugs[0]}/seg_1_000.ts")
            self.assertEqual(r_head_seg.status_code, 200)
            self.assertEqual(r_head_seg.headers["Content-Length"], str(len(seg_payload)))
            self.assertEqual(r_head_seg.data, b"")

            session = self.mgr._procs[self.slugs[0]]
            self.assertEqual(session.bytes_served, 0)
            self.assertFalse(session.first_seg_logged)
            self.assertEqual(self.mgr.bandwidth.snapshot()["total_sent_mb"], bw_after_pl)

            # Real GET counts bytes normally
            r_get_seg = self.client.get(f"/{self.slugs[0]}/seg_1_000.ts")
            self.assertEqual(r_get_seg.status_code, 200)
            self.assertEqual(len(r_get_seg.data), len(seg_payload))
            r_get_seg.close()
            self.assertEqual(session.bytes_served, len(seg_payload))
            self.assertTrue(session.first_seg_logged)

    def test_epg_plain_xml_with_misleading_gzip_header_and_large_preamble(self) -> None:
        preamble = b"<!-- " + (b"x" * 6000) + b" -->\n"
        plain_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            + preamble
            + b'<tv><channel id="1"><display-name>CCTV1</display-name></channel></tv>\n'
        )

        class MisleadingHeaderResponse:
            headers = {"Content-Encoding": "gzip"}

            def __init__(self, data: bytes) -> None:
                self._bio = io.BytesIO(data)

            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)

            def __enter__(self) -> MisleadingHeaderResponse:
                return self

            def __exit__(self, *_args: object) -> None:
                pass

        with mock.patch("urllib.request.urlopen", return_value=MisleadingHeaderResponse(plain_xml)):
            self.assertTrue(self.mgr.epg.refresh(force=True))
            self.assertEqual(self.mgr.epg.lookup_channel("CCTV-1高清", "CCTV-1高清")[0], "CCTV1")

    def test_vaapi_fallback_no_history_pollution_and_single_discontinuity_bump(self) -> None:
        cfg_va = proxy_app.Config(
            m3u_path=str(self.m3u),
            hls_dir=self.root / "hls_va_fb",
            ffmpeg_hwaccel="auto",
            wait_playlist_timeout=0.8,
        )
        mgr_va = proxy_app.ProxyManager(cfg_va)
        mgr_va.reload_if_changed()
        client_va = proxy_app.create_app(mgr_va).test_client()
        created: list[FakePopen] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            start_num = int(cmd[cmd.index("-start_number") + 1]) if "-start_number" in cmd else 0
            seg_tpl = Path(cmd[cmd.index("-hls_segment_filename") + 1]).name
            seg0 = seg_tpl.replace("%03d", f"{start_num:03d}")
            seg1 = seg_tpl.replace("%03d", f"{start_num + 1:03d}")
            body = (
                f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n"
                f"#EXT-X-MEDIA-SEQUENCE:{start_num}\n"
                f"#EXTINF:2.0,\n{seg0}\n#EXTINF:2.0,\n{seg1}\n"
            ).encode("utf-8")
            vf = cmd[cmd.index("-vf") + 1]
            # Fail the 2nd launch (reconnect attempt on vaapi_full) to force fallback to vaapi_nodeint
            if len(created) == 1 and "deinterlace_vaapi" in vf:
                p = FakePopen(
                    cmd,
                    exit_code=1,
                    stderr_bytes=b"deinterlace_vaapi: Invalid argument\n",
                    create_playlist=False,
                )
            else:
                p = FakePopen(cmd, create_playlist=True, playlist_body=body, segments={seg0: b"A", seg1: b"B"})
            created.append(p)
            return p

        try:
            with mock.patch("iptv_proxy.manager.is_vaapi_available", return_value=True), \
                 mock.patch("app.subprocess.Popen", side_effect=fake_popen):
                # 1st play succeeds on vaapi_full -> next_media_seq=2
                r1 = client_va.get(f"/{self.slugs[0]}/index.m3u8")
                self.assertEqual(r1.status_code, 200)
                # Simulate mid-stream drop
                created[0].returncode = 1

                # 2nd play reconnects (start_number=2): vaapi_full fails -> falls back to vaapi_nodeint
                r2 = client_va.get(f"/{self.slugs[0]}/index.m3u8")
                self.assertEqual(r2.status_code, 200)
                # Discontinuity sequence must be bumped only ONCE (0 with first seg present, not 1)
                self.assertIn(b"#EXT-X-DISCONTINUITY-SEQUENCE:0", r2.data)
                self.assertEqual(mgr_va._discontinuity_seq[self.slugs[0]], 1)

                # Watch history must only record the dead session, never internal fallback attempts
                hist = mgr_va.get_history()
                self.assertEqual(len(hist), 1)
                self.assertEqual(hist[0]["reason"], "dead")
        finally:
            mgr_va.shutdown()

    def test_stale_client_pruning_dead_reason_single_pid_sample_and_settings_str_bool(self) -> None:
        with mock.patch("app.subprocess.Popen", side_effect=lambda cmd, **_kw: FakePopen(cmd, create_playlist=True)):
            self.assertEqual(self.client.get(f"/{self.slugs[0]}/index.m3u8", headers={"X-Real-IP": "10.0.0.9"}).status_code, 200)
            session = self.mgr._procs[self.slugs[0]]
            session.clients["10.0.0.1"] = time.monotonic() - 120.0

            with mock.patch.object(self.mgr.metrics, "sample_pid", wraps=self.mgr.metrics.sample_pid) as spy_pid:
                st = self.client.get("/health").get_json()
                # sample_pid must only be called once for the single active ffmpeg PID
                self.assertEqual(spy_pid.call_count, 1)

            self.assertEqual([c["ip"] for c in st["streams"][self.slugs[0]]["clients"]], ["10.0.0.9"])
            self.assertNotIn("10.0.0.1", session.clients)

            # Dead process reaped by cleanup_idle records reason='dead' (not 'idle timeout')
            session.proc.returncode = 1
            self.mgr.cleanup_idle()
            hist = self.mgr.get_history()
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["reason"], "dead")

        # /api/settings safely parses string "false" as False
        r_set = self.client.post("/api/settings", json={"epg_optimize_tvg_name": "false"})
        self.assertEqual(r_set.status_code, 200)
        self.assertFalse(r_set.get_json()["epg_optimize_tvg_name"])

    def test_concurrent_stderr_drain_and_health_status_safe(self) -> None:
        errors: list[Exception] = []
        stop = threading.Event()
        with mock.patch("app.subprocess.Popen", side_effect=lambda cmd, **_kw: FakePopen(cmd, create_playlist=True)):
            self.assertEqual(self.client.get(f"/{self.slugs[0]}/index.m3u8").status_code, 200)
            session = self.mgr._procs[self.slugs[0]]

            def writer() -> None:
                i = 0
                while not stop.is_set():
                    with session.stderr_lock:
                        session.stderr_tail.append(f"warn line {i}")
                    i += 1

            t = threading.Thread(target=writer, daemon=True)
            t.start()
            try:
                for _ in range(100):
                    try:
                        st = self.mgr.health_status()
                        self.assertIn(self.slugs[0], st["streams"])
                    except Exception as exc:
                        errors.append(exc)
            finally:
                stop.set()
                t.join(timeout=2.0)

        self.assertEqual(errors, [])

    def test_playback_profiles_and_vaapi_bitrate_derivation(self) -> None:
        self.assertEqual(proxy_app.derive_vaapi_bitrate("6000k"), "3600k")
        self.assertEqual(proxy_app.derive_vaapi_bitrate("6M"), "3600k")
        self.assertEqual(proxy_app.derive_vaapi_bitrate("200k"), "200k")
        self.assertEqual(proxy_app.derive_vaapi_bitrate("6000k", "2500k"), "2500k")
        # Explicit target exceeding maxrate is safely clamped to maxrate
        self.assertEqual(proxy_app.derive_vaapi_bitrate("3000k", "5000k"), "3000k")
        self.assertEqual(proxy_app.derive_vaapi_bitrate("custom"), "custom")

        with mock.patch.dict(os.environ, {}, clear=True):
            cfg_def = proxy_app.Config.from_env()
        self.assertEqual(cfg_def.playback_profile, "balanced")
        self.assertFalse(cfg_def.has_custom_playback_env)
        self.assertEqual(cfg_def.hls_time, 3)
        self.assertEqual(cfg_def.hls_ready_segments, 2)
        self.assertEqual(cfg_def.ffmpeg_vaapi_bitrate, "3600k")
        self.assertEqual(cfg_def.stall_timeout, 12.0)

        with mock.patch.dict(os.environ, {"HLS_TIME": "4", "FFMPEG_MAXRATE": "4500k"}, clear=True):
            cfg_custom = proxy_app.Config.from_env()
        self.assertEqual(cfg_custom.playback_profile, "env")
        self.assertTrue(cfg_custom.has_custom_playback_env)
        self.assertEqual(cfg_custom.hls_time, 4)
        self.assertEqual(cfg_custom.ffmpeg_maxrate, "4500k")
        self.assertEqual(cfg_custom.ffmpeg_vaapi_bitrate, "")

        with mock.patch.dict(os.environ, {"PLAYBACK_PROFILE": "stable_wan"}, clear=True):
            cfg_wan = proxy_app.Config.from_env()
        self.assertEqual(cfg_wan.playback_profile, "stable_wan")
        self.assertEqual(cfg_wan.ffmpeg_max_height, 720)
        self.assertEqual(cfg_wan.ffmpeg_maxrate, "3000k")
        self.assertEqual(cfg_wan.ffmpeg_vaapi_bitrate, "2000k")
        self.assertEqual(cfg_wan.hls_time, 4)
        self.assertEqual(cfg_wan.hls_ready_segments, 3)
        self.assertEqual(cfg_wan.stall_timeout, 16.0)

    def test_copy_mode_long_gop_becomes_ready_on_single_long_segment(self) -> None:
        cfg_copy = proxy_app.Config(
            m3u_path=str(self.m3u),
            hls_dir=self.root / "hls_copy",
            ffmpeg_video_mode="copy",
            ffmpeg_hwaccel="none",
            hls_time=3,
            hls_ready_segments=2,
            wait_playlist_timeout=0.6,
        )
        mgr_copy = proxy_app.ProxyManager(cfg_copy)
        mgr_copy.reload_if_changed()
        client_copy = proxy_app.create_app(mgr_copy).test_client()

        long_gop_pl = (
            b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:5\n"
            b"#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:4.5,\nseg_1_000.ts\n"
        )
        try:
            with mock.patch(
                "app.subprocess.Popen",
                side_effect=lambda cmd, **_kw: FakePopen(
                    cmd,
                    create_playlist=True,
                    playlist_body=long_gop_pl,
                    segments={"seg_1_000.ts": b"LONG_GOP_TS"},
                ),
            ):
                r = client_copy.get(f"/{self.slugs[0]}/index.m3u8")
                self.assertEqual(r.status_code, 200)
                self.assertIn(b"seg_1_000.ts", r.data)
        finally:
            mgr_copy.shutdown()

    def test_stall_watchdog_seamless_restart_segment_retention_and_retry_cap(self) -> None:
        cfg_wd = proxy_app.Config(
            m3u_path=str(self.m3u),
            hls_dir=self.root / "hls_wd",
            ffmpeg_hwaccel="none",
            stall_timeout=4.0,
            segment_retention_s=20.0,
            dead_source_cooldown=5.0,
            wait_playlist_timeout=0.6,
        )
        mgr_wd = proxy_app.ProxyManager(cfg_wd)
        mgr_wd.reload_if_changed()
        client_wd = proxy_app.create_app(mgr_wd).test_client()
        spawned: list[FakePopen] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            start_num = int(cmd[cmd.index("-start_number") + 1]) if "-start_number" in cmd else 0
            seg_tpl = Path(cmd[cmd.index("-hls_segment_filename") + 1]).name
            seg0 = seg_tpl.replace("%03d", f"{start_num:03d}")
            seg1 = seg_tpl.replace("%03d", f"{start_num + 1:03d}")
            body = (
                f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:3\n"
                f"#EXT-X-MEDIA-SEQUENCE:{start_num}\n"
                f"#EXTINF:1.0,\n{seg0}\n"
                f"#EXTINF:3.0,\n{seg1}\n"
            ).encode("utf-8")
            p = FakePopen(
                cmd,
                create_playlist=True,
                playlist_body=body,
                segments={seg0: f"GEN{len(spawned) + 1}_0".encode(), seg1: f"GEN{len(spawned) + 1}_1".encode()},
            )
            spawned.append(p)
            return p

        try:
            with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
                r1 = client_wd.get(f"/{self.slugs[0]}/index.m3u8", headers={"X-Real-IP": "192.168.1.99"})
                self.assertEqual(r1.status_code, 200)
                s1 = mgr_wd._procs[self.slugs[0]]

                # Appending a new segment while MEDIA-SEQUENCE stays 0 counts as healthy progress (no false stall!)
                s1.last_playlist_progress_at = time.monotonic() - 10.0
                (s1.out_dir / "seg_1_002.ts").write_bytes(b"GEN1_2")
                (s1.out_dir / "index.m3u8").write_bytes(
                    b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:3\n"
                    b"#EXT-X-MEDIA-SEQUENCE:0\n"
                    b"#EXTINF:1.0,\nseg_1_000.ts\n"
                    b"#EXTINF:3.0,\nseg_1_001.ts\n"
                    b"#EXTINF:3.0,\nseg_1_002.ts\n"
                )
                self.assertEqual(mgr_wd.check_stalled_streams(), 0)
                self.assertEqual(len(spawned), 1)

                # Now stall without any new segment for > stall_timeout -> triggers seamless restart!
                s1.last_playlist_progress_at = time.monotonic() - 10.0
                self.assertEqual(mgr_wd.check_stalled_streams(), 1)
                self.assertEqual(len(spawned), 2)
                self.assertTrue(spawned[0].terminated)
                self.assertEqual(spawned[1].cmd[spawned[1].cmd.index("-start_number") + 1], "3")

                # Old generation segment remains servable during retention grace window (no 404!)
                r_old_seg = client_wd.get(f"/{self.slugs[0]}/seg_1_002.ts", headers={"X-Real-IP": "192.168.1.99"})
                self.assertEqual(r_old_seg.status_code, 200)
                self.assertEqual(r_old_seg.data, b"GEN1_2")
                r_old_seg.close()

                # New session preserves client IP and records stall_restarts=1
                r2 = client_wd.get(f"/{self.slugs[0]}/index.m3u8", headers={"X-Real-IP": "192.168.1.99"})
                self.assertEqual(r2.status_code, 200)
                self.assertIn(b"#EXT-X-DISCONTINUITY\n#EXTINF:1.0,\nseg_2_003.ts", r2.data)
                st = client_wd.get("/api/status").get_json()
                self.assertEqual(st["streams"][self.slugs[0]]["stall_restarts"], 1)
                self.assertEqual([c["ip"] for c in st["streams"][self.slugs[0]]["clients"]], ["192.168.1.99"])

                # Expire retired dir -> cleanup_idle removes old dir and seg_1_002.ts now returns 404
                with mgr_wd._lock:
                    for key in list(mgr_wd._retired_dirs):
                        old_dir, _ = mgr_wd._retired_dirs[key]
                        mgr_wd._retired_dirs[key] = (old_dir, time.monotonic() - 1.0)
                mgr_wd.cleanup_idle()
                self.assertFalse(spawned[0].out_dir.exists())
                self.assertEqual(client_wd.get(f"/{self.slugs[0]}/seg_1_002.ts").status_code, 404)

                # Trigger 2 more stalls (total 3 within window), then 4th stall hits cap and stops with cooldown
                for expected_restarts in (2, 3):
                    cur = mgr_wd._procs[self.slugs[0]]
                    cur.last_playlist_progress_at = time.monotonic() - 10.0
                    self.assertEqual(mgr_wd.check_stalled_streams(), 1)
                    self.assertEqual(client_wd.get(f"/{self.slugs[0]}/index.m3u8").status_code, 200)
                    self.assertEqual(mgr_wd._procs[self.slugs[0]].stall_restarts, expected_restarts)

                cur_last = mgr_wd._procs[self.slugs[0]]
                cur_last.last_playlist_progress_at = time.monotonic() - 10.0
                self.assertEqual(mgr_wd.check_stalled_streams(), 0)
                self.assertNotIn(self.slugs[0], mgr_wd._procs)
                self.assertEqual(client_wd.get(f"/{self.slugs[0]}/index.m3u8").status_code, 502)
                self.assertEqual(mgr_wd.get_history(limit=1)[0]["reason"], "stall limit reached")
        finally:
            mgr_wd.shutdown()

    def test_settings_persistence_profile_switch_seamless_restart_and_ro_fallback(self) -> None:
        settings_file = self.root / "settings.json"
        cfg_ps = proxy_app.Config(
            m3u_path=str(self.m3u),
            settings_path=str(settings_file),
            playback_profile="balanced",
            hls_dir=self.root / "hls_ps",
            ffmpeg_hwaccel="none",
            wait_playlist_timeout=0.6,
        )
        mgr_ps = proxy_app.ProxyManager(cfg_ps)
        mgr_ps.reload_if_changed()
        client_ps = proxy_app.create_app(mgr_ps).test_client()
        spawned_cmds: list[list[str]] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> FakePopen:
            spawned_cmds.append(cmd)
            start_num = int(cmd[cmd.index("-start_number") + 1]) if "-start_number" in cmd else 0
            seg_tpl = Path(cmd[cmd.index("-hls_segment_filename") + 1]).name
            seg0 = seg_tpl.replace("%03d", f"{start_num:03d}")
            seg1 = seg_tpl.replace("%03d", f"{start_num + 1:03d}")
            seg2 = seg_tpl.replace("%03d", f"{start_num + 2:03d}")
            body = (
                f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n"
                f"#EXT-X-MEDIA-SEQUENCE:{start_num}\n"
                f"#EXTINF:1.0,\n{seg0}\n"
                f"#EXTINF:3.0,\n{seg1}\n"
                f"#EXTINF:3.0,\n{seg2}\n"
            ).encode("utf-8")
            return FakePopen(
                cmd,
                create_playlist=True,
                playlist_body=body,
                segments={seg0: b"P0", seg1: b"P1", seg2: b"P2"},
            )

        try:
            # Dashboard HTML includes preset switcher UI
            dash_html = client_ps.get("/").get_data(as_text=True)
            self.assertIn("播放防抖预设", dash_html)

            with mock.patch("app.subprocess.Popen", side_effect=fake_popen):
                self.assertEqual(client_ps.get(f"/{self.slugs[0]}/index.m3u8").status_code, 200)
                self.assertEqual(spawned_cmds[0][spawned_cmds[0].index("-hls_time") + 1], "3")
                self.assertEqual(spawned_cmds[0][spawned_cmds[0].index("-maxrate") + 1], "6000k")

                # Switch to stable_wan -> persists to settings.json and seamlessly restarts active stream!
                r_sw = client_ps.post(
                    "/api/settings",
                    json={"playback_profile": "stable_wan", "epg_optimize_tvg_name": False},
                )
                self.assertEqual(r_sw.status_code, 200)
                body_sw = r_sw.get_json()
                self.assertEqual(body_sw["playback_profile"], "stable_wan")
                self.assertFalse(body_sw["epg_optimize_tvg_name"])
                self.assertEqual(body_sw["restarted_streams"], 1)
                self.assertTrue(body_sw["persisted"])
                self.assertTrue(settings_file.is_file())

                self.assertEqual(len(spawned_cmds), 2)
                self.assertEqual(spawned_cmds[1][spawned_cmds[1].index("-hls_time") + 1], "4")
                self.assertEqual(spawned_cmds[1][spawned_cmds[1].index("-maxrate") + 1], "3000k")
                self.assertIn("min(ih,720)", spawned_cmds[1][spawned_cmds[1].index("-vf") + 1])
                self.assertEqual(spawned_cmds[1][spawned_cmds[1].index("-start_number") + 1], "3")

                # Old segment stays servable during switch transition
                r_old = client_ps.get(f"/{self.slugs[0]}/seg_1_000.ts")
                self.assertEqual(r_old.status_code, 200)
                self.assertEqual(r_old.data, b"P0")
                r_old.close()

                # Invalid profile rejected with 400
                r_bad = client_ps.post("/api/settings", json={"playback_profile": "ultra_mega"})
                self.assertEqual(r_bad.status_code, 400)

                # Read-only mount / write failure gracefully falls back to memory-only without error
                with mock.patch("iptv_proxy.manager.os.replace", side_effect=OSError(30, "Read-only file system")):
                    r_ro = client_ps.post("/api/settings", json={"playback_profile": "fast_lan"})
                    self.assertEqual(r_ro.status_code, 200)
                    ro_json = r_ro.get_json()
                    self.assertEqual(ro_json["playback_profile"], "fast_lan")
                    self.assertFalse(ro_json["persisted"])
                    self.assertFalse(ro_json["settings_storage"]["writable"])
                    self.assertEqual(mgr_ps.playback_profile, "fast_lan")
        finally:
            mgr_ps.shutdown()

        # Restart simulation: a new ProxyManager loads persisted settings ("stable_wan", epg_optimize=False)
        mgr_reloaded = proxy_app.ProxyManager(cfg_ps)
        try:
            self.assertEqual(mgr_reloaded.playback_profile, "stable_wan")
            self.assertFalse(mgr_reloaded.epg_optimize_tvg_name)
            self.assertEqual(mgr_reloaded.effective_config().ffmpeg_max_height, 720)
            self.assertEqual(mgr_reloaded.effective_config().hls_time, 4)
        finally:
            mgr_reloaded.shutdown()

    def test_admin_auth_login_lockout_escalation_and_player_bypass(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "ADMIN_PASSWORD": "  MySecret#123  ",
                "ADMIN_SESSION_TTL": "3600",
                "ADMIN_MAX_ATTEMPTS": "3",
                "ADMIN_LOCKOUT_SECONDS": "600",
            },
            clear=True,
        ):
            cfg_env = proxy_app.Config.from_env()
        self.assertEqual(cfg_env.admin_password, "  MySecret#123  ")
        self.assertEqual(cfg_env.admin_session_ttl, 3600.0)
        self.assertEqual(cfg_env.admin_max_attempts, 3)
        self.assertEqual(cfg_env.admin_lockout_seconds, 600.0)

        with mock.patch.dict(os.environ, {"ADMIN_PASSWORD": "   "}, clear=True):
            self.assertEqual(proxy_app.Config.from_env().admin_password, "")

        cfg_auth = proxy_app.Config(
            m3u_path=str(self.m3u),
            hls_dir=self.root / "hls_auth",
            ffmpeg_hwaccel="none",
            admin_password="Secret#2026",
            admin_max_attempts=3,
            admin_lockout_seconds=600.0,
            wait_playlist_timeout=0.6,
        )
        mgr_auth = proxy_app.ProxyManager(cfg_auth)
        mgr_auth.reload_if_changed()
        app_auth = proxy_app.create_app(mgr_auth)
        auth_mgr = app_auth.config["ADMIN_AUTH"]
        client_a = app_auth.test_client()
        client_b = app_auth.test_client()

        try:
            # Unauthenticated dashboard redirects to /login; /login renders login page
            r_root = client_a.get("/")
            self.assertEqual(r_root.status_code, 302)
            self.assertTrue(r_root.headers["Location"].endswith("/login"))

            r_login_page = client_a.get("/login")
            self.assertEqual(r_login_page.status_code, 200)
            self.assertIn("IPTV Proxy 后台登录", r_login_page.get_data(as_text=True))

            # Management APIs blocked with 401 when unauthenticated
            for method, path in (
                ("GET", "/api/status"),
                ("GET", "/api/channels"),
                ("GET", "/api/logs"),
                ("POST", "/api/settings"),
                ("POST", "/api/reload"),
                ("POST", f"/api/streams/{self.slugs[0]}/stop"),
            ):
                resp = client_a.open(path, method=method, json={})
                self.assertEqual(resp.status_code, 401, msg=f"expected 401 for {method} {path}")
                self.assertTrue(resp.get_json()["auth_required"])

            # /health returns minimal ok payload when unauthenticated (no stream/client leak)
            h_anon = client_a.get("/health")
            self.assertEqual(h_anon.status_code, 200)
            self.assertEqual(h_anon.get_json(), {"status": "ok"})

            # IPTV playback & subscription endpoints stay accessible without admin login
            self.assertEqual(client_a.get("/iptv.m3u").status_code, 200)
            with mock.patch("app.subprocess.Popen", side_effect=lambda cmd, **_kw: FakePopen(cmd, create_playlist=True)):
                self.assertEqual(client_a.get(f"/{self.slugs[0]}/index.m3u8").status_code, 200)

            ip_a = {"X-Real-IP": "10.1.1.1"}
            ip_b = {"X-Real-IP": "10.2.2.2"}

            # 3 wrong passwords -> 10 minute (600s) lockout
            r1 = client_a.post("/api/login", json={"password": "bad1"}, headers=ip_a)
            self.assertEqual(r1.status_code, 401)
            self.assertEqual(r1.get_json()["attempts_remaining"], 2)
            self.assertFalse(r1.get_json()["locked"])

            r2 = client_a.post("/api/login", json={"password": "bad2"}, headers=ip_a)
            self.assertEqual(r2.status_code, 401)
            self.assertEqual(r2.get_json()["attempts_remaining"], 1)

            r3 = client_a.post("/api/login", json={"password": "bad3"}, headers=ip_a)
            self.assertEqual(r3.status_code, 429)
            b3 = r3.get_json()
            self.assertTrue(b3["locked"])
            self.assertEqual(b3["lockout_level"], 1)
            self.assertGreaterEqual(b3["retry_after"], 595)
            self.assertLessEqual(b3["retry_after"], 600)
            self.assertIn("Retry-After", r3.headers)

            # During lockout, even the correct password from the locked IP is rejected with 429
            r_during = client_a.post("/api/login", json={"password": "Secret#2026"}, headers=ip_a)
            self.assertEqual(r_during.status_code, 429)

            # Another IP is unaffected by IP A's lockout and can log in (with Secure cookie under HTTPS)
            r_b_ok = client_b.post(
                "/api/login",
                json={"password": "Secret#2026"},
                headers={**ip_b, "X-Forwarded-Proto": "https"},
            )
            self.assertEqual(r_b_ok.status_code, 200)
            set_cookie_b = r_b_ok.headers.get("Set-Cookie", "")
            self.assertIn("HttpOnly", set_cookie_b)
            self.assertIn("SameSite=Lax", set_cookie_b)
            self.assertIn("Secure", set_cookie_b)

            # Simulate first 10m lockout expiring, then 3 more wrong attempts -> escalates to 20m (1200s)!
            with auth_mgr._lock:
                auth_mgr._attempts["10.1.1.1"].locked_until = time.monotonic() - 1.0

            self.assertEqual(client_a.post("/api/login", json={"password": "x1"}, headers=ip_a).status_code, 401)
            self.assertEqual(client_a.post("/api/login", json={"password": "x2"}, headers=ip_a).status_code, 401)
            r6 = client_a.post("/api/login", json={"password": "x3"}, headers=ip_a)
            self.assertEqual(r6.status_code, 429)
            b6 = r6.get_json()
            self.assertEqual(b6["lockout_level"], 2)
            self.assertGreaterEqual(b6["retry_after"], 1195)
            self.assertLessEqual(b6["retry_after"], 1200)

            # Expire 20m lockout -> correct password succeeds, resets lockout level, and grants dashboard/API access
            with auth_mgr._lock:
                auth_mgr._attempts["10.1.1.1"].locked_until = time.monotonic() - 1.0

            r_ok = client_a.post("/api/login", json={"password": "Secret#2026"}, headers=ip_a)
            self.assertEqual(r_ok.status_code, 200)
            set_cookie_a = r_ok.headers.get("Set-Cookie", "")
            self.assertIn("HttpOnly", set_cookie_a)
            self.assertNotIn("Secure", set_cookie_a)
            raw_token = set_cookie_a.split("iptv_admin_session=", 1)[1].split(";", 1)[0]

            self.assertEqual(auth_mgr.lockout_status("10.1.1.1")["lockout_level"], 0)
            r_dash = client_a.get("/")
            self.assertEqual(r_dash.status_code, 200)
            self.assertIn("退出登录", r_dash.get_data(as_text=True))
            self.assertEqual(client_a.get("/api/status").status_code, 200)
            self.assertIn("streams", client_a.get("/health").get_json())

            # Logout revokes session server-side so replaying the old cookie is rejected
            self.assertEqual(client_a.post("/api/logout").status_code, 200)
            self.assertEqual(client_a.get("/api/status").status_code, 401)
            client_replay = app_auth.test_client()
            client_replay.set_cookie("iptv_admin_session", raw_token)
            self.assertEqual(client_replay.get("/api/status").status_code, 401)
        finally:
            mgr_auth.shutdown()


if __name__ == "__main__":
    unittest.main()
