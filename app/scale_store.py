"""量表编辑、校验与本地持久化。

作用：在保留 app/scales.py 内置标准题库快照的前提下，支持编辑现有量表、
新增或删除自定义量表、恢复内置默认，并将变更持久化到本地 JSON 文件。
边界：仅使用 Python 标准库与 UTF-8 文件读写；变更会同步刷新内存中的
SCALE_REGISTRY 与 DEMO_ANSWERS，使计分引擎、报告、命令行与网页共用同一题库。
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from pathlib import Path

from app.errors import InputError, ScoreError
from app.models import Item, Level, Option, Scale
import app.scales as scales_module

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STORE_PATH = ROOT / "data" / "custom_scales.json"

STORE_VERSION = 1
CODE_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
ENTRY_CODE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
FORBIDDEN_ADVICE_PHRASES = ("确诊", "诊断为", "停药", "调整用药")

DEFAULT_SCALE_COPY: dict[str, tuple[str, str, int]] = {
    "adl": (
        "日常生活能力（ADL）",
        "看看吃饭、洗澡、穿衣、如厕和行走这些日常小事，目前能做到什么程度。",
        2,
    ),
    "braden": (
        "压力性损伤风险（Braden）",
        "从感知、潮湿、活动、移动、营养和摩擦剪切力六个方面，提示压疮风险。",
        2,
    ),
    "frail": (
        "衰弱评估（FRAIL）",
        "用 5 个简单问题，快速看看疲劳、爬楼、行走、慢病和体重变化这些信号。",
        1,
    ),
}

GENERIC_SUMMARY = "逐题选择最符合的一项，系统会自动计分并给出提示。"
GENERIC_STANDARD_REF = "自定义量表"
DEFAULT_MINUTES = 2

MAX_NAME_LEN = 80
MAX_SHORT_NAME_LEN = 40
MAX_SUMMARY_LEN = 160
MAX_STANDARD_REF_LEN = 80
MAX_ITEM_LABEL_LEN = 200
MAX_OPTION_LABEL_LEN = 120
MAX_LEVEL_LABEL_LEN = 40
MAX_ADVICE_LEN = 300
MAX_ITEMS = 50
MAX_OPTIONS = 20
MAX_LEVELS = 20
MAX_MINUTES = 60
MIN_SCORE_BOUND = -1000
MAX_SCORE_BOUND = 1000

# 在模块首次导入时捕获内置标准量表与演示答案快照，作为“恢复默认”的唯一依据。
BUILTIN_SCALES: dict[str, Scale] = dict(scales_module.SCALE_REGISTRY)
BUILTIN_DEMO_ANSWERS: dict[str, dict[str, str]] = {
    code: dict(answers) for code, answers in scales_module.DEMO_ANSWERS.items()
}


@dataclass(frozen=True)
class ScaleMeta:
    """量表展示元数据（不参与计分）。"""

    short_name: str
    summary: str
    estimated_minutes: int


@dataclass(frozen=True)
class StoredScale:
    """经过校验、可直接落盘与同步注册表的完整量表定义。"""

    scale: Scale
    meta: ScaleMeta
    demo_answers: dict[str, str]


def _default_meta(scale: Scale) -> ScaleMeta:
    short_name, summary, minutes = DEFAULT_SCALE_COPY.get(
        scale.code,
        (scale.name, GENERIC_SUMMARY, DEFAULT_MINUTES),
    )
    return ScaleMeta(short_name=short_name, summary=summary, estimated_minutes=minutes)


def _require_str(
    value: object,
    field_name: str,
    max_len: int,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise InputError(f"{field_name}必须是文本")
    text = value.strip()
    if not allow_empty and not text:
        raise InputError(f"{field_name}不能为空")
    if len(text) > max_len:
        raise InputError(f"{field_name}不能超过 {max_len} 个字符")
    return text


def _require_int(value: object, field_name: str, min_val: int, max_val: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError(f"{field_name}必须是整数")
    if value < min_val or value > max_val:
        raise InputError(f"{field_name}必须在 {min_val} 到 {max_val} 之间")
    return value


def _validate_items(raw_items: object) -> tuple[Item, ...]:
    if not isinstance(raw_items, list) or not raw_items:
        raise InputError("量表至少需要包含 1 道题目")
    if len(raw_items) > MAX_ITEMS:
        raise InputError(f"题目数量不能超过 {MAX_ITEMS} 道")

    seen_item_codes: set[str] = set()
    items: list[Item] = []
    for item_index, raw_item in enumerate(raw_items, start=1):
        if not isinstance(raw_item, dict):
            raise InputError(f"第 {item_index} 道题目格式不正确")
        item_code = _require_str(
            raw_item.get("code"), f"第 {item_index} 题的编码", 48
        )
        if not ENTRY_CODE_PATTERN.match(item_code):
            raise InputError(
                f"第 {item_index} 题的编码「{item_code}」不合法：仅允许字母、数字、下划线和短横线，且需以字母或数字开头"
            )
        if item_code in seen_item_codes:
            raise InputError(f"题目编码重复：{item_code}")
        seen_item_codes.add(item_code)

        label = _require_str(
            raw_item.get("label"), f"第 {item_index} 题的题干", MAX_ITEM_LABEL_LEN
        )
        required = raw_item.get("required", True)
        if not isinstance(required, bool):
            raise InputError(f"第 {item_index} 题的必答标记必须是布尔值")

        raw_options = raw_item.get("options")
        if not isinstance(raw_options, list) or len(raw_options) < 2:
            raise InputError(f"第 {item_index} 题至少需要 2 个选项")
        if len(raw_options) > MAX_OPTIONS:
            raise InputError(f"第 {item_index} 题的选项数量不能超过 {MAX_OPTIONS} 个")

        seen_option_codes: set[str] = set()
        options: list[Option] = []
        for opt_index, raw_option in enumerate(raw_options, start=1):
            if not isinstance(raw_option, dict):
                raise InputError(f"第 {item_index} 题第 {opt_index} 个选项格式不正确")
            opt_code = _require_str(
                raw_option.get("code"),
                f"第 {item_index} 题第 {opt_index} 个选项的编码",
                48,
            )
            if not ENTRY_CODE_PATTERN.match(opt_code):
                raise InputError(
                    f"第 {item_index} 题选项编码「{opt_code}」不合法：仅允许字母、数字、下划线和短横线，且需以字母或数字开头"
                )
            if opt_code in seen_option_codes:
                raise InputError(f"第 {item_index} 题存在重复选项编码：{opt_code}")
            seen_option_codes.add(opt_code)

            opt_label = _require_str(
                raw_option.get("label"),
                f"第 {item_index} 题第 {opt_index} 个选项的文案",
                MAX_OPTION_LABEL_LEN,
            )
            opt_score = _require_int(
                raw_option.get("score"),
                f"第 {item_index} 题第 {opt_index} 个选项的分值",
                MIN_SCORE_BOUND,
                MAX_SCORE_BOUND,
            )
            options.append(Option(code=opt_code, label=opt_label, score=opt_score))

        items.append(
            Item(code=item_code, label=label, options=tuple(options), required=required)
        )
    return tuple(items)


def _validate_levels(raw_levels: object, min_total: int, max_total: int) -> tuple[Level, ...]:
    if not isinstance(raw_levels, list) or not raw_levels:
        raise InputError("量表至少需要配置 1 个分级区间")
    if len(raw_levels) > MAX_LEVELS:
        raise InputError(f"分级数量不能超过 {MAX_LEVELS} 个")

    levels: list[Level] = []
    for level_index, raw_level in enumerate(raw_levels, start=1):
        if not isinstance(raw_level, dict):
            raise InputError(f"第 {level_index} 个分级格式不正确")
        label = _require_str(
            raw_level.get("label"),
            f"第 {level_index} 个分级的名称",
            MAX_LEVEL_LABEL_LEN,
        )
        min_score = _require_int(
            raw_level.get("min_score"),
            f"第 {level_index} 个分级的最低分",
            MIN_SCORE_BOUND * MAX_ITEMS,
            MAX_SCORE_BOUND * MAX_ITEMS,
        )
        max_score = _require_int(
            raw_level.get("max_score"),
            f"第 {level_index} 个分级的最高分",
            MIN_SCORE_BOUND * MAX_ITEMS,
            MAX_SCORE_BOUND * MAX_ITEMS,
        )
        if min_score > max_score:
            raise InputError(
                f"分级「{label}」的最低分（{min_score}）不能大于最高分（{max_score}）"
            )
        advice = _require_str(
            raw_level.get("advice"),
            f"分级「{label}」的建议说明",
            MAX_ADVICE_LEN,
        )
        for phrase in FORBIDDEN_ADVICE_PHRASES:
            if phrase in advice:
                raise InputError(
                    f"分级「{label}」的建议说明包含禁用词「{phrase}」，请改用“提示/建议/请医师确认”等合规措辞"
                )
        levels.append(
            Level(label=label, min_score=min_score, max_score=max_score, advice=advice)
        )

    ordered = sorted(levels, key=lambda item: (item.min_score, item.max_score))
    if ordered[0].min_score != min_total:
        raise InputError(
            f"分级区间未覆盖最低总分 {min_total} 分（当前最小分级从 {ordered[0].min_score} 分开始）"
        )
    if ordered[-1].max_score != max_total:
        raise InputError(
            f"分级区间未覆盖最高总分 {max_total} 分（当前最大分级到 {ordered[-1].max_score} 分结束）"
        )
    for previous, current in zip(ordered, ordered[1:]):
        if current.min_score <= previous.max_score:
            raise InputError(
                f"分级区间存在重叠：「{previous.label}」（{previous.min_score}～{previous.max_score}）"
                f" 与 「{current.label}」（{current.min_score}～{current.max_score}）"
            )
        if current.min_score > previous.max_score + 1:
            gap_start = previous.max_score + 1
            gap_end = current.min_score - 1
            gap_text = f"{gap_start} 分" if gap_start == gap_end else f"{gap_start}～{gap_end} 分"
            raise InputError(
                f"分级区间存在空缺：{gap_text} 未被任何分级覆盖"
            )
    return tuple(levels)


def _validate_demo_answers(
    raw_demo: object,
    items: tuple[Item, ...],
    strict: bool,
) -> dict[str, str]:
    if raw_demo is None:
        return {}
    if not isinstance(raw_demo, dict):
        raise InputError("示例答案必须是键值对象")

    option_map = {
        item.code: {option.code for option in item.options} for item in items
    }
    cleaned: dict[str, str] = {}
    for item_code, option_code in raw_demo.items():
        if not isinstance(item_code, str) or not isinstance(option_code, str):
            if strict:
                raise InputError("示例答案的题目编码与选项编码必须是文本")
            continue
        if not option_code.strip():
            continue
        allowed_options = option_map.get(item_code)
        if allowed_options is None:
            if strict:
                raise InputError(f"示例答案包含未知题目编码：{item_code}")
            continue
        if option_code not in allowed_options:
            if strict:
                raise InputError(
                    f"示例答案中题目 {item_code} 的选项编码不存在：{option_code}"
                )
            continue
        cleaned[item_code] = option_code
    return cleaned


def validate_scale_payload(
    payload: object,
    expected_code: str | None = None,
    fallback_demo: dict[str, str] | None = None,
) -> StoredScale:
    """校验并构造 StoredScale；任何不合法字段均抛 InputError。"""
    if not isinstance(payload, dict):
        raise InputError("量表数据必须是 JSON 对象")

    if expected_code is not None:
        raw_code = payload.get("code", expected_code)
        code = _require_str(raw_code, "量表编码", 32)
        if code != expected_code:
            raise InputError(f"量表编码不允许修改（当前为 {expected_code}，提交为 {code}）")
    else:
        code = _require_str(payload.get("code"), "量表编码", 32)

    if not CODE_PATTERN.match(code):
        raise InputError(
            "量表编码不合法：须以小写字母开头，仅包含小写字母、数字、下划线或短横线，最长 32 位"
        )

    name = _require_str(payload.get("name"), "量表名称", MAX_NAME_LEN)
    raw_short_name = payload.get("short_name")
    if raw_short_name is None or (isinstance(raw_short_name, str) and not raw_short_name.strip()):
        short_name = name[:MAX_SHORT_NAME_LEN]
    else:
        short_name = _require_str(raw_short_name, "量表简称", MAX_SHORT_NAME_LEN)

    raw_summary = payload.get("summary")
    if raw_summary is None or (isinstance(raw_summary, str) and not raw_summary.strip()):
        summary = GENERIC_SUMMARY
    else:
        summary = _require_str(raw_summary, "量表说明", MAX_SUMMARY_LEN)

    raw_standard_ref = payload.get("standard_ref")
    if raw_standard_ref is None or (
        isinstance(raw_standard_ref, str) and not raw_standard_ref.strip()
    ):
        standard_ref = GENERIC_STANDARD_REF
    else:
        standard_ref = _require_str(raw_standard_ref, "标准来源", MAX_STANDARD_REF_LEN)

    raw_minutes = payload.get("estimated_minutes", DEFAULT_MINUTES)
    estimated_minutes = _require_int(raw_minutes, "预计耗时（分钟）", 1, MAX_MINUTES)

    items = _validate_items(payload.get("items"))
    min_total = sum(min(option.score for option in item.options) for item in items)
    max_total = sum(max(option.score for option in item.options) for item in items)
    levels = _validate_levels(payload.get("levels"), min_total, max_total)

    if "demo_answers" in payload:
        demo_answers = _validate_demo_answers(payload.get("demo_answers"), items, strict=True)
    elif fallback_demo is not None:
        demo_answers = _validate_demo_answers(fallback_demo, items, strict=False)
    else:
        demo_answers = {}

    scale = Scale(
        code=code,
        name=name,
        standard_ref=standard_ref,
        items=items,
        levels=levels,
    )
    meta = ScaleMeta(
        short_name=short_name,
        summary=summary,
        estimated_minutes=estimated_minutes,
    )
    return StoredScale(scale=scale, meta=meta, demo_answers=demo_answers)


def serialize_stored_scale(stored: StoredScale) -> dict:
    """将 StoredScale 序列化为可写入 JSON 的字典。"""
    scale = stored.scale
    return {
        "code": scale.code,
        "name": scale.name,
        "short_name": stored.meta.short_name,
        "summary": stored.meta.summary,
        "standard_ref": scale.standard_ref,
        "estimated_minutes": stored.meta.estimated_minutes,
        "items": [
            {
                "code": item.code,
                "label": item.label,
                "required": item.required,
                "options": [
                    {"code": opt.code, "label": opt.label, "score": opt.score}
                    for opt in item.options
                ],
            }
            for item in scale.items
        ],
        "levels": [
            {
                "label": level.label,
                "min_score": level.min_score,
                "max_score": level.max_score,
                "advice": level.advice,
            }
            for level in scale.levels
        ],
        "demo_answers": dict(stored.demo_answers),
    }


def _build_builtin_stored(code: str) -> StoredScale:
    scale = BUILTIN_SCALES[code]
    meta = _default_meta(scale)
    demo = dict(BUILTIN_DEMO_ANSWERS.get(code, {}))
    return StoredScale(scale=scale, meta=meta, demo_answers=demo)


class ScaleStore:
    """管理量表的内存状态与本地 JSON 覆盖文件。"""

    def __init__(self, path: Path | None = None, sync_global: bool = True) -> None:
        self.path = path if path is not None else DEFAULT_STORE_PATH
        self._sync_global = sync_global
        self._lock = threading.RLock()
        self._overrides: dict[str, StoredScale] = {}
        self.load()

    def load(self) -> None:
        """从本地 JSON 文件加载自定义与修改过的量表；文件不存在时仅使用内置量表。"""
        with self._lock:
            overrides: dict[str, StoredScale] = {}
            if self.path.exists():
                try:
                    text = self.path.read_text(encoding="utf-8")
                    data = json.loads(text)
                except OSError as exc:
                    raise InputError(f"读取量表配置文件失败：{self.path}") from exc
                except json.JSONDecodeError as exc:
                    raise InputError(
                        f"量表配置文件不是合法 JSON：第 {exc.lineno} 行第 {exc.colno} 列"
                    ) from exc

                if not isinstance(data, dict):
                    raise InputError("量表配置文件根节点必须是对象")
                raw_overrides = data.get("overrides", {})
                if not isinstance(raw_overrides, dict):
                    raise InputError("量表配置文件中的 overrides 字段必须是对象")
                for code, entry in raw_overrides.items():
                    if not isinstance(code, str):
                        raise InputError("量表配置文件包含非文本的量表编码")
                    overrides[code] = validate_scale_payload(entry, expected_code=code)

            self._overrides = overrides
            self._apply_registry()

    def _apply_registry(self) -> None:
        """将内置量表与覆盖配置合并，并按需同步到全局 SCALE_REGISTRY / DEMO_ANSWERS。"""
        if not self._sync_global:
            return
        merged_scales: dict[str, Scale] = dict(BUILTIN_SCALES)
        merged_demos: dict[str, dict[str, str]] = {
            code: dict(answers) for code, answers in BUILTIN_DEMO_ANSWERS.items()
        }
        for code, stored in self._overrides.items():
            merged_scales[code] = stored.scale
            if stored.demo_answers:
                merged_demos[code] = dict(stored.demo_answers)
            else:
                merged_demos.pop(code, None)

        scales_module.SCALE_REGISTRY.clear()
        scales_module.SCALE_REGISTRY.update(merged_scales)
        scales_module.DEMO_ANSWERS.clear()
        scales_module.DEMO_ANSWERS.update(merged_demos)

    def _save(self) -> None:
        """原子写入覆盖配置文件（UTF-8 无 BOM）。"""
        payload = {
            "version": STORE_VERSION,
            "overrides": {
                code: serialize_stored_scale(self._overrides[code])
                for code in sorted(self._overrides)
            },
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_name(f".{self.path.name}.tmp")
            tmp_path.write_text(text, encoding="utf-8")
            tmp_path.replace(self.path)
        except OSError as exc:
            raise InputError(f"保存量表配置文件失败：{self.path}") from exc

    def _effective_map(self) -> dict[str, StoredScale]:
        merged: dict[str, StoredScale] = {
            code: _build_builtin_stored(code) for code in BUILTIN_SCALES
        }
        merged.update(self._overrides)
        return merged

    def get_copy(self, code: str) -> tuple[str, str, int]:
        """获取页面卡片展示用文案（简称、说明、预计分钟数）。"""
        with self._lock:
            stored = self._overrides.get(code)
            if stored is not None:
                return (
                    stored.meta.short_name,
                    stored.meta.summary,
                    stored.meta.estimated_minutes,
                )
            builtin = BUILTIN_SCALES.get(code)
            if builtin is not None:
                meta = _default_meta(builtin)
                return meta.short_name, meta.summary, meta.estimated_minutes
            scale = scales_module.SCALE_REGISTRY.get(code)
            if scale is not None:
                return scale.name, GENERIC_SUMMARY, DEFAULT_MINUTES
            return code, GENERIC_SUMMARY, DEFAULT_MINUTES

    def list_definitions(self) -> list[dict]:
        """列出全部量表的完整可编辑定义（含分值、分级与状态标记）。"""
        with self._lock:
            effective = self._effective_map()
            return [
                self._to_definition_payload(code, effective[code])
                for code in sorted(effective)
            ]

    def get_definition(self, code: str) -> dict:
        """按编码获取单张量表的完整可编辑定义。"""
        with self._lock:
            effective = self._effective_map()
            stored = effective.get(code)
            if stored is None:
                registered = "、".join(sorted(effective))
                raise ScoreError(f"未注册的量表：{code}（当前可用：{registered}）")
            return self._to_definition_payload(code, stored)

    def create_scale(self, payload: object) -> dict:
        """新增自定义量表并持久化。"""
        with self._lock:
            stored = validate_scale_payload(payload)
            code = stored.scale.code
            effective = self._effective_map()
            if code in effective:
                raise InputError(f"量表编码已存在：{code}，请换一个编码或直接编辑现有量表")
            self._overrides[code] = stored
            self._save()
            self._apply_registry()
            return self._to_definition_payload(code, stored)

    def update_scale(self, code: str, payload: object) -> dict:
        """更新现有量表（内置或自定义）并持久化。"""
        with self._lock:
            effective = self._effective_map()
            existing = effective.get(code)
            if existing is None:
                registered = "、".join(sorted(effective))
                raise ScoreError(f"未注册的量表：{code}（当前可用：{registered}）")
            stored = validate_scale_payload(
                payload,
                expected_code=code,
                fallback_demo=existing.demo_answers,
            )
            self._overrides[code] = stored
            self._save()
            self._apply_registry()
            return self._to_definition_payload(code, stored)

    def delete_scale(self, code: str) -> None:
        """删除自定义量表；内置量表拒绝删除并提示改用恢复默认。"""
        with self._lock:
            if code in BUILTIN_SCALES:
                raise InputError(
                    f"内置量表「{code}」不允许删除；如需还原请使用“恢复默认”"
                )
            if code not in self._overrides:
                registered = "、".join(sorted(self._effective_map()))
                raise ScoreError(f"未注册的量表：{code}（当前可用：{registered}）")
            del self._overrides[code]
            self._save()
            self._apply_registry()

    def reset_scale(self, code: str) -> dict:
        """将内置量表恢复为标准默认定义。"""
        with self._lock:
            if code not in BUILTIN_SCALES:
                raise InputError(f"量表「{code}」不是内置量表，无法恢复默认")
            self._overrides.pop(code, None)
            self._save()
            self._apply_registry()
            return self._to_definition_payload(code, _build_builtin_stored(code))

    def _to_definition_payload(self, code: str, stored: StoredScale) -> dict:
        is_builtin = code in BUILTIN_SCALES
        is_modified = is_builtin and code in self._overrides
        scale = stored.scale
        data = serialize_stored_scale(stored)
        data.update(
            {
                "question_count": len(scale.items),
                "min_total": scale.min_total,
                "max_total": scale.max_total,
                "is_builtin": is_builtin,
                "is_modified": is_modified,
                "can_reset": is_modified,
                "can_delete": not is_builtin,
                "demo_available": len(stored.demo_answers) == len(scale.items),
            }
        )
        return data
