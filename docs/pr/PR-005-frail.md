# PR #5　新增 FRAIL 衰弱评估量表（B.10）

- 来源分支：`feat/frail-scale` → 目标分支：`main`
- 关联标准：WS/T 888—2026 附录 B 表 B.10

## 1. 背景

main 已有 ADL、Braden 两张量表，FRAIL 在 `项目构想总需求.md` 第 7 节列为二期计划。
本次沿用"新增量表只加数据、不改引擎"的约定，补上第三张量表，验证通用引擎对 0/1 计分题型的复用能力。

## 2. 变更内容

| 文件 | 变更 |
| --- | --- |
| `app/scales.py` | 新增 `FRAIL`：疲乏、阻力、行走、疾病、体重下降 5 个条目，每项 0/1 分，总分 0～5；3 档分级；注册进 `SCALE_REGISTRY` |
| `app/scales.py` | `DEMO_ANSWERS` 增加 `frail` 演示数据（1 分，衰弱前期） |
| `tests/test_frail.py` | 新增 13 项用例：题库结构、0/1/2/3/5 分边界、缺项校验、报告输出 |
| `README.md`、`AGENT.md`、`项目构想总需求.md`、`docs/命令接口约定.md` | 同步三张量表的实现状态、演示命令与 health 输出示例 |

计分引擎 `app/engine.py` 未改动，阈值只写在 `app/scales.py`。

## 3. 分级口径

- 0 分：无衰弱
- 1～2 分：衰弱前期
- 3～5 分：衰弱

区间连续覆盖 0～5 分且互不重叠；机构口径不同时只改 `FRAIL.levels`，不改引擎。

## 4. 验证方式

```powershell
python -m app.cli verify
python -m app.cli list-scales
python -m app.cli score --scale frail --demo
python -m app.cli report --scale frail --demo
```

实际结果：规则扫描 9/9 通过；单元测试 84 项全部通过；`frail --demo` 总分 1/5，分级为衰弱前期。

## 5. 风险与回滚

- 风险：3 档口径与部分机构使用的 5 档 FRAIL 细分不一致，可能需要按机构配置调整。
- 回滚：`git revert` 合并提交即可；FRAIL 未写入任何持久化数据，无迁移成本。
