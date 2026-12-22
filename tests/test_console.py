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

from camera_console.audio import RTSPAudioWorker, TwoWayAudioSession, pcm16le_to_alaw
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
    decode_motion_grid,
    encode_motion_grid,
    motion_rect_to_grid,
    parse_bool_caps_xml,
    parse_field_detection_xml,
    parse_line_detection_xml,
    parse_motion_detection_xml,
    patch_field_detection_xml,
    patch_line_detection_xml,
    patch_motion_detection_xml,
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

        # Verify ETag / 304 Not Modified and gzip compression on static assets
        req_gz = urllib.request.Request(
            self.base + "/static/app.js", headers={"Accept-Encoding": "gzip"}
        )
        with urllib.request.urlopen(req_gz, timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
            etag = resp.headers.get("ETag")
            self.assertTrue(etag)
        code_304, _, _ = self._req("/static/app.js", headers={"If-None-Match": etag})
        self.assertEqual(code_304, 304)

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

    def test_host_rebinding_blocked_and_security_headers(self) -> None:
        # DNS rebinding Host header must be rejected with 403
        code, _, _ = self._req(
            "/api/health", headers={"Host": "evil.example:8765"}
        )
        self.assertEqual(code, 403)

        req = urllib.request.Request(self.base + "/api/health")
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
            self.assertEqual(resp.headers.get("Referrer-Policy"), "no-referrer")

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

        # Out-of-bounds range returns 416
        code, _, _ = self._req(
            "/media/recordings/rec_test.mp4", headers={"Range": "bytes=999-1000"}
        )
        self.assertEqual(code, 416)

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


class AudioAndSmartZoneTests(unittest.TestCase):
    def test_pcm16le_to_alaw_matches_alaw_format(self) -> None:
        import struct
        pcm = struct.pack("<6h", 0, 1000, -1000, 16000, -16000, -32768)
        encoded = pcm16le_to_alaw(pcm)
        self.assertEqual(len(encoded), 6)
        self.assertEqual(encoded[0], 0xD5)  # standard positive zero in A-law
        self.assertEqual(encoded[-1], 0x2A)  # standard min sample in A-law
        # Odd byte length safely truncated
        self.assertEqual(len(pcm16le_to_alaw(pcm + b"\x00")), 6)

    def test_audio_worker_and_talk_offline_lifecycle(self) -> None:
        worker = RTSPAudioWorker(AppConfig(password=""), "/usr/bin/true")
        self.assertEqual(worker.status()["state"], "unconfigured")
        worker.reconfigure(AppConfig(host="192.168.1.88", password="ok"))
        self.assertEqual(worker.status()["state"], "idle")
        worker.shutdown()
        self.assertTrue(worker.is_shutdown())

        cfg = AppConfig(host="192.168.1.88", password="ok")
        talk = TwoWayAudioSession(cfg, HikISAPI(cfg))
        self.assertFalse(talk.status()["active"])
        with self.assertRaises(ValueError):
            talk.push_audio(b"\xd5" * 16, fmt="alaw")
        with self.assertRaises(ValueError):
            talk.push_audio(b"", fmt="alaw")
        with self.assertRaises(ValueError):
            talk.push_audio(b"\x00\x01", fmt="mp3")
        talk.shutdown()

    def test_line_detection_parse_and_patch_preserves_no_xmlns(self) -> None:
        sample = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<LineDetection><id>1</id><enabled>false</enabled>"
            "<normalizedScreenSize><normalizedScreenWidth>1000</normalizedScreenWidth>"
            "<normalizedScreenHeight>1000</normalizedScreenHeight></normalizedScreenSize>"
            '<LineItemList size="1"><LineItem><id>1</id><enabled>false</enabled>'
            "<sensitivityLevel>50</sensitivityLevel>"
            "<directionSensitivity>any</directionSensitivity>"
            "<CoordinatesList>"
            "<Coordinates><positionX>0</positionX><positionY>1000</positionY></Coordinates>"
            "<Coordinates><positionX>0</positionX><positionY>1000</positionY></Coordinates>"
            "</CoordinatesList></LineItem></LineItemList></LineDetection>"
        )
        parsed = parse_line_detection_xml(ET.fromstring(sample))
        self.assertFalse(parsed["enabled"])
        self.assertFalse(parsed["items"][0]["configured"])

        patched = patch_line_detection_xml(
            sample,
            {
                "enabled": True,
                "item_id": 1,
                "item_enabled": True,
                "sensitivity": 75,
                "direction": "left-right",
                "points": [{"x": 100, "y": 200}, {"x": 900, "y": 800}],
            },
        )
        self.assertNotIn("ns0:", patched)
        self.assertNotIn("xmlns=", patched)
        parsed2 = parse_line_detection_xml(ET.fromstring(patched))
        self.assertTrue(parsed2["enabled"])
        it = parsed2["items"][0]
        self.assertTrue(it["enabled"])
        self.assertTrue(it["configured"])
        self.assertEqual(it["sensitivity"], 75)
        self.assertEqual(it["direction"], "left-right")
        self.assertEqual(it["points"], [{"x": 100, "y": 200}, {"x": 900, "y": 800}])

    def test_field_detection_parse_and_patch_preserves_xmlns(self) -> None:
        sample = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<FieldDetection version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            "<id>1</id><enabled>false</enabled>"
            "<normalizedScreenSize><normalizedScreenWidth>1000</normalizedScreenWidth>"
            "<normalizedScreenHeight>1000</normalizedScreenHeight></normalizedScreenSize>"
            '<FieldDetectionRegionList size="1">'
            '<FieldDetectionRegion version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            "<id>1</id><enabled>false</enabled><sensitivityLevel>50</sensitivityLevel>"
            "<timeThreshold>5</timeThreshold><RegionCoordinatesList></RegionCoordinatesList>"
            "</FieldDetectionRegion></FieldDetectionRegionList></FieldDetection>"
        )
        pts = [
            {"x": 100, "y": 100},
            {"x": 500, "y": 100},
            {"x": 500, "y": 600},
            {"x": 100, "y": 600},
        ]
        patched = patch_field_detection_xml(
            sample,
            {
                "enabled": True,
                "region_id": 1,
                "region_enabled": True,
                "sensitivity": 60,
                "time_threshold": 3,
                "points": pts,
            },
        )
        self.assertNotIn("ns0:", patched)
        self.assertIn('xmlns="http://www.hikvision.com/ver20/XMLSchema"', patched)
        parsed = parse_field_detection_xml(ET.fromstring(patched))
        self.assertTrue(parsed["enabled"])
        reg = parsed["regions"][0]
        self.assertTrue(reg["configured"])
        self.assertEqual(reg["time_threshold"], 3)
        self.assertEqual(reg["points"], pts)

        cleared = patch_field_detection_xml(patched, {"region_id": 1, "points": []})
        self.assertFalse(parse_field_detection_xml(ET.fromstring(cleared))["regions"][0]["configured"])

    def test_motion_grid_roundtrip_and_patch(self) -> None:
        empty = "0" * 108
        mat = decode_motion_grid(empty, rows=18, cols=22)
        self.assertEqual(len(mat), 18)
        self.assertEqual(len(mat[0]), 22)
        self.assertEqual(encode_motion_grid(mat, rows=18, cols=22), empty)

        rect_mat = motion_rect_to_grid(0, 0, 500, 500, rows=18, cols=22)
        self.assertEqual(rect_mat[0][0], 1)
        self.assertEqual(rect_mat[17][21], 0)
        hex_str = encode_motion_grid(rect_mat, rows=18, cols=22)
        self.assertEqual(len(hex_str), 108)
        self.assertEqual(decode_motion_grid(hex_str, rows=18, cols=22), rect_mat)

        sample = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<MotionDetection version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            "<enabled>false</enabled>"
            "<Grid><rowGranularity>18</rowGranularity><columnGranularity>22</columnGranularity></Grid>"
            '<MotionDetectionLayout version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            "<sensitivityLevel>0</sensitivityLevel>"
            f"<layout><gridMap>{empty}</gridMap></layout>"
            "</MotionDetectionLayout></MotionDetection>"
        )
        patched = patch_motion_detection_xml(
            sample, {"enabled": True, "sensitivity": 60, "rect": {"x1": 0, "y1": 0, "x2": 500, "y2": 500}}
        )
        self.assertNotIn("ns0:", patched)
        parsed = parse_motion_detection_xml(ET.fromstring(patched))
        self.assertTrue(parsed["enabled"])
        self.assertEqual(parsed["sensitivity"], 60)
        self.assertGreater(parsed["active_cells"], 0)
        self.assertEqual(parsed["grid_map"], hex_str)

    def test_alert_auto_snapshot_with_cooldown(self) -> None:
        import time
        with tempfile.TemporaryDirectory() as tmp:
            cap_dir = Path(tmp) / "captures"
            calls = []

            def fake_cap():
                calls.append(1)
                return b"\xff\xd8\xff\xd9", "mock"

            worker = AlertStreamWorker(
                AppConfig(password="secret"),
                capture_fn=fake_cap,
                captures_dir=cap_dir,
            )
            st = worker.configure(auto_snapshot=True, cooldown_sec=60)
            self.assertTrue(st["auto_snapshot"])
            self.assertEqual(st["cooldown_sec"], 60)

            ev1 = worker._record_event({"time": "10:00:00", "type": "VMD", "description": "m"})
            ev2 = worker._record_event({"time": "10:00:01", "type": "VMD", "description": "m2"})
            for _ in range(20):
                if ev1.get("snapshot"):
                    break
                time.sleep(0.05)
            self.assertEqual(len(calls), 1)
            self.assertIn("snapshot", ev1)
            self.assertNotIn("snapshot", ev2)
            self.assertTrue((cap_dir / ev1["snapshot"]).exists())
            self.assertEqual(ev1["id"], 1)
            self.assertEqual(ev2["id"], 2)

    def test_new_http_audio_talk_and_alert_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(password="dummy-secret", listen_host="127.0.0.1", listen_port=0)
            app = AppState(
                cfg,
                "/usr/bin/true",
                config_path=Path(tmp) / "config.local.json",
                captures_dir=Path(tmp) / "captures",
                recordings_dir=Path(tmp) / "recordings",
            )
            server = ConsoleServer(("127.0.0.1", 0), ConsoleHandler, app)
            port = server.server_address[1]
            app.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                def call(path, method="GET", body=None, headers=None):
                    req = urllib.request.Request(
                        base + path, data=body, method=method, headers=headers or {}
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=3.0) as resp:
                            return resp.status, resp.read()
                    except urllib.error.HTTPError as exc:
                        return exc.code, exc.read()

                code, raw = call("/api/audio/status")
                self.assertEqual(code, 200)
                data = json.loads(raw)
                self.assertIn("listen", data)
                self.assertIn("talk", data)

                code, _ = call("/api/talk/stop", method="POST", body=b"{}")
                self.assertEqual(code, 200)

                # CSRF blocked
                code, _ = call(
                    "/api/talk/chunk?format=alaw",
                    method="POST",
                    body=b"\xd5\xd5",
                    headers={"Origin": "https://evil.example"},
                )
                self.assertEqual(code, 403)

                # Empty chunk rejected with 400
                code, _ = call("/api/talk/chunk?format=alaw", method="POST", body=b"")
                self.assertEqual(code, 400)

                # Invalid format rejected with 400
                code, _ = call("/api/talk/chunk?format=bad", method="POST", body=b"\xd5\xd5")
                self.assertEqual(code, 400)

                # Alert config update
                code, raw = call(
                    "/api/alerts/config",
                    method="POST",
                    body=json.dumps({"auto_snapshot": True, "cooldown_sec": 15}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(code, 200)
                al = json.loads(raw)["alerts"]
                self.assertTrue(al["auto_snapshot"])
                self.assertEqual(al["cooldown_sec"], 15)
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=2.0)


class StreamVideoTests(unittest.TestCase):
    SAMPLE_CAPS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<StreamingChannel version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
<id opt="1,2,3">101</id>
<Video>
  <videoCodecType opt="H.264,H.265">H.264</videoCodecType>
  <videoResolutionWidth opt="1280,1280,1920">1280</videoResolutionWidth>
  <videoResolutionHeight opt="720,960,1080">720</videoResolutionHeight>
  <videoQualityControlType opt="CBR,VBR">CBR</videoQualityControlType>
  <constantBitRate min="32" max="16384">2048</constantBitRate>
  <maxFrameRate opt="2500,2000,1500,1000,50,25">1000</maxFrameRate>
  <H264Profile opt="Baseline,Main,High">Main</H264Profile>
</Video>
</StreamingChannel>"""

    SAMPLE_STREAM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<StreamingChannel version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
<id>101</id>
<Video>
  <videoCodecType>H.264</videoCodecType>
  <videoResolutionWidth>1280</videoResolutionWidth>
  <videoResolutionHeight>720</videoResolutionHeight>
  <videoQualityControlType>CBR</videoQualityControlType>
  <constantBitRate>2048</constantBitRate>
  <maxFrameRate>1000</maxFrameRate>
  <H264Profile>Main</H264Profile>
</Video>
</StreamingChannel>"""

    def test_parse_stream_capabilities(self) -> None:
        from camera_console.xml_utils import parse_stream_capabilities_xml, parse_xml

        _, root = parse_xml(self.SAMPLE_CAPS_XML)
        caps = parse_stream_capabilities_xml(root)
        self.assertEqual(
            [(r["width"], r["height"]) for r in caps["resolutions"]],
            [(1920, 1080), (1280, 960), (1280, 720)],
        )
        self.assertEqual(caps["codecs"], ["H.264", "H.265"])
        self.assertEqual(caps["fps_options"], [25.0, 20.0, 15.0, 10.0])
        self.assertEqual(caps["bitrate_min"], 32)
        self.assertEqual(caps["bitrate_max"], 16384)

    def test_patch_stream_video_xml(self) -> None:
        from camera_console.xml_utils import patch_stream_video_xml

        patched = patch_stream_video_xml(
            self.SAMPLE_STREAM_XML,
            {
                "codec": "H.265",
                "width": 1920,
                "height": 1080,
                "quality_control": "VBR",
                "bitrate_kbps": 4096,
                "max_frame_rate_raw": 2500,
                "h264_profile": "High",
            },
        )
        self.assertIn("<videoCodecType>H.265</videoCodecType>", patched)
        self.assertIn("<videoResolutionWidth>1920</videoResolutionWidth>", patched)
        self.assertIn("<videoResolutionHeight>1080</videoResolutionHeight>", patched)
        self.assertIn("<videoQualityControlType>VBR</videoQualityControlType>", patched)
        self.assertIn("<vbrUpperCap>4096</vbrUpperCap>", patched)
        self.assertIn("<maxFrameRate>2500</maxFrameRate>", patched)

    def test_format_stream_label(self) -> None:
        from camera_console.config import format_stream_label

        self.assertEqual(
            format_stream_label("101", "1920", "1080", 1),
            "主码流 1080P (1920×1080)",
        )
        self.assertEqual(
            format_stream_label("102", "352", "288", 1),
            "子码流 288P (352×288)",
        )


class CliTests(unittest.TestCase):
    def test_cli_parsers(self) -> None:
        from camera_console.cli import parse_bool, parse_patrol_sequences, parse_points

        self.assertTrue(parse_bool("true"))
        self.assertFalse(parse_bool("off"))
        self.assertEqual(
            parse_points("100,200;300,400"),
            [{"x": 100, "y": 200}, {"x": 300, "y": 400}],
        )
        self.assertEqual(
            parse_patrol_sequences("1,2@30/20", 15, 15),
            [
                {"preset_id": 1, "speed": 15, "delay": 15},
                {"preset_id": 2, "speed": 30, "delay": 20},
            ],
        )

    def test_cli_commands_and_safety_guards(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from camera_console.cli import main as cli_main

        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main(["commands"])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(len(data["commands"]), 40)

        # Preset 94 reboot must be blocked without --confirm-reboot
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli_main(["preset", "goto", "94"])
        self.assertEqual(rc, 2)
        self.assertIn("--confirm-reboot", err.getvalue())

        # media clear must be blocked without --yes
        err2 = io.StringIO()
        with redirect_stderr(err2):
            rc = cli_main(["media", "clear", "captures"])
        self.assertEqual(rc, 2)
        self.assertIn("--yes", err2.getvalue())

        # --direct continuous move must be rejected for safety
        err3 = io.StringIO()
        with redirect_stderr(err3):
            rc = cli_main(["--direct", "ptz", "move", "--pan", "20", "--continuous"])
        self.assertEqual(rc, 2)
        self.assertIn("--direct", err3.getvalue())

    def test_cli_direct_ptz_move_stops_before_exit(self) -> None:
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from camera_console.cli import main as cli_main

        events = []

        class FakeISAPI:
            def __init__(self, _cfg) -> None:
                pass

            def continuous_move(self, pan, tilt, zoom, duration_ms=None) -> None:
                events.append(("move", pan, tilt, zoom, duration_ms))

            def stop_move(self, timeout=3.0) -> None:
                events.append(("stop",))

        out = io.StringIO()
        with patch("camera_console.cli.HikISAPI", FakeISAPI), patch(
            "camera_console.cli.time.sleep", lambda _s: events.append(("sleep",))
        ), redirect_stdout(out):
            rc = cli_main(["--direct", "ptz", "move", "--pan", "25", "--duration-ms", "100"])
        self.assertEqual(rc, 0)
        self.assertEqual(events, [("move", 25, 0, 0, 100), ("sleep",), ("stop",)])

    def test_cli_password_stdin_over_http(self) -> None:
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from camera_console.cli import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.local.json"
            cfg = AppConfig(password="old-secret", listen_host="127.0.0.1", listen_port=0)
            app = AppState(
                cfg,
                "/usr/bin/true",
                config_path=cfg_path,
                captures_dir=Path(tmp) / "captures",
                recordings_dir=Path(tmp) / "recordings",
            )
            server = ConsoleServer(("127.0.0.1", 0), ConsoleHandler, app)
            port = server.server_address[1]
            app.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                out = io.StringIO()
                with patch("sys.stdin", io.StringIO("new-secret-value\n")), redirect_stdout(out):
                    rc = cli_main(
                        [
                            "--base-url",
                            f"http://127.0.0.1:{port}",
                            "config",
                            "set",
                            "--host",
                            "192.168.1.99",
                            "--password-stdin",
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertNotIn("new-secret-value", out.getvalue())
                self.assertEqual(app.cfg.host, "192.168.1.99")
                self.assertEqual(app.cfg.password, "new-secret-value")
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=2.0)


class IsapiThreadSafetyTests(unittest.TestCase):
    def test_thread_local_openers_and_reconfigure_invalidation(self) -> None:
        isapi = HikISAPI(AppConfig(host="192.168.1.10", password="secret"))
        opener_main = isapi._get_thread_opener(
            isapi._config_gen, isapi.base_url, isapi.username, isapi.password
        )
        opener_main_again = isapi._get_thread_opener(
            isapi._config_gen, isapi.base_url, isapi.username, isapi.password
        )
        self.assertIs(opener_main, opener_main_again)

        other_openers = []

        def worker() -> None:
            other_openers.append(
                isapi._get_thread_opener(
                    isapi._config_gen, isapi.base_url, isapi.username, isapi.password
                )
            )

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=2.0)
        self.assertEqual(len(other_openers), 1)
        self.assertIsNot(opener_main, other_openers[0])

        isapi.reconfigure(AppConfig(host="192.168.1.20", password="secret2"))
        opener_after_reconfig = isapi._get_thread_opener(
            isapi._config_gen, isapi.base_url, isapi.username, isapi.password
        )
        self.assertIsNot(opener_main, opener_after_reconfig)

    def test_ptz_swr_cache_and_invalidation(self) -> None:
        isapi = HikISAPI(AppConfig(host="192.168.1.10", password="secret"))
        calls = []

        def fake_get_root(_path: str, timeout: float = 3.0) -> ET.Element:
            calls.append(1)
            return ET.fromstring(
                '<PTZStatus xmlns="http://www.hikvision.com/ver20/XMLSchema">'
                "<AbsoluteHigh><elevation>120</elevation><azimuth>450</azimuth>"
                "<absoluteZoom>20</absoluteZoom></AbsoluteHigh></PTZStatus>"
            )

        isapi._get_xml_root = fake_get_root  # type: ignore[method-assign]
        first = isapi.get_ptz_status()
        self.assertEqual(first["azimuth_deg"], 45.0)
        self.assertEqual(len(calls), 1)

        # SWR within refresh window should return immediately without extra camera call
        cached = isapi.get_ptz_status_swr(stale_ttl_sec=4.0, refresh_after_sec=10.0)
        self.assertEqual(cached["azimuth_deg"], 45.0)
        self.assertEqual(len(calls), 1)

        # Invalidation forces a fresh fetch
        isapi._invalidate_ptz_cache()
        fresh = isapi.get_ptz_status_swr(stale_ttl_sec=4.0, refresh_after_sec=10.0)
        self.assertEqual(fresh["azimuth_deg"], 45.0)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
