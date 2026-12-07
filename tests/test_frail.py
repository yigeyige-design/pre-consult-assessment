"""FRAIL 衰弱评估量表测试：结构、分级边界、缺项与报告。"""

import unittest

from app.engine import score
from app.errors import ScoreError
from app.models import Answer
from app.report import render_report
from app.scales import DEMO_ANSWERS, FRAIL, SCALE_REGISTRY

ALL_NO = {
    "frail_fatigue": "no",
    "frail_resistance": "no",
    "frail_ambulation": "no",
    "frail_illness": "no",
    "frail_weight_loss": "no",
}

ALL_YES = {
    "frail_fatigue": "yes",
    "frail_resistance": "yes",
    "frail_ambulation": "yes",
    "frail_illness": "yes",
    "frail_weight_loss": "yes",
}


def make_answers(mapping: dict[str, str]) -> list[Answer]:
    """把条目到选项的字典转成作答列表"""
    return [Answer(item_code=item, option_code=option) for item, option in mapping.items()]


class TestFrailStructure(unittest.TestCase):
    """题库结构"""

    def test_registered(self):
        self.assertIn("frail", SCALE_REGISTRY)
        self.assertIs(SCALE_REGISTRY["frail"], FRAIL)

    def test_item_count_and_range(self):
        self.assertEqual(len(FRAIL.items), 5)
        self.assertEqual(FRAIL.min_total, 0)
        self.assertEqual(FRAIL.max_total, 5)

    def test_standard_reference(self):
        self.assertIn("WS/T 888", FRAIL.standard_ref)
        self.assertIn("B.10", FRAIL.standard_ref)

    def test_levels_cover_every_score(self):
        for total in range(FRAIL.min_total, FRAIL.max_total + 1):
            hits = [level for level in FRAIL.levels if level.min_score <= total <= level.max_score]
            self.assertEqual(len(hits), 1, f"总分 {total} 命中 {len(hits)} 个分级")

    def test_each_item_has_two_unique_options(self):
        for item in FRAIL.items:
            self.assertEqual(len(item.options), 2, item.code)
            codes = [option.code for option in item.options]
            self.assertEqual(len(codes), len(set(codes)), item.code)


class TestFrailLevels(unittest.TestCase):
    """分级边界（阈值来自 WS/T 888—2026 附录 B 表 B.10）"""

    def test_all_no_is_robust(self):
        result = score("frail", make_answers(ALL_NO))
        self.assertEqual(result.total, 0)
        self.assertEqual(result.level_label, "无衰弱")

    def test_one_yes_is_prefrail(self):
        mapping = dict(ALL_NO)
        mapping["frail_fatigue"] = "yes"
        result = score("frail", make_answers(mapping))
        self.assertEqual(result.total, 1)
        self.assertEqual(result.level_label, "衰弱前期")

    def test_two_yes_is_prefrail(self):
        mapping = dict(ALL_NO)
        mapping["frail_fatigue"] = "yes"
        mapping["frail_resistance"] = "yes"
        result = score("frail", make_answers(mapping))
        self.assertEqual(result.total, 2)
        self.assertEqual(result.level_label, "衰弱前期")

    def test_three_yes_is_frail(self):
        mapping = dict(ALL_NO)
        mapping["frail_fatigue"] = "yes"
        mapping["frail_resistance"] = "yes"
        mapping["frail_ambulation"] = "yes"
        result = score("frail", make_answers(mapping))
        self.assertEqual(result.total, 3)
        self.assertEqual(result.level_label, "衰弱")

    def test_all_yes_is_frail(self):
        result = score("frail", make_answers(ALL_YES))
        self.assertEqual(result.total, 5)
        self.assertEqual(result.level_label, "衰弱")

    def test_demo_is_prefrail(self):
        result = score("frail", make_answers(DEMO_ANSWERS["frail"]))
        self.assertEqual(result.total, 1)
        self.assertEqual(result.level_label, "衰弱前期")


class TestFrailValidation(unittest.TestCase):
    """校验与报告"""

    def test_missing_item(self):
        mapping = dict(ALL_NO)
        del mapping["frail_weight_loss"]
        with self.assertRaises(ScoreError) as ctx:
            score("frail", make_answers(mapping))
        self.assertIn("frail_weight_loss", str(ctx.exception))

    def test_report_contains_scale_and_level(self):
        result = score("frail", make_answers(DEMO_ANSWERS["frail"]))
        text = render_report(result)
        self.assertIn("FRAIL", text)
        self.assertIn("1 / 5", text)
        self.assertIn("衰弱前期", text)
        self.assertIn("疲乏", text)


if __name__ == "__main__":
    unittest.main()
