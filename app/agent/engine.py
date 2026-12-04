# -*- coding: utf-8 -*-
"""Agent 推理层 —— 规则库加载 + 推荐主流程。

三层结构（计划书 7.6）：
    [1] 硬过滤 filter_rules.json   -> 合法搭配集合
    [2] 排除已展示 + 打分 score_rules.json
    [3] 差异化取 Top3 + 理由生成（模板 + 规则来源）
"""
import heapq
import json
import os
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import product
from pathlib import Path
from typing import Any

from app import config
from app.agent import climate
from app.agent.garment_profile import (
    _norm_sub as normalize_sub_category,
    effective_warmth_named,
    fabric_similarity,
    jaccard,
    normalize_category,
    normalize_color,
    normalize_fabric,
)

_CAT_ORDER = ("上装", "下装", "外套", "连衣裙", "鞋", "配饰", "套装")

# ---------------------------------------------------------- 26℃ 穿衣法参数
# 民间经验公式：体感目标 26℃。衣物折算成「度」，穿衣保暖总额补到
# 26 - 气温。只累计「上装/外套/连衣裙」+ 名字识别出的围巾；下装与鞋不计。
COMFORT_TEMP = 26.0
# 26℃穿衣法低温收敛参数（见 RecommendEngine._warmth_need 的实测说明）：
# >= 11℃ 用线性 26-temp；< 11℃ 从 15.0 起按 0.2/℃ 缓增，避免极寒区
# 出现「需求远超单套可达折算上限」导致 F010 把全部搭配误杀。
LOW_TEMP_LINEAR_BOUNDARY = 11.0
LOW_TEMP_NEED_BASE = 15.0
LOW_TEMP_SLOPE = 0.2
# 暖度档位(1-5) -> 折算度数：薄T恤1 / 衬衫2 / 针织衫4 / 毛衣6 / 羽绒服9
WARMTH_DEGREES = {1: 1.0, 2: 2.0, 3: 4.0, 4: 6.0, 5: 9.0}
# ------------------------------------------------- 配饰温度分类（2026-11-30 Vivian 拍板）
# 旧实现把「丝巾」当围巾算 3℃ 保暖，导致「吊带 + 丝巾」在低温天过关。
# 现按是否真的保暖分两类：保暖型计入 26℃ 折算并受温度约束；装饰型一律不计度数、任何温度可用。
_WARM_WRAP_KEYWORDS = ("围巾", "脖套", "围脖")
_WARM_ACC_KEYWORDS = _WARM_WRAP_KEYWORDS + ("手套", "针织帽", "毛线帽", "保暖帽", "耳罩")
# 丝巾明确归装饰型——保暖效果极弱，算 3℃ 是添乱
_DECOR_ACC_KEYWORDS = ("丝巾", "项链", "手链", "戒指", "耳环", "腰带", "墨镜", "遮阳帽", "棒球帽")
_WARM_ACC_DEGREES = {
    "围巾": 3.0, "围脖": 3.0, "脖套": 2.0,
    "手套": 1.0, "针织帽": 1.0, "毛线帽": 1.0, "保暖帽": 1.0, "耳罩": 1.0,
}
_SCARF_KEYWORDS = _WARM_WRAP_KEYWORDS  # 兼容旧调用名
_SCARF_DEGREES = 3.0

# ------------------------------------------------- 最低温夏装禁令
# 2026-11-30 拍板：最低温 ≤15℃ 禁吊带/背心/短裤/凉鞋/短裙，≤10℃ 再禁短袖。
# 只用代表温度会漏掉早晚温差（实测「代表 22.5℃ / 最低 12℃」穿过全部过滤）。
_LOW_TEMP_SUMMER_LINE = 15.0
_LOW_TEMP_SHORT_SLEEVE_LINE = 10.0
_SUMMER_HEAVY_KEYWORDS = ("吊带", "背心", "短裤", "凉鞋", "短裙", "超短裙")
_SUMMER_LIGHT_KEYWORDS = ("短袖", "薄裙", "薄衬衫")
# 洋葱/三明治分层关键词（按「外层→中层→内层」顺序匹配，先长后短）
_OUTER_KEYWORDS = ("羽绒服", "棉服", "冲锋衣", "毛呢大衣", "呢子大衣", "大衣",
                   "风衣", "夹克", "皮衣", "西装外套")
_MIDDLE_KEYWORDS = ("厚毛衣", "毛衣", "抓绒", "针织开衫", "针织衫", "卫衣",
                    "马甲", "加绒")
_INNER_KEYWORDS = ("长袖衬衫", "打底衫", "长袖T恤", "短袖T恤", "衬衫", "T恤",
                   "Polo衫", "背心", "吊带")

# ---------- 面料冲突 / 风格一致性 / 正式度（方案1） ----------
# 精致轻薄面料 + 功能性硬壳外套 = 材质语言打架（雪纺衬衫配冲锋衣）。
# 只看「上装/连衣裙」内层，围巾等配饰不算冲突。
_DELICATE_FABRICS = ("真丝", "桑蚕丝", "雪纺", "蕾丝", "缎", "丝", "醋酸")
_OUTDOOR_SHELL_KEYWORDS = ("冲锋衣", "防风衣", "滑雪服", "硬壳", "机能")

# 场合语境冲突：正式单品（FL≥4 的核心品类）与强休闲单品不能同框。
# 西裤配拖鞋/卫衣在任何场合都不成立——这是 S016 打分拦不住的硬冲突。
# T恤/运动鞋不在此列：T恤配西裤、运动鞋配西裤属于可接受的 smart casual。
_STRONG_CASUAL_SUBS = ("拖鞋", "凉鞋", "洞洞鞋", "卫衣", "运动裤", "短裤", "背心", "吊带", "家居服")
_FORMAL_ANCHOR_CATS = ("上装", "下装", "外套", "连衣裙", "套装", "鞋")

# 风格轴：clean 为百搭中性轴，不与任何轴冲突；其余按下表判互斥。
_STYLE_AXIS = {
    "基础款": "clean", "简约": "clean", "中性": "clean",
    "通勤": "formal", "休闲": "casual", "运动": "sport",
    "甜美": "soft", "设计款": "statement", "复古": "retro",
}
_STYLE_CONFLICTS = {
    frozenset(("formal", "sport")), frozenset(("formal", "soft")),
    frozenset(("sport", "soft")), frozenset(("sport", "retro")),
    frozenset(("sport", "statement")),
}

# 场合 → 目标正式度（1-5）。用于替代只看子品类黑名单的粗糙判断。
_FORMALITY_TARGET = {
    "面试": 5, "正式": 5, "通勤": 4, "出差": 4,
    "约会": 3, "聚会": 3,
    "日常": 2, "上课": 2, "出游": 2, "旅游": 2,
    "居家": 1, "运动": 1,
}

# ------------------------------------------------------- Top3 多样性（MMR）
# 风格/颜色/版型是主要差异来源，单品 ID 只作补充——只换一双鞋不该算
# 「明显不同的搭配」。缺失维度不进分母，按剩余权重归一化（沿用判重口径）。
_DIVERSITY_WEIGHTS = {
    "style": 0.30, "color": 0.25, "silhouette": 0.20,
    "formality": 0.15, "item": 0.10,
}
# 核心骨架（上装+下装/连衣裙）相同的两套，差异度直接记 0。
# 实测 76 件衣橱的 101811 个合法组合只落在 239 个骨架，单骨架最多派生
# 690 套。最初取 0.35 封顶，但 style/版型字段缺失时分母会缩到只剩正式度
# 与单品项，换鞋的 D≈0.2 根本触不到封顶，λ=0.7 下 10 分质量差就能压过
# 差异项——Top3 仍退化成同骨架换鞋。语义上「同一套上装下装换鞋」也就是
# 同一套搭配，差异记 0 更准。
_DIVERSITY_SAME_CORE_DIFF = 0.0
_MMR_LAMBDA = 0.7        # 质量权重；越大越重视分数，越小越重视差异
_MMR_POOL_LIMIT = 300    # 进入 MMR 的候选上限
_MMR_PER_CORE = 3        # 每个核心骨架最多入池几套，防止单一骨架霸榜

# ----------------------- 方向一：核心分桶 + 桶内局部 TopK（2026-12-03 Vivian 授权）
# 2026-12-03 Vivian 以产品负责人身份放弃「12/12 逐字节一致」与全局 MMR：
# 用户要的是好看的 Top3，不是与昨天完全相同的快照。本开关默认开启；
# ENGINE_CORE_BUCKET=0 可一键回退到全量枚举 + 全局 MMR 的旧路径。
# 其余四个参数可在压测时调：每 core 保留的外套/配饰候选数、每 core 进
# 跨核选择的名额、跨核候选总上限。
ENGINE_CORE_BUCKET = os.getenv("ENGINE_CORE_BUCKET", "1") == "1"
ENGINE_CORE_OUTER_K = max(1, int(os.getenv("ENGINE_CORE_OUTER_K", "3")))
ENGINE_CORE_ACC_K = max(1, int(os.getenv("ENGINE_CORE_ACC_K", "3")))
ENGINE_CORE_LOCAL_K = max(1, int(os.getenv("ENGINE_CORE_LOCAL_K", "2")))
ENGINE_CORE_CANDIDATES = max(3, int(os.getenv("ENGINE_CORE_CANDIDATES", "80")))

# ------------------------- 分层叠穿（2026-12-03 Vivian 拍板）
# 低温区允许「1 内层 + 1 中层 + 1 外层」，用衣橱现有衣物补足体感缺口。
# 关键设计：不新开笛卡尔积维度——只把 1 件叠穿层挂到每 core 的最佳变体上，
# 组合增量每 core 仅 +K 个，避免 3s 性能底线被击穿。
# 灰度：默认 0（关闭，与叠穿上线前逐字节一致）；Vivian 看过实测报告后改为 1。
ENGINE_LAYERING = os.getenv("ENGINE_LAYERING", "0") == "1"
ENGINE_LAYER_K = max(1, int(os.getenv("ENGINE_LAYER_K", "1")))
_LAYER_TEMP_CEIL = 11.0        # 仅在低温收敛区展开（高温由 F002/F011/F021 处理）
_LAYER_FEEL_TARGET = 24.0      # _feel_label「舒适」下限；体感低于它才考虑叠穿
_LAYER_GAP_MIN = 2.0           # 体感缺口 <2℃ 不值得叠
# 层秩：inner 可同层叠加（打底衫+衬衫），middle 只能由更外层 core 往下挂。
# 同层 inner 用 item_id 序做规范，避免同一套从两个 core 各生成一次（镜像重复）。
_LAYER_RANK = {"inner": 1, "middle": 2, "outer": 3}

# ------------------------------------------------------- 视觉美感（只罚不奖）
# 2026-11-24 Vivian 拍板：V001/V002/V003 的分数只写进
# outfit['visual_scores'] 明细，排序时**只取负分做扣减、正分一律不奖**：
#   rank_score = score + min(0, 三个视觉子项 delta 之和)
# 理由：实测视觉分与主分相关系数仅 -0.12/-0.07/-0.036（正交、非重复计分），
# 保暖 S008 在所有权重下恒定满值 9.0；但对称并入（正分也奖）会把
# 「黑大衣+西装马甲+牛仔背带裤」这类视觉分高、单品语义荒谬的搭配抬进 Top3。
# 故只做减法：把视觉不协调的搭配压下去，不把视觉整齐的怪搭配抬上来。
# 主 score 字段保持原值（前端展示、理由文案照旧），只有排序键变。
# 三条子项的边界（拍板口径）：
#   V001 配色比例：用 color + 品类角色推面积（上装/下装/连衣裙/套装=大面积，
#     鞋/配饰=点缀），评「主色/辅助色/点缀是否成比例」，不评色相关系
#     （S004-S006 已评）、不评颜色数量（F005 已硬拦 >3）。面积是近似推算，
#     衣橱没有真实占比字段。
#   V002 版型协调：评上下松紧组合，但**跳过 S007 已认领的「上宽下窄」**那档，
#     只补它没覆盖的方向（上紧下松、上下同松、上下同紧）。
#   V003 材质协调：fabric 归一后用 fabric_family 判整套质感是否统一，
#     只处理「没到 F014 硬拦、但质感不搭」的软层；不评季节（S009 已评）。
_VISUAL_LARGE_CATS = ("上装", "下装", "连衣裙", "套装", "外套")
_VISUAL_ACCENT_CATS = ("鞋", "配饰")
# 中性色：与色轮里的黑白灰米卡其一致，作为主色的「安全底」不算花
_VISUAL_NEUTRALS = {"黑", "白", "灰", "米", "卡其"}


def _is_delicate(item: dict) -> bool:
    """是否是精致轻薄面料。有 fabric 字段时只信字段，避免「丝光棉」这类名字误杀。"""
    fabric = (item.get("fabric") or "").strip()
    if fabric:
        return any(kw in fabric for kw in _DELICATE_FABRICS)
    return any(kw in (item.get("name") or "") for kw in _DELICATE_FABRICS)


def _is_outdoor_shell(item: dict) -> bool:
    """是否是户外功能性硬壳外套。"""
    text = f"{item.get('name') or ''} {item.get('sub_category') or ''} {item.get('fabric') or ''}"
    return any(kw in text for kw in _OUTDOOR_SHELL_KEYWORDS)


@lru_cache(maxsize=512)
def _formal_int(value: Any) -> int:
    """正式度健壮解析：缺失/异常回落到中性 3，不能当成最低档误杀。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 3


def _item_text(item: dict) -> str:
    """名字 + 子品类，语义识别统一入口（category 字段常被标错）。"""
    return f"{item.get('name') or ''} {item.get('sub_category') or ''}"


def _is_warm_accessory(item: dict) -> bool:
    """是否保暖型配饰。实测有围巾被标成「包包」，所以名字优先于 category。"""
    text = _item_text(item)
    return any(kw in text for kw in _WARM_ACC_KEYWORDS)


def _is_scarf(item: dict) -> bool:
    """保暖颈饰（不含丝巾）。旧名保留，语义已收窄。"""
    text = _item_text(item)
    return any(kw in text for kw in _WARM_WRAP_KEYWORDS)


def _is_decor_accessory(item: dict) -> bool:
    """装饰型配饰：丝巾/项链/包/腰带等，一律不计保暖度数。"""
    text = _item_text(item)
    return any(kw in text for kw in _DECOR_ACC_KEYWORDS)


def _counts_for_warmth(item: dict) -> bool:
    """是否计入 26℃ 保暖总额：上装/外套/连衣裙 + 保暖型配饰。

    丝巾已移出保暖配饰（2026-11-30），不再靠名字里的「巾」混进 3℃。
    """
    if normalize_category(item.get("category")) in ("上装", "外套", "连衣裙"):
        # 标成上装但实际是外套的，仍按衣物计入（外层也算保暖层）
        return True
    return _is_warm_accessory(item)


def _item_degrees(item: dict) -> float:
    """单品折算度数：保暖型配饰按类型给的固定度数；其余按暖度档位映射。"""
    if _is_warm_accessory(item):
        text = _item_text(item)
        return max((v for kw, v in _WARM_ACC_DEGREES.items() if kw in text), default=0.0)
    warmth = effective_warmth_named(item)
    return WARMTH_DEGREES.get(int(warmth), 4.0)


def _summer_heavy(item: dict) -> bool:
    """最低温 ≤15℃ 就不该出现的夏装（吊带/背心/短裤/凉鞋/短裙）。"""
    return any(kw in _item_text(item) for kw in _SUMMER_HEAVY_KEYWORDS)


def _summer_light(item: dict) -> bool:
    """最低温 ≤10℃ 再禁的夏装（短袖/薄裙）。"""
    return any(kw in _item_text(item) for kw in _SUMMER_LIGHT_KEYWORDS)


def _layer_of(item: dict) -> str | None:
    """洋葱/三明治分层：outer 防风 / middle 保暖 / inner 贴身透气。"""
    text = _item_text(item)
    if any(kw in text for kw in _OUTER_KEYWORDS):
        return "outer"
    if any(kw in text for kw in _MIDDLE_KEYWORDS):
        return "middle"
    if any(kw in text for kw in _INNER_KEYWORDS):
        return "inner"
    return None


def _has_outer_layer(items: list[dict]) -> bool:
    """语义识别外层：category=外套，或名字命中外套关键词（含被标成「上装」的外套）。"""
    return any(
        normalize_category(it.get("category")) == "外套" or _layer_of(it) == "outer"
        for it in items
    )


def _has_inner_layer(items: list[dict]) -> bool:
    """语义识别内搭：非外层的上装 / 连衣裙 / 套装 / 连体衣。

    连体衣、套装自带内搭，不会被 F020 误杀（外部评审提的误杀场景）。
    被标成「上装」但名字是外套的单品不算内搭。
    """
    for it in items:
        text = _item_text(it)
        cat = normalize_category(it.get("category"))
        if cat in ("连衣裙", "套装") or "连体" in text:
            return True
        if cat == "上装" and _layer_of(it) != "outer":
            return True
        # 名字明确是打底/针织/衬衫，即使 category 标错也算内搭
        if _layer_of(it) in ("inner", "middle"):
            return True
    return False


def _cat_rank(value: Any) -> int:
    """搭配展示排序：上装→下装→外套→连衣裙→鞋→配饰。"""
    c = normalize_category(value)
    return _CAT_ORDER.index(c) if c in _CAT_ORDER else 99


def _pref_int(value: Any) -> int:
    """健壮地把长期偏好分解析成整数，异常/缺失一律回中性 5。"""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return 5
    return v


def _summer_warm_clash(items: list[dict]) -> bool:
    """夏装主体 + 保暖型配饰 = 季节错配（丝巾属装饰型，不参与）。"""
    return (any(_summer_heavy(it) or _summer_light(it) for it in items)
            and any(_is_warm_accessory(it) for it in items))


# ---------------------------------------------------------------- 单品属性快照
# 2026-12-02 精确等价加速：_reject_reason 在 41 万组合上重复调用
# normalize_category / minimal_category_key / _item_degrees / _item_text 等纯函数。
# 这些结果只依赖单品自身，76 件衣橱只需算 76 次，其余全部查表。
# 约束：快照字段必须与下方规则逐个对应，任何判据改动都要同步两处；
# 等价性由 scripts/test_recommend_equivalence.py 锁定。
_F004_ACTIVITY_BAD = ("牛仔", "针织", "开衫", "毛衣", "大衣", "风衣", "百褶",
                      "西装", "乐福", "皮鞋", "靴", "凉鞋", "拖鞋", "腰带")
_F004_SPORT_SUBS = {"运动裤", "运动鞋", "背心", "T恤", "卫衣", "短裤", "打底裤", "帆布鞋"}
_F003_FORBID_SUBS = {"运动裤", "拖鞋", "背心", "短裤", "卫衣"}
_F004_FORBID_SUBS = {"皮鞋", "西装外套", "衬衫", "乐福鞋", "靴子", "凉鞋", "拖鞋",
                     "百褶裙", "半身裙", "西裤", "牛仔夹克", "皮衣", "针织开衫",
                     "针织衫", "毛衣", "大衣", "风衣", "腰带", "西装套装"}
_F015B_HAT_SUBS = {"帽子", "毛线帽", "针织帽", "棒球帽", "遮阳帽"}
_F001_FORBID_SUBS = {"短裤", "短袖", "吊带", "背心", "凉鞋"}
_F002_FORBID_SUBS = {"羽绒服", "棉服", "大衣", "厚毛衣"}
_F021_HEAVY_SUBS = {"大衣", "棉服", "羽绒服", "冲锋衣", "厚毛衣"}
_F013_WET_SUBS = {"凉鞋", "拖鞋"}


@dataclass(frozen=True)
class _ItemFacts:
    """单品派生属性快照。字段与 _reject_reason 的每条规则一一对应。"""
    item_id: str
    name: str
    category: object          # 原始 category（F005 按原始值判「配饰」）
    cat: str                  # 归一品类
    sub: object               # 原始 sub_category（可能为 None）
    min_cat: str              # 最小品类键（F022）
    color: str                # 原始色值（空串表示缺失）
    formality: int
    degrees: float
    counts_warmth: bool
    summer_heavy: bool
    summer_light: bool
    warm_accessory: bool
    is_outer: bool
    is_inner: bool
    layer: str | None          # inner / middle / outer（叠穿与 F023 用）
    delicate: bool
    outdoor_shell: bool
    strong_casual: bool
    formal_anchor: bool
    activity_bad: bool        # F004 名字兜底
    hat_name: bool            # F015b 名字兜底
    item: dict                # 原对象：打分/理由仍需完整字段


def _build_item_facts(item: dict) -> _ItemFacts:
    """对单品做一次派生属性计算。判据逐条复用既有纯函数，保证等价。"""
    name = str(item.get("name") or "")
    cat = normalize_category(item.get("category"))
    sub = item.get("sub_category")
    layer = _layer_of(item)
    formality = _formal_int(item.get("formality_level"))
    is_outer = cat == "外套" or layer == "outer"
    # 与 _has_inner_layer 的单品判定完全一致
    if cat in ("连衣裙", "套装") or "连体" in _item_text(item):
        is_inner = True
    elif cat == "上装" and layer != "outer":
        is_inner = True
    elif layer in ("inner", "middle"):
        is_inner = True
    else:
        is_inner = False
    return _ItemFacts(
        item_id=item["item_id"],
        name=name,
        category=item.get("category"),
        cat=cat,
        sub=sub,
        min_cat=minimal_category_key(item),
        color=item.get("color", "") or "",
        formality=formality,
        degrees=_item_degrees(item),
        counts_warmth=_counts_for_warmth(item),
        summer_heavy=_summer_heavy(item),
        summer_light=_summer_light(item),
        warm_accessory=_is_warm_accessory(item),
        is_outer=is_outer,
        is_inner=is_inner,
        layer=layer,
        delicate=_is_delicate(item),
        outdoor_shell=_is_outdoor_shell(item),
        strong_casual=sub in _STRONG_CASUAL_SUBS,
        formal_anchor=formality >= 4 and cat in _FORMAL_ANCHOR_CATS,
        activity_bad=any(kw in name for kw in _F004_ACTIVITY_BAD),
        hat_name="帽" in name,
        item=item,
    )


class RuleLoadError(Exception):
    """规则库 JSON 缺失或格式不对时抛出。"""


@dataclass
class RuleRepository:
    """规则库仓库：启动时一次性加载 4 份 JSON，进程内复用。"""

    rules_dir: Path = config.RULES_DIR

    filter_rules: list[dict[str, Any]] = field(default_factory=list)
    score_rules: list[dict[str, Any]] = field(default_factory=list)
    body_rules: dict[str, Any] = field(default_factory=dict)
    clothing_meta: dict[str, Any] = field(default_factory=dict)

    # 颜色关系表：用于色彩协调打分
    color_neighbors: dict[str, list[str]] = field(default_factory=dict)
    color_contrasts: dict[str, list[str]] = field(default_factory=dict)

    def load(self) -> "RuleRepository":
        self.filter_rules = self._load_file("filter_rules.json", need_key="rules")["rules"]
        self.score_rules = self._load_file("score_rules.json", need_key="rules")["rules"]
        body = self._load_file("body_rules.json", need_key="body_shapes")
        self.body_rules = body["body_shapes"]
        self.clothing_meta = self._load_file("clothing_meta.json")
        self._init_color_relations()
        return self

    def _load_file(self, name: str, need_key: str | None = None) -> dict[str, Any]:
        path = self.rules_dir / name
        if not path.exists():
            raise RuleLoadError(f"规则库文件缺失: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if need_key and need_key not in data:
            raise RuleLoadError(f"{name} 缺少字段: {need_key}")
        return data

    def _init_color_relations(self):
        """简单色轮：邻近色与对比色。"""
        families = self.clothing_meta.get("color_family", [])
        ring = [c for c in families if c not in ("黑", "白", "灰", "米", "卡其")]
        n = len(ring)
        for i, c in enumerate(ring):
            self.color_neighbors[c] = [ring[(i - 1) % n], ring[(i + 1) % n]]
            self.color_contrasts[c] = [ring[(i + n // 2) % n]]
        for neutral in ("黑", "白", "灰", "米", "卡其"):
            self.color_neighbors[neutral] = []
            self.color_contrasts[neutral] = []

    def rule_sources(self) -> list[dict[str, str]]:
        rows = []
        for r in self.filter_rules + self.score_rules:
            rows.append({"rule_id": r["rule_id"], "name": r["name"], "source": r["source"]})
        return rows


@dataclass
class RecommendContext:
    """一次推荐的输入。"""

    user_id: str
    occasion: str | None = None
    # None 表示没有拿到实时天气：此时不做天气硬过滤，也不给天气分，
    # 避免用一个编造的 22℃ 去误导穿搭。
    weather_temp: float | None = None
    # 2026-11-30：最低/最高温独立参与判定。低温夏装禁令、保暖配饰互斥
    # 都以 weather_temp_min 为准；缺失时回落到 weather_temp（保守，不猜高温）。
    weather_temp_min: float | None = None
    weather_temp_max: float | None = None
    weather_rain: str | None = None
    # 降雨概率（0-100）；None 表示未知。比「rain」文案更可靠
    weather_rain_prob: float | None = None
    # 地域气候修正快照（见 app/agent/climate.py）。None 表示未知/灰度关闭，
    # 引擎完整回落到旧的「只看气温」口径，保证 12/12 等价性基线不受影响。
    climate: dict | None = None
    temp_pref: dict | None = None
    constraints: dict | None = None
    shown_outfit_ids: list | None = None
    body_shape: str | None = None
    long_term_prefs: dict | None = None
    # 动态画像有效权重表 {"color": {"蓝": 2.4, ...}, ...}（utils.effective_profile）。
    # 有值时 S003 走真·逐值匹配；缺省时回落到旧五维标量口径，兼容老调用方。
    user_profile: dict | None = None
    # feedback / cold_start / none，用于解释画像是否来自真实反馈。
    profile_source: str = "none"
    # 被用户否定过的搭配核心签名（上装+下装/连衣裙的 item_id 组合）。
    # 「这些都不喜欢」时记录，之后整组排除，换鞋/配饰也一样不再推。
    rejected_cores: list | None = None


# 搭配「核心」= 上装+下装（或连衣裙）的 item_id 组合，用于负反馈整组排除。
# chat.py 直接 import 本函数，保证记录与过滤用同一套算法。
# 注意：只用 normalize_category 归一后的 category，不用 sub_category——
# 历史 response 里的 item 只有 item_id/category/name/image_url，无 sub_category，
# 两端字段不一致会导致签名对不上、排除失效（2026-11-17 实测踩坑）。
_CORE_CATS = {"上装", "下装", "连衣裙"}


def outfit_core_signature(outfit: dict) -> str:
    """返回搭配核心签名（排序后的 item_id 拼接）；无核心返回空串。"""
    ids = []
    for it in outfit.get("items", []):
        if normalize_category(it.get("category")) in _CORE_CATS:
            iid = it.get("item_id")
            if iid:
                ids.append(str(iid))
    return "_".join(sorted(ids))


def minimal_category_key(item: dict) -> str:
    """单品的最小品类键：sub_category 经 clothing_meta 别名归一。

    2026-12-01 Vivian 拍板：一套穿搭里同一最小品类最多一件
    （已有「黑色链条单肩包」就不能再「加个配饰」加到「黑色托特包」）。
    「托特包/斜挎包/链条包」在数据里都归一为 sub_category「包包」，
    别名表再兜底「阔腿裤→长裤」「短袖→T恤」等脏值。
    """
    return normalize_sub_category(item.get("sub_category"))


def minimal_category_keys(items: list[dict]) -> list[str]:
    """非空最小品类键列表；缺子品类的历史数据不参与唯一性判定。"""
    return [k for k in (minimal_category_key(it) for it in items) if k]


@dataclass
class RecommendEngine:
    """推荐主流程。"""

    repo: RuleRepository

    def recommend(self, ctx: RecommendContext, items: list[dict]) -> dict[str, Any]:
        """按 7.6 执行顺序产出 Top 搭配 + 理由 + 剩余数量。"""
        ctx.constraints = ctx.constraints or {}
        ctx.shown_outfit_ids = ctx.shown_outfit_ids or []
        ctx.temp_pref = ctx.temp_pref or {}
        ctx.long_term_prefs = ctx.long_term_prefs or {}

        # 1 + 2. 惰性枚举 + 流式硬过滤。
        # 旧实现先物化 41 万个完整 outfit 字典再逐个过滤；改为生成器逐组产出，
        # 只用轻量 facts 元组判定，通过后才构造完整字典。拒绝原因统计口径不变。
        rejected_by_rule: Counter[str] = Counter()
        kept: list[dict] = []
        rescued: list[dict] = []
        # 方向一：核心分桶只展开 top-K 配饰，把 1.34M 组合压到约 11 万。
        # ENGINE_CORE_BUCKET=0 一键回退全量枚举（旧路径，用于 A/B 与排障）。
        combo_iter = (self._iter_bounded_combos(items, ctx) if ENGINE_CORE_BUCKET
                      else self._iter_combos(items, ctx))
        # 地域气候修正（灰度）：顺手记下衣橱在本次气候下的最大可达保暖，
        # 只在极端寒冷时用于「衣橱挡不住」告警，不参与任何过滤/排序。
        climate_snap = self._climate_of(ctx)
        max_capacity = 0.0
        for facts in combo_iter:
            if climate_snap and self._capacity_eligible(facts):
                cap = self._effective_degrees(facts, climate_snap)
                if cap > max_capacity:
                    max_capacity = cap
            why = self._reject_reason_from_facts(facts, ctx)
            if why is None:
                kept.append(self._combo_from_facts(facts))
                continue
            rejected_by_rule[why] += 1
            # F019 降级替换：不整组淘汰。摘掉保暖型配饰后若整套合规，
            # 保留主体搭配——用户衣柜里只有夏装 + 一条围巾时不至于全军覆没。
            if why == "F019":
                trimmed = self._trim_warm_accessories_facts(facts)
                if trimmed is not None and self._reject_reason(trimmed, ctx) is None:
                    rescued.append(trimmed)
        outfits = kept + rescued
        if not outfits:
            # 兜底提示：按拒绝原因给出可执行的诊断，绝不只说「没有满足约束的搭配」
            return self._with_climate_alert(
                {"outfits": [], "reason": self._diagnose_empty(ctx, rejected_by_rule)},
                self._climate_alert(ctx, max_capacity))

        # 3. 排除已展示（用 items 的 id 集合做指纹）
        shown_fingerprints = set(ctx.shown_outfit_ids)
        outfits = [o for o in outfits if o["fingerprint"] not in shown_fingerprints]

        # 3.5 排除被用户否定过的「核心组合」（上装+下装/连衣裙）。
        # 只排除整套指纹不够：换个鞋/配饰又会出同一套上装+下装，
        # 用户说「这些都不喜欢」后必须整组换掉。
        rejected = set(ctx.rejected_cores or [])
        if rejected:
            outfits = [o for o in outfits if outfit_core_signature(o) not in rejected]

        if ENGINE_CORE_BUCKET and len(outfits) < 3:
            # 分桶只展开 top-K 配饰，可能与 shown/rejected_cores 交集后不足 3 套。
            # 此时回退全量枚举重算一次（低频慢路径），保证「看过的搭配」仍能补位；
            # 拒绝统计也同步回到全量口径，空结果诊断不受影响。
            full_kept, full_rescued, full_rejected = [], [], Counter()
            for facts in self._iter_combos(items, ctx):
                if climate_snap and self._capacity_eligible(facts):
                    cap = self._effective_degrees(facts, climate_snap)
                    if cap > max_capacity:
                        max_capacity = cap
                why = self._reject_reason_from_facts(facts, ctx)
                if why is None:
                    full_kept.append(self._combo_from_facts(facts))
                    continue
                full_rejected[why] += 1
                if why == "F019":
                    trimmed = self._trim_warm_accessories_facts(facts)
                    if trimmed is not None and self._reject_reason(trimmed, ctx) is None:
                        full_rescued.append(trimmed)
            candidate = full_kept + full_rescued
            candidate = [o for o in candidate if o["fingerprint"] not in shown_fingerprints]
            if rejected:
                candidate = [o for o in candidate
                             if outfit_core_signature(o) not in rejected]
            if len(candidate) > len(outfits) or not outfits:
                outfits = candidate if candidate else outfits
                rejected_by_rule = full_rejected

        if not outfits:
            return self._with_climate_alert({
                "outfits": [],
                "reason": ("符合今天天气的搭配都看过了（或和你说过不喜欢的组合很像）。"
                           "可以换个场合/偏好再试，或者往衣橱补几件新单品。"),
            }, self._climate_alert(ctx, max_capacity))

        # 4. 打分（方向一分桶后候选已收缩到 ≤80/core，不再需要两阶段截断）
        for o in outfits:
            o["score"], o["score_details"] = self._score(o, ctx)
            o["visual_scores"] = self._visual_scores(o)

        # 5. 按「主分 + 视觉负分扣减」降序；主 score 本身不变。
        outfits.sort(key=self._rank_score, reverse=True)

        # 6. 差异化取 Top3
        # 方向一：每 core 局部 TopK 后再跨核差异化；旧路径保留全局 MMR。
        top3 = (self._core_bucket_select(outfits, top_k=3) if ENGINE_CORE_BUCKET
                else self._diversify(outfits, top_k=3))

        # 7. 生成理由
        for o in top3:
            o["reason"] = self._generate_reason(o, ctx)
            o["outfit_id"] = o["fingerprint"]

        return self._with_climate_alert(
            {"outfits": [self._to_response(o) for o in top3]},
            self._climate_alert(ctx, max_capacity))

    @staticmethod
    def _combo_from_facts(facts: tuple[_ItemFacts, ...]) -> dict:
        """把一组单品快照还原成完整 outfit 字典（结构与旧 _enumerate 一致）。"""
        combo = [f.item for f in facts]
        ids = sorted([it["item_id"] for it in combo])
        return {
            "items": combo,
            "fingerprint": "_".join(ids),
            "categories": {f.cat for f in facts},
            "sub_categories": {f.sub for f in facts},
            "colors": [f.color for f in facts if f.color],
            "_facts": facts,
        }

    def _iter_combos(self, items: list[dict], ctx: RecommendContext | None = None):
        """惰性枚举搭配组合：上装+下装+鞋 / 连衣裙+鞋，可选外套/配饰。

        产物是 _ItemFacts 元组（轻量、可哈希判据已预算好），只在通过硬过滤后
        才由 _combo_from_facts 构造完整字典。枚举顺序与旧 _enumerate 完全一致。
        ctx 可缺省：购前评估/_enumerate 不传（不触发叠穿）；recommend 全量路径
        （bucket=0）传入以与分桶路径保持叠穿语义一致。
        """
        by_cat: dict[str, list[_ItemFacts]] = {}
        for it in items:
            f = _build_item_facts(it)
            # 品类归一：前端展示用「上衣/连衣装/套装」，引擎内部按「上装/连衣裙」枚举
            by_cat.setdefault(f.cat, []).append(f)

        tops = by_cat.get("上装", [])
        bottoms = by_cat.get("下装", [])
        shoes = by_cat.get("鞋", [])
        dresses = by_cat.get("连衣裙", [])
        outerwears = by_cat.get("外套", [])
        accessories = by_cat.get("配饰", [])
        suits = by_cat.get("套装", [])
        inner_middles = [f for f in tops if f.layer in ("inner", "middle")]

        # 叠穿门控所需的温度/需求（仅在传入 ctx 时有意义）
        temp = ctx.weather_temp if ctx is not None else None
        need = self._warmth_need(temp) if temp is not None else None

        def layering(core: tuple[_ItemFacts, ...]):
            """把叠穿层挂到该 core 的最佳变体；门控不满足时直接返回。"""
            if not (ENGINE_LAYERING and temp is not None and need is not None
                    and temp < _LAYER_TEMP_CEIL):
                return
            best = core
            if outerwears:
                best = (max(outerwears, key=lambda o: o.degrees),) + best
            warm_acc = next((a for a in accessories if a.warm_accessory), None)
            if warm_acc:
                best = best + (warm_acc,)
            base_deg = sum(f.degrees for f in best if f.counts_warmth)
            if _LAYER_FEEL_TARGET - (temp + base_deg) < _LAYER_GAP_MIN:
                return
            if not any(f.layer in ("inner", "middle") for f in core):
                return
            for l in self._pick_layer(core, inner_middles, ENGINE_LAYER_K):
                yield (l,) + best

        # 方案 A：上装 + 下装 + 鞋
        for t, b, s in product(tops, bottoms, shoes):
            core = (t, b, s)
            yield core
            for o in outerwears:
                yield (o,) + core
            for a in accessories:
                yield core + (a,)
            for o in outerwears:
                for a in accessories:
                    yield (o,) + core + (a,)
            yield from layering(core)

        # 方案 B：连衣裙 + 鞋（外套与配饰可同时叠加，与方案 A 对齐）
        for d, s in product(dresses, shoes):
            core = (d, s)
            yield core
            for o in outerwears:
                yield (o,) + core
            for a in accessories:
                yield core + (a,)
            for o in outerwears:
                for a in accessories:
                    yield (o,) + core + (a,)
            yield from layering(core)

        # 方案 C：套装 + 鞋（套装自带上下装，不再叠外套；配饰可选）
        for su, s in product(suits, shoes):
            core = (su, s)
            yield core
            for a in accessories:
                yield core + (a,)

    def _coarse_item_fit(self, f: _ItemFacts, degrees_core: float,
                         ctx: RecommendContext, need: float | None,
                         target_season: str | None) -> float:
        """单品相对某 core 的粗排适配分（方向一的核心启发式）。

        只读 `_ItemFacts` 已缓存的派生属性，O(1)；不建 dict、不跑任何打分规则。
        信号按 _score 的贡献量级加权：S008 保暖契合（±9）主导，其次 S015 风格、
        S016 正式度、S004-S006 配色、S009 季节。用于每 core 只挑 top-K 件
        外套/配饰展开，把 306 变体/core 压到 1+K_o+K_a+K_o*K_a。
        """
        score = 0.0
        # S008：加这件后是否更接近所需度数（差值缩小多少）
        if need is not None and f.counts_warmth:
            before = abs(degrees_core - need)
            after = abs(degrees_core + f.degrees - need)
            score += (before - after) * 3.0
        # 温度硬约束：暖配饰在高温被 F018 拒、夏装低温被 F017 拒，直接排除
        if f.warm_accessory:
            t_min = getattr(ctx, "weather_temp_min", None)
            if t_min is None and ctx.weather_temp is not None:
                t_min = ctx.weather_temp
            if t_min is not None and t_min >= 20.0:
                return -1e9
        # S004-S006 配色（core 色已在 facts 里；这里只看单品自身色）
        if target_season is not None:
            season = str(f.item.get("season") or "四季")
            if season == "四季" or season == target_season or (
                    target_season == "春秋" and season in ("春", "秋")):
                score += 0.5
        # S015 风格：正式 negotiate 度对齐场合目标
        target_formality = _FORMALITY_TARGET.get(ctx.occasion or "")
        if target_formality is not None and f.cat in _FORMAL_ANCHOR_CATS:
            score -= abs(f.formality - target_formality) * 0.8
        # 微调：正式单品 + 强休闲同框会被 F016 拒，给负分降低入选概率
        return score

    def _pick_layer(self, core: tuple[_ItemFacts, ...],
                    pool: list[_ItemFacts], k: int) -> list[_ItemFacts]:
        """挑最多 k 件叠穿层：sub 不冲突、按补温降序、不撞 F023 层预算。

        只读 _ItemFacts 缓存属性，O(|pool|)；不建 dict、不跑打分。
        三条约束：
          1. inner 可同层叠加（打底衫+衬衫），但同层时用 item_id 序做规范，
             避免同一套从两个 core 各生成一次（镜像重复浪费候选名额）；
          2. middle 不能再挂 middle（F023 封杀两件毛衣），只有 core 是更外层
             （如被标成上装的大衣）时才往下挂 middle；
          3. 层预算 middle≤1 / inner≤2，与 F023 同口径。
        """
        if not pool:
            return []
        core_top = next((f for f in core if f.cat == "上装" and f.layer), None)
        if core_top is None:
            return []
        core_rank = _LAYER_RANK.get(core_top.layer, 0)
        core_layers = [f.layer for f in core if f.layer]
        inner_left = 2 - core_layers.count("inner")
        middle_left = 1 - core_layers.count("middle")
        core_subs = {f.min_cat for f in core if f.min_cat}
        keyed = []
        for f in pool:
            if not f.counts_warmth or f.layer not in _LAYER_RANK:
                continue
            if f.min_cat in core_subs:
                continue
            if f.layer == "inner":
                if inner_left <= 0:
                    continue
                if (f.layer == core_top.layer
                        and str(f.item_id) <= str(core_top.item_id)):
                    continue
            elif f.layer == "middle":
                if middle_left <= 0 or core_rank <= _LAYER_RANK["middle"]:
                    continue
            else:
                continue
            keyed.append((-f.degrees, str(f.item_id), f))
        keyed.sort()
        picked = []
        for _, _, f in keyed[:k]:
            picked.append(f)
            if f.layer == "inner":
                inner_left -= 1
            else:
                middle_left -= 1
        return picked

    def _iter_bounded_combos(self, items: list[dict], ctx: RecommendContext):
        """方向一：按核心分桶，每桶只用粗排挑 top-K 件外套/配饰展开。

        组合数从 `(T*B+D+U)*S*(1+O+A+O*A)` 降到
        `(T*B+D+U)*S*(1+K_o+K_a+K_o*K_a)`：95 件 / 4411 core 时
        306 变体/core → 25 变体/core，1.34M → 约 11 万组合。

        每个 core 的 base 三件套始终保留（保证「素搭配」不被粗排误删）；
        外套/配饰在 core 内独立排序，top-K 之外的不再展开。硬过滤、打分、
        理由生成全部沿用既有函数——只砍候选集合，不改任何判定语义。
        """
        by_cat: dict[str, list[_ItemFacts]] = {}
        for it in items:
            f = _build_item_facts(it)
            by_cat.setdefault(f.cat, []).append(f)

        tops = by_cat.get("上装", [])
        bottoms = by_cat.get("下装", [])
        shoes = by_cat.get("鞋", [])
        dresses = by_cat.get("连衣裙", [])
        outerwears = by_cat.get("外套", [])
        accessories = by_cat.get("配饰", [])
        suits = by_cat.get("套装", [])
        # 叠穿候选池：只从「上装」里取 inner/middle 层，外套由 outer 槽位独占
        inner_middles = [f for f in tops if f.layer in ("inner", "middle")]

        # 与 _score S009 同口径的季节目标，只算一次
        temp = ctx.weather_temp
        if temp is None:
            target_season = None
        elif temp < 10:
            target_season = "冬"
        elif temp >= 28:
            target_season = "夏"
        else:
            target_season = "春秋"
        need = self._warmth_need(temp) if temp is not None else None

        def pick(core: tuple[_ItemFacts, ...], pool: list[_ItemFacts], k: int):
            if not pool:
                return []
            degrees_core = sum(f.degrees for f in core if f.counts_warmth)
            keyed = [
                (self._coarse_item_fit(f, degrees_core, ctx, need, target_season),
                 str(f.item_id), f)
                for f in pool
            ]
            # 降序取 top-k；item_id 兜底保证并列时输出稳定
            keyed.sort(key=lambda row: (-row[0], row[1]))
            return [row[2] for row in keyed[:k]]

        def emit(core: tuple[_ItemFacts, ...]):
            outer = pick(core, outerwears, ENGINE_CORE_OUTER_K)
            acc = pick(core, accessories, ENGINE_CORE_ACC_K)
            yield core
            for o in outer:
                yield (o,) + core
            for a in acc:
                yield core + (a,)
            for o in outer:
                for a in acc:
                    yield (o,) + core + (a,)

            # ---- 分层叠穿：三重门控，只挂到最佳变体，不重开笛卡尔积 ----
            if not (ENGINE_LAYERING and temp is not None and need is not None
                    and temp < _LAYER_TEMP_CEIL):
                return
            best = core
            if outer:
                best = (max(outer, key=lambda o: o.degrees),) + best
            warm_acc = next((a for a in acc if a.warm_accessory), None)
            if warm_acc:
                best = best + (warm_acc,)
            base_deg = sum(f.degrees for f in best if f.counts_warmth)
            if _LAYER_FEEL_TARGET - (temp + base_deg) < _LAYER_GAP_MIN:
                return                      # 体感缺口 <2℃，不值得叠
            if not any(f.layer in ("inner", "middle") for f in core):
                return                      # core 不是内搭/中层，无可叠
            for l in self._pick_layer(core, inner_middles, ENGINE_LAYER_K):
                yield (l,) + best           # 每 core 仅 +K 个变体

        for t, b, s in product(tops, bottoms, shoes):
            yield from emit((t, b, s))
        for d, s in product(dresses, shoes):
            yield from emit((d, s))
        for su, s in product(suits, shoes):
            yield from emit((su, s))

    def _enumerate(self, items: list[dict]) -> list[dict]:
        """枚举全部搭配组合（保留旧接口：购前评估与测试直接调用）。

        用惰性生成器重写以避免中间列表，返回结构与加速前逐字段一致；
        _facts 仅供内部快速过滤使用，不影响外部消费的字段。
        """
        facts = list(self._iter_combos(items))
        return [self._combo_from_facts(f) for f in facts]

    def _hard_filter(self, outfit: dict, ctx: RecommendContext) -> bool:
        """兼容旧调用方（购前评估 / 测试）的 bool 接口。"""
        return self._reject_reason(outfit, ctx) is None

    def _reject_reason_original(self, outfit: dict, ctx: RecommendContext) -> str | None:
        """原始逐项硬过滤（权威基线）：直接对 item dict 逐条判定。

        保留原因码是为了空结果时能给出具体诊断（「缺内搭」/「全是夏装」），
        而不是一句「没有满足条件的搭配，建议放宽条件」。
        外部调用方（_trial_outfit / 购前评估 / 测试）与等价性基线均走本函数；
        recommend 主链路走 _reject_reason_from_facts，两者必须产出同一原因码。
        """
        items = outfit["items"]
        weather_known = ctx.weather_temp is not None
        temp = ctx.weather_temp if weather_known else 22.0
        # 最低温优先用独立字段；老会话没有该字段时回落到代表温度（保守，不猜高温）
        t_min = getattr(ctx, "weather_temp_min", None)
        if t_min is None and weather_known:
            t_min = temp
        t_max = getattr(ctx, "weather_temp_max", None)
        occasion = ctx.occasion or ""
        constraints = ctx.constraints or {}

        # ---------- 与天气无关的硬规则 ----------
        # F003 正式场合禁休闲
        if occasion in ("面试", "正式"):
            forbid = {"运动裤", "拖鞋", "背心", "短裤", "卫衣"}
            if outfit["sub_categories"] & forbid:
                return "F003"

        # F004 运动场合：只留真正能动的单品。
        # 旧黑名单只有皮鞋/西装外套/衬衫，实测「牛仔夹克+凉鞋」「针织开衫」
        # 「百褶裙+乐福鞋」都能混进来。按语义补三类：非运动鞋履、正装/外套、
        # 不适合活动的下装与配饰。运动鞋/帆布鞋/板鞋可动，保留。
        if occasion == "运动":
            forbid = {"皮鞋", "西装外套", "衬衫", "乐福鞋", "靴子", "凉鞋", "拖鞋",
                      "百褶裙", "半身裙", "西裤", "牛仔夹克", "皮衣", "针织开衫",
                      "针织衫", "毛衣", "大衣", "风衣", "腰带", "西装套装"}
            if outfit["sub_categories"] & forbid:
                return "F004"
            # 名字兜底：子品类标错时（如「运动休闲鞋」被标成别的）按名字再拦一次
            activity_bad = ("牛仔", "针织", "开衫", "毛衣", "大衣", "风衣", "百褶",
                            "西装", "乐福", "皮鞋", "靴", "凉鞋", "拖鞋", "腰带")
            if any(any(k in str(it.get("name") or "") for k in activity_bad) for it in items):
                return "F004"
            # 至少有一件明确运动单品（运动裤/运动鞋/背心/T恤/卫衣），否则是日常装冒充运动
            sport_subs = {"运动裤", "运动鞋", "背心", "T恤", "卫衣", "短裤", "打底裤", "帆布鞋"}
            if not (outfit["sub_categories"] & sport_subs):
                return "F004"

        # F015 正式场合正式度下限：2026-11-30 从 ≤1 收紧到 ≤2。
        # 旧阈值放行「白T(2)+牛仔夹克(2)+帆布鞋(2)」进面试；实测这类
        # 全低正式度组合不该出现在面试/正式场合。
        if occasion in ("面试", "正式") and any(_formal_int(it.get("formality_level")) <= 2 for it in items):
            return "F015"
        # F015b 正式场合禁帽子（毛线帽/棒球帽/遮阳帽都属于休闲配饰）
        if occasion in ("面试", "正式"):
            hat_subs = {"帽子", "毛线帽", "针织帽", "棒球帽", "遮阳帽"}
            if outfit["sub_categories"] & hat_subs:
                return "F015"
            if any(any(k in str(it.get("name") or "") for k in ("帽",)) for it in items):
                return "F015"

        # F005 三色原则（配饰不算）
        main_colors = [it.get("color", "") for it in items if it.get("category") != "配饰" and it.get("color")]
        if len(set(main_colors)) > 3:
            return "F005"

        # F020 外套必须有内搭（2026-11-30 Vivian 拍板）。
        # 放在 F006 之前：外套+下装+鞋这种「没内搭」的情况要给出具体诊断，
        # 而不是被笼统归为「品类不完整」。语义识别，连体衣/套装自带内搭不误杀。
        if _has_outer_layer(items) and not _has_inner_layer(items):
            return "F020"

        # F006 品类完整性
        cats = outfit["categories"]
        has_top_bottom = {"上装", "下装", "鞋"}.issubset(cats)
        has_dress = {"连衣裙", "鞋"}.issubset(cats)
        has_suit = {"套装", "鞋"}.issubset(cats)
        if not (has_top_bottom or has_dress or has_suit):
            return "F006"

        # F007 同单品不重复
        ids = [it["item_id"] for it in items]
        if len(ids) != len(set(ids)):
            return "F007"

        # F022 同一最小品类最多一件（2026-12-01 Vivian 拍板）。
        # F007 只挡同一个 item_id，挡不住「链条单肩包 + 托特包」两只不同的包。
        # 用归一后的 sub_category 判，避免「阔腿裤/长裤」这类别名绕过。
        min_cats = minimal_category_keys(items)
        if len(min_cats) != len(set(min_cats)):
            return "F022"

        # F023 同层唯一（叠穿防呆）：outer/middle 最多 1 件、inner 最多 2 件。
        # F022 只挡同 sub，挡不住「羽绒服+大衣」「厚毛衣+针织衫」这类跨 sub 同层叠加。
        if ENGINE_LAYERING:
            # 「防晒服」等不在 _OUTER_KEYWORDS 里，但 category=外套 仍属外层；
            # 不补这条口子，augment 仍能拼出「羽绒服+防晒服」两件外套。
            layers = [_layer_of(it) or (
                "outer" if normalize_category(it.get("category")) == "外套" else None
            ) for it in items]
            if (layers.count("outer") > 1 or layers.count("middle") > 1
                    or layers.count("inner") > 2):
                return "F023"

        # F008 用户排除色
        exclude_colors = set(constraints.get("exclude_colors", []))
        if exclude_colors and set(outfit["colors"]) & exclude_colors:
            return "F008"

        # F014 面料冲突：精致轻薄内搭 + 户外硬壳外套，材质语言互斥。
        inner = [it for it in items if normalize_category(it.get("category")) in ("上装", "连衣裙")]
        outer = [it for it in items if normalize_category(it.get("category")) == "外套"]
        if any(_is_delicate(it) for it in inner) and any(_is_outdoor_shell(it) for it in outer):
            return "F014"

        # F016 场合语境冲突：正式单品 + 强休闲单品整组淘汰。
        has_formal_anchor = any(
            _formal_int(it.get("formality_level")) >= 4
            and normalize_category(it.get("category")) in _FORMAL_ANCHOR_CATS
            for it in items
        )
        has_strong_casual = any(
            (it.get("sub_category") or "") in _STRONG_CASUAL_SUBS for it in items
        )
        if has_formal_anchor and has_strong_casual:
            return "F016"

        # ---------- 天气相关硬规则 ----------
        # 天气未知时不跑保暖类规则；但季节冲突（F019）与温度无关，仍要判。
        if not weather_known:
            return "F019" if _summer_warm_clash(items) else None

        # F017 最低温禁夏装（替代旧 F001 的「代表温度 ≤5℃」口径）。
        # 最低温 ≤15℃ 禁吊带/背心/短裤/凉鞋/短裙；≤10℃ 再禁短袖/薄裙。
        if t_min is not None:
            if t_min <= _LOW_TEMP_SUMMER_LINE and any(_summer_heavy(it) for it in items):
                return "F017"
            if t_min <= _LOW_TEMP_SHORT_SLEEVE_LINE and any(_summer_light(it) for it in items):
                return "F017"

        # F018 保暖型配饰受温度约束：最低温 ≥20℃ 时围巾/手套/针织帽不合时宜。
        # 用最低温而非代表温度：最低 12℃ / 最高 23℃ 的早晚，围巾仍然合理。
        if t_min is not None and t_min >= 20.0 and any(_is_warm_accessory(it) for it in items):
            return "F018"

        # F001 极寒兜底（保留旧子品类黑名单，用最低温判定）
        if t_min is not None and t_min <= 5:
            forbid = {"短裤", "短袖", "吊带", "背心", "凉鞋"}
            if outfit["sub_categories"] & forbid:
                return "F001"

        # F002 高温禁厚装：优先用最高温，避免白天升温仍推大衣
        hi = t_max if t_max is not None else temp
        if hi >= 28:
            forbid = {"羽绒服", "棉服", "大衣", "厚毛衣"}
            if outfit["sub_categories"] & forbid:
                return "F002"

        wear = [it for it in items if _counts_for_warmth(it)]
        # 地域气候修正（灰度）：need_fit 用体感折算温度；折扣只落在非防风外层。
        # 开关关闭时 snap=None，下面两行与旧实现逐字节等价。
        snap = self._climate_of(ctx)
        degrees = self._effective_degrees(wear, snap)
        need, _, _ = self._effective_need(temp, snap)

        # F009 保暖总额上限：常温 +2.5℃；低温叠穿区放宽到 +4.0℃。
        # 放宽仅限 t<11℃ 且 ENGINE_LAYERING=1：低温 need 已收敛（3℃ 需 16.6），
        # +2.5 的 cap 19.1 正好卡住叠穿补温（打底+毛衣+羽绒+围巾 deg=20 被拒）。
        # F023 同层唯一先行兜底，不会变成「两件厚外套」无脑穿多。
        cap_extra = 4.0 if (ENGINE_LAYERING and temp < _LAYER_TEMP_CEIL) else 2.5
        if degrees > need + cap_extra:
            return "F009"

        # F021 温和天气禁厚重外套：代表温度 >15℃ 时，大衣/棉服/羽绒服/冲锋衣
        # 属于明显穿多（这些是冬季 5-12℃ 的主力），即便 26℃ 折算未超标也淘汰。
        # 只看外套品类，风衣/夹克/针织开衫等过渡款保留。
        if temp > 15.0:
            heavy_outer = {"大衣", "棉服", "羽绒服", "冲锋衣", "厚毛衣"}
            if outfit["sub_categories"] & heavy_outer:
                return "F021"
        # F010 保暖总额下限：低于需求 5℃ 属于明显穿少
        if degrees < need - 5.0:
            return "F010"

        # F011 高温清凉夏装：>26℃ 时上身只能用薄款（折算 ≤2℃）
        if temp > COMFORT_TEMP and any(_item_degrees(it) > 2.0 for it in wear):
            return "F011"

        # F012 单品级极端错配：单件折算度数超过总需求 +2
        if any(_item_degrees(it) > need + 2.0 for it in wear):
            return "F012"

        # F013 雨天禁凉鞋/拖鞋：湿滑且不合场合
        if self._is_rainy(ctx):
            wet_forbid = {"凉鞋", "拖鞋"}
            if outfit["sub_categories"] & wet_forbid:
                return "F013"

        # F019 放在温度规则之后：最低温 12℃ 的「吊带+围巾」优先报 F017（温度错配），
        # 不能先报 F019 而被降级替换救回一件本就不该出现的吊带。
        # 只记原因；是否降级由 recommend 决定（摘掉保暖配饰后整套重验）。
        if _summer_warm_clash(items):
            return "F019"

        return None

    # ------------------------------------------ 精确等价加速入口（2026-12-02）
    def _reject_reason(self, outfit: dict, ctx: RecommendContext) -> str | None:
        """统一硬过滤入口：有 _facts 快照走 O(1) 判定，否则走原始逐项判定。

        _facts 只在 recommend 主链路的组合上挂载；外部调用（_trial_outfit /
        购前评估 / 规则测试）没有快照，自动落到 _reject_reason_original，
        行为与加速前完全一致。两条路径的原因码由等价性测试锁定一致。
        """
        facts = outfit.get("_facts")
        if facts is not None:
            return self._reject_reason_from_facts(facts, ctx)
        return self._reject_reason_original(outfit, ctx)

    def _reject_reason_from_facts(self, facts: tuple[_ItemFacts, ...],
                                  ctx: RecommendContext) -> str | None:
        """基于单品快照的硬过滤。逐条镜像 _reject_reason_original 的顺序与原因码。

        单品级判据（品类/暖度/面料/季节/正式度等）已在 _build_item_facts 里
        算好，这里只做集合求交与 sum，不再对每个组合重复归一化。
        """
        weather_known = ctx.weather_temp is not None
        temp = ctx.weather_temp if weather_known else 22.0
        t_min = getattr(ctx, "weather_temp_min", None)
        if t_min is None and weather_known:
            t_min = temp
        t_max = getattr(ctx, "weather_temp_max", None)
        occasion = ctx.occasion or ""
        constraints = ctx.constraints or {}

        subs = {f.sub for f in facts}
        cats = {f.cat for f in facts}
        colors = [f.color for f in facts if f.color]

        # F003（镜像原文）
        if occasion in ("面试", "正式") and subs & _F003_FORBID_SUBS:
            return "F003"

        # F004
        if occasion == "运动":
            if subs & _F004_FORBID_SUBS:
                return "F004"
            if any(f.activity_bad for f in facts):
                return "F004"
            if not (subs & _F004_SPORT_SUBS):
                return "F004"

        # F015 / F015b
        if occasion in ("面试", "正式"):
            if any(f.formality <= 2 for f in facts):
                return "F015"
            if subs & _F015B_HAT_SUBS or any(f.hat_name for f in facts):
                return "F015"

        # F005 三色原则：按原始 category 判「配饰」（与原文一致）
        main_colors = [f.color for f in facts if f.category != "配饰" and f.color]
        if len(set(main_colors)) > 3:
            return "F005"

        # F020 外套必须有内搭
        if any(f.is_outer for f in facts) and not any(f.is_inner for f in facts):
            return "F020"

        # F006 品类完整性
        if not ({"上装", "下装", "鞋"}.issubset(cats)
                or {"连衣裙", "鞋"}.issubset(cats)
                or {"套装", "鞋"}.issubset(cats)):
            return "F006"

        # F007 同单品不重复
        ids = [f.item_id for f in facts]
        if len(ids) != len(set(ids)):
            return "F007"

        # F022 同一最小品类最多一件（空键不参与，与 minimal_category_keys 一致）
        min_cats = [f.min_cat for f in facts if f.min_cat]
        if len(min_cats) != len(set(min_cats)):
            return "F022"

        # F023 同层唯一（镜像原文）：outer/middle ≤1、inner ≤2
        if ENGINE_LAYERING:
            # 镜像原文：category=外套 一律算 outer，堵住「羽绒服+防晒服」。
            layers = [f.layer or ("outer" if f.cat == "外套" else None) for f in facts]
            if (layers.count("outer") > 1 or layers.count("middle") > 1
                    or layers.count("inner") > 2):
                return "F023"

        # F008 用户排除色
        exclude_colors = set(constraints.get("exclude_colors", []))
        if exclude_colors and set(colors) & exclude_colors:
            return "F008"

        # F014 精致内搭 + 户外硬壳
        if (any(f.delicate for f in facts if f.cat in ("上装", "连衣裙"))
                and any(f.outdoor_shell for f in facts if f.cat == "外套")):
            return "F014"

        # F016 正式单品 + 强休闲单品
        if any(f.formal_anchor for f in facts) and any(f.strong_casual for f in facts):
            return "F016"

        # 天气未知：只判季节冲突
        if not weather_known:
            summer_clash = (any(f.summer_heavy or f.summer_light for f in facts)
                            and any(f.warm_accessory for f in facts))
            return "F019" if summer_clash else None

        # F017 最低温禁夏装
        if t_min is not None:
            if t_min <= _LOW_TEMP_SUMMER_LINE and any(f.summer_heavy for f in facts):
                return "F017"
            if t_min <= _LOW_TEMP_SHORT_SLEEVE_LINE and any(f.summer_light for f in facts):
                return "F017"

        # F018 保暖型配饰受温度约束
        if t_min is not None and t_min >= 20.0 and any(f.warm_accessory for f in facts):
            return "F018"

        # F001 极寒兜底
        if t_min is not None and t_min <= 5 and subs & _F001_FORBID_SUBS:
            return "F001"

        # F002 高温禁厚装
        hi = t_max if t_max is not None else temp
        if hi >= 28 and subs & _F002_FORBID_SUBS:
            return "F002"

        wear = [f for f in facts if f.counts_warmth]
        # 镜像原文：灰度关闭时 snap=None，degrees/need 与 _reject_reason_original 一致。
        snap = self._climate_of(ctx)
        degrees = self._effective_degrees(wear, snap)
        need, _, _ = self._effective_need(temp, snap)

        # F009 保暖总额上限（镜像原文：低温叠穿区 +4.0，常温 +2.5）
        cap_extra = 4.0 if (ENGINE_LAYERING and temp < _LAYER_TEMP_CEIL) else 2.5
        if degrees > need + cap_extra:
            return "F009"
        # F021 温和天气禁厚重外套
        if temp > 15.0 and subs & _F021_HEAVY_SUBS:
            return "F021"
        # F010 保暖总额下限
        if degrees < need - 5.0:
            return "F010"
        # F011 高温清凉夏装
        if temp > COMFORT_TEMP and any(f.degrees > 2.0 for f in wear):
            return "F011"
        # F012 单品级极端错配
        if any(f.degrees > need + 2.0 for f in wear):
            return "F012"
        # F013 雨天禁凉鞋/拖鞋
        if self._is_rainy(ctx) and subs & _F013_WET_SUBS:
            return "F013"
        # F019 季节错配（F019 降级由 recommend 决定）
        if (any(f.summer_heavy or f.summer_light for f in facts)
                and any(f.warm_accessory for f in facts)):
            return "F019"

        return None

    @staticmethod
    def _trim_warm_accessories(outfit: dict) -> dict | None:
        """F019 降级替换：只摘保暖型配饰，主体搭配原样保留。

        丝巾是装饰型，不会被摘掉；被摘的件名记进 degraded_note，理由里如实说明。
        """
        dropped = [it for it in outfit["items"] if _is_warm_accessory(it)]
        if not dropped:
            return None
        kept = [it for it in outfit["items"] if not _is_warm_accessory(it)]
        ids = sorted(str(it["item_id"]) for it in kept)
        return {
            "items": kept,
            "fingerprint": "trim_" + "_".join(ids),
            "categories": {normalize_category(it["category"]) for it in kept},
            "sub_categories": {it.get("sub_category") for it in kept},
            "colors": [it.get("color", "") for it in kept if it.get("color")],
            "degraded_note": "已去掉不合季节的保暖配饰：" + "、".join(
                str(it.get("name") or it.get("sub_category") or "配饰") for it in dropped
            ),
        }

    @staticmethod
    def _trim_warm_accessories_facts(facts: tuple[_ItemFacts, ...]) -> dict | None:
        """F019 降级的 facts 版：摘掉保暖型配饰，保留完整字段供理由生成。

        与原 _trim_warm_accessories 的差别：保留 _facts（重验时走快速路径）。
        fingerprint 用与原版相同的口径（trim_ + 排序 id）。
        """
        dropped = [f for f in facts if f.warm_accessory]
        if not dropped:
            return None
        kept_facts = tuple(f for f in facts if not f.warm_accessory)
        outfit = RecommendEngine._combo_from_facts(kept_facts)
        outfit["fingerprint"] = "trim_" + outfit["fingerprint"]
        outfit.pop("_facts", None)  # 与旧 _trim_warm_accessories 一致：重验走原始入口
        outfit["degraded_note"] = "已去掉不合季节的保暖配饰：" + "、".join(
            str(f.item.get("name") or f.item.get("sub_category") or "配饰")
            for f in dropped
        )
        return outfit

    @staticmethod
    def _diagnose_empty(ctx: RecommendContext, rejected_by_rule: Counter[str]) -> str:
        """空结果兜底：按被拒最多的规则给具体诊断，不返回空泛提示。"""
        t_min = getattr(ctx, "weather_temp_min", None)
        if t_min is None:
            t_min = getattr(ctx, "weather_temp", None)
        ts = f"{t_min:g}°C" if isinstance(t_min, (int, float)) else "当前温度"
        cnt = lambda rule: rejected_by_rule.get(rule, 0)

        if cnt("F020"):
            return (f"今天最低温 {ts}，你衣柜里的外套暂时没有能配的内搭。"
                    "有外套就要有内搭，建议先添一件薄打底衫或针织衫，我再帮你搭。")
        if cnt("F017"):
            return (f"今天最低温 {ts}，衣柜里没有能扛住这个温度的搭配。"
                    "吊带、背心、短裤、短裙这类夏装早晚太冷，建议补一件长袖上装或薄外套。")
        if cnt("F018"):
            return f"今天最低温 {ts}，围巾、手套这类保暖配饰太热了。换成丝巾/项链这类装饰配饰，或者不戴。"
        if cnt("F010") or cnt("F009") or cnt("F011") or cnt("F012"):
            if isinstance(t_min, (int, float)) and t_min <= 15:
                advice = "建议补一件薄针织衫或外套"
            elif isinstance(t_min, (int, float)) and t_min > 26:
                advice = "建议补一件短袖或薄款上装"
            else:
                advice = "建议补一件厚薄适中的上装"
            return f"按 {ts} 算，衣柜里现有的单品凑不出保暖量合适的组合（太厚或太薄）。{advice}。"
        if cnt("F008"):
            return "你排除的颜色太多，剩下的单品凑不出一套。少排除几种颜色试试。"
        if cnt("F006") or cnt("F005"):
            return "衣柜里还缺下装或鞋，或者主色太杂，暂时凑不成完整一套。先补一件基础款试试。"
        if cnt("F003") or cnt("F004") or cnt("F015") or cnt("F016"):
            occ = ctx.occasion or "这个场合"
            return f"「{occ}」场合下衣柜里暂时凑不出合适的搭配，建议补充一两件符合该场合的单品。"
        if cnt("F013"):
            return "今天可能下雨，衣柜里没有既适合雨天又符合温度的鞋子，建议补一双防水鞋。"
        if cnt("F019"):
            return "夏装和保暖配饰没法同穿，衣柜里暂时没有可直接替换的组合。"
        if cnt("F022"):
            return ("一套里同一个最小品类最多只能放一件（比如两只包不能同时出现）。"
                    "换别的品类试试，或者直接说「换个包」。")
        return "没有满足当前约束的搭配，建议放宽条件（如减少排除色、换场合）。"

    def _score(self, outfit: dict, ctx: RecommendContext) -> tuple[float, list[dict]]:
        """打分：基础分 60 + 各规则加权。"""
        items = outfit["items"]
        score = 60.0
        details = []

        # S001 临时偏好-颜色
        temp_color = ctx.temp_pref.get("color") if ctx.temp_pref else None
        if temp_color:
            brightnesses = [it.get("color_brightness", "") for it in items]
            if temp_color in brightnesses:
                score += 2.0
                details.append({"rule_id": "S001", "name": "临时偏好-颜色", "delta": 2.0})

        # S002 临时偏好-款式
        temp_style = ctx.temp_pref.get("style") if ctx.temp_pref else None
        if temp_style:
            styles = [it.get("style", "") for it in items]
            if temp_style in styles:
                score += 2.0
                details.append({"rule_id": "S002", "name": "临时偏好-款式", "delta": 2.0})

        # S003 长期偏好匹配
        # 2026-11-24 改为「真·逐值匹配」：画像存具体属性值权重（蓝 +3、黑 -2），
        # 直接看这套搭配里有没有用户喜欢/反感的值。旧实现只有 0-10 标量分，
        # 无法知道用户喜欢什么颜色，只能给所有搭配无差别加减，等于半失效。
        # 有 user_profile 时走逐值匹配；缺省回落旧标量口径，兼容老调用方。
        profile = ctx.user_profile or {}
        s003_delta = 0.0
        if profile:
            # 抽这套搭配的属性值；缺失字段不臆造，与画像写入同一归一口径
            from app import utils
            hit_attrs = utils.profile_attrs(outfit["items"])
            hit_attrs = {a for a in hit_attrs if a.split(":", 1)[0] in profile}
            for attr in hit_attrs:
                dim, _, val = attr.partition(":")
                w = (profile.get(dim) or {}).get(val)
                if w:
                    s003_delta += w * 0.4  # 单属性权重 2 → +0.8，命中多个累加
            s003_delta = max(-3.0, min(3.0, s003_delta))  # 画像不能锁死推荐
        else:
            prefs = ctx.long_term_prefs or {}
            for dim, key in (("color", "color"), ("style", "style"), ("comfort", "fit_snug")):
                val = _pref_int(prefs.get(dim))
                if val == 5:
                    continue
                s003_delta += (val - 5) * 0.5
        score += s003_delta
        if s003_delta:
            details.append({
                "rule_id": "S003",
                "name": "长期偏好匹配" if s003_delta > 0 else "长期偏好规避",
                "delta": round(s003_delta, 1),
            })

        # S004-S006 色彩协调
        colors = [c for c in outfit["colors"] if c]
        if len(colors) >= 2:
            same_family = len(set(colors)) < len(colors)
            adjacent = any(b in self.repo.color_neighbors.get(a, []) for a in colors for b in colors if a != b)
            contrast = any(b in self.repo.color_contrasts.get(a, []) for a in colors for b in colors if a != b)
            if same_family:
                score += 1.0
                details.append({"rule_id": "S004", "name": "色彩协调-同色系", "delta": 1.0})
            elif adjacent:
                score += 0.8
                details.append({"rule_id": "S005", "name": "色彩协调-邻近色", "delta": 0.8})
            elif contrast:
                score += 0.5
                details.append({"rule_id": "S006", "name": "色彩协调-对比色", "delta": 0.5})

        # S007 版型比例-上宽下窄
        top = next((it for it in items if normalize_category(it["category"]) == "上装"), None)
        bottom = next((it for it in items if normalize_category(it["category"]) == "下装"), None)
        if top and bottom:
            if top.get("fit_snug") in ("宽松", "Oversize") and bottom.get("fit_silhouette") in ("直筒", "紧身"):
                score += 1.0
                details.append({"rule_id": "S007", "name": "版型比例-上宽下窄", "delta": 1.0})

        # S008 26℃ 穿衣法：保暖总额与「26 - 气温」的契合度。
        # 与旧的「平均暖度」不同，求和模型下多叠一件厚衣会直接推高总额、
        # 拉开差距，从机制上消除「越穿越高分」的偏向。
        if ctx.weather_temp is not None:
            temp = float(ctx.weather_temp)
            need = self._warmth_need(temp)
            # 第五卡点（2026-12-03）：低温收敛后的 need 只是「不至于无衣可穿」的
            # 工程下限（3℃=16.6），拿它当 S008 舒适中心会把真正补温的叠穿组合
            # （deg 18~20）判成「过度保暖」扣分，导致 F009 放开后仍进不了 Top3。
            # 与诚实文案同源：叠穿开启时低温区的舒适中心改为真实体感下限折算度数。
            # 只在 ENGINE_LAYERING=1 且 t<11℃ 生效；灰度关闭时逐字节不变。
            if ENGINE_LAYERING and temp < _LAYER_TEMP_CEIL:
                need = max(need, _LAYER_FEEL_TARGET - temp)
            wear = [it for it in items if _counts_for_warmth(it)]
            degrees = sum(_item_degrees(it) for it in wear)
            gap = degrees - need  # 正=穿多，负=穿少
            abs_gap = abs(gap)

            if abs_gap <= 1.0:
                score += 9.0
                details.append({"rule_id": "S008", "name": "26℃穿衣法-保暖总额精准", "delta": 9.0})
            elif abs_gap <= 2.5:
                score += 5.0
                details.append({"rule_id": "S008", "name": "26℃穿衣法-保暖总额接近", "delta": 5.0})
            elif abs_gap <= 4.0:
                score += 1.0
                details.append({"rule_id": "S008", "name": "26℃穿衣法-保暖总额略偏", "delta": 1.0})
            else:
                score -= 5.0
                details.append({"rule_id": "S008", "name": "26℃穿衣法-保暖总额明显偏差", "delta": -5.0})

            # 穿多比穿少惩罚更重（用户明确反馈：宁可略凉也不要过度保暖）
            if gap > 2.0:
                score -= 4.0
                details.append({"rule_id": "S008", "name": "避免过度保暖", "delta": -4.0})

            # S013 洋葱式叠穿：外层+内层，或中层+内层，至少两层且组合合理
            layers = {_layer_of(it) for it in wear}
            layers.discard(None)
            if len(layers) >= 2:
                score += 2.0
                details.append({"rule_id": "S013", "name": "洋葱式分层叠穿", "delta": 2.0})
            # S014 三明治穿法：内/中/外三层齐全，湿冷天尤其合适
            if {"inner", "middle", "outer"}.issubset(layers):
                score += 1.5
                details.append({"rule_id": "S014", "name": "三明治穿法-三层齐全", "delta": 1.5})
            elif self._is_rainy(ctx) and {"inner", "outer"}.issubset(layers):
                score += 1.0
                details.append({"rule_id": "S014", "name": "雨天内外层防护", "delta": 1.0})

            # S010 雨天鞋履适配：有降雨时优先闭合式鞋
            if self._is_rainy(ctx):
                shoes = [it.get("sub_category", "") for it in items if it.get("category") == "鞋"]
                if shoes and not any(s in ("凉鞋", "拖鞋") for s in shoes):
                    score += 2.0
                    details.append({"rule_id": "S010", "name": "雨天鞋履适配", "delta": 2.0})

        # S009 面料季节适配
        temp = ctx.weather_temp if ctx.weather_temp is not None else None
        if temp is None:
            target_season = None
        elif temp < 10:
            target_season = "冬"
        elif temp >= 28:
            target_season = "夏"
        else:
            target_season = "春秋"
        if target_season is not None:
            for it in items:
                item_season = it.get("season", "四季")
                season_ok = (
                    item_season == "四季"
                    or item_season == target_season
                    or (target_season == "春秋" and item_season in ("春", "秋"))
                )
                if season_ok:
                    score += 0.5
                    details.append({"rule_id": "S009", "name": "面料季节适配", "delta": 0.5})
                    break

        # S015 风格一致性：上装/下装/外套/连衣裙的风格轴不能互斥。
        # clean（基础款/简约/中性）是百搭轴，与任何轴都不冲突。
        styled = [
            (it, _STYLE_AXIS.get(it.get("style", "")))
            for it in items
            if normalize_category(it.get("category")) in ("上装", "下装", "外套", "连衣裙", "套装", "鞋")
        ]
        axes = [(it, ax) for it, ax in styled if ax]
        if len(axes) >= 2:
            conflict = any(
                frozenset((axes[i][1], axes[j][1])) in _STYLE_CONFLICTS
                for i in range(len(axes)) for j in range(i + 1, len(axes))
            )
            if conflict:
                score -= 4.0
                details.append({"rule_id": "S015", "name": "风格互斥降权", "delta": -4.0})
            elif len({ax for _, ax in axes}) == 1:
                score += 3.0
                details.append({"rule_id": "S015", "name": "风格统一", "delta": 3.0})
            else:
                score += 1.5
                details.append({"rule_id": "S015", "name": "风格协调", "delta": 1.5})

        # S016 正式度一致性：整套平均正式度对齐场合目标。
        target_formality = _FORMALITY_TARGET.get(ctx.occasion or "")
        formality_vals = [
            _formal_int(it.get("formality_level")) for it in items
            if normalize_category(it.get("category")) in ("上装", "下装", "外套", "连衣裙", "套装")
        ]
        if target_formality is not None and formality_vals:
            gap = abs(sum(formality_vals) / len(formality_vals) - target_formality)
            if gap <= 0.75:
                score += 2.0
                details.append({"rule_id": "S016", "name": "正式度契合场合", "delta": 2.0})
            elif gap <= 1.5:
                score += 0.5
                details.append({"rule_id": "S016", "name": "正式度接近场合", "delta": 0.5})
            else:
                score -= 3.0
                details.append({"rule_id": "S016", "name": "正式度偏离场合", "delta": -3.0})

        # S011/S012 体型适配
        shape = ctx.body_shape
        if shape and shape in self.repo.body_rules:
            rule = self.repo.body_rules[shape]
            for it in items:
                sc = it.get("sub_category", "")
                if any(r in sc for r in rule.get("recommend", [])):
                    score += 1.0
                    details.append({"rule_id": "S011", "name": "体型适配-优势强化", "delta": 1.0})
                    break
            for it in items:
                sc = it.get("sub_category", "")
                if any(a in sc for a in rule.get("avoid", [])):
                    score -= 1.0
                    details.append({"rule_id": "S012", "name": "体型适配-避坑降权", "delta": -1.0})
                    break

        return round(max(0, min(100, score)), 1), details

    # ------------------------------------------------------ 视觉美感（影子分）
    # 三个子项各自返回 (delta, reason)；delta 仅进 visual_scores 明细，
    # 绝不并入 score。缺失维度返回 (0.0, "")，不臆造、不进比较。
    @staticmethod
    def _visual_v001(outfit: dict) -> tuple[float, str]:
        """V001 配色比例：主色/辅助色/点缀的面积配比（面积用品类角色近似）。

        与 S004-S006（色相关系）、F005（颜色数量）正交：这里评的是「谁占大面积、
        谁做点缀」。数据现实：F005 已把主色数限制在 ≤3，本项只看配比结构。
        """
        items = outfit["items"]
        large = [normalize_color(it.get("color", "")) for it in items
                 if normalize_category(it.get("category")) in _VISUAL_LARGE_CATS
                 and it.get("color")]
        accent = [normalize_color(it.get("color", "")) for it in items
                  if normalize_category(it.get("category")) in _VISUAL_ACCENT_CATS
                  and it.get("color")]
        if not large:
            return 0.0, ""
        main_colors = [c for c in large if c not in _VISUAL_NEUTRALS]
        neutral_count = len(large) - len(main_colors)
        delta = 0.0
        reasons = []
        # 主色：大面积里的非中性色，种类越少越聚焦
        uniq_main = set(main_colors)
        if len(uniq_main) == 1:
            delta += 1.0
            reasons.append(f"大面积以{next(iter(uniq_main))}为主色，配色聚焦")
        elif len(uniq_main) == 2:
            delta += 0.5
            reasons.append("大面积双主色，有层次")
        elif len(uniq_main) >= 3:
            delta -= 0.5
            reasons.append("大面积主色偏多，视觉略杂")
        # 中性色作为辅助底（有主色时才有意义）
        if neutral_count and uniq_main:
            delta += 0.5
            reasons.append("中性色作辅助底，主次分明")
        # 点缀色：小面积出现与主色不同的颜色
        accent_diff = [c for c in accent if c not in uniq_main and c not in _VISUAL_NEUTRALS]
        if accent_diff:
            delta += 0.5
            reasons.append("鞋/配饰有点睛色")
        return round(delta, 1), "；".join(reasons)

    @staticmethod
    def _visual_v002(outfit: dict) -> tuple[float, str]:
        """V002 版型协调：上下松紧组合，跳过 S007 已认领的「上宽下窄」。

        版型字段缺失严重（76 件里 fit_silhouette 仅 7 件有区分度），
        故优先取 fit_silhouette、缺失退 fit_snug，取不到就不评。
        """
        items = outfit["items"]
        top = next((it for it in items if normalize_category(it.get("category")) == "上装"), None)
        bottom = next((it for it in items if normalize_category(it.get("category")) == "下装"), None)
        if not (top and bottom):
            return 0.0, ""

        def looseness(it: dict) -> str | None:
            sil = str(it.get("fit_silhouette") or "").strip()
            snug = str(it.get("fit_snug") or "").strip()
            if sil in ("阔腿", "A字", "宽松"):
                return "loose"
            if sil in ("紧身", "修身"):
                return "tight"
            if snug in ("宽松", "Oversize"):
                return "loose"
            if snug == "修身":
                return "tight"
            return None  # 直筒/常规/合身/缺失：中性，不臆造

        tl, bl = looseness(top), looseness(bottom)
        if not tl or not bl:
            return 0.0, ""
        # S007 已认领「上宽松/oversize + 下直筒/紧身」：这里不重复给分。
        # 下紧身且上宽松的组合归 S007，V002 跳过。
        if tl == "loose" and bl == "tight":
            return 0.0, ""
        if tl == "tight" and bl == "loose":
            return 1.0, "上紧下松，比例利落"
        if tl == "loose" and bl == "loose":
            return -0.8, "上下同宽，轮廓偏拖沓"
        if tl == "tight" and bl == "tight":
            return -0.6, "上下同紧，略显局促"
        return 0.0, ""

    @staticmethod
    def _visual_v003(outfit: dict) -> tuple[float, str]:
        """V003 材质协调：整套面料质感是否统一（fabric_family）。

        只处理 S009（季节）、F014（精致内搭+户外硬壳硬拦）之外的软层：
        核心品类里两种面料都归一成功且不同家族 → 质感不搭，扣分；
        同家族 → +0.5。混纺与任何面料半匹配（沿用判重口径），不臆造。
        """
        items = outfit["items"]
        fabrics = [
            (it, normalize_fabric(it.get("fabric", "")))
            for it in items
            if normalize_category(it.get("category")) in _VISUAL_LARGE_CATS
            and it.get("fabric")
        ]
        named = [(it, f) for it, f in fabrics if f]
        if len(named) < 2:
            return 0.0, ""
        # 取前两件有明确面料的核心单品做质感配对（避免多件时组合爆炸）
        (_, f1), (_, f2) = named[0], named[1]
        if f1 == f2:
            return 0.5, f"整套以{f1}为主，质感统一"
        sim = fabric_similarity(f1, f2)
        if sim is None or sim >= 0.5:
            return 0.0, ""  # 混纺/同家族半匹配：不臆造优劣
        return -0.6, f"{f1}与{f2}质感差异较大"

    def _visual_v004(self, outfit: dict) -> tuple[float, str]:
        """V004 风格一致性：正式轴与运动/甜美等轴同框，明显违和。

        复用 S015 的 _STYLE_AXIS/_STYLE_CONFLICTS；只看有明确 style 的单品，
        缺失不臆造。衣橱里大量 style 为空，命中才罚，保证不误伤。
        """
        axes: dict[str, str] = {}
        for it in outfit["items"]:
            style = str(it.get("style") or "").strip()
            axis = _STYLE_AXIS.get(style)
            if axis and axis != "clean":
                axes.setdefault(axis, str(it.get("name") or ""))
        for a, b in _STYLE_CONFLICTS:
            if a in axes and b in axes:
                return -2.0, f"{axes[a]}与{axes[b]}风格冲突"
        return 0.0, ""

    def _visual_v005(self, outfit: dict) -> tuple[float, str]:
        """V005 鞋履调性：鞋与整体正式度是否匹配。

        实测「衬衫+运动裤+皮鞋」「冲锋衣+拖鞋」「百褶裙+乐福鞋+腰带」——
        鞋履是全身最容易被注意到的单品，调性错位拉低整套观感。
        """
        shoes = [it for it in outfit["items"] if normalize_category(it.get("category")) == "鞋"]
        if not shoes:
            return 0.0, ""
        shoe = shoes[0]
        sub = str(shoe.get("sub_category") or "")
        name = str(shoe.get("name") or "")
        core = [it for it in outfit["items"] if normalize_category(it.get("category"))
                in ("上装", "下装", "连衣裙", "套装", "外套")]
        if not core:
            return 0.0, ""
        avg_fl = sum(_formal_int(it.get("formality_level")) for it in core) / len(core)
        # 运动鞋/帆布鞋 = 休闲轴；皮鞋/乐福鞋 = 正式轴；凉鞋/拖鞋 = 极休闲
        casual_shoe = sub in ("运动鞋", "帆布鞋", "板鞋", "休闲鞋") or any(
            k in name for k in ("运动鞋", "帆布鞋", "板鞋"))
        formal_shoe = sub in ("皮鞋", "乐福鞋", "靴子") or any(
            k in name for k in ("皮鞋", "乐福", "短靴", "长靴"))
        very_casual = sub in ("拖鞋", "凉鞋", "洞洞鞋")
        if formal_shoe and avg_fl <= 2.5:
            return -1.5, f"{name}偏正式，与整体休闲风格不搭"
        if casual_shoe and avg_fl >= 4.0:
            return -1.5, f"{name}太休闲，压不住整体正式感"
        if very_casual and avg_fl >= 3.5:
            return -2.0, f"{name}过于随意，不适合这身搭配"
        # 户外硬壳/功能外套配拖鞋凉鞋：调性极端错位（实测「冲锋衣+拖鞋」）
        if very_casual and any(_is_outdoor_shell(it) for it in core):
            return -2.0, f"{name}与功能性外套不搭"
        return 0.0, ""

    def _visual_scores(self, outfit: dict) -> list[dict]:
        """计算视觉子项分。返回明细列表，delta 恒不进主 score。"""
        rows = []
        for rid, name, fn in (
            ("V001", "配色比例", self._visual_v001),
            ("V002", "版型协调", self._visual_v002),
            ("V003", "材质协调", self._visual_v003),
            ("V004", "风格一致性", self._visual_v004),
            ("V005", "鞋履调性", self._visual_v005),
        ):
            delta, reason = fn(outfit)
            rows.append({
                "rule_id": rid, "name": name, "delta": delta,
                "reason": reason, "shadow": True,
            })
        return rows

    @staticmethod
    def _rank_score(outfit: dict) -> float:
        """只罚不奖的排序键：主分 + min(0, 视觉分合计)。

        - 主 score 字段保持原值，前端展示与理由文案不受影响；
        - 没有 visual_scores 的调用方（如购前评估）自动按主分排序，
          行为与改造前完全一致。
        """
        visual = sum(v["delta"] for v in outfit.get("visual_scores", []))
        return outfit["score"] + min(0.0, visual)

    @staticmethod
    def _outfit_features(outfit: dict) -> dict:
        """把一套搭配压成多样性特征向量。缺失维度留空集，差异度里不进分母。

        - style：用现有 _STYLE_AXIS 把「简约/通勤/运动」映射到风格轴；
          未收录或空值不臆造，留空集。
        - silhouette：优先 fit_silhouette，缺失退 fit_snug（实测 76 件里
          前者仅 7 件有区分度，后者分布更全）。
        - formality：只取核心品类（与 S016 同口径），配饰不计。
        """
        items = outfit["items"]
        axes = {
            _STYLE_AXIS[style]
            for it in items
            if (style := str(it.get("style") or "").strip()) in _STYLE_AXIS
        }
        colors = {normalize_color(c) for c in outfit.get("colors", []) if c}
        silhouettes = {
            str(it.get("fit_silhouette") or it.get("fit_snug") or "").strip()
            for it in items
        }
        silhouettes.discard("")
        formality_vals = [
            _formal_int(it.get("formality_level")) for it in items
            if normalize_category(it.get("category")) in _FORMAL_ANCHOR_CATS
        ]
        return {
            "core": outfit_core_signature(outfit),
            "style": axes,
            "color": colors,
            "silhouette": silhouettes,
            "formality": (
                sum(formality_vals) / len(formality_vals) if formality_vals else 3.0
            ),
            "item_ids": frozenset(it["item_id"] for it in items),
        }

    @staticmethod
    def _outfit_difference(a: dict, b: dict) -> float:
        """两套搭配的加权差异度 0~1。缺失维度不进分母，避免空属性占便宜。

        核心骨架相同的两套差异记 0：只换鞋/外套/配饰不算有意义的差异。
        """
        parts: dict[str, float] = {}
        if a["style"] and b["style"]:
            parts["style"] = 1.0 - jaccard(a["style"], b["style"])
        if a["color"] and b["color"]:
            parts["color"] = 1.0 - jaccard(a["color"], b["color"])
        if a["silhouette"] and b["silhouette"]:
            parts["silhouette"] = 1.0 - jaccard(a["silhouette"], b["silhouette"])
        parts["formality"] = min(1.0, abs(a["formality"] - b["formality"]) / 3.0)
        parts["item"] = 1.0 - jaccard(a["item_ids"], b["item_ids"])

        den = sum(_DIVERSITY_WEIGHTS[k] for k in parts)
        diff = (
            sum(_DIVERSITY_WEIGHTS[k] * v for k, v in parts.items()) / den
            if den else 0.0
        )
        if a["core"] and a["core"] == b["core"]:
            diff = _DIVERSITY_SAME_CORE_DIFF
        return round(diff, 4)

    @staticmethod
    def _mmr_pool(outfits: list[dict], limit: int = _MMR_POOL_LIMIT,
                  per_core: int = _MMR_PER_CORE) -> list[dict]:
        """按分数降序建池，每个核心骨架最多取 per_core 套。

        实测最热骨架能派生 690 套；若直接截前 300，MMR 会全部在同一个
        骨架里打转，差异化形同虚设。
        """
        seen: dict[str, int] = {}
        pool: list[dict] = []
        for o in outfits:  # recommend 已按分数降序
            core = outfit_core_signature(o)
            if seen.get(core, 0) >= per_core:
                continue
            seen[core] = seen.get(core, 0) + 1
            pool.append(o)
            if len(pool) >= limit:
                break
        return pool

    def _core_bucket_select(self, outfits: list[dict], top_k: int = 3) -> list[dict]:
        """方向一：每 core 只留局部 TopK，再跨 core 做轻量差异化。

        outfits 已由 recommend 按 rank_score 降序排好。全局 MMR 的瓶颈在于
        _mmr_pool 的 per_core 名额要从全量 20 万套里逐 core 轮询；这里先在
        core 内截断（每 core ≤ ENGINE_CORE_LOCAL_K），候选总数从 20 万降到
        ≤ ENGINE_CORE_CANDIDATES，再复用同一个 _diversify 做颜色/风格差异。
        """
        if len(outfits) <= top_k:
            return outfits
        by_core: dict[str, list[dict]] = {}
        for o in outfits:
            sig = outfit_core_signature(o)
            bucket = by_core.setdefault(sig, [])
            if len(bucket) < ENGINE_CORE_LOCAL_K:
                bucket.append(o)
        candidates = [o for bucket in by_core.values() for o in bucket]
        candidates.sort(key=self._rank_score, reverse=True)
        candidates = candidates[:ENGINE_CORE_CANDIDATES]
        return self._diversify(candidates, top_k=top_k)

    def _diversify(self, outfits: list[dict], top_k: int = 3) -> list[dict]:
        """MMR 差异化取 TopK：第 1 套锁定最高分，后两套按质量-差异权衡。

        MMR(x) = λ·(rank/max_rank) − (1−λ)·max_sim(x, 已选)
        sim = 1 − 差异度。λ=0.7 偏重质量，不至于为了差异牺牲搭配合理性。
        质量项统一用 rank_score（只罚不奖），与 recommend 的排序同口径；
        没有 visual_scores 的调用方按主分计算，行为不变。
        """
        if len(outfits) <= top_k:
            return outfits

        pool = self._mmr_pool(outfits)
        if len(pool) <= top_k:
            return pool[:top_k]

        feats = [self._outfit_features(o) for o in pool]
        ranks = [self._rank_score(o) for o in pool]
        max_rank = max(ranks) or 1.0
        selected = [0]
        while len(selected) < top_k:
            best_i, best_key = None, None
            for i, o in enumerate(pool):
                if i in selected:
                    continue
                relevance = ranks[i] / max_rank
                similarity = max(
                    1.0 - self._outfit_difference(feats[i], feats[j])
                    for j in selected
                )
                # 并列时排序分高优先；再并列时保持原顺序（稳定输出）
                key = (
                    _MMR_LAMBDA * relevance - (1 - _MMR_LAMBDA) * similarity,
                    ranks[i], -i,
                )
                if best_key is None or key > best_key:
                    best_key, best_i = key, i
            selected.append(best_i)
        return [pool[i] for i in selected]

    def _generate_reason(self, outfit: dict, ctx: RecommendContext) -> dict[str, Any]:
        """生成可解释理由。"""
        items = outfit["items"]
        points = []

        # F019 降级替换：如实地告诉用户去掉了什么，不能默默改掉搭配
        if outfit.get("degraded_note"):
            points.append({"type": "degrade", "text": outfit["degraded_note"] + "，其余单品保留。",
                           "rule_id": "F019"})

        # 天气：只在拿到真实气温时描述，绝不编造一个温度写进推荐理由。
        # temp 取 ctx 原值（未取到天气时为 None），不能用打分处的 22.0 兜底值，
        # 否则会出现「卡片无温度、文案却说 22°C」的矛盾。
        temp = ctx.weather_temp
        wear = [it for it in items if _counts_for_warmth(it)]
        degrees = sum(_item_degrees(it) for it in wear)
        if temp is None:
            points.append({"type": "weather",
                           "text": "本次未获取到实时天气，方案按你的衣橱厚薄搭配，建议以实际体感调整。",
                           "rule_id": "S008"})
        else:
            need = self._warmth_need(temp)
            total = round(float(temp) + degrees, 1)
            diff = degrees - need
            if temp > COMFORT_TEMP:
                head = f"气温 {temp}°C 高于 26°C，按清凉夏装标准挑选轻薄单品。"
            elif temp < LOW_TEMP_LINEAR_BOUNDARY:
                # 低温区：need 为「本衣橱可达上限」的收敛值，达标 ≠ 真的暖和。
                # 必须按实际体感播报，不能再说「贴近 26℃ 舒适线」。
                label = self._feel_label(total)
                if label == "舒适":
                    head = f"气温 {temp}°C，衣物折算约 {degrees:g}°C，体感约 {total:g}°C，接近舒适。"
                else:
                    head = (f"气温 {temp}°C，衣物折算约 {degrees:g}°C，体感约 {total:g}°C，依然{label}；"
                            "这是当前衣橱能达到的较厚搭配，建议补充羽绒服、厚毛衣等保暖单品。")
            elif abs(diff) <= 1.0:
                head = f"气温 {temp}°C，衣物折算约 {degrees:g}°C，相加 {total:g}°C 贴近 26°C 舒适线。"
            elif diff > 0:
                head = f"气温 {temp}°C，衣物折算约 {degrees:g}°C，相加 {total:g}°C 略偏暖。"
            else:
                head = f"气温 {temp}°C，衣物折算约 {degrees:g}°C，相加 {total:g}°C 略偏凉。"
            points.append({"type": "weather", "text": head, "rule_id": "S008"})

            # 洋葱/三明治穿法说明：多套方案里最多点名两种，避免文案堆砌
            layers = {_layer_of(it) for it in wear}
            layers.discard(None)
            if {"inner", "middle", "outer"}.issubset(layers):
                points.append({"type": "layering", "text": "内-中-外三层齐全，按三明治穿法兼顾透气、保暖与防风。", "rule_id": "S014"})
            elif len(layers) >= 2:
                points.append({"type": "layering", "text": "上下分层叠穿，采用洋葱式穿法，可按体感随时增减。", "rule_id": "S013"})
            elif temp > COMFORT_TEMP:
                points.append({"type": "layering", "text": "单层清凉穿搭，透气散热，适合高温天气。", "rule_id": "S011"})

        # 体型
        shape = ctx.body_shape
        if shape and shape in self.repo.body_rules:
            rule = self.repo.body_rules[shape]
            rec_items = [it["name"] for it in items if any(r in it.get("sub_category", "") for r in rule.get("recommend", []))]
            avoid_items = [it["name"] for it in items if any(a in it.get("sub_category", "") for a in rule.get("avoid", []))]
            if rec_items:
                points.append({"type": "body", "text": f"{shape}身材适合{rec_items[0]}，能突出优势。", "rule_id": "S011"})
            if avoid_items:
                points.append({"type": "body", "text": f"注意{avoid_items[0]}对{shape}身材不够友好，已尽量降低优先级。", "rule_id": "S012"})

        # 场合
        occasion = ctx.occasion
        if occasion:
            points.append({"type": "occasion", "text": f"整体风格符合「{occasion}」场景的着装要求。", "rule_id": "F003"})

        # 颜色
        colors = [it.get("color", "") for it in items if it.get("color")]
        if len(set(colors)) <= 3:
            points.append({"type": "color", "text": f"主色控制在 {len(set(colors))} 种，符合三色原则。", "rule_id": "F005"})

        # 风格 / 正式度：只解释通过校验的方案，不把降权方案硬说成风格统一
        details = outfit.get("score_details", [])
        s015 = next((d for d in details if d.get("rule_id") == "S015" and d.get("delta", 0) > 0), None)
        if s015:
            text = ("上装、下装与外套风格统一，视觉语言一致。" if s015["delta"] >= 3
                    else "各单品风格协调，没有明显的混搭冲突。")
            points.append({"type": "style", "text": text, "rule_id": "S015"})
        s016 = next((d for d in details if d.get("rule_id") == "S016" and d.get("delta", 0) > 0), None)
        if s016 and len(points) < 6:
            points.append({"type": "occasion", "text": "单品正式度与场合要求一致。", "rule_id": "S016"})

        # 偏好
        temp_pref = ctx.temp_pref or {}
        if temp_pref.get("color"):
            points.append({"type": "preference", "text": f"照顾到你本次想要的「{temp_pref['color']}」倾向。", "rule_id": "S001"})
        if temp_pref.get("style"):
            points.append({"type": "preference", "text": f"照顾到你本次想要的「{temp_pref['style']}」风格。", "rule_id": "S002"})

        # 把已有的规则明细按用户可理解的决策层次组织起来；前端仍可兼容旧 points。
        positive = [d for d in details if d.get("delta", 0) > 0]
        negative = [d for d in details if d.get("delta", 0) < 0]
        sections = [
            {"type": "constraints", "title": "已满足的约束",
             "items": [p["text"] for p in points if p["type"] in ("weather", "occasion", "color")][:3]},
            {"type": "advantages", "title": "主要加分项",
             "items": [d["name"] for d in positive if d.get("rule_id") not in ("S008",)][:3]},
        ]
        if ctx.profile_source == "feedback":
            sections.append({"type": "personalization", "title": "个性化依据",
                             "items": ["参考了你的历史反馈偏好"]})
        elif ctx.profile_source == "cold_start":
            sections.append({"type": "personalization", "title": "个性化依据",
                             "items": ["基于你填写的风格和衣橱结构作低置信度推测；反馈后会自动校正"]})
        if negative:
            sections.append({"type": "tradeoffs", "title": "需要留意",
                             "items": [d["name"] for d in negative][:2]})

        summary = f"这套搭配得分为 {outfit['score']} 分，"
        if occasion:
            summary += f"适合「{occasion}」"
        else:
            summary += "适合日常"
        if temp is not None:
            # 摘要按真实体感分级，不再无脑承诺「穿着舒适」。
            feel_total = round(float(temp) + degrees, 1)
            summary += f"，{temp}°C 体感约 {feel_total:g}°C，{self._feel_label(feel_total)}。"
        else:
            summary += "（未取到实时天气，按常规厚度搭配）。"

        return {"summary": summary, "points": points,
                "sections": [s for s in sections if s["items"]]}

    @staticmethod
    def _is_rainy(ctx) -> bool:
        """是否在下雨。

        「rain」文案千奇百怪（晴 / 多云 / 小雨 / 中雨…），不能只靠黑名单，
        所以同时看降雨概率：概率 ≥ 50 直接判为有雨；文案明确含雨/雪也算。
        """
        prob = getattr(ctx, "weather_rain_prob", None)
        if prob is not None:
            try:
                if float(prob) >= 50:
                    return True
                if float(prob) < 20:
                    return False
            except (TypeError, ValueError):
                pass
        text = (getattr(ctx, "weather_rain", None) or "").strip()
        if not text:
            return False
        if text in ("无降雨", "未知", "晴", "多云", "阴"):
            return False
        return any(k in text for k in ("雨", "雪", "雷", "阵雨", "storm", "rain", "snow"))

    @staticmethod
    def _warmth_need(temp: float) -> float:
        """26℃ 穿衣法：所需衣物折算度数 = 26 - 气温，下限 1℃。

        气温高于 26℃ 时保留 1℃（一件薄衫），避免需求为 0/负数导致
        所有组合都得 0 分无法区分；清凉夏装由 F011 硬过滤保证。

        低温收敛（2026-11-22 实测修正）：26 - temp 是经验公式的线性外推，
        在 < 11℃ 时会要求 16~21℃ 以上的衣物折算；但本引擎按 26℃穿衣法
        的行业口径只把「上装/外套/连衣裙/围巾」计入折算（下装与鞋不计），
        单套可达上限约 15℃（厚上装 6 + 羽绒服 9）。两者叠加导致 F010
        下限（need - 5）在 5℃ 以下结构性不可达，整套推荐与购前评估全部
        归零 → 冬天买羽绒服反被判「不建议购买」。
        极寒区改按洋葱式叠穿的实际上限收敛，保留温和的温度区分，
        不再让线性外推制造不可能达标的需求。>= 11℃ 完全沿用原公式。
        """
        if temp is None:
            return 4.0
        t = float(temp)
        raw = max(1.0, round(COMFORT_TEMP - t, 1))
        if t >= LOW_TEMP_LINEAR_BOUNDARY:
            return raw
        # 11℃ 时 15.0；每低 1℃ 只再加 0.2℃，5℃ 约 16.2、-5℃ 约 18.2
        return round(LOW_TEMP_NEED_BASE + (LOW_TEMP_LINEAR_BOUNDARY - t) * LOW_TEMP_SLOPE, 1)

    # ------------------------------------------- 地域气候修正（灰度）
    @staticmethod
    def _climate_of(ctx: RecommendContext) -> dict | None:
        """灰度关闭或快照缺失时返回 None：所有气候分支自动退化为旧口径。"""
        if not climate.CLIMATE_MODIFIER:
            return None
        return getattr(ctx, "climate", None) or None

    @staticmethod
    def _effective_need(temp: float | None, snap: dict | None) -> tuple[float, float, float]:
        """返回 (need_fit, need_truth, delta)。

        need_fit 用于 F009/F010/F011/F012 硬过滤，仍沿用低温收敛公式；
        need_truth 是物理上诚实的 26 - t_eff，只用于极端寒冷告警与文案。
        """
        base = RecommendEngine._warmth_need(temp)
        if not snap or temp is None:
            return base, base, 0.0
        delta_raw = (snap.get("delta") or {}).get("total")
        delta = climate._num(delta_raw) or 0.0
        t_eff = round(float(temp) - delta, 1)
        # 过滤需求封顶，避免极寒 + 大风折扣把 F010 下限抬到衣橱永远够不着；
        # 诚实需求 need_truth 不封顶，告警照常触发。
        need_fit = min(RecommendEngine._warmth_need(t_eff), climate.FIT_NEED_CAP)
        return (need_fit,
                max(1.0, round(COMFORT_TEMP - t_eff, 1)), delta)

    @staticmethod
    def _is_outer_item(item: dict) -> bool:
        return (normalize_category(item.get("category")) == "外套"
                or _layer_of(item) == "outer")

    @staticmethod
    def _wind_discount(items, snap: dict | None) -> float:
        """风速 < 20km/h 一律 1.0；大风时只在非防风外层上打温和折扣。"""
        if not snap:
            return 1.0
        wind = climate._num(snap.get("wind_kmh"))
        if wind is None or wind < climate.WINDPROOF_WIND_START:
            return 1.0
        outers = [it for it in items if (it.is_outer if hasattr(it, "is_outer")
                                         else RecommendEngine._is_outer_item(it))]
        if not outers:
            return 1.0
        return min(climate.windproof_factor(it.item if hasattr(it, "item") else it)
                   for it in outers)

    @classmethod
    def _effective_degrees(cls, items, snap: dict | None) -> float:
        """合计保暖折算；折扣只作用于外层，内层与保暖配饰原样计入。"""
        factor = cls._wind_discount(items, snap)
        total = 0.0
        for it in items:
            counts = it.counts_warmth if hasattr(it, "counts_warmth") else _counts_for_warmth(it)
            if not counts:
                continue
            outer = it.is_outer if hasattr(it, "is_outer") else cls._is_outer_item(it)
            deg = it.degrees if hasattr(it, "degrees") else _item_degrees(it)
            total += deg * (factor if outer else 1.0)
        return total

    @staticmethod
    def _capacity_eligible(facts: tuple[_ItemFacts, ...]) -> bool:
        """只统计「本来就有资格成一套」的组合的最大保暖能力，避免虚高告警。"""
        cats = {f.cat for f in facts}
        if not ({"上装", "下装", "鞋"}.issubset(cats)
                or {"连衣裙", "鞋"}.issubset(cats)
                or {"套装", "鞋"}.issubset(cats)):
            return False
        if any(f.is_outer for f in facts) and not any(f.is_inner for f in facts):
            return False
        min_cats = [f.min_cat for f in facts if f.min_cat]
        return len(min_cats) == len(set(min_cats))

    def _climate_alert(self, ctx: RecommendContext, capacity: float) -> dict | None:
        """极端寒冷且衣橱确实挡不住时才给前端硬信号（默认阈值 8℃ 且 <0℃）。"""
        snap = self._climate_of(ctx)
        if not snap:
            return None
        temp = climate._num(getattr(ctx, "weather_temp", None))
        if temp is None or temp >= climate.ALERT_TEMP_CEIL:
            return None
        _, need_truth, delta = self._effective_need(temp, snap)
        gap = round(need_truth - capacity, 1)
        if gap < climate.ALERT_GAP:
            return None
        city = str(snap.get("city") or "当前目的地")
        need_s = f"{need_truth:g}"
        cap_s = f"{capacity:g}"
        return {
            "city": city,
            "temp": temp,
            "apparent_temp": snap.get("apparent_temp"),
            "delta": delta,
            "need_truth": need_truth,
            "max_capacity": round(capacity, 1),
            "gap": gap,
            "message": (f"{city}体感需求约{need_s}℃，你的衣橱最多约{cap_s}℃保暖，"
                        f"现有衣物挡不住严寒，建议到当地补一件特厚防风羽绒服。"),
        }

    @staticmethod
    def _with_climate_alert(result: dict, alert: dict | None) -> dict:
        if alert:
            result["climate_alert"] = alert
        return result

    @staticmethod
    def _feel_label(total: float) -> str:
        """按「气温 + 衣物折算」的体感温度诚实分级，绝不无脑承诺「舒适」。

        低温区（< 11℃）衣物折算上限受衣橱结构限制，`total` 可能只有 13~19℃，
        此时必须直说「偏冷/偏凉」，不能把收敛后的 need 达标说成贴近 26℃ 舒适线。
        温和区（24≤total<30）本就接近 26℃，仍标「舒适」；≥30℃ 标「偏热」，
        避免高温天摘要又说「舒适」。
        """
        if total >= 30.0:
            return "偏热"
        if total >= 24.0:
            return "舒适"
        if total >= 18.0:
            return "偏凉"
        return "偏冷"

    @staticmethod
    def _target_warmth(temp: float) -> float:
        """兼容旧调用：返回旧的平均暖度目标（已不在推荐主链路使用）。"""
        if temp is None:
            return 3.0
        if temp <= 5:
            return 5.0
        if temp <= 12:
            return 4.2
        if temp <= 18:
            return 3.4
        if temp <= 24:
            return 2.8
        if temp <= 29:
            return 2.0
        return 1.4

    @staticmethod
    def _trial_outfit(items: list[dict]) -> dict:
        """把 augment/refine 的临时组合包装成硬过滤可判定的结构。"""
        return {
            "items": items,
            "fingerprint": "_".join(sorted(str(it["item_id"]) for it in items)),
            "categories": {normalize_category(it["category"]) for it in items},
            "sub_categories": {it.get("sub_category") for it in items},
            "colors": [it.get("color", "") for it in items if it.get("color")],
        }

    @staticmethod
    def _hydrate_items(base_items: list[dict], all_items: list[dict]) -> list[dict]:
        """把对话历史里的精简 item（只有 item_id/category/name/image_url）补全为
        引擎输入（warmth_level / season / sub_category 等），避免打分时全用默认值。
        找不到就保留原字典，不丢单品。
        """
        by_id = {it["item_id"]: it for it in all_items}
        return [by_id.get(it.get("item_id"), it) for it in base_items]

    def augment(self, base_items: list[dict], add_category: str,
                all_items: list[dict], ctx: RecommendContext) -> dict[str, Any]:
        """在锁定方案上加一件单品（对话式「加个配饰 / 添件外套」），返回单套。

        与 refine 的区别：refine 是替换，augment 是追加。两者都只动锁定套，
        不重新出三套方案。
        """
        base_items = self._hydrate_items(base_items, all_items)
        base_ids = {it["item_id"] for it in base_items}
        base_min_cats = set(minimal_category_keys(base_items))
        target = normalize_category(add_category)
        same_cat = [
            it for it in all_items
            if normalize_category(it.get("category")) == target
            and it["item_id"] not in base_ids
        ]
        # 2026-12-01：「加个配饰」只排除已在方案里的 item_id，结果方案里已有
        # 链条单肩包，又加了一只托特包。同一最小品类（包包/帽子/围巾…）只能有一件，
        # 所以先把被占用的子品类从候选里摘掉；F022 是最后一道兜底。
        cands = [it for it in same_cat
                 if minimal_category_key(it) not in base_min_cats]
        if not cands and same_cat:
            occupied = next((k for k in base_min_cats
                             if any(minimal_category_key(c) == k for c in same_cat)), "")
            existing = next((it for it in base_items
                             if minimal_category_key(it) == occupied), None)
            label = str((existing or {}).get("name") or occupied or add_category)
            verb = "换个包" if occupied == "包包" else f"换个{occupied}"
            return {"outfit": None,
                    "reason": (f"这套里已经有一件「{label}」（{occupied}），"
                               f"同一最小品类只能有一件；想换掉它请说「{verb}」。")}
        if not cands:
            return {"outfit": None,
                    "reason": f"衣橱里没有可添加的「{add_category}」单品，先往衣橱补一件吧。"}
        # 锁定套本身违规（老会话可能是新规则上线前生成的），加任何单品都救不回来
        if self._reject_reason(self._trial_outfit(base_items), ctx) is not None:
            return {"outfit": None,
                    "reason": "这套本身就不符合今天的温度或场合规则，建议先重新推荐一套。"}

        exclude = set((ctx.constraints or {}).get("exclude_colors", []))
        if exclude:
            cands = [c for c in cands if c.get("color") not in exclude] or cands

        temp = ctx.weather_temp
        deg_before = sum(_item_degrees(it) for it in base_items if _counts_for_warmth(it))
        target_deg = self._warmth_need(temp) if temp is not None else deg_before
        base_colors = [it.get("color", "") for it in base_items if it.get("color")]

        def trial_score(cand: dict) -> float:
            s = 0.0
            # 新增件若计入保暖，纳入 26℃ 契合度；纯配饰不影响保暖
            if _counts_for_warmth(cand):
                new_deg = deg_before + _item_degrees(cand)
                s -= abs(new_deg - target_deg) * 3.0
                if new_deg - target_deg > 2.0:
                    s -= 2.0
            if cand.get("color") and cand["color"] in base_colors:
                s += 2.0
            main = {it.get("color") for it in base_items
                    if it.get("category") != "配饰" and it.get("color")}
            ccat = normalize_category(cand.get("category"))
            if cand.get("color") and ccat != "配饰":
                main.add(cand["color"])
            if len(main) <= 3:
                s += 2.0
            return s

        cands.sort(key=trial_score, reverse=True)
        # 2026-11-30：augment 过去直接取排序第一，完全绕过硬过滤。
        # 现在候选逐套过硬规则，避免「加件外套却没内搭」「加围巾配吊带」。
        best = None
        modify_rejects: Counter[str] = Counter()
        for cand in cands:
            why = self._reject_reason(self._trial_outfit(base_items + [cand]), ctx)
            if why is None:
                best = cand
                break
            modify_rejects[why] += 1
        if best is None:
            hint = self._diagnose_empty(ctx, modify_rejects)
            return {"outfit": None,
                    "reason": f"没找到能加上且符合今天天气的「{add_category}」。{hint}"}
        new_items = sorted(base_items + [best], key=lambda it: _cat_rank(it.get("category")))
        score = round(max(0.0, min(100.0, 70.0 + trial_score(best))), 1)

        points = [{"type": "augment",
                   "text": f"在锁定的这套里加入了「{best.get('name')}」（{add_category}），其余单品保持不变。",
                   "rule_id": "A001"}]
        if temp is not None:
            new_deg = sum(_item_degrees(it) for it in new_items if _counts_for_warmth(it))
            points.append({"type": "weather",
                           "text": f"气温 {temp}°C，加入后衣物折算约 {new_deg:g}°C。",
                           "rule_id": "S008"})

        return {
            "outfit": {
                "items": new_items,
                "score": score,
                "fingerprint": "augment_" + "_".join(sorted(it["item_id"] for it in new_items)),
                "categories": {normalize_category(it["category"]) for it in new_items},
                "sub_categories": {it.get("sub_category") for it in new_items},
                "colors": [it.get("color", "") for it in new_items if it.get("color")],
                "reason": {"summary": f"在锁定方案上加了「{best.get('name')}」，整体更完整。",
                           "points": points},
            },
            "added_name": best.get("name"),
            "points": points,
        }

    def recolor(self, base_items: list[dict], all_items: list[dict],
                ctx: RecommendContext, tone: str = "",
                color_hints: list[str] | None = None) -> dict[str, Any]:
        """「整体颜色有些单调」：在锁定套上换 1-2 件不同颜色的 SKU。

        2026-12-01 Vivian 拍板：这类指令是**换单品**，不是重新推荐三套，
        更不是回一句「请输入推荐」。替换件必须与原件同大类、同最小品类
        （保住版型），只换颜色；候选逐套过硬规则，最多换两件，避免把
        整套风格推翻。tone 取 亮色/暗色/柔和/丰富，color_hints 是点名色。
        """
        base_items = self._hydrate_items(base_items, all_items)
        if self._reject_reason(self._trial_outfit(base_items), ctx) is not None:
            return {"outfit": None,
                    "reason": "这套本身就不符合今天的温度或场合规则，建议先重新推荐一套。"}

        base_ids = {it["item_id"] for it in base_items}
        exclude = set((ctx.constraints or {}).get("exclude_colors", []))
        hints = {normalize_color(c) for c in (color_hints or []) if c}

        def tone_value(items: list[dict]) -> float:
            main = [it for it in items
                    if normalize_category(it.get("category")) != "配饰"] or items
            color_list = [normalize_color(it.get("color")) for it in main if it.get("color")]
            colors = set(color_list)
            bright = sum(1 for it in main if it.get("color_brightness") == "亮色")
            dark = sum(1 for it in main if it.get("color_brightness") == "暗色")
            # 一色独大要罚：一身黑换掉一件才体现「调开色调」
            dominance = max(Counter(color_list).values(), default=0)
            v = float(len(colors)) * 3.0 - dominance * 1.5
            if tone == "亮色":
                v += bright * 3.0
            elif tone == "暗色":
                v += dark * 3.0
            elif tone == "柔和":
                mellow = {"米", "白", "灰", "卡其"}
                v += sum(1.5 for it in main
                         if normalize_color(it.get("color")) in mellow)
            if hints:
                v += sum(2.0 for it in main
                         if normalize_color(it.get("color")) in hints)
            return v

        base_value = tone_value(base_items)
        base_main_colors = {
            normalize_color(it.get("color")) for it in base_items
            if normalize_category(it.get("category")) != "配饰" and it.get("color")
        }
        # 主视觉部位优先换：上装/连衣裙/套装 > 下装 > 外套 > 鞋 > 配饰
        slot_weight = {"上装": 1.0, "连衣裙": 1.0, "套装": 1.0, "下装": 0.8,
                       "外套": 0.7, "鞋": 0.4, "配饰": 0.2}

        slots: list[tuple[int, dict, list[tuple[float, dict, float]]]] = []
        for idx, old in enumerate(base_items):
            cat = normalize_category(old.get("category"))
            sub = minimal_category_key(old)
            old_color = normalize_color(old.get("color"))
            opts: list[tuple[float, dict, float]] = []
            for cand in all_items:
                if cand["item_id"] in base_ids:
                    continue
                if normalize_category(cand.get("category")) != cat:
                    continue
                # 同最小品类才换：不能借「换色」把长裤换成半身裙
                if minimal_category_key(cand) != sub:
                    continue
                ccolor = normalize_color(cand.get("color"))
                if ccolor == old_color or (hints and ccolor not in hints):
                    continue
                if cand.get("color") in exclude:
                    continue
                trial = base_items[:idx] + [cand] + base_items[idx + 1:]
                if self._reject_reason(self._trial_outfit(trial), ctx) is not None:
                    continue
                # 引入衣橱里这套没出现过的色系才算真的调开色调
                novelty = 2.0 if ccolor not in base_main_colors else 0.0
                gain = tone_value(trial) - base_value + novelty
                if gain > 0:
                    opts.append((gain, cand, novelty))
            if opts:
                opts.sort(key=lambda x: (-x[0], str(x[1].get("item_id"))))
                slots.append((idx, old, opts[:4]))

        if not slots:
            return {"outfit": None,
                    "reason": "衣橱里没有同版型、不同颜色且适合今天天气的单品可换。"
                              "先往衣橱补一件别的颜色的上衣或裤子，我再帮你调色调。"}

        def trial_for(picks):
            items = list(base_items)
            for idx, cand in picks:
                items[idx] = cand
            return items

        best_score, best_picks = -1e9, []
        for idx, old, opts in slots:
            for gain, cand, _novelty in opts:
                score = gain + slot_weight.get(normalize_category(old.get("category")), 0.3)
                if score > best_score:
                    best_score, best_picks = score, [(idx, cand)]
        # 第二件要有 marginal 收益才换，避免为了换而换
        for a in range(len(slots)):
            i1, o1, opts1 = slots[a]
            for b in range(a + 1, len(slots)):
                i2, o2, opts2 = slots[b]
                for _, c1, n1 in opts1[:3]:
                    for _, c2, n2 in opts2[:3]:
                        trial = trial_for([(i1, c1), (i2, c2)])
                        if self._reject_reason(self._trial_outfit(trial), ctx) is not None:
                            continue
                        gain = tone_value(trial) - base_value + n1 + n2
                        score = (gain
                                 + slot_weight.get(normalize_category(o1.get("category")), 0.3)
                                 + slot_weight.get(normalize_category(o2.get("category")), 0.3)
                                 - 1.2)
                        if score > best_score:
                            best_score, best_picks = score, [(i1, c1), (i2, c2)]

        new_items = sorted(trial_for(best_picks), key=lambda it: _cat_rank(it.get("category")))
        changes = [{"from": base_items[idx].get("name"), "to": cand.get("name")}
                   for idx, cand in best_picks]
        summary = "、".join(f"「{c['from']}」换成「{c['to']}」" for c in changes)
        points = [{"type": "recolor",
                   "text": f"为了调开整体色调，把{summary}，版型和其余单品保持不变。",
                   "rule_id": "S003"}]
        return {
            "outfit": {
                "items": new_items,
                "score": 75.0,
                "fingerprint": "recolor_" + "_".join(sorted(it["item_id"] for it in new_items)),
                "categories": {normalize_category(it["category"]) for it in new_items},
                "sub_categories": {it.get("sub_category") for it in new_items},
                "colors": [it.get("color", "") for it in new_items if it.get("color")],
                "reason": {"summary": f"把{summary}，整体色调更有层次。", "points": points},
            },
            "changes": changes,
            "points": points,
        }

    def refine(self, base_items: list[dict], target_category: str,
               all_items: list[dict], ctx: RecommendContext,
               sub_category: str | None = None,
               name_hint: str | None = None) -> dict[str, Any]:
        """锁定一套方案，仅替换目标品类单品，返回单套修改版。

        sub_category：用户点名了具体单品（「换成裙子」）时，优先在同一子品类里找替代；
        衣橱里没有该子品类才回退到整个大类，避免换出「名为换裙、实为换裤」。
        name_hint：用户点名了具体名称（「把毛线帽换掉」）时，只替换那一件，
        同套里的其他配饰（如围巾）必须保留，不能整类清空。
        """
        base_items = self._hydrate_items(base_items, all_items)
        base_ids = {it["item_id"] for it in base_items}
        target_cat = normalize_category(target_category)
        # LLM 槽位常把「黑色托特包（配饰）」整串塞进来；括号里是大类标注，不是单品名。
        hint = str(name_hint or "").strip()
        if hint:
            hint = hint.split("（", 1)[0].split("(", 1)[0].strip()
        # 先定位要换掉的原单品：点名具体名称 > 点名子类 > 该品类第一件
        old_item = None
        if hint:
            old_item = next((it for it in base_items
                             if hint in str(it.get("name") or "")), None)
        sub_hit = None
        if sub_category:
            sub_hit = next((it for it in base_items
                            if it.get("sub_category") == sub_category), None)
        if old_item is None:
            old_item = sub_hit
        # 点名了具体单品却两处都没命中：不能静默换成同品类的其他件（例如
        # 「毛线帽怪怪的」把围巾换掉），明确告知这套里没有它。
        if hint and old_item is None:
            return {"outfit": None,
                    "reason": f"这套里没有「{hint}」，我没法直接换它。"
                              f"你可以说「加一件{hint}」或指定其他单品。"}
        if old_item is None:
            old_item = next((it for it in base_items
                             if normalize_category(it.get("category")) == target_cat), None)
        old_id = old_item["item_id"] if old_item else None
        # 候选：同品类、可穿、且不在原方案中
        cands = [
            it for it in all_items
            if normalize_category(it.get("category")) == target_cat and it["item_id"] not in base_ids
        ]
        if not cands:
            return {"outfit": None, "reason": f"衣橱里没有可替换的「{target_category}」，建议先补充衣物。"}
        # 点名子品类时优先同子类（如「换成裙子」只在半身裙里挑）
        if sub_category:
            narrowed = [it for it in cands if it.get("sub_category") == sub_category]
            if narrowed:
                cands = narrowed

        # 26℃ 穿衣法：换装后按「当前气温 + 上身折算度数」贴近 26℃ 打分。
        # 天气未知时退回「保留原方案保暖量」，避免用假温度挑单品。
        temp = ctx.weather_temp
        base_degrees = sum(_item_degrees(it) for it in base_items if _counts_for_warmth(it))
        target = self._warmth_need(temp) if temp is not None else base_degrees
        exclude_colors = set((ctx.constraints or {}).get("exclude_colors", []))
        if exclude_colors:
            cands = [c for c in cands if c.get("color") not in exclude_colors] or cands

        # 点名具体单品时只拿掉那一件；没点名才保持旧的「整类替换」口径。
        if old_id:
            kept = [it for it in base_items if it["item_id"] != old_id]
        else:
            kept = [it for it in base_items if normalize_category(it.get("category")) != target_cat]

        def trial_score(cand):
            trial_items = kept + [cand]
            deg = sum(_item_degrees(it) for it in trial_items if _counts_for_warmth(it))
            diff = deg - target
            s = -abs(diff) * 3.0
            # 穿多额外惩罚（与推荐主链路一致）
            if diff > 2.0:
                s -= 2.0
            # 与保留单品的色彩协调
            base_colors = [it.get("color", "") for it in kept if it.get("color")]
            c = cand.get("color", "")
            if c and c in base_colors:
                s += 2.0
            main_colors = set([it.get("color") for it in trial_items if it.get("category") != "配饰" and it.get("color")])
            if len(main_colors) <= 3:
                s += 2.0
            return s

        cands.sort(key=trial_score, reverse=True)
        # 2026-11-30：refine 过去直接取排序第一，绕过硬过滤。
        # 「把针织衫换成吊带」在 12℃ 也能通过——现在逐套过规则。
        best = None
        modify_rejects: Counter[str] = Counter()
        for cand in cands:
            why = self._reject_reason(self._trial_outfit(kept + [cand]), ctx)
            if why is None:
                best = cand
                break
            modify_rejects[why] += 1
        if best is None:
            hint = self._diagnose_empty(ctx, modify_rejects)
            return {"outfit": None,
                    "reason": f"没找到能替换且符合今天天气的「{target_category}」。{hint}"}
        new_items = kept + [best]

        for it in new_items:
            it["score"] = round(60.0 + trial_score(best), 1)
        new_items.sort(key=lambda it: _cat_rank(it.get("category")))

        new_deg = sum(_item_degrees(it) for it in new_items if _counts_for_warmth(it))
        if temp is not None:
            # 低温区同样按真实体感播报，不能把收敛后的 target 达标说成「贴近 26℃」。
            new_total = round(float(temp) + new_deg, 1)
            if float(temp) < LOW_TEMP_LINEAR_BOUNDARY:
                tail = f"体感约 {new_total:g}°C，{self._feel_label(new_total)}"
            else:
                tail = ('贴近 26℃ 舒适线' if abs(new_deg - target) <= 1 else '保暖量有偏差')
            points = [{"type": "weather",
                       "text": f"气温 {temp}°C，替换后衣物折算 {new_deg:g}°C（目标 {target:g}°C），{tail}。",
                       "rule_id": "S008"}]
        else:
            points = [{"type": "weather",
                       "text": f"替换后衣物折算 {new_deg:g}°C，与原方案保暖量保持一致。",
                       "rule_id": "S008"}]
        if old_item:
            points.append({"type": "refine",
                           "text": f"保留原方案其余 {len(kept)} 件，把「{old_item.get('name')}」换成「{best.get('name')}」。",
                           "rule_id": "R001"})
        elif name_hint:
            points.append({"type": "refine",
                           "text": f"这套里没有「{name_hint}」，按天气补上了「{best.get('name')}」。",
                           "rule_id": "R001"})

        return {
            "outfit": {
                "items": new_items,
                "score": round(60.0 + trial_score(best), 1),
                "fingerprint": "refine_" + "_".join(sorted(it["item_id"] for it in new_items)),
                "categories": {normalize_category(it["category"]) for it in new_items},
                "sub_categories": {it.get("sub_category") for it in new_items},
                "colors": [it.get("color", "") for it in new_items if it.get("color")],
            },
            "kept_count": len(kept),
            "from_name": old_item.get("name") if old_item else "",
            "to_name": best.get("name"),
            "points": points,
        }

    def to_response(self, outfit: dict) -> dict[str, Any]:
        return self._to_response(outfit)

    def _to_response(self, outfit: dict) -> dict[str, Any]:
        items = sorted(outfit["items"], key=lambda it: _cat_rank(it.get("category")))
        return {
            "outfit_id": outfit["fingerprint"],
            "items": [
                {
                    "item_id": it["item_id"],
                    "category": it["category"],
                    "name": it["name"],
                    "image_url": it.get("image_url", ""),
                }
                for it in items
            ],
            "score": outfit["score"],
            "reason": outfit["reason"],
            "is_diff": True,
        }


# 进程级单例
rule_repo = RuleRepository()
