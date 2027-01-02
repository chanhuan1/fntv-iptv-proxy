from __future__ import annotations

import gzip
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as proxy_app  # noqa: E402
from tests.test_app import FakePopen  # noqa: E402


class _FakeHTTPResp:
    def __init__(self, body: bytes, *, url: str = "http://upstream.example/live.m3u8", content_type: str = "application/vnd.apple.mpegurl", headers: dict[str, str] | None = None) -> None:
        self._bio = io.BytesIO(body)
        self._url = url
        self.headers = {"Content-Type": content_type, **(headers or {})}
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        return self._bio.read(n)

    def geturl(self) -> str:
        return self._url

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> _FakeHTTPResp:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


class TestIPTVManagementPlatform(unittest.TestCase):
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
        self.db_path = self.root / "iptv.db"
        self.settings_path = self.root / "settings.json"
        self.hls = self.root / "hls"
        self.m3u = self.root / "iptv_channels.m3u"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_manager(self, *, with_local_m3u: bool = False, **cfg_kwargs: object) -> tuple[proxy_app.ProxyManager, object]:
        m3u_path: str | None = None
        if with_local_m3u:
            self.m3u.write_text(
                '#EXTM3U x-tvg-url="http://local.epg/e.xml"\n'
                '#EXTINF:-1 tvg-name="CCTV-1" group-title="央视频道",CCTV-1高清\n'
                "rtsp://10.0.0.1/cctv1\n"
                '#EXTINF:-1 tvg-name="购物频道" group-title="其他",乐享购物\n'
                "rtsp://10.0.0.1/shop\n",
                encoding="utf-8",
            )
            m3u_path = str(self.m3u)
        else:
            m3u_path = str(self.root / "nonexistent.m3u")

        cfg = proxy_app.Config(
            m3u_path=m3u_path,
            db_path=str(self.db_path),
            settings_path=str(self.settings_path),
            hls_dir=self.hls,
            ffmpeg_hwaccel="none",
            wait_playlist_timeout=0.6,
            **cfg_kwargs,
        )
        mgr = proxy_app.ProxyManager(cfg)
        mgr.reload_if_changed(force=True)
        flask_app = proxy_app.create_app(mgr)
        self.addCleanup(mgr.shutdown)
        return mgr, flask_app

    def test_parse_txt_m3u_headers_and_txt_export(self) -> None:
        txt_sample = (
            "央视频道,#genre#\n"
            "CCTV-1,http://10.0.0.1/c1.m3u8#http://10.0.0.2/c1_bak.m3u8$备用线路\n"
            "CCTV-2,rtsp://10.0.0.1/c2\n"
            "卫视频道,#genre#\n"
            "湖南卫视,https://cdn.example/hn.m3u8\n"
            "无效行,ftp://bad/url\n"
        )
        chs, epg = proxy_app.parse_playlist_text(txt_sample)
        self.assertIsNone(epg)
        self.assertEqual(len(chs), 4)
        self.assertEqual(chs[0]["name"], "CCTV-1")
        self.assertEqual(chs[0]["url"], "http://10.0.0.1/c1.m3u8")
        self.assertEqual(chs[0]["extras"]["group-title"], "央视频道")
        self.assertEqual(chs[1]["name"], "CCTV-1")
        self.assertEqual(chs[1]["url"], "http://10.0.0.2/c1_bak.m3u8")
        self.assertEqual(chs[3]["extras"]["group-title"], "卫视频道")

        m3u_headers = (
            "#EXTM3U\n"
            '#EXTINF:-1 group-title="卫视",东方卫视\n'
            "#EXTVLCOPT:http-user-agent=CustomPlayer/2.0\n"
            "#EXTVLCOPT:http-referrer=https://ref.example/\n"
            "https://live.example/dfws.m3u8\n"
        )
        mchs, _ = proxy_app.parse_playlist_text(m3u_headers)
        self.assertEqual(len(mchs), 1)
        self.assertEqual(mchs[0]["user_agent"], "CustomPlayer/2.0")
        self.assertEqual(mchs[0]["referer"], "https://ref.example/")

        txt_out = proxy_app.generate_proxy_txt(chs, "http://nas:18888")
        self.assertIn("央视频道,#genre#", txt_out)
        self.assertIn("卫视频道,#genre#", txt_out)
        self.assertIn(f"CCTV-1,http://nas:18888/{chs[0]['slug']}/index.m3u8", txt_out)

    def test_multi_source_upload_remote_manual_local_aggregation_and_priority(self) -> None:
        mgr, flask_app = self._make_manager(with_local_m3u=True)
        client = flask_app.test_client()

        # 1. Built-in local source is present and cannot be deleted while file exists
        sources = client.get("/api/sources").get_json()["sources"]
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["id"], "builtin_local")
        self.assertEqual(sources[0]["channel_count"], 2)
        self.assertEqual(client.delete("/api/sources/builtin_local").status_code, 400)

        # 2. Upload GB18030 TXT source via multipart/form-data
        gbk_txt = "卫视频道,#genre#\n湖南卫视,http://10.0.1.1/hn.m3u8\nCCTV-1,rtsp://10.0.0.1/cctv1\n".encode("gb18030")
        r_up = client.post(
            "/api/sources",
            data={
                "name": "上传TXT源",
                "source_type": "upload",
                "proxy_mode": "direct",
                "file": (io.BytesIO(gbk_txt), "my_list.txt"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(r_up.status_code, 201)
        up_src = r_up.get_json()["source"]
        self.assertEqual(up_src["channel_count"], 2)

        # Duplicate URL (rtsp://10.0.0.1/cctv1) is deduplicated keeping higher-priority local source!
        chs = client.get("/api/channels").get_json()["channels"]
        self.assertEqual(len(chs), 3)
        cctv1 = next(c for c in chs if c["name"] == "CCTV-1高清")
        self.assertEqual(cctv1["source_id"], "builtin_local")
        hn = next(c for c in chs if c["name"] == "湖南卫视")
        self.assertEqual(hn["effective_proxy_mode"], "direct")

        # 3. Remote gzipped M3U source
        remote_m3u = gzip.compress(
            (
                '#EXTM3U x-tvg-url="http://remote.epg/e.xml"\n'
                '#EXTINF:-1 group-title="央视频道",CCTV-1备用\n'
                "https://cdn.example/cctv1.m3u8\n"
            ).encode("utf-8")
        )
        with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResp(remote_m3u, content_type="application/gzip")):
            r_rem = client.post(
                "/api/sources",
                json={
                    "name": "远程订阅源",
                    "source_type": "remote",
                    "url": "https://sub.example/live.m3u.gz?token=TOPSECRET",
                    "refresh_interval_hours": 12,
                    "proxy_mode": "http_proxy",
                    "user_agent": "MyBox/1.0",
                    "referer": "https://ref.example",
                },
            )
        self.assertEqual(r_rem.status_code, 201)
        rem_src = r_rem.get_json()["source"]
        self.assertEqual(rem_src["channel_count"], 1)

        # Remote list masks secret in url_masked
        src_list = client.get("/api/sources").get_json()["sources"]
        rem_item = next(s for s in src_list if s["id"] == rem_src["id"])
        self.assertNotIn("TOPSECRET", rem_item["url_masked"])
        self.assertIn("token=***", rem_item["url_masked"])

        # Refresh failure preserves previously cached channels and records last_error
        with mock.patch("urllib.request.urlopen", side_effect=OSError("Connection timed out")):
            r_fail = client.post(f"/api/sources/{rem_src['id']}/refresh")
            self.assertEqual(r_fail.status_code, 502)
            self.assertIn("timed out", r_fail.get_json()["error"])
        self.assertEqual(len(client.get("/api/channels").get_json()["channels"]), 4)

        # 4. Manual channel add (single + batch)
        r_man1 = client.post(
            "/api/channels",
            json={"name": "手动测试台", "url": "http://10.0.9.9/test.ts", "group": "自建分组"},
        )
        self.assertEqual(r_man1.status_code, 201)
        r_man2 = client.post(
            "/api/channels",
            json={"raw_text": "粘贴台A,http://10.0.9.9/a.ts\nhttp://10.0.9.9/b.ts\n", "group": "自建分组"},
        )
        self.assertEqual(r_man2.status_code, 201)
        self.assertEqual(r_man2.get_json()["added"], 2)
        self.assertEqual(len(client.get("/api/channels").get_json()["channels"]), 7)

        # 5. Reordering sources updates priority cleanly
        all_ids = [s["id"] for s in client.get("/api/sources").get_json()["sources"]]
        rev_ids = list(reversed(all_ids))
        r_ord = client.post("/api/sources/reorder", json={"source_ids": rev_ids})
        self.assertEqual(r_ord.status_code, 200)
        self.assertEqual([s["id"] for s in r_ord.get_json()["sources"]], rev_ids)

        # 6. Deleting uploaded source removes its channels
        self.assertEqual(client.delete(f"/api/sources/{up_src['id']}").status_code, 200)
        names_after = {c["name"] for c in client.get("/api/channels").get_json()["channels"]}
        self.assertNotIn("湖南卫视", names_after)

    def test_three_proxy_modes_and_http_relay_security_and_headers(self) -> None:
        mgr, flask_app = self._make_manager(with_local_m3u=False)
        client = flask_app.test_client()

        # Add 3 sources with 3 proxy modes
        client.post(
            "/api/sources",
            json={
                "name": "FFmpeg源",
                "source_type": "upload",
                "proxy_mode": "ffmpeg",
                "user_agent": "FF-UA/1.0",
                "referer": "https://ff.ref",
                "raw_content": "央视1,http://10.1.0.1/c1.ts\n",
            },
        )
        client.post(
            "/api/sources",
            json={
                "name": "HTTP转发源",
                "source_type": "upload",
                "proxy_mode": "http_proxy",
                "user_agent": "RelayUA/2.0",
                "referer": "https://relay.ref",
                "raw_content": "转发HLS,https://origin.example/live/master.m3u8\n非HTTP回退,rtsp://10.1.0.2/live\n",
            },
        )
        client.post(
            "/api/sources",
            json={
                "name": "直连源",
                "source_type": "upload",
                "proxy_mode": "direct",
                "raw_content": "直连台,https://public.example/direct.m3u8\n",
            },
        )

        # Verify generated /iptv.m3u emits right URLs per mode
        m3u_out = client.get("/iptv.m3u").get_data(as_text=True)
        chs = {c["name"]: c for c in client.get("/api/channels").get_json()["channels"]}
        self.assertIn(f"http://localhost/{chs['央视1']['slug']}/index.m3u8", m3u_out)
        self.assertIn(f"http://localhost/relay/{chs['转发HLS']['slug']}", m3u_out)
        # RTSP channel in http_proxy source safely falls back to FFmpeg HLS URL
        self.assertIn(f"http://localhost/{chs['非HTTP回退']['slug']}/index.m3u8", m3u_out)
        self.assertEqual(chs["非HTTP回退"]["effective_proxy_mode"], "ffmpeg")
        # Direct mode outputs original upstream URL verbatim
        self.assertIn("https://public.example/direct.m3u8", m3u_out)

        # Verify FFmpeg command carries custom UA & Referer for HTTP source
        cmd = proxy_app.build_ffmpeg_cmd(
            "http://10.1.0.1/c1.ts",
            Path("/tmp/hls/hdr"),
            mgr.effective_config(),
            user_agent="FF-UA/1.0",
            referer="https://ff.ref",
        )
        self.assertIn("-user_agent", cmd)
        self.assertEqual(cmd[cmd.index("-user_agent") + 1], "FF-UA/1.0")
        self.assertIn("-headers", cmd)
        self.assertIn("Referer: https://ff.ref", cmd[cmd.index("-headers") + 1])

        # Verify HTTP Relay rewrites HLS manifest & signs sub-URLs with HMAC
        relay_slug = chs["转发HLS"]["slug"]
        upstream_manifest = (
            b"#EXTM3U\n"
            b'#EXT-X-KEY:METHOD=AES-128,URI="enc.key"\n'
            b"#EXTINF:4.0,\n"
            b"chunk_001.ts\n"
        )
        seen_headers: list[dict[str, str]] = []

        def fake_urlopen(req, timeout=10.0):
            seen_headers.append(dict(req.header_items()))
            url = req.full_url
            if url.endswith("master.m3u8"):
                return _FakeHTTPResp(upstream_manifest, url="https://origin.example/live/master.m3u8")
            if url.endswith("chunk_001.ts"):
                return _FakeHTTPResp(b"RELAY_TS_BYTES", url=url, content_type="video/mp2t", headers={"Content-Length": "14"})
            raise AssertionError(f"Unexpected URL {url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            r_man = client.get(f"/relay/{relay_slug}")
            self.assertEqual(r_man.status_code, 200)
            man_text = r_man.get_data(as_text=True)
            self.assertIn(f"/relay/{relay_slug}/part?u=", man_text)
            self.assertNotIn("chunk_001.ts", man_text)
            self.assertEqual(seen_headers[0].get("User-agent"), "RelayUA/2.0")
            self.assertEqual(seen_headers[0].get("Referer"), "https://relay.ref")

            # Extract rewritten segment URL and fetch through /relay/<slug>/part
            seg_line = [ln.strip() for ln in man_text.splitlines() if ln.startswith(f"/relay/{relay_slug}/part")][0]
            r_seg = client.get(seg_line)
            self.assertEqual(r_seg.status_code, 200)
            self.assertEqual(r_seg.data, b"RELAY_TS_BYTES")

            # Tampered signature or forged open-proxy URL must be rejected with 403!
            r_forged = client.get(f"/relay/{relay_slug}/part?u=aHR0cDovLzEyNy4wLjAuMS8&e=9999999999&s=deadbeef")
            self.assertEqual(r_forged.status_code, 403)
            # Wrong slug with valid signature must also be 403!
            other_slug = chs["央视1"]["slug"]
            r_wrong_slug = client.get(seg_line.replace(relay_slug, other_slug, 1))
            self.assertEqual(r_wrong_slug.status_code, 403)

    def test_channel_overrides_groups_filters_and_batch_actions(self) -> None:
        mgr, flask_app = self._make_manager(with_local_m3u=True)
        client = flask_app.test_client()

        chs_init = client.get("/api/channels?include_hidden=1").get_json()["channels"]
        slug_cctv1 = next(c["slug"] for c in chs_init if c["name"] == "CCTV-1高清")
        slug_shop = next(c["slug"] for c in chs_init if c["name"] == "乐享购物")

        # 1. Keyword blacklist rule hides "购物"
        r_rule = client.post("/api/filters", json={"pattern": "购物", "match_field": "name"})
        self.assertEqual(r_rule.status_code, 201)
        rule_id = r_rule.get_json()["rule"]["id"]
        pub_names = [c["name"] for c in client.get("/api/channels").get_json()["channels"]]
        self.assertNotIn("乐享购物", pub_names)
        all_map = {c["slug"]: c for c in client.get("/api/channels?include_hidden=1").get_json()["channels"]}
        self.assertIn("filter_rule", all_map[slug_shop]["hide_reasons"])

        # 2. Channel edit override (rename, group, logo, pinned) persists across local file reload!
        r_ed = client.put(
            f"/api/channels/{slug_cctv1}",
            json={"name": "央视一套VIP", "group": "精选频道", "tvg_logo": "https://img.test/c1.png", "pinned": True},
        )
        self.assertEqual(r_ed.status_code, 200)
        # Touch local M3U to trigger reload
        self.m3u.write_text(self.m3u.read_text(encoding="utf-8") + "\n#EXTINF:-1,北京卫视\nrtsp://10.0.0.1/bjws\n", encoding="utf-8")
        client.post("/api/reload")
        pub_after = client.get("/api/channels").get_json()["channels"]
        self.assertEqual(pub_after[0]["name"], "央视一套VIP")
        self.assertEqual(pub_after[0]["group"], "精选频道")
        self.assertTrue(pub_after[0]["pinned"])

        # 3. Group rename/merge & disable
        client.post("/api/groups", json={"name": "卫视频道", "display_name": "热门卫视"})
        m3u_grp = client.get("/iptv.m3u").get_data(as_text=True)
        self.assertIn('group-title="热门卫视"', m3u_grp)

        client.put("/api/groups/热门卫视", json={"enabled": False})
        self.assertNotIn("北京卫视", client.get("/iptv.m3u").get_data(as_text=True))
        client.put("/api/groups/热门卫视", json={"enabled": True})

        # Reorder groups so 热门卫视 comes before 精选频道 (unpin cctv1 first so group order decides)
        client.put(f"/api/channels/{slug_cctv1}", json={"pinned": False})
        client.post("/api/groups/reorder", json={"names": ["热门卫视", "精选频道"]})
        ordered_pub = client.get("/api/channels").get_json()["channels"]
        self.assertEqual(ordered_pub[0]["name"], "北京卫视")
        self.assertEqual(ordered_pub[1]["name"], "央视一套VIP")

        # 4. Batch actions
        client.post("/api/channels/batch", json={"action": "set_group", "slugs": [slug_cctv1], "group": "批量组"})
        self.assertEqual(
            client.get(f"/api/channels/{slug_cctv1}").get_json()["channel"]["group"],
            "批量组",
        )
        client.post("/api/channels/batch", json={"action": "reset_override", "slugs": [slug_cctv1]})
        self.assertEqual(
            client.get(f"/api/channels/{slug_cctv1}").get_json()["channel"]["name"],
            "CCTV-1高清",
        )

        # Delete filter rule restores 乐享购物
        self.assertEqual(client.delete(f"/api/filters/{rule_id}").status_code, 200)
        self.assertIn("乐享购物", [c["name"] for c in client.get("/api/channels").get_json()["channels"]])

    def test_auto_hide_consecutive_probe_failures_and_auto_restore(self) -> None:
        mgr, flask_app = self._make_manager(with_local_m3u=True)
        client = flask_app.test_client()

        client.post("/api/settings", json={"auto_hide_fail_threshold": 2, "auto_restore_on_probe_ok": True})
        chs = client.get("/api/channels").get_json()["channels"]
        slug_c1 = next(c["slug"] for c in chs if c["name"] == "CCTV-1高清")

        def run_probe_sync(ok: bool) -> None:
            res = proxy_app.ProbeResult(
                can_copy_video=ok,
                can_copy_audio=ok,
                probed_at=time.monotonic(),
                ok=ok,
                video_codec="h264" if ok else "",
                audio_codec="aac" if ok else "",
                height=1080 if ok else 0,
                latency_ms=80 if ok else 500,
                error="" if ok else "Connection refused",
            )
            with mock.patch("iptv_proxy.manager.probe_stream", return_value=res):
                client.post("/api/probe", json={"slugs": [slug_c1], "include_hidden": True})
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and mgr.probe_status()["running"]:
                    time.sleep(0.02)

        # 1st failure: still visible
        run_probe_sync(False)
        self.assertIn(slug_c1, [c["slug"] for c in client.get("/api/channels").get_json()["channels"]])

        # 2nd consecutive failure: auto-hidden!
        run_probe_sync(False)
        self.assertNotIn(slug_c1, [c["slug"] for c in client.get("/api/channels").get_json()["channels"]])
        all_c = {c["slug"]: c for c in client.get("/api/channels?include_hidden=1").get_json()["channels"]}
        self.assertTrue(all_c[slug_c1]["auto_hidden"])
        self.assertEqual(all_c[slug_c1]["consecutive_failures"], 2)

        # Probe recovers -> auto-restored!
        run_probe_sync(True)
        self.assertIn(slug_c1, [c["slug"] for c in client.get("/api/channels").get_json()["channels"]])
        all_c2 = {c["slug"]: c for c in client.get("/api/channels?include_hidden=1").get_json()["channels"]}
        self.assertFalse(all_c2[slug_c1]["auto_hidden"])
        self.assertEqual(all_c2[slug_c1]["consecutive_failures"], 0)

    def test_custom_subscriptions_stream_token_web_password_and_wizard(self) -> None:
        mgr, flask_app = self._make_manager(with_local_m3u=False)
        client = flask_app.test_client()

        # Fresh start needs setup wizard
        self.assertTrue(client.get("/api/status").get_json()["needs_setup"])

        # Add source & complete wizard
        r_s1 = client.post(
            "/api/sources",
            json={
                "name": "主源",
                "source_type": "upload",
                "raw_content": (
                    "#EXTM3U\n"
                    '#EXTINF:-1 group-title="央视频道",CCTV-1\nrtsp://10.0.0.1/c1\n'
                    '#EXTINF:-1 group-title="卫视频道",浙江卫视\nhttp://10.0.0.1/zj.m3u8\n'
                ),
            },
        )
        src_id = r_s1.get_json()["source"]["id"]

        # Set Web admin password -> auto-issues cookie & persists hash in SQLite
        r_pw = client.post("/api/auth/password", json={"new_password": "WebPass#2026"})
        self.assertEqual(r_pw.status_code, 200)
        self.assertTrue(r_pw.get_json()["auth_enabled"])
        self.assertEqual(r_pw.get_json()["auth_source"], "web")
        stored_hash = mgr.get_web_password_hash()
        self.assertTrue(stored_hash.startswith("pbkdf2:sha256:"))
        self.assertNotIn("WebPass#2026", stored_hash)

        # Unauthenticated client is blocked from /api/status until logged in
        anon = flask_app.test_client()
        self.assertEqual(anon.get("/api/status").status_code, 401)
        self.assertEqual(anon.post("/api/login", json={"password": "WebPass#2026"}).status_code, 200)
        self.assertEqual(anon.get("/api/status").status_code, 200)

        # Complete setup wizard
        client.post("/api/setup/complete")
        self.assertFalse(client.get("/api/status").get_json()["needs_setup"])

        # Create custom sub-subscription filtering to 卫视频道 + direct mode
        r_sub = client.post(
            "/api/subscriptions",
            json={
                "name": "外网卫视",
                "slug": "wan-tv",
                "source_ids": [src_id],
                "groups": ["卫视频道"],
                "proxy_mode_override": "direct",
            },
        )
        self.assertEqual(r_sub.status_code, 201)

        # Enable random stream token
        r_tok = client.post("/api/settings/token/generate")
        self.assertEqual(r_tok.status_code, 200)
        token = r_tok.get_json()["stream_token"]
        self.assertTrue(len(token) >= 16)

        # External unauthenticated player without token gets 403
        ext = flask_app.test_client()
        self.assertEqual(ext.get("/iptv.m3u").status_code, 403)
        self.assertEqual(ext.get("/iptv.txt").status_code, 403)
        self.assertEqual(ext.get("/sub/wan-tv.m3u").status_code, 403)
        self.assertEqual(ext.get("/epg.xml").status_code, 403)

        # With valid ?token=... player gets 200 and links include ?token=...
        r_m3u = ext.get(f"/iptv.m3u?token={token}")
        self.assertEqual(r_m3u.status_code, 200)
        m3u_txt = r_m3u.get_data(as_text=True)
        self.assertIn(f"/epg.xml?token={token}", m3u_txt)
        self.assertIn(f"/index.m3u8?token={token}", m3u_txt)

        # Custom subscription filters to 卫视频道 only & direct URL
        r_sub_m3u = ext.get(f"/sub/wan-tv.m3u?token={token}")
        self.assertEqual(r_sub_m3u.status_code, 200)
        sub_txt = r_sub_m3u.get_data(as_text=True)
        self.assertIn("浙江卫视", sub_txt)
        self.assertIn("http://10.0.0.1/zj.m3u8", sub_txt)
        self.assertNotIn("CCTV-1", sub_txt)

        # Custom TXT subscription & download header
        r_sub_txt = ext.get(f"/sub/wan-tv.txt?token={token}&download=1")
        self.assertEqual(r_sub_txt.status_code, 200)
        self.assertIn("attachment", r_sub_txt.headers.get("Content-Disposition", ""))
        self.assertIn("卫视频道,#genre#", r_sub_txt.get_data(as_text=True))

        # HLS index.m3u8 rewrites segment URLs to include ?token=...
        chs = client.get("/api/channels").get_json()["channels"]
        slug_c1 = next(c["slug"] for c in chs if c["name"] == "CCTV-1")
        with mock.patch("app.subprocess.Popen", side_effect=lambda cmd, **_kw: FakePopen(cmd, create_playlist=True)):
            self.assertEqual(ext.get(f"/{slug_c1}/index.m3u8").status_code, 403)
            r_pl = ext.get(f"/{slug_c1}/index.m3u8?token={token}")
            self.assertEqual(r_pl.status_code, 200)
            self.assertIn(f"seg_1_000.ts?token={token}".encode("ascii"), r_pl.data)
            self.assertEqual(ext.get(f"/{slug_c1}/seg_1_000.ts").status_code, 403)
            r_seg = ext.get(f"/{slug_c1}/seg_1_000.ts?token={token}")
            self.assertEqual(r_seg.status_code, 200)
            r_seg.close()

    def test_full_settings_backup_restore_and_static_assets(self) -> None:
        mgr, flask_app = self._make_manager(with_local_m3u=False)
        client = flask_app.test_client()

        # Static assets & modular UI served cleanly without external CDN
        for asset in ("/static/css/app.css", "/static/js/app.js", "/static/vendor/hls.min.js"):
            with client.get(asset) as r_ast:
                self.assertEqual(r_ast.status_code, 200, msg=f"Missing static asset {asset}")
                self.assertGreater(len(r_ast.data), 100)

        # Configure source, override, group, filter, subscription & custom settings
        client.post("/api/sources", json={"name": "备份测试源", "source_type": "upload", "raw_content": "CCTV-5,rtsp://10.0.0.5/c5\n"})
        chs = client.get("/api/channels").get_json()["channels"]
        client.put(f"/api/channels/{chs[0]['slug']}", json={"name": "体育台", "group": "体育专区"})
        client.post("/api/filters", json={"pattern": "测试", "match_field": "name"})
        client.post("/api/subscriptions", json={"name": "体育订阅", "slug": "sports", "groups": ["体育专区"]})
        r_set = client.post(
            "/api/settings",
            json={
                "max_concurrent": 6,
                "idle_timeout": 90,
                "ffmpeg_crf": 22,
                "auto_probe_enabled": True,
                "auto_probe_interval_hours": 12,
                "public_base_url": "https://tv.home.arpa",
            },
        )
        self.assertEqual(r_set.status_code, 200)
        # Direct edit of ffmpeg_crf switched profile to 'custom'
        self.assertEqual(r_set.get_json()["playback_profile"], "custom")

        # Export full JSON backup
        r_exp = client.get("/api/backup/export")
        self.assertEqual(r_exp.status_code, 200)
        backup = json.loads(r_exp.get_data(as_text=True))
        self.assertEqual(backup["format"], "fntv-iptv-backup")

        # Restore into a completely fresh SQLite DB & manager
        fresh_db = self.root / "fresh.db"
        fresh_cfg = proxy_app.Config(
            m3u_path=str(self.root / "none.m3u"),
            db_path=str(fresh_db),
            settings_path=str(self.root / "fresh_settings.json"),
            hls_dir=self.root / "hls_fresh",
            ffmpeg_hwaccel="none",
        )
        mgr2 = proxy_app.ProxyManager(fresh_cfg)
        self.addCleanup(mgr2.shutdown)
        c2 = proxy_app.create_app(mgr2).test_client()

        r_imp = c2.post("/api/backup/import", json=backup)
        self.assertEqual(r_imp.status_code, 200)
        self.assertEqual(r_imp.get_json()["imported"]["sources"], 1)

        c2_chs = c2.get("/api/channels").get_json()["channels"]
        self.assertEqual(len(c2_chs), 1)
        self.assertEqual(c2_chs[0]["name"], "体育台")
        self.assertEqual(c2_chs[0]["group"], "体育专区")
        self.assertEqual(len(c2.get("/api/filters").get_json()["rules"]), 1)
        self.assertEqual(len(c2.get("/api/subscriptions").get_json()["subscriptions"]), 1)
        vals2 = c2.get("/api/settings").get_json()["values"]
        self.assertEqual(vals2["max_concurrent"], 6)
        self.assertEqual(vals2["idle_timeout"], 90)
        self.assertTrue(vals2["auto_probe_enabled"])
        self.assertEqual(vals2["public_base_url"], "https://tv.home.arpa")

    def test_multiline_health_latency_sorting_and_ro_db_fallback_and_scheduler(self) -> None:
        mgr, flask_app = self._make_manager(with_local_m3u=False)
        client = flask_app.test_client()

        # Two sources both provide CCTV-1: source A (higher priority, slow/dead), source B (lower priority, fast/healthy)
        client.post(
            "/api/sources",
            json={
                "name": "主源A",
                "source_type": "upload",
                "priority": 10,
                "raw_content": "央视频道,#genre#\nCCTV-1高清,http://10.0.1.1/slow.ts\n",
            },
        )
        client.post(
            "/api/sources",
            json={
                "name": "备源B",
                "source_type": "upload",
                "priority": 20,
                "raw_content": "央视频道,#genre#\nCCTV-1,http://10.0.2.2/fast.ts\n",
            },
        )

        # Before probing, higher-priority source A comes first
        chs_before = client.get("/api/channels").get_json()["channels"]
        self.assertEqual(chs_before[0]["source_name"], "主源A")

        # After probing: source A fails (1st fail, not yet auto-hidden), source B succeeds fast -> B bubbles first!
        def fake_probe(url: str, _cfg: proxy_app.Config) -> proxy_app.ProbeResult:
            if "fast" in url:
                return proxy_app.ProbeResult(True, True, time.monotonic(), ok=True, video_codec="h264", audio_codec="aac", height=1080, latency_ms=45)
            return proxy_app.ProbeResult(False, False, time.monotonic(), ok=False, latency_ms=900, error="timeout")

        with mock.patch("iptv_proxy.manager.probe_stream", side_effect=fake_probe):
            client.post("/api/probe", json={})
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and mgr.probe_status()["running"]:
                time.sleep(0.02)

        chs_after = client.get("/api/channels").get_json()["channels"]
        self.assertEqual(chs_after[0]["source_name"], "备源B")
        self.assertEqual(chs_after[1]["source_name"], "主源A")

        # Scheduled refresh picks up a due remote source automatically
        remote_body = b"#EXTM3U\n#EXTINF:-1,ScheduledCh\nhttp://10.0.3.3/live.ts\n"
        with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResp(remote_body, content_type="audio/x-mpegurl")):
            r_rem = client.post(
                "/api/sources",
                json={
                    "name": "定时源",
                    "source_type": "remote",
                    "url": "https://sched.example/list.m3u",
                    "refresh_interval_hours": 6,
                    "fetch_now": False,
                },
            )
            rem_id = r_rem.get_json()["source"]["id"]
            mgr._last_scheduler_tick = 0.0
            mgr.run_scheduled_tasks()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                s = mgr.get_source(rem_id)
                if s and s["channel_count"] == 1:
                    break
                time.sleep(0.02)
            self.assertEqual(mgr.get_source(rem_id)["channel_count"], 1)

        # Unwritable DB path gracefully falls back to in-memory SQLite without crashing
        bad_dir_as_file = self.root / "not_a_dir"
        bad_dir_as_file.write_text("blocker", encoding="utf-8")
        ro_store = proxy_app.IPTVStore(bad_dir_as_file / "iptv.db")
        try:
            self.assertFalse(ro_store.writable)
            self.assertTrue(ro_store.storage_status()["in_memory"])
            src = ro_store.create_source(name="内存源", source_type="manual")
            self.assertEqual(src["name"], "内存源")
        finally:
            ro_store.close()

    def test_audit_bug_regressions(self) -> None:
        mgr, flask_app = self._make_manager(with_local_m3u=False)
        client = flask_app.test_client()

        # 1. Invalid source numeric fields return 400 (never 500), whitespace password returns 400
        self.assertEqual(
            client.post("/api/sources", json={"name": "Bad", "source_type": "remote", "url": "http://x/a.m3u", "refresh_interval_hours": "abc"}).status_code,
            400,
        )
        self.assertEqual(
            client.post("/api/sources", json={"name": "Bad2", "source_type": "upload", "priority": "xyz", "raw_content": "A,http://x/1.ts"}).status_code,
            400,
        )
        self.assertEqual(client.post("/api/auth/password", json={"new_password": "    "}).status_code, 400)

        # 2. TXT parser preserves '$' inside query strings while stripping trailing '$remark'
        txt = (
            "测试组,#genre#\n"
            "带参数台,http://10.0.0.1/live?id=a$b&k=1\n"
            "带备注台,http://10.0.0.1/live2.m3u8$超清线路\n"
        )
        parsed, _ = proxy_app.parse_playlist_text(txt)
        self.assertEqual(parsed[0]["url"], "http://10.0.0.1/live?id=a$b&k=1")
        self.assertEqual(parsed[1]["url"], "http://10.0.0.1/live2.m3u8")

        # 3. Web-only deployment (no local M3U) keeps /iptv.m3u render cache hot across repeated requests
        client.post(
            "/api/sources",
            json={
                "name": "纯Web源",
                "source_type": "upload",
                "raw_content": "#EXTM3U\n#EXTINF:-1,CCTV-1高清\nrtsp://10.0.0.1/c1\n#EXTINF:-1,湖南卫视\nhttp://10.0.0.2/hn.m3u8\n",
            },
        )
        with mock.patch("iptv_proxy.manager.generate_proxy_m3u", wraps=proxy_app.generate_proxy_m3u) as spy:
            r1 = client.get("/iptv.m3u")
            r2 = client.get("/iptv.m3u")
            self.assertEqual(r1.data, r2.data)
            self.assertEqual(spy.call_count, 1)

        # 4. Explicit custom_group ("其他") and custom_tvg_name survive auto_group & EPG optimize_tvg_name
        chs = {c["name"]: c for c in client.get("/api/channels").get_json()["channels"]}
        slug_c1 = chs["CCTV-1高清"]["slug"]
        client.put(f"/api/channels/{slug_c1}", json={"group": "其他", "tvg_name": "CustomEPGName"})
        sample_xml = b'<?xml version="1.0"?><tv><channel id="1"><display-name>CCTV1</display-name></channel></tv>'
        with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResp(sample_xml, content_type="application/xml")):
            mgr.epg.refresh(force=True)
        m3u_custom = client.get("/iptv.m3u").get_data(as_text=True)
        self.assertIn('group-title="其他"', m3u_custom)
        self.assertIn('tvg-name="CustomEPGName"', m3u_custom)

        # 5. Chained group rename (卫视频道 -> 热门卫视 -> 精品卫视)
        client.post("/api/groups", json={"name": "卫视频道", "display_name": "热门卫视"})
        client.post("/api/groups", json={"name": "热门卫视", "display_name": "精品卫视"})
        self.assertIn('group-title="精品卫视"', client.get("/iptv.m3u").get_data(as_text=True))

        # 6. Ungrouped ("未分组") hide works when auto_group=False
        client.post("/api/settings", json={"auto_group": False})
        client.put("/api/groups/未分组", json={"enabled": False})
        # 湖南卫视 has empty original group -> mapped to 未分组 -> now hidden!
        self.assertNotIn("湖南卫视", client.get("/iptv.m3u").get_data(as_text=True))
        client.put("/api/groups/未分组", json={"enabled": True})
        client.post("/api/settings", json={"auto_group": True})

        # 7. preview_url includes stream token when enabled
        r_tok = client.post("/api/settings/token/generate").get_json()
        tok = r_tok["stream_token"]
        chs_tok = client.get("/api/channels").get_json()["channels"]
        self.assertIn(f"token={tok}", chs_tok[0]["preview_url"])
        client.post("/api/settings", json={"stream_token": ""})

        # 8. HTTP Relay: gzipped M3U8, Range/206 forwarding, and unsafe redirect blocking
        slug_hn = chs["湖南卫视"]["slug"]
        gz_m3u8 = gzip.compress(b"#EXTM3U\n#EXTINF:2.0,\nseg0.ts\n")
        with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResp(gz_m3u8, url="http://10.0.0.2/hn.m3u8")):
            r_gz = client.get(f"/relay/{slug_hn}")
            self.assertEqual(r_gz.status_code, 200)
            self.assertIn(f"/relay/{slug_hn}/part?u=", r_gz.get_data(as_text=True))

        range_seen: list[str] = []

        class _PartialResp(_FakeHTTPResp):
            status = 206

        def fake_partial(req, timeout=10.0):
            range_seen.append(req.get_header("Range") or "")
            return _PartialResp(
                b"PART",
                url="http://10.0.0.2/seg.m4s",
                content_type="video/iso.segment",
                headers={"Content-Length": "4", "Content-Range": "bytes 0-3/100", "Accept-Ranges": "bytes"},
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_partial):
            r_206 = client.get(f"/relay/{slug_hn}", headers={"Range": "bytes=0-3"})
            self.assertEqual(r_206.status_code, 206)
            self.assertEqual(r_206.headers.get("Content-Range"), "bytes 0-3/100")
            self.assertEqual(range_seen[0], "bytes=0-3")

        with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResp(b"secret", url="ftp://evil/file")):
            r_bad_redir = client.get(f"/relay/{slug_hn}")
            self.assertEqual(r_bad_redir.status_code, 502)

        # 9. Backup import rollback preserves existing data on corrupt backup
        bad_backup = {
            "format": "fntv-iptv-backup",
            "version": 1,
            "sources": [{"id": "s1", "name": "BadPri", "priority": "not-an-int"}],
        }
        r_bad_imp = client.post("/api/backup/import", json=bad_backup)
        self.assertEqual(r_bad_imp.status_code, 400)
        # Existing source is completely intact after rollback!
        self.assertEqual(len(client.get("/api/sources").get_json()["sources"]), 1)

    def test_brand_icons_favicons_and_manifest(self) -> None:
        mgr, flask_app = self._make_manager(with_local_m3u=False, admin_password="BrandPass#2027")
        anon = flask_app.test_client()

        # Root favicon & apple-touch-icon are publicly accessible even when admin auth is enabled
        with anon.get("/favicon.ico") as r_ico:
            self.assertEqual(r_ico.status_code, 200)
            self.assertIn("icon", r_ico.content_type)
            self.assertTrue(r_ico.data.startswith(b"\x00\x00\x01\x00"))
        with anon.head("/favicon.ico") as r_ico_head:
            self.assertEqual(r_ico_head.status_code, 200)
        with anon.get("/apple-touch-icon.png") as r_apple:
            self.assertEqual(r_apple.status_code, 200)
            self.assertEqual(r_apple.mimetype, "image/png")
            self.assertTrue(r_apple.data.startswith(b"\x89PNG\r\n\x1a\n"))

        # Complete icon asset suite & webmanifest served from /static/
        svg_assets = ("/static/icons/logo.svg", "/static/icons/favicon.svg")
        for asset in svg_assets:
            with anon.get(asset) as r:
                self.assertEqual(r.status_code, 200, msg=f"Missing {asset}")
                self.assertEqual(r.mimetype, "image/svg+xml")
                text = r.get_data(as_text=True)
                self.assertIn("<svg", text)
                self.assertIn("</svg>", text)

        png_assets = (
            "/static/icons/favicon-16x16.png",
            "/static/icons/favicon-32x32.png",
            "/static/icons/apple-touch-icon.png",
            "/static/icons/icon-192.png",
            "/static/icons/icon-512.png",
            "/static/icons/icon-maskable-512.png",
        )
        for asset in png_assets:
            with anon.get(asset) as r:
                self.assertEqual(r.status_code, 200, msg=f"Missing {asset}")
                self.assertEqual(r.mimetype, "image/png")
                self.assertTrue(r.data.startswith(b"\x89PNG\r\n\x1a\n"))

        with anon.get("/static/site.webmanifest") as r_man:
            self.assertEqual(r_man.status_code, 200)
            self.assertIn("manifest+json", r_man.content_type)
            manifest = json.loads(r_man.get_data(as_text=True))
            self.assertEqual(manifest["short_name"], "IPTV Proxy")
            self.assertGreaterEqual(len(manifest["icons"]), 3)
            for icon in manifest["icons"]:
                with anon.get(icon["src"]) as r_ic:
                    self.assertEqual(r_ic.status_code, 200, msg=f"Broken manifest icon {icon['src']}")

        # Login page includes full favicon tags, manifest, and brand logo
        login_html = anon.get("/login").get_data(as_text=True)
        for snippet in (
            'href="/static/icons/favicon.ico?v=2"',
            'href="/static/icons/favicon.svg?v=2"',
            'href="/static/icons/favicon-32x32.png?v=2"',
            'href="/static/icons/favicon-16x16.png?v=2"',
            'href="/static/icons/apple-touch-icon.png?v=2"',
            'href="/static/site.webmanifest?v=2"',
            'src="/static/icons/logo.svg"',
        ):
            self.assertIn(snippet, login_html)

        # Authenticated dashboard also includes full favicon tags, manifest, and sidebar brand logo
        self.assertEqual(anon.post("/api/login", json={"password": "BrandPass#2027"}).status_code, 200)
        dash_html = anon.get("/").get_data(as_text=True)
        for snippet in (
            'href="/static/icons/favicon.ico?v=2"',
            'href="/static/icons/favicon.svg?v=2"',
            'href="/static/icons/favicon-32x32.png?v=2"',
            'href="/static/icons/favicon-16x16.png?v=2"',
            'href="/static/icons/apple-touch-icon.png?v=2"',
            'href="/static/site.webmanifest?v=2"',
            'src="/static/icons/logo.svg"',
        ):
            self.assertIn(snippet, dash_html)


if __name__ == "__main__":
    unittest.main()
