from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

import logManager  # noqa: E402
logManager.logger.configure_logger("CRITICAL")
from lights.protocols import wled  # noqa: E402


def device_reporting(bri):
    device = object.__new__(wled.WledDevice)
    segment = {"bri": bri, "on": True, "col": [[255, 128, 0]]}
    device.getLightState = lambda: {"state": {"seg": [segment]}}
    return device


class BrightnessTests(unittest.TestCase):
    def test_reported_brightness_stays_in_hue_range(self):
        self.assertEqual(device_reporting(255).getSegState(0)["bri"], 254)
        self.assertEqual(device_reporting(1).getSegState(0)["bri"], 1)
        self.assertEqual(device_reporting(0).getSegState(0)["bri"], 1)

    def test_brightness_round_trips(self):
        device = device_reporting(0)
        light = SimpleNamespace(protocol_cfg={"segmentId": 0}, dynamics={})
        for bri in (1, 127, 254):
            with self.subTest(bri=bri):
                with patch.object(device, "sendJson", create=True) as send:
                    wled.send_light_data(device, light, {"bri": bri})
                sent = send.call_args.args[0]["seg"][0]["bri"]
                self.assertEqual(device_reporting(sent).getSegState(0)["bri"], bri)


class GradientTests(unittest.TestCase):
    def _light(self, led_count=100):
        return SimpleNamespace(
            protocol_cfg={"segmentId": 0, "ledCount": led_count},
            dynamics={},
        )

    def test_gradient_sends_single_hex_payload_under_150_leds(self):
        device = device_reporting(255)
        light = self._light(100)
        gradient = {
            "points": [
                {"color": {"xy": {"x": 0.15, "y": 0.06}}},
                {"color": {"xy": {"x": 0.64, "y": 0.33}}},
            ],
            "mode": "interpolated_palette",
        }
        with patch.object(device, "sendJson", create=True) as send:
            wled.send_light_data(device, light, {"on": True, "gradient": gradient})
        self.assertEqual(send.call_count, 1)
        seg = send.call_args.args[0]["seg"][0]
        self.assertEqual(seg["fx"], 0)
        self.assertTrue(seg["frz"])
        self.assertEqual(len(seg["i"]), 100)
        self.assertTrue(all(isinstance(c, str) and len(c) == 6 for c in seg["i"]))

    def test_gradient_chunks_with_indexed_syntax_over_150_leds(self):
        device = device_reporting(255)
        light = self._light(200)
        gradient = {
            "points": [
                {"color": {"xy": {"x": 0.15, "y": 0.06}}},
                {"color": {"xy": {"x": 0.17, "y": 0.70}}},
                {"color": {"xy": {"x": 0.64, "y": 0.33}}},
            ],
        }
        with patch.object(device, "sendJson", create=True) as send:
            wled.send_light_data(device, light, {"gradient": gradient})
        self.assertEqual(send.call_count, 3)
        offsets = [call.args[0]["seg"][0]["i"][0] for call in send.call_args_list]
        self.assertEqual(offsets, [0, 80, 160])
        counts = [len(call.args[0]["seg"][0]["i"]) // 2 for call in send.call_args_list]
        self.assertEqual(counts, [80, 80, 40])

    def test_gradient_modes_mirrored_and_pixelated(self):
        pts = [[255, 0, 0], [0, 0, 255]]
        mirrored_rgb, mode = wled._extract_gradient_rgb(
            {
                "points": [[0.64, 0.33], [0.15, 0.06]],
                "mode": "interpolated_palette_mirrored",
            }
        )
        self.assertEqual(mode, "interpolated_palette_mirrored")
        self.assertEqual(len(mirrored_rgb), 3)
        self.assertEqual(mirrored_rgb[0], mirrored_rgb[2])

        pixelated = wled._build_gradient_pixels(pts, 4, "random_pixelated")
        self.assertEqual(pixelated, [[255, 0, 0], [255, 0, 0], [0, 0, 255], [0, 0, 255]])

    def test_solid_xy_and_ct_clear_freeze_and_effect(self):
        device = device_reporting(255)
        light = self._light(100)
        for payload in ({"xy": [0.3, 0.3]}, {"ct": 300}):
            with self.subTest(payload=payload):
                with patch.object(device, "sendJson", create=True) as send:
                    wled.send_light_data(device, light, payload)
                seg = send.call_args.args[0]["seg"][0]
                self.assertEqual(seg["fx"], 0)
                self.assertFalse(seg["frz"])


if __name__ == "__main__":
    unittest.main()
