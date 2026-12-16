"""网页评估台测试：接口契约、计分复用与错误提示。"""

import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from app.scales import DEMO_ANSWERS
from app.web import create_server


class WebServerCase(unittest.TestCase):
    """启动一个只用本机回环地址的临时服务。"""

    @classmethod
    def setUpClass(cls):
        cls.server = create_server("127.0.0.1", 0, quiet=True)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.opener = build_opener(ProxyHandler({}))

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)

    def request(self, method, path, payload=None):
        """发送请求并返回（状态码、响应头、正文对象）。"""
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=5) as response:
                body = response.read().decode("utf-8")
                return response.status, response.headers, body
        except HTTPError as exc:
            body = exc.read().decode("utf-8")
            return exc.code, exc.headers, body

    def get_json(self, path):
        status, headers, body = self.request("GET", path)
        self.assertEqual(status, 200, body)
        self.assertIn("application/json", headers["Content-Type"])
        return json.loads(body)

    def post_json(self, path, payload):
        status, headers, body = self.request("POST", path, payload)
        self.assertIn("application/json", headers["Content-Type"])
        return status, json.loads(body)


class TestPage(WebServerCase):
    """首页与静态文件"""

    def test_homepage_is_chinese_and_self_contained(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("老年综合评估", body)
        self.assertIn("网页评估台", body)
        self.assertIn("查看结果", body)
        self.assertNotIn("cdn.", body)
        self.assertNotIn("googleapis", body)

    def test_missing_static_path_returns_404(self):
        status, headers, body = self.request("GET", "/README.md")
        self.assertEqual(status, 404)
        self.assertIn("application/json", headers["Content-Type"])
        self.assertIn("页面不存在", body)

    def test_score_path_rejects_get(self):
        status, headers, body = self.request("GET", "/api/score")
        self.assertEqual(status, 405)
        self.assertIn("application/json", headers["Content-Type"])
        self.assertIn("只支持 POST", body)


class TestScaleInterface(WebServerCase):
    """题库接口"""

    def test_lists_three_scales_and_all_questions(self):
        payload = self.get_json("/api/scales")
        self.assertEqual(payload["scale_count"], 3)
        codes = [scale["code"] for scale in payload["scales"]]
        self.assertEqual(codes, ["adl", "braden", "frail"])
        self.assertEqual(len(payload["version"].split(".")), 3)
        counts = {scale["code"]: scale["question_count"] for scale in payload["scales"]}
        self.assertEqual(counts, {"adl": 10, "braden": 6, "frail": 5})

    def test_questions_have_labels_and_options_without_scores(self):
        payload = self.get_json("/api/scales")
        for scale in payload["scales"]:
            self.assertTrue(scale["name"])
            self.assertTrue(scale["summary"])
            self.assertTrue(scale["standard_ref"])
            self.assertTrue(scale["items"])
            for item in scale["items"]:
                self.assertTrue(item["label"])
                self.assertGreaterEqual(len(item["options"]), 2)
                for option in item["options"]:
                    self.assertIn("code", option)
                    self.assertIn("label", option)
                    self.assertNotIn("score", option)

    def test_demo_answers_cover_every_question(self):
        payload = self.get_json("/api/scales")
        for scale in payload["scales"]:
            self.assertTrue(scale["demo_available"])
            self.assertEqual(set(scale["demo_answers"]), {item["code"] for item in scale["items"]})


class TestScoreInterface(WebServerCase):
    """计分接口"""

    def test_scores_frail_demo_and_returns_report(self):
        status, payload = self.post_json(
            "/api/score",
            {
                "scale_code": "frail",
                "answers": [
                    {"item_code": item, "option_code": option}
                    for item, option in DEMO_ANSWERS["frail"].items()
                ],
                "subject": "王奶奶（演示）",
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["result"]["total"], 1)
        self.assertEqual(payload["result"]["max_total"], 5)
        self.assertEqual(payload["result"]["level_label"], "衰弱前期")
        self.assertIn("王奶奶（演示）", payload["report"])
        self.assertIn("不作为诊断依据", payload["report"])

    def test_missing_answer_is_rejected_with_chinese_message(self):
        status, payload = self.post_json(
            "/api/score",
            {
                "scale_code": "adl",
                "answers": [{"item_code": "adl_eat", "option_code": "full"}],
            },
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])
        self.assertIn("缺少必填条目", payload["message"])

    def test_unknown_scale_is_rejected(self):
        status, payload = self.post_json(
            "/api/score",
            {
                "scale_code": "nrs2002",
                "answers": [{"item_code": "nrs_eat", "option_code": "full"}],
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("未注册的量表", payload["message"])

    def test_bad_json_is_rejected(self):
        request = Request(
            self.base + "/api/score",
            data=b"{not-json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as ctx:
            self.opener.open(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("不是合法 JSON", ctx.exception.read().decode("utf-8"))

    def test_subject_must_be_short_string(self):
        status, payload = self.post_json(
            "/api/score",
            {
                "scale_code": "frail",
                "answers": [
                    {"item_code": item, "option_code": option}
                    for item, option in DEMO_ANSWERS["frail"].items()
                ],
                "subject": "张" * 41,
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("不能超过", payload["message"])


if __name__ == "__main__":
    unittest.main()
