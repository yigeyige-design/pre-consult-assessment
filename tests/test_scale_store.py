"""量表编辑与持久化测试：校验规则、增删改、恢复默认与重启持久性。"""

import json
import tempfile
import unittest
from pathlib import Path

from app.engine import score
from app.errors import InputError, ScoreError
from app.models import Answer
from app.scale_store import BUILTIN_DEMO_ANSWERS, BUILTIN_SCALES, ScaleStore
import app.scales as scales_module


def make_custom_scale(code: str = "sleep_demo") -> dict:
    """构造一份合法的自定义测试量表。"""
    return {
        "code": code,
        "name": "睡眠质量简易评估",
        "short_name": "睡眠评估",
        "summary": "快速了解近两周的入睡与睡眠连续情况。",
        "standard_ref": "自定义演示量表",
        "estimated_minutes": 1,
        "items": [
            {
                "code": f"{code}_onset",
                "label": "入睡是否困难",
                "required": True,
                "options": [
                    {"code": "good", "label": "否", "score": 0},
                    {"code": "hard", "label": "是", "score": 1},
                ],
            },
            {
                "code": f"{code}_wake",
                "label": "夜间是否易醒",
                "required": True,
                "options": [
                    {"code": "good", "label": "否", "score": 0},
                    {"code": "wake", "label": "是", "score": 1},
                ],
            },
        ],
        "levels": [
            {"label": "睡眠良好", "min_score": 0, "max_score": 0, "advice": "建议保持规律作息。"},
            {"label": "需关注睡眠", "min_score": 1, "max_score": 2, "advice": "提示存在睡眠困扰，建议咨询医师确认。"},
        ],
        "demo_answers": {
            f"{code}_onset": "hard",
            f"{code}_wake": "good",
        },
    }


class TestScaleStore(unittest.TestCase):
    """使用独立临时目录，避免污染仓库与全局内置量表状态。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store_path = Path(self.temp_dir.name) / "custom_scales.json"
        self.store = ScaleStore(path=self.store_path, sync_global=True)

    def tearDown(self):
        scales_module.SCALE_REGISTRY.clear()
        scales_module.SCALE_REGISTRY.update(BUILTIN_SCALES)
        scales_module.DEMO_ANSWERS.clear()
        scales_module.DEMO_ANSWERS.update(
            {code: dict(answers) for code, answers in BUILTIN_DEMO_ANSWERS.items()}
        )
        self.temp_dir.cleanup()

    def test_create_persists_and_syncs_engine(self):
        created = self.store.create_scale(make_custom_scale("sleep_check"))
        self.assertEqual(created["code"], "sleep_check")
        self.assertTrue(created["can_delete"])
        self.assertFalse(created["is_builtin"])
        self.assertTrue(self.store_path.exists())

        result = score(
            "sleep_check",
            [
                Answer("sleep_check_onset", "hard"),
                Answer("sleep_check_wake", "wake"),
            ],
        )
        self.assertEqual(result.total, 2)
        self.assertEqual(result.level_label, "需关注睡眠")

        # 重新加载模拟服务重启
        reloaded = ScaleStore(path=self.store_path, sync_global=True)
        fetched = reloaded.get_definition("sleep_check")
        self.assertEqual(fetched["name"], "睡眠质量简易评估")
        self.assertEqual(fetched["question_count"], 2)

    def test_update_builtin_and_reset_default(self):
        original = self.store.get_definition("frail")
        updated_payload = json.loads(json.dumps(original))
        updated_payload["short_name"] = "衰弱评估（院内版）"
        updated_payload["items"][0]["label"] = "疲乏：近期是否容易感到疲劳"
        updated_payload["levels"][1]["advice"] = "存在衰弱前期表现，建议加强随访并请医师确认。"

        updated = self.store.update_scale("frail", updated_payload)
        self.assertTrue(updated["is_builtin"])
        self.assertTrue(updated["is_modified"])
        self.assertTrue(updated["can_reset"])
        self.assertFalse(updated["can_delete"])
        self.assertEqual(scales_module.get_scale("frail").items[0].label, "疲乏：近期是否容易感到疲劳")

        reset = self.store.reset_scale("frail")
        self.assertFalse(reset["is_modified"])
        self.assertEqual(
            scales_module.get_scale("frail").items[0].label,
            BUILTIN_SCALES["frail"].items[0].label,
        )

    def test_delete_custom_scale_and_reject_builtin_delete(self):
        self.store.create_scale(make_custom_scale("temp_scale"))
        self.store.delete_scale("temp_scale")
        self.assertNotIn("temp_scale", scales_module.SCALE_REGISTRY)
        with self.assertRaises(ScoreError):
            self.store.get_definition("temp_scale")

        with self.assertRaises(InputError) as ctx:
            self.store.delete_scale("adl")
        self.assertIn("内置量表", str(ctx.exception))

    def test_rejects_duplicate_code_on_create(self):
        with self.assertRaises(InputError) as ctx:
            self.store.create_scale(make_custom_scale("adl"))
        self.assertIn("已存在", str(ctx.exception))

    def test_rejects_level_gap_and_overlap(self):
        gap = make_custom_scale("gap_scale")
        gap["levels"] = [
            {"label": "低", "min_score": 0, "max_score": 0, "advice": "建议保持。"},
            {"label": "高", "min_score": 2, "max_score": 2, "advice": "建议复评。"},
        ]
        with self.assertRaises(InputError) as ctx:
            self.store.create_scale(gap)
        self.assertIn("空缺", str(ctx.exception))

        overlap = make_custom_scale("overlap_scale")
        overlap["levels"] = [
            {"label": "低", "min_score": 0, "max_score": 1, "advice": "建议保持。"},
            {"label": "高", "min_score": 1, "max_score": 2, "advice": "建议复评。"},
        ]
        with self.assertRaises(InputError) as ctx:
            self.store.create_scale(overlap)
        self.assertIn("重叠", str(ctx.exception))

    def test_rejects_level_not_covering_bounds(self):
        bad = make_custom_scale("bound_scale")
        bad["levels"] = [
            {"label": "中", "min_score": 0, "max_score": 1, "advice": "建议观察。"},
        ]
        with self.assertRaises(InputError) as ctx:
            self.store.create_scale(bad)
        self.assertIn("最高总分", str(ctx.exception))

    def test_rejects_forbidden_medical_words_in_advice(self):
        bad = make_custom_scale("word_scale")
        bad["levels"][1]["advice"] = "可直接确诊为睡眠障碍并建议停药。"
        with self.assertRaises(InputError) as ctx:
            self.store.create_scale(bad)
        self.assertIn("禁用词", str(ctx.exception))

    def test_rejects_duplicate_item_or_option_codes(self):
        dup_item = make_custom_scale("dup_item")
        dup_item["items"][1]["code"] = dup_item["items"][0]["code"]
        with self.assertRaises(InputError) as ctx:
            self.store.create_scale(dup_item)
        self.assertIn("题目编码重复", str(ctx.exception))

        dup_opt = make_custom_scale("dup_opt")
        dup_opt["items"][0]["options"][1]["code"] = dup_opt["items"][0]["options"][0]["code"]
        with self.assertRaises(InputError) as ctx:
            self.store.create_scale(dup_opt)
        self.assertIn("重复选项编码", str(ctx.exception))

    def test_update_omitting_demo_answers_prunes_stale_entries(self):
        self.store.create_scale(make_custom_scale("demo_prune"))
        payload = make_custom_scale("demo_prune")
        payload.pop("demo_answers")
        payload["items"][0]["options"][1]["code"] = "very_hard"
        updated = self.store.update_scale("demo_prune", payload)
        self.assertNotIn("demo_prune_onset", updated["demo_answers"])
        self.assertEqual(updated["demo_answers"]["demo_prune_wake"], "good")
        self.assertFalse(updated["demo_available"])

    def test_corrupted_store_file_raises_input_error(self):
        self.store_path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(InputError) as ctx:
            ScaleStore(path=self.store_path, sync_global=False)
        self.assertIn("不是合法 JSON", str(ctx.exception))

    def test_rejects_code_mismatch_on_update(self):
        self.store.create_scale(make_custom_scale("code_fixed"))
        payload = make_custom_scale("code_changed")
        with self.assertRaises(InputError) as ctx:
            self.store.update_scale("code_fixed", payload)
        self.assertIn("不允许修改", str(ctx.exception))

    def test_rejects_reset_on_custom_scale(self):
        self.store.create_scale(make_custom_scale("custom_only"))
        with self.assertRaises(InputError) as ctx:
            self.store.reset_scale("custom_only")
        self.assertIn("不是内置量表", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
