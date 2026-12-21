"""Offline stdlib unit tests for camera_console (no camera hardware required)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from camera_console.config import (
    AppConfig,
    DEFAULT_SPECIAL_PRESETS,
    load_config,
    save_config,
)
from camera_console.discovery import normalize_mac, parse_sadp_response
from camera_console.http_api import AppState, ConsoleHandler, ConsoleServer
from camera_console.isapi import HikISAPI
from camera_console.media import (
    AlertStreamWorker,
    TimelapseWorker,
    list_media_files,
    resolve_safe_media_path,
)
from camera_console.worker import RTSPMjpegWorker
from camera_console.xml_utils import (
    parse_bool_caps_xml,
    redact,
    safe_bool_str,
    safe_enum,
    safe_int,
    set_xml_tag_text,
)


class XmlUtilsTests(unittest.TestCase):
    def test_redact_plain_and_encoded(self) -> None:
        secret = "p@ss:word!"
        raw = f"rtsp://admin:{secret}@192.168.1.1/101 p%40ss%3Aword%21"
        self.assertNotIn(secret, redact(raw, secret))
        self.assertNotIn("p%40ss%3Aword%21", redact(raw, secret))

    def test_safe_helpers(self) -> None:
        self.assertEqual(safe_int("55.6", 0, 100, "x"), 56)
        self.assertEqual(safe_int(-20, 0, 100, "x"), 0)
        self.assertEqual(safe_int(999, 0, 100, "x"), 100)
        with self.assertRaises(ValueError):
            safe_int("abc", 0, 100, "x")
        with self.assertRaises(ValueError):
            safe_int(float("nan"), 0, 100, "x")
        with self.assertRaises(ValueError):
            safe_int(float("inf"), 0, 100, "x")
        self.assertEqual(safe_bool_str(True), "true")
        self.assertEqual(safe_bool_str(0), "false")
        self.assertEqual(safe_enum("day", ("day", "night"), "mode"), "day")
        with self.assertRaises(ValueError):
            safe_enum("invalid", ("day", "night"), "mode")

    def test_set_xml_tag_text_with_marker(self) -> None:
        xml = (
            "<Overlays>"
            "<DateTimeOverlay><enabled>true</enabled></DateTimeOverlay>"
            "<channelNameOverlay><enabled>false</enabled></channelNameOverlay>"
            "</Overlays>"
        )
        updated = set_xml_tag_text(
            xml, "enabled", "true", after_marker="<channelNameOverlay"
        )
        self.assertIn("<DateTimeOverlay><enabled>true</enabled></DateTimeOverlay>", updated)
        self.assertIn("<channelNameOverlay><enabled>true</enabled></channelNameOverlay>", updated)
        with self.assertRaises(ValueError):
            set_xml_tag_text(xml, "nonexistent", "1")

    def test_set_xml_tag_text_with_attributes_and_escaping(self) -> None:
        xml = '<Config><enabled opt="true,false">false</enabled><name>a</name></Config>'
        updated = set_xml_tag_text(xml, "enabled", "true")
        self.assertIn('<enabled opt="true,false">true</enabled>', updated)
        escaped = set_xml_tag_text(updated, "name", "A&B<1>")
        self.assertIn("<name>A&amp;B&lt;1&gt;</name>", escaped)

    def test_parse_bool_caps_xml(self) -> None:
        xml = (
            '<SmartCap xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            "<isSupportROI>true</isSupportROI>"
            "<isSupportFaceDetect>false</isSupportFaceDetect>"
            "<isSupportROI>true</isSupportROI>"
            "</SmartCap>"
        )
        on, off = parse_bool_caps_xml(ET.fromstring(xml))
        self.assertEqual(on, ["isSupportROI"])
        self.assertEqual(off, ["isSupportFaceDetect"])


class PresetProtectionTests(unittest.TestCase):
    def setUp(self) -> None:
        cfg = AppConfig(password="dummy-secret")
        self.isapi = HikISAPI(cfg)
        self.isapi._caps_cache = {
            "pan_min": 0,
            "pan_max": 3600,
            "tilt_min": 0,
            "tilt_max": 900,
            "zoom_min": 10,
            "zoom_max": 40,
            "max_preset_num": 300,
            "max_preset_name_len": 20,
            "max_patrol_num": 8,
            "max_pattern_num": 0,
            "support_3d_pos": True,
            "support_limits": True,
            "special_preset_ids": sorted(DEFAULT_SPECIAL_PRESETS),
        }
        self.isapi._caps_ts = 1e18

    def test_special_preset_blocked_for_set_and_delete(self) -> None:
        for pid in (34, 94, 105):
            with self.assertRaises(ValueError):
                self.isapi.set_preset(pid, "overwrite")
            with self.assertRaises(ValueError):
                self.isapi.delete_preset(pid)

    def test_preset_range_validated(self) -> None:
        with self.assertRaises(ValueError):
            self.isapi.set_preset(0, "bad")
        with self.assertRaises(ValueError):
            self.isapi.delete_preset(301)
        with self.assertRaises(ValueError):
            self.isapi.goto_preset(999)

    def test_patrol_validation(self) -> None:
        with self.assertRaises(ValueError):
            self.isapi.save_patrol(0, "bad", [{"preset_id": 1}])
        with self.assertRaises(ValueError):
            self.isapi.save_patrol(9, "bad", [{"preset_id": 1}])
        with self.assertRaises(ValueError):
            self.isapi.save_patrol(1, "empty", [])


class DiscoveryAndConfigTests(unittest.TestCase):
    def test_parse_sadp_and_mac_normalization(self) -> None:
        self.assertEqual(normalize_mac("AA-BB-CC-DD-EE-FF"), "aa:bb:cc:dd:ee:ff")
        xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b"<ProbeMatch>"
            b"<DeviceDescription>DS-2DC2204IW-DE3/W</DeviceDescription>"
            b"<IPv4Address>192.168.1.64</IPv4Address>"
            b"<HttpPort>80</HttpPort>"
            b"<MAC>AA-BB-CC-DD-EE-FF</MAC>"
            b"<SoftwareVersion>V5.4.22</SoftwareVersion>"
            b"<DHCP>true</DHCP>"
            b"</ProbeMatch>"
        )
        parsed = parse_sadp_response(xml)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["host"], "192.168.1.64")
        self.assertEqual(parsed["mac"], "aa:bb:cc:dd:ee:ff")
        self.assertEqual(parsed["http_port"], 80)
        self.assertTrue(parsed["dhcp"])

    def test_config_save_0600_and_incomplete_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.local.json"
            incomplete = load_config(cfg_path, allow_incomplete=True)
            self.assertFalse(incomplete.is_configured)

            cfg = AppConfig(
                host="192.168.1.50",
                password="secret-value",
                mac="aa:bb:cc:dd:ee:ff",
            )
            save_config(cfg, cfg_path)
            mode = stat.S_IMODE(os.stat(cfg_path).st_mode)
            self.assertEqual(mode, 0o600)

            loaded = load_config(cfg_path)
            self.assertEqual(loaded.host, "192.168.1.50")
            self.assertEqual(loaded.mac, "aa:bb:cc:dd:ee:ff")
            pub = loaded.public_dict()
            self.assertNotIn("password", pub)
            self.assertTrue(pub["has_password"])


class WorkerTests(unittest.TestCase):
    def test_initial_status_and_frame_seq(self) -> None:
        cfg = AppConfig(password="dummy-secret")
        worker = RTSPMjpegWorker(cfg, "/usr/bin/true")
        seq, frame = worker.get_latest_frame_with_seq()
        self.assertEqual(seq, 0)
        self.assertIsNone(frame)
        st = worker.status()
        self.assertEqual(st["state"], "idle")
        self.assertEqual(st["stream_id"], "101")
        worker.shutdown()
        self.assertTrue(worker.is_shutdown())

    def test_unconfigured_worker_and_reconfigure(self) -> None:
        worker = RTSPMjpegWorker(AppConfig(password=""), "/usr/bin/true")
        self.assertEqual(worker.status()["state"], "unconfigured")
        worker.reconfigure(AppConfig(host="192.168.1.88", password="ok"))
        self.assertEqual(worker.status()["state"], "idle")
        worker.shutdown()

    def test_switch_invalid_stream(self) -> None:
        cfg = AppConfig(password="dummy-secret")
        worker = RTSPMjpegWorker(cfg, "/usr/bin/true")
        with self.assertRaises(ValueError):
            worker.switch_stream("999")


class HttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._cfg_path = Path(self._tmpdir.name) / "config.local.json"
        self._cap_dir = Path(self._tmpdir.name) / "captures"
        self._rec_dir = Path(self._tmpdir.name) / "recordings"
        cfg = AppConfig(password="dummy-secret", listen_host="127.0.0.1", listen_port=0)
        app = AppState(
            cfg,
            "/usr/bin/true",
            config_path=self._cfg_path,
            captures_dir=self._cap_dir,
            recordings_dir=self._rec_dir,
        )
        app.isapi._caps_cache = {
            "pan_min": 0,
            "pan_max": 3600,
            "tilt_min": 0,
            "tilt_max": 900,
            "zoom_min": 10,
            "zoom_max": 40,
            "max_preset_num": 300,
            "max_preset_name_len": 20,
            "max_patrol_num": 8,
            "max_pattern_num": 0,
            "support_3d_pos": True,
            "support_limits": True,
            "special_preset_ids": sorted(DEFAULT_SPECIAL_PRESETS),
        }
        app.isapi._caps_ts = 1e18
        self.server = ConsoleServer(("127.0.0.1", 0), ConsoleHandler, app)
        port = self.server.server_address[1]
        app.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.base = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)
        self._tmpdir.cleanup()

    def _req(self, path: str, method: str = "GET", body=None, headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers=headers or {},
        )
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type", ""), exc.read()

    def test_health_and_static_assets(self) -> None:
        code, ctype, raw = self._req("/api/health")
        self.assertEqual(code, 200)
        self.assertIn("application/json", ctype)
        self.assertTrue(json.loads(raw)["ok"])

        code, ctype, _ = self._req("/static/style.css")
        self.assertEqual(code, 200)
        self.assertIn("text/css", ctype)

        code, ctype, _ = self._req("/static/app.js")
        self.assertEqual(code, 200)
        self.assertIn("javascript", ctype)

    def test_static_traversal_blocked(self) -> None:
        code, _, _ = self._req("/static/../config.local.json")
        self.assertIn(code, (403, 404))

    def test_csrf_and_preset_94_blocked(self) -> None:
        code, _, _ = self._req(
            "/api/health", headers={"Origin": "https://evil.example"}
        )
        self.assertEqual(code, 403)

        code, _, _ = self._req(
            "/api/ptz/preset/set",
            method="POST",
            body={"id": 94, "name": "hack"},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(code, 400)

        code, _, _ = self._req("/api/ptz/preset/94", method="DELETE")
        self.assertEqual(code, 400)

        code, _, _ = self._req(
            "/api/ptz/preset/set",
            method="POST",
            body={"id": None, "name": "bad"},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(code, 400)

    def test_config_api_redacts_password_and_persists(self) -> None:
        code, _, raw = self._req("/api/config")
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertNotIn("password", body["config"])
        self.assertTrue(body["config"]["has_password"])
        self.assertNotIn(b"dummy-secret", raw)

        code, _, raw = self._req(
            "/api/config",
            method="POST",
            body={"host": "192.168.1.120", "http_port": 80, "rtsp_port": 554},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(code, 200)
        updated = json.loads(raw)
        self.assertEqual(updated["config"]["host"], "192.168.1.120")
        self.assertNotIn(b"dummy-secret", raw)
        self.assertTrue(self._cfg_path.exists())
        self.assertEqual(stat.S_IMODE(os.stat(self._cfg_path).st_mode), 0o600)
        self.assertEqual(self.server.app.cfg.password, "dummy-secret")

    def test_media_listing_range_serving_and_delete(self) -> None:
        self._cap_dir.mkdir(parents=True, exist_ok=True)
        self._rec_dir.mkdir(parents=True, exist_ok=True)
        (self._cap_dir / "hik_test.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        (self._rec_dir / "rec_test.mp4").write_bytes(b"0123456789")

        code, _, raw = self._req("/api/media")
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertEqual(len(body["captures"]), 1)
        self.assertEqual(len(body["recordings"]), 1)

        # HTTP Range playback check
        code, ctype, raw = self._req(
            "/media/recordings/rec_test.mp4", headers={"Range": "bytes=2-5"}
        )
        self.assertEqual(code, 206)
        self.assertIn("video/mp4", ctype)
        self.assertEqual(raw, b"2345")

        # Traversal blocked
        code, _, _ = self._req("/media/captures/..%2Fconfig.local.json")
        self.assertEqual(code, 403)

        # Delete capture
        code, _, _ = self._req("/api/media/captures/hik_test.jpg", method="DELETE")
        self.assertEqual(code, 200)
        self.assertFalse((self._cap_dir / "hik_test.jpg").exists())

        # Bulk clear recordings
        code, _, raw = self._req(
            "/api/media/clear",
            method="POST",
            body={"kind": "recordings"},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["removed"], 1)
        self.assertFalse((self._rec_dir / "rec_test.mp4").exists())

        # Alert XML parsing & /api/alerts read-only status
        code, _, raw = self._req("/api/alerts")
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(raw)["alerts"]["running"])
        ev = AlertStreamWorker.parse_alert_xml(
            '<EventNotificationAlert xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            "<channelID>1</channelID><eventType>VMD</eventType>"
            "<eventState>active</eventState><eventDescription>Motion</eventDescription>"
            "</EventNotificationAlert>"
        )
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev["type"], "VMD")
        self.assertIsNone(
            AlertStreamWorker.parse_alert_xml(
                "<EventNotificationAlert><eventType>videoloss</eventType><eventState>active</eventState></EventNotificationAlert>"
            )
        )

    def test_timelapse_worker_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cap_dir = Path(tmp) / "captures"
            tl = TimelapseWorker(lambda: (b"\xff\xd8\xff\xd9", "mock"), captures_dir=cap_dir)
            st = tl.start(interval_sec=5)
            self.assertTrue(st["running"])
            # Wait briefly for first immediate capture
            import time
            for _ in range(20):
                if tl.status()["count"] >= 1:
                    break
                time.sleep(0.05)
            self.assertGreaterEqual(tl.status()["count"], 1)
            st = tl.stop()
            self.assertFalse(st["running"])
            self.assertEqual(len(list_media_files(cap_dir, (".jpg",))), 1)
            with self.assertRaises(ValueError):
                resolve_safe_media_path(cap_dir, "../evil.jpg", (".jpg",))


if __name__ == "__main__":
    unittest.main()
