# -*- coding: utf-8 -*-
"""阶段 4：衣橱目标 → 品类饱和度（`pressure`）分档口径。

设计边界（与字段规格 I1–I5 一致）：
- **只改 `category_saturation.pressure` 的分档倍率**，不改判重阈值、不改 R1–R9
  规则顺序、不调用任何新的引擎枚举。
- 倍率仍是「该二级品类占其一级品类的比例 ÷ 该用户自身二级品类占比中位数」，
  是相对自身衣橱的分布信号，不是绝对件数阈值，也不看组合数。
- 未知 / 非法值一律回落到 `balanced`（与阶段 1 上线的口径逐字节一致），
  保证老账号、老前端、历史评估记录都不受影响。

四档目标的含义：
- `balanced` 通用平衡：沿用原阈值 2.0 / 1.2。
- `capsule`  胶囊衣橱：追求少而精，对同类集中更敏感，阈值 1.5 / 1.1。
- `commute`  通勤优先：常用工作单品允许一定重复，阈值 2.3 / 1.35。
- `collect`  收藏多样：偏好丰富度，容忍更高集中，阈值 3.0 / 1.8。
"""
from typing import Any

WARDROBE_GOALS: dict[str, dict[str, Any]] = {
    "balanced": {
        "label": "通用平衡",
        "high": 2.0,
        "medium": 1.2,
        "desc": "沿用原口径，兼顾多样与实用",
    },
    "capsule": {
        "label": "胶囊衣橱",
        "high": 1.5,
        "medium": 1.1,
        "desc": "少而精，对同类集中更敏感",
    },
    "commute": {
        "label": "通勤优先",
        "high": 2.3,
        "medium": 1.35,
        "desc": "常用通勤单品允许一定重复",
    },
    "collect": {
        "label": "收藏多样",
        "high": 3.0,
        "medium": 1.8,
        "desc": "偏好丰富度，容忍更高集中",
    },
}

DEFAULT_GOAL = "balanced"

# 温和归一：前端中文标签、历史别名、大小写都收进规范 code；不认识就当未指定。
_GOAL_ALIASES = {
    "通用": "balanced", "平衡": "balanced", "通用平衡": "balanced",
    "一般": "balanced", "默认": "balanced",
    "胶囊": "capsule", "胶囊衣橱": "capsule", "极简": "capsule",
    "通勤": "commute", "通勤优先": "commute", "职场": "commute",
    "收藏": "collect", "收藏多样": "collect", "多样": "collect",
}
_UNSET = {"", "auto", "default", "none", "null", "不指定", "跟随资料", "跟随我的资料"}


def normalize_wardrobe_goal(value: Any) -> str:
    """归一为规范 code；未指定 / 非法值返回空串（由调用方决定是否回落默认）。"""
    if value is None:
        return ""
    text = str(value).strip().lower()
    if text in _UNSET:
        return ""
    if text in WARDROBE_GOALS:
        return text
    return _GOAL_ALIASES.get(text, "")


def resolve_goal(value: Any, fallback: Any = None) -> str:
    """请求单次值优先，其次账号资料里的目标，最后回落 balanced。"""
    return (
        normalize_wardrobe_goal(value)
        or normalize_wardrobe_goal(fallback)
        or DEFAULT_GOAL
    )


def goal_config(goal: Any) -> dict[str, Any]:
    """取目标配置；未知 code 一律返回 balanced 的配置。"""
    code = normalize_wardrobe_goal(goal) or DEFAULT_GOAL
    return WARDROBE_GOALS.get(code, WARDROBE_GOALS[DEFAULT_GOAL])


def goal_label(goal: Any) -> str:
    return str(goal_config(goal)["label"])


def threshold_text(goal: Any) -> str:
    """给结论文案用的短说明，例如「高≥1.50× / 中≥1.10×」。"""
    cfg = goal_config(goal)
    return f"高≥{cfg['high']:.2f}× / 中≥{cfg['medium']:.2f}×"


def pressure_from_ratio(ratio: float | None, goal: Any) -> str:
    """按目标的倍率阈值分档；ratio 不可算时保持 unknown（不进结论）。"""
    if ratio is None:
        return "unknown"
    cfg = goal_config(goal)
    r = float(ratio)
    if r >= cfg["high"]:
        return "high"
    if r >= cfg["medium"]:
        return "medium"
    return "low"
