"""Offline protocol fixtures only. No provider is contacted by these tests."""
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import threading
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from vision import VisionError, VisionService


def fixture_image():
    buf = io.BytesIO()
    Image.new("RGB", (8, 5), "#224466").save(buf, format="PNG")
    return buf.getvalue()


def fixture_result():
    return {
        "name": "菱形连续纹", "ethnicity": "待确认", "category": "几何",
        "confidence": 61, "features": "菱形单元横向重复。",
        "basis": "外轮廓呈连续菱形。", "alternatives": [],
        "notes": "同类母题见于多地。", "needsVerification": ["对照采集记录核查来源"],
    }


class VisionTests(unittest.TestCase):
    def setUp(self):
        self.env = {"PATTERN_VISION_PROVIDER": "openai", "PATTERN_VISION_MODEL": "fixture-model",
                    "PATTERN_VISION_API_KEY": "unit-test-placeholder"}
        self.service = VisionService(self.env)
        self.image = fixture_image()
        remote = patch("vision.http.client.HTTPSConnection")
        local = patch("vision.http.client.HTTPConnection")
        self.remote = remote.start()
        self.local = local.start()
        self.addCleanup(remote.stop)
        self.addCleanup(local.stop)
        self.connection = self.remote.return_value
        self.set_response(fixture_result())

    def set_response(self, result, status=200, finish="stop"):
        response = self.connection.getresponse.return_value
        response.status = status
        response.read.return_value = json.dumps({"model": "fixture-revision",
            "choices": [{"finish_reason": finish, "message": {"content": json.dumps(result)}}]
        }).encode()

    def recognize(self):
        return self.service.recognize(self.image, "image/png", "user-1")

    def test_bailian_fails_over_before_sending_the_image(self):
        self.service = VisionService(dict(self.env, PATTERN_VISION_PROVIDER="dashscope"))
        primary = Mock()
        primary.connect.side_effect = OSError(99, "Cannot assign requested address")
        self.remote.side_effect = [primary, self.connection]
        self.recognize()
        self.assertEqual([call.args[0] for call in self.remote.call_args_list],
                         ["dashscope.aliyuncs.com", "trial.cn-beijing.maas.aliyuncs.com"])
        primary.request.assert_not_called()
        primary.close.assert_called_once()
        self.connection.request.assert_called_once()

    def test_bailian_does_not_resubmit_after_a_partial_send(self):
        self.service = VisionService(dict(self.env, PATTERN_VISION_PROVIDER="dashscope"))
        self.connection.request.side_effect = ConnectionResetError()
        with self.assertRaises(VisionError):
            self.recognize()
        self.remote.assert_called_once()
        self.connection.request.assert_called_once()

    def test_submits_server_selected_model_and_decodable_image(self):
        result = self.recognize()
        self.assertEqual(result["ethnicity"], "待确认")
        self.assertEqual(result["basis"], "外轮廓呈连续菱形。")
        self.assertEqual(result["mode"], "api")
        self.assertEqual(result["provider"], "openai")
        self.assertEqual(result["model"], "fixture-revision")
        self.assertEqual(self.remote.call_args.args[0], "api.openai.com")
        verb, path = self.connection.request.call_args.args
        self.assertEqual((verb, path), ("POST", "/v1/chat/completions"))
        args = self.connection.request.call_args.kwargs
        body = json.loads(args["body"])
        self.assertEqual(body["model"], "fixture-model")
        self.assertEqual(args["headers"]["Authorization"], "Bearer unit-test-placeholder")
        image_part = body["messages"][1]["content"][1]
        header, encoded = image_part["image_url"]["url"].split(",")
        self.assertEqual(header, "data:image/jpeg;base64")
        with Image.open(io.BytesIO(base64.b64decode(encoded))) as sent:
            self.assertEqual(sent.size, (8, 5))
        self.assertNotIn("unit-test-placeholder", json.dumps(self.service.status()))

    def test_invalid_provider_and_missing_cloud_key_block_outbound_requests(self):
        for config in [{}, {"PATTERN_VISION_PROVIDER": "https://invalid.example",
                           "PATTERN_VISION_API_KEY": "unit-test-placeholder"}]:
            with self.subTest(config=config):
                service = VisionService(config)
                self.assertFalse(service.status()["configured"])
                with self.assertRaises(VisionError) as fail:
                    service.recognize(self.image, "image/png", "user-1")
                self.assertEqual(fail.exception.status, 503)
        self.remote.assert_not_called()
        self.local.assert_not_called()

    def test_low_confidence_ethnicity_is_only_a_candidate(self):
        self.set_response(dict(fixture_result(), ethnicity="苗", confidence=42))
        result = self.recognize()
        self.assertEqual(result["ethnicity"], "待确认")
        self.assertEqual(result["alternatives"][0]["ethnicity"], "苗")

    def test_dashscope_review_uses_handbook_and_preserves_pattern_description(self):
        self.service = VisionService(dict(self.env, PATTERN_VISION_PROVIDER="dashscope"))
        cases = [
            ("仅共用线索", 98, "待确认", 40),
            ("仅共用线索", 26, "待确认", 26),
            ("待补证", 95, "待确认", 69),
            (None, 95, "待确认", 69),
            ("异常值", 95, "待确认", 69),
            ("组合证据", 29, "待确认", 29),
            ("组合证据", 30, "土家", 30),
            ("组合证据", 35, "土家", 35),
            ("组合证据", 70, "土家", 70),
        ]
        for evidence, score, expected, final_score in cases:
            with self.subTest(evidence=evidence, score=score):
                data = dict(fixture_result(), ethnicity="土家", confidence=score)
                if evidence is not None:
                    data["ethnicityEvidence"] = evidence
                self.set_response(data)
                result = self.recognize()
                self.assertEqual((result["ethnicity"], result["confidence"]), (expected, final_score))
                self.assertEqual(result["features"], data["features"])
                self.assertEqual(result["category"], "几何")
                if evidence == "仅共用线索":
                    self.assertEqual(result["alternatives"], [])
        body = json.loads(self.connection.request.call_args.kwargs["body"])
        prompt = body["messages"][0]["content"]
        for term in ("锡绣", "粘膏染", "火镰", "西兰卡普", "ethnicityEvidence"):
            self.assertIn(term, prompt)

    def test_deepseek_web_search_uses_provider_telemetry(self):
        self.service = VisionService(dict(self.env, PATTERN_VISION_PROVIDER="dashscope",
                                         PATTERN_VISION_MODEL="deepseek-v4.1-flash-1017"))
        response = self.connection.getresponse.return_value
        envelope = json.loads(response.read.return_value)
        answer = json.dumps({"ethnicity": "苗", "category": "动物"})
        envelope["choices"][0]["message"]["content"] = answer
        envelope["usage"] = {"x_tools": {"search": {"count": 2}}}
        response.read.return_value = json.dumps(envelope).encode()
        result = self.recognize()
        self.assertEqual((result["ethnicity"], result["category"]), ("苗", "动物"))
        self.assertNotIn("answer", result)
        self.assertNotIn("confidence", result)
        self.assertEqual(result["webSearchCount"], 2)
        payload = json.loads(self.connection.request.call_args.kwargs["body"])
        self.assertEqual([m["role"] for m in payload["messages"]], ["user"])
        parts = payload["messages"][0]["content"]
        self.assertEqual([part["type"] for part in parts], ["text", "image_url"])
        self.assertEqual(parts[0]["text"], "判断这是哪个民族的纹绣")
        self.assertEqual(payload["response_format"]["type"], "json_schema")
        schema = payload["response_format"]["json_schema"]["schema"]
        self.assertIn("土族", schema["properties"]["ethnicity"]["enum"])
        envelope["choices"][0]["message"]["content"] = json.dumps({"ethnicity": "土族", "category": "花卉"})
        response.read.return_value = json.dumps(envelope).encode()
        self.assertEqual(self.recognize()["ethnicity"], "土族")
        self.assertTrue(payload["enable_search"] and payload["search_options"]["forced_search"])
        self.assertTrue(payload["include_tool_usage"])
        del envelope["usage"]
        response.read.return_value = json.dumps(envelope).encode()
        self.assertIsNone(self.recognize()["webSearchCount"])

    def test_deepseek_flash_alias_preserves_classification_without_paid_search(self):
        for setting, enabled in [("0", False), ("1", True)]:
            with self.subTest(setting=setting):
                self.service = VisionService(dict(self.env, PATTERN_VISION_PROVIDER="dashscope",
                                                  PATTERN_VISION_MODEL="deepseek-v4.1-flash",
                                                  PATTERN_VISION_WEB_SEARCH=setting))
                self.set_response({"ethnicity": "待确认", "category": "动物"})
                result = self.recognize()
                self.assertEqual(result["category"], "动物")
                payload = json.loads(self.connection.request.call_args.kwargs["body"])
                self.assertEqual(payload["model"], "deepseek-v4.1-flash")
                self.assertEqual(payload["response_format"]["type"], "json_schema")
                self.assertEqual(bool(payload.get("enable_search")), enabled)
                self.assertEqual(self.service.status()["webSearch"], enabled)

    def test_ollama_only_contacts_loopback_and_has_no_authorization_header(self):
        service = VisionService({"PATTERN_VISION_PROVIDER": "ollama",
                                 "PATTERN_VISION_MODEL": "fixture-model"})
        self.local.return_value.getresponse.return_value = self.connection.getresponse.return_value
        self.assertTrue(service.status()["configured"])
        self.assertEqual(service.recognize(self.image, "image/png", "user-1")["provider"], "ollama")
        self.assertEqual(self.local.call_args.args[0], "127.0.0.1:11434")
        self.assertNotIn("Authorization", self.local.return_value.request.call_args.kwargs["headers"])
        self.remote.assert_not_called()

    def test_drawing_candidate_keeps_basis_and_shared_motifs_abstain(self):
        self.service = VisionService(dict(self.env, PATTERN_VISION_PROVIDER="dashscope"))
        candidate = {"ethnicity": "苗", "category": "动物", "reason": "蝶、鸟、鱼以曲线相接；请核对图版。"}
        data = dict(fixture_result(), name="鱼鸟蝶缠绕纹", category="动物", ethnicity="苗",
                    imageType="纹样图稿", ethnicityEvidence="待补证", alternatives=[candidate])
        self.set_response(data)
        result = self.recognize()
        self.assertEqual((result["imageType"], result["category"], result["ethnicity"]), ("纹样图稿", "动物", "待确认"))
        self.assertEqual(result["alternatives"], [candidate])
        self.assertTrue(result["guideVersion"])
        self.set_response(dict(data, ethnicityEvidence="仅共用线索", confidence=95))
        result = self.recognize()
        self.assertEqual((result["ethnicity"], result["confidence"], result["alternatives"]), ("待确认", 40, [candidate]))

    def test_corrupt_or_mislabeled_images_never_leave_server(self):
        for data, mime in [(self.image[:30], "image/png"), (self.image, "image/jpeg"),
                           (b"not an image", "image/png")]:
            with self.subTest(mime=mime, length=len(data)), self.assertRaises(VisionError) as fail:
                self.service.recognize(data, mime, "user-1")
            self.assertEqual(fail.exception.status, 400)
        self.remote.assert_not_called()

    def test_rejects_bad_fields_and_incomplete_or_non_json_responses(self):
        for updates in [{"confidence": True}, {"confidence": 105}, {"ethnicity": "未知民族"},
                        {"category": "fabric"}, {"basis": ""}, {"alternatives": [{}]},
                        {"needsVerification": "未核实"}, {"name": chr(0xD800)}]:
            with self.subTest(updates=updates):
                self.set_response(dict(fixture_result(), **updates))
                with self.assertRaises(VisionError) as fail:
                    self.recognize()
                self.assertEqual(fail.exception.status, 502)
        self.set_response(fixture_result(), finish="length")
        with self.assertRaises(VisionError):
            self.recognize()
        self.connection.getresponse.return_value.read.return_value = b"<html></html>"
        with self.assertRaises(VisionError):
            self.recognize()

    def test_maps_upstream_failures_and_never_retries_or_echoes_secrets(self):
        response = self.connection.getresponse.return_value
        response.read.return_value = b"unit-test-placeholder"
        for status, expected in [(401, 502), (429, 429), (503, 502), (302, 502)]:
            with self.subTest(status=status), self.assertRaises(VisionError) as fail:
                response.status = status
                self.recognize()
            self.assertEqual(fail.exception.status, expected)
            self.assertNotIn("unit-test-placeholder", str(fail.exception))
        self.connection.getresponse.side_effect = TimeoutError()
        with self.assertRaises(VisionError) as fail:
            self.recognize()
        self.assertEqual(fail.exception.status, 504)
        self.assertEqual(self.connection.request.call_count, 5)

    def test_burst_limit_is_per_user(self):
        for _ in range(20):
            self.recognize()
        with self.assertRaises(VisionError) as fail:
            self.recognize()
        self.assertEqual(fail.exception.status, 429)
        self.service.recognize(self.image, "image/png", "user-2")
        self.assertEqual(self.connection.request.call_count, 21)

    def test_hourly_limit_covers_all_accounts_and_expires(self):
        with patch("vision.time.monotonic", return_value=1000) as clock:
            for i in range(120):
                self.service.recognize(self.image, "image/png", "user-" + str(i))
            with self.assertRaises(VisionError) as fail:
                self.recognize()
            self.assertEqual(fail.exception.status, 429)
            clock.return_value = 4600
            self.recognize()
        self.assertEqual(self.connection.request.call_count, 121)

    def test_concurrent_requests_release_slots_after_provider_returns(self):
        active = threading.Barrier(3)
        release = threading.Event()
        response = self.connection.getresponse.return_value

        def block_response():
            active.wait(timeout=5)
            if not release.wait(timeout=5):
                raise TimeoutError
            return response

        self.connection.getresponse.side_effect = block_response
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(self.recognize) for _ in range(2)]
            try:
                active.wait(timeout=5)
                with self.assertRaises(VisionError) as fail:
                    self.recognize()
                self.assertEqual(fail.exception.status, 429)
            finally:
                release.set()
            for request in requests:
                self.assertEqual(request.result()["category"], "几何")
        self.connection.getresponse.side_effect = None
        self.assertEqual(self.recognize()["category"], "几何")


if __name__ == "__main__":
    unittest.main()
