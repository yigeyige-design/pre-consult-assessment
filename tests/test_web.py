"""网页评估台测试：接口契约、计分复用与错误提示。"""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from app.scale_store import BUILTIN_DEMO_ANSWERS, BUILTIN_SCALES
from app.scales import DEMO_ANSWERS
import app.scales as scales_module
from app.web import create_server


class WebServerCase(unittest.TestCase):
    """启动一个只用本机回环地址的临时服务，并使用隔离的临时量表存储文件。"""

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.store_path = Path(cls.temp_dir.name) / "custom_scales.json"
        cls.server = create_server("127.0.0.1", 0, quiet=True, store_path=cls.store_path)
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
        scales_module.SCALE_REGISTRY.clear()
        scales_module.SCALE_REGISTRY.update(BUILTIN_SCALES)
        scales_module.DEMO_ANSWERS.clear()
        scales_module.DEMO_ANSWERS.update(
            {code: dict(answers) for code, answers in BUILTIN_DEMO_ANSWERS.items()}
        )
        cls.temp_dir.cleanup()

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


class TestScaleDefinitionsInterface(WebServerCase):
    """量表编辑接口（CRUD + 恢复默认 + 校验）"""

    def _custom_payload(self, code="sleep_web_test"):
        return {
            "code": code,
            "name": "睡眠评估（接口测试）",
            "short_name": "睡眠测试",
            "summary": "用于验证网页端量表编辑接口。",
            "standard_ref": "自定义测试量表",
            "estimated_minutes": 1,
            "items": [
                {
                    "code": f"{code}_q1",
                    "label": "入睡是否困难",
                    "required": True,
                    "options": [
                        {"code": "no", "label": "否", "score": 0},
                        {"code": "yes", "label": "是", "score": 1},
                    ],
                }
            ],
            "levels": [
                {"label": "正常", "min_score": 0, "max_score": 0, "advice": "建议保持规律作息。"},
                {"label": "需关注", "min_score": 1, "max_score": 1, "advice": "提示需关注，建议请医师确认。"},
            ],
            "demo_answers": {f"{code}_q1": "yes"},
        }

    def test_list_definitions_includes_scores_and_levels(self):
        payload = self.get_json("/api/scale-definitions")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["scale_count"], 3)
        frail = next(item for item in payload["scales"] if item["code"] == "frail")
        self.assertTrue(frail["is_builtin"])
        self.assertFalse(frail["can_delete"])
        self.assertIn("score", frail["items"][0]["options"][0])
        self.assertTrue(frail["levels"])

    def test_create_update_score_and_delete_custom_scale(self):
        status, created = self.post_json(
            "/api/scale-definitions", self._custom_payload("sleep_web_test")
        )
        self.assertEqual(status, 201, created)
        self.assertTrue(created["ok"])

        # 新增量表立即可被 /api/scales 与 /api/score 使用
        scales_list = self.get_json("/api/scales")
        self.assertIn("sleep_web_test", [s["code"] for s in scales_list["scales"]])
        score_status, score_res = self.post_json(
            "/api/score",
            {
                "scale_code": "sleep_web_test",
                "answers": [{"item_code": "sleep_web_test_q1", "option_code": "yes"}],
            },
        )
        self.assertEqual(score_status, 200, score_res)
        self.assertEqual(score_res["result"]["total"], 1)
        self.assertEqual(score_res["result"]["level_label"], "需关注")

        # 编辑自定义量表
        updated_body = self._custom_payload("sleep_web_test")
        updated_body["short_name"] = "睡眠测试（新版）"
        put_status, put_res = self.post_json_method(
            "PUT", "/api/scale-definitions/sleep_web_test", updated_body
        )
        self.assertEqual(put_status, 200, put_res)
        self.assertEqual(put_res["scale"]["short_name"], "睡眠测试（新版）")

        # 删除自定义量表
        del_status, del_res = self.request_json("DELETE", "/api/scale-definitions/sleep_web_test")
        self.assertEqual(del_status, 200, del_res)
        self.assertEqual(del_res["deleted"], "sleep_web_test")

        # 删除后查询返回 404
        miss_status, _ = self.request_json("GET", "/api/scale-definitions/sleep_web_test")
        self.assertEqual(miss_status, 404)

    def test_edit_and_reset_builtin_scale(self):
        detail = self.get_json("/api/scale-definitions/frail")["scale"]
        detail["short_name"] = "衰弱评估（自定义）"
        put_status, put_res = self.post_json_method(
            "PUT", "/api/scale-definitions/frail", detail
        )
        self.assertEqual(put_status, 200, put_res)
        self.assertTrue(put_res["scale"]["is_modified"])
        self.assertTrue(put_res["scale"]["can_reset"])

        # 内置量表不允许删除
        del_status, del_res = self.request_json("DELETE", "/api/scale-definitions/frail")
        self.assertEqual(del_status, 400)
        self.assertIn("内置量表", del_res["message"])

        # 恢复默认
        reset_status, reset_res = self.post_json("/api/scale-definitions/frail/reset", {})
        self.assertEqual(reset_status, 200, reset_res)
        self.assertFalse(reset_res["scale"]["is_modified"])

    def test_rejects_invalid_level_coverage_and_forbidden_word(self):
        bad_gap = self._custom_payload("bad_gap_web")
        bad_gap["levels"] = [
            {"label": "正常", "min_score": 0, "max_score": 0, "advice": "建议保持。"},
        ]
        status, payload = self.post_json("/api/scale-definitions", bad_gap)
        self.assertEqual(status, 400)
        self.assertIn("最高总分", payload["message"])

        bad_word = self._custom_payload("bad_word_web")
        bad_word["levels"][1]["advice"] = "可直接确诊。"
        status2, payload2 = self.post_json("/api/scale-definitions", bad_word)
        self.assertEqual(status2, 400)
        self.assertIn("禁用词", payload2["message"])

    def test_editor_ui_elements_present_on_homepage(self):
        status, _, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("管理量表", body)
        self.assertIn("/api/scale-definitions", body)

    def post_json_method(self, method, path, payload):
        status, headers, body = self.request(method, path, payload)
        self.assertIn("application/json", headers["Content-Type"])
        return status, json.loads(body)

    def request_json(self, method, path):
        status, headers, body = self.request(method, path)
        self.assertIn("application/json", headers["Content-Type"])
        return status, json.loads(body)


if __name__ == "__main__":
    unittest.main()
