# -*- coding: utf-8 -*-
"""购前评估模块（计划书 13.6 + 知识库 K-ALG-05 / K-PREF-03）。

POST   /purchase/evaluate        新品评估（能否搭配 / 是否重复）
GET    /purchase/history         评估历史
DELETE /purchase/{evaluation_id} 删除一条评估记录

相对旧实现修正的缺陷：
1. 搭配必须包含目标单品。旧实现直接取引擎 Top3，拿到的是「整套衣橱搭配」，
   目标单品可能一套都没出现，却仍被计入 matchable_count。
   实测：衣橱全是夏装时评估重型羽绒服，返回的第 2 套完全不含羽绒服。
2. 硬过滤依赖暖度。旧实现衣柜单品暖度一律是默认 3，羽绒服与薄衬衫等价，
   F002/F014/F015 全部失效，出现「羽绒服 + 凉鞋」仍通过。
   现按子品类推断暖度（garment_profile），并保留用户显式录入值。
3. 气温不再写死 22℃：优先用请求里的 temperature，其次按 city 取实时天气，
   再次按季节默认值，并把实际来源如实返回。
4. 重复度改 Jaccard（K-ALG-05），并点名最相似单品与共同属性。
5. 购买建议按 K-PREF-03 阈值：<0.5 且 组合数≥3 才建议购买。
6. matchable_count 语义改为「含目标单品的合法搭配数」，
   另给 closet_only_count 作为衣橱原有搭配对照。
7.（2026-11-19 测评）季节默认气温补「春秋」键：前端季节下拉与
   clothing_meta.json 枚举都有「春秋」，缺键导致选春秋被静默按
   「四季 20℃」错标来源。
8.（2026-11-19 测评）季节留空时按拟购单品暖度推断季节，不再一律
   假设「四季 20℃」——否则羽绒服不填季节就被误判「20℃ 不合常理」。
9.（2026-11-19 测评）季节冲突补「春秋款 × 夏季」分支，旧实现静默放行。
10.（2026-11-19 测评）重复度按 K-ALG-05「关键属性高度重合」原意，
   对衣橱单品做「拟购单品已知维度」投影后算 Jaccard；并做子品类别名
   归一与暖度分档，修复「同名同色 T 恤只算 0.2 可新增」的失效判定
   （详见 garment_profile.duplicate_analysis）。
11.（2026-11-22 测评）低温误判修复：引擎 26℃穿衣法在 <11℃ 线性外推
   出的保暖需求超过单套可达折算上限，F010 把全部搭配误杀，导致冬天
   买羽绒服反被判「不建议购买」（详见 engine._warmth_need）。评估层
   同步补齐 wardrobe_gap 保暖缺口诊断与对症文案。
12.（2026-11-22 测评）target_item 零校验：warmth_level=9 / 品类与子品类
   矛盾 /气温 50℃ 全部照收。改为温和归一（越界交回推断，不硬 422
   打挂图片识别降级），颜色别名归一，前端补子品类下拉。
13.（2026-11-22 测评）历史无限堆积、城市无效静默降级、套装恒 0 套、
   空衣橱首评体验差：分别改为同签名同条件复用记录、明确提示降级、
   套装/空衣橱文案兜底。
"""
import json
from datetime import datetime
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app import schemas, utils
from app.agent.engine import RecommendContext, outfit_core_signature
from app.agent.garment_profile import (
    SUB_UNKNOWN,
    duplicate_analysis,
    effective_season,
    effective_warmth,
    infer_season,
    infer_sub_category,
    infer_warmth,
    norm_sub_category,
    normalize_category,
    normalize_color,
    normalize_fabric,
    normalize_season,
    season_similarity,
    valid_sub_category,
    warmth_bucket,
)
from app.api import ok
from app.db import ClothingItem, PurchaseEvaluation, User, get_db
from app.wardrobe_goals import (
    goal_config,
    goal_label,
    normalize_wardrobe_goal,
    pressure_from_ratio,
    resolve_goal,
    threshold_text,
)

router = APIRouter()

TARGET_ID = "purchase_target"

# 季节默认气温：仅在用户既没给温度、又拿不到实时天气时使用，并如实标注。
# 2026-11-19 实测修正：季节枚举一等公民包含「春秋」（clothing_meta.json、
# 前端季节下拉都是「四季/春秋/夏/冬」），缺该键时用户选春秋会静默落到
# 「四季 20℃」并被错标来源。
# 2026-11-23 口径统一：normalize_season 已收敛到 meta 规范枚举
# （春/夏/秋/冬/春秋/四季），补齐规范键；保留旧「春/夏/秋/冬季」键
# 兼容历史评估记录回放，不删。
SEASON_DEFAULT_TEMP = {
    "春季": 18.0, "夏季": 28.0, "秋季": 18.0, "冬季": 5.0,
    "春": 18.0, "夏": 28.0, "秋": 18.0, "冬": 5.0,
    "春秋": 18.0, "四季": 20.0,
}

# 引擎硬过滤里的品类禁配清单，用于目标单品自身校验（与 engine._hard_filter 保持一致）
FORMAL_FORBID = {"运动裤", "拖鞋", "背心", "短裤", "卫衣"}
SPORT_FORBID = {"皮鞋", "西装外套", "衬衫"}
COLD_FORBID = {"短裤", "短袖", "吊带", "背心", "凉鞋"}
HOT_FORBID = {"羽绒服", "棉服", "大衣", "厚毛衣"}


def _brightness(color: str | None) -> str:
    """明度归类，供引擎 S001（临时偏好-颜色）使用。

    2026-11-23 口径事故修正：旧实现返回「深色/浅色/中色」，而 S001
    与衣物录入用的枚举是「亮色/暗色」（clothing_meta.color_brightness），
    评估 target 的明度从未匹配上过临时偏好。现对齐规范枚举。
    """
    text = str(color or "")
    if not text:
        return ""
    if any(k in text for k in ("黑", "深", "暗", "藏", "咖", "棕", "灰", "酒红", "墨")):
        return "暗色"
    if any(k in text for k in ("白", "米", "浅", "杏", "奶", "亮")):
        return "亮色"
    return ""


def _target_warmth_for(temp: float | None) -> float:
    """与引擎 RecommendEngine._target_warmth 保持一致的理想暖度。"""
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


def _weather_from_city(city: str) -> tuple[float | None, str | None]:
    """按城市取实时气温；失败返回 (None, None)，不编造数据。"""
    city = (city or "").strip()
    if not city:
        return None, None
    try:
        from app.api import weather as weather_api
    except Exception:
        return None, None

    fetcher = getattr(weather_api, "_fetch_weather", None)
    if not callable(fetcher):
        return None, None
    try:
        data = fetcher(city)
    except Exception:
        return None, None
    if not isinstance(data, dict):
        return None, None

    temp = None
    for key in ("temp", "temperature", "temp_c", "temperature_c", "weather_temp"):
        value = data.get(key)
        if isinstance(value, (int, float)):
            temp = float(value)
            break
    if temp is None:
        for nest in ("current", "weather", "data"):
            sub = data.get(nest)
            if isinstance(sub, dict):
                for key in ("temp", "temperature", "temp_c"):
                    value = sub.get(key)
                    if isinstance(value, (int, float)):
                        temp = float(value)
                        break
            if temp is not None:
                break

    rain = None
    for key in ("rain", "rain_desc", "precip", "precipitation"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            rain = value.strip()
            break
    return temp, rain


def _resolve_temperature(req: schemas.PurchaseEvaluateRequest, target: dict | None = None) -> tuple[float | None, str]:
    """返回 (气温, 来源)。来源用于前端如实标注，不能把估算值说成实时天气。

    季节留空时不假设「四季 20℃」（2026-11-19 实测缺陷：羽绒服不填
    季节/气温/城市时，被按 20℃ 评估并误判「极厚单品在 20℃ 不合常理」，
    结论南辕北辙）。改为按拟购单品的暖度推断季节再取默认值，
    来源仍如实标注 season_default。
    """
    if isinstance(req.temperature, (int, float)):
        return float(req.temperature), "user"
    if (req.city or "").strip():
        temp, _ = _weather_from_city(req.city)
        if temp is not None:
            return temp, f"weather:{req.city.strip()}"
    raw_season = (req.season or "").strip()
    season = normalize_season(raw_season) if raw_season else ""
    if not season and target is not None:
        season = infer_season(int(target.get("warmth_level") or 3))
    if season in SEASON_DEFAULT_TEMP:
        return SEASON_DEFAULT_TEMP[season], f"season_default:{season}"
    return SEASON_DEFAULT_TEMP["四季"], "season_default:四季"


def _build_target(raw: schemas.TargetItem) -> dict:
    """把请求里的拟购单品转成引擎可用的单品字典，并补齐推断属性。"""
    category = normalize_category(raw.category) or "上装"
    name = (raw.name or "").strip() or "待评估单品"
    raw_sub = (raw.sub_category or "").strip()
    # 2026-11-22 实测修正：旧实现直接采信传入的子品类，
    # 「上衣 × 羽绒服」这类品类/子品类矛盾会静默放行，且暖度推断
    # 被错带成 5 档。此处做归属校验，不合法时退回按名称/品类推断，
    # 并在 _attr_source 标注 corrected，不伪装成用户确认值。
    sub_ok = valid_sub_category(raw_sub, category)
    # 2026-12-02 阶段 0：「其他 / 不确定」哨兵原样保留，禁止触发
    # infer_sub_category 兜底推断成伪精确值；_attr_source 标 unknown，
    # 前端不得把它显示为已确认的二级品类。
    is_unknown = raw_sub == SUB_UNKNOWN
    sub_category = (SUB_UNKNOWN if is_unknown
                    else infer_sub_category(name, category, raw_sub if sub_ok else ""))
    sub_source = "unknown" if is_unknown else (
        "corrected" if raw_sub and not sub_ok else (
            "user" if raw_sub else "inferred"
        )
    )

    warmth_source = "user"
    warmth = raw.warmth_level
    if warmth is None or int(warmth) <= 0:
        warmth = infer_warmth(sub_category, category)
        warmth_source = "inferred"
    warmth = int(warmth)

    season_source = "user"
    season = normalize_season(raw.season)
    if not season or season in ("四季", "None"):
        season = infer_season(warmth)
        season_source = "inferred"

    formality = raw.formality_level
    if formality is None or int(formality) <= 0:
        formality = 3

    return {
        "item_id": TARGET_ID,
        "name": name,
        "category": category,
        "sub_category": sub_category,
        "color": normalize_color(raw.color),
        "color_brightness": _brightness(raw.color),
        "season": season,
        "fit_snug": (raw.fit_snug or "").strip(),
        "fit_silhouette": (raw.fit_silhouette or "").strip(),
        # 2026-11-23 口径统一：识别预填的「羊毛/涤纶」等别名统一归一到
        # meta.fabric 枚举（毛/化纤），否则判重面料维度永远失配。
        "fabric": normalize_fabric(raw.fabric),
        "style": (raw.style or "").strip(),
        "occasion": list(raw.occasion or []),
        "warmth_level": warmth,
        "formality_level": int(formality),
        "image_url": "",
        "tags": [],
        # 供前端展示字段来源，避免把推断值伪装成用户确认过的属性
        "_attr_source": {
            "sub_category": sub_source,
            "warmth_level": warmth_source,
            "season": season_source,
        },
    }


def _closet_item(row: ClothingItem) -> dict:
    """衣橱单品转引擎字典，并用推断暖度替换占位默认值。"""
    item = {
        "item_id": row.item_id,
        "name": row.name,
        "category": normalize_category(row.category),
        "sub_category": row.sub_category,
        "color": row.color or "",
        "color_brightness": row.color_brightness or _brightness(row.color),
        "season": row.season or "",
        "fit_snug": row.fit_snug or "",
        "fit_silhouette": row.fit_silhouette or "",
        "fabric": row.fabric or "",
        "style": row.style or "",
        "occasion": list(row.occasion or []),
        "warmth_level": row.warmth_level,
        "formality_level": row.formality_level,
        "image_url": row.image_url or "",
        "tags": list(row.tags or []),
        # 阶段 3：结构化状态/频次；老库迁移前 get 兜底，不影响判重与枚举
        "status": str(getattr(row, "status", None) or "ok"),
        "wear_count": int(getattr(row, "wear_count", None) or 0),
        "last_worn": str(getattr(row, "last_worn", None) or ""),
    }
    item["warmth_level"] = effective_warmth(item)
    if not item["season"] or normalize_season(item["season"]) in ("", "四季", "None"):
        item["season"] = infer_season(item["warmth_level"])
    return item


def _season_conflict(target_season: str, season: str) -> str:
    """季节与拟购单品是否明显冲突；返回冲突说明，无冲突返回空串。"""
    target_season = normalize_season(target_season)
    season = normalize_season(season)
    if not season or season == "四季" or not target_season or target_season == "四季":
        return ""
    if season == "夏季" and target_season == "冬季":
        return "冬季单品不适合夏季穿着"
    # 2026-11-19 实测补充：春秋款在夏季场景明显偏厚，旧实现对此静默放行
    if season == "夏季" and target_season == "春秋":
        return "春秋款在夏季偏厚"
    if season == "冬季" and target_season == "夏季":
        return "夏季单品不适合冬季穿着"
    if season == "冬季" and target_season == "春秋":
        return "春秋款在冬季偏薄"
    return ""


def _target_self_check(target: dict, temp: float | None, occasion: str, season: str) -> dict:
    """目标单品自身的硬校验。

    只校验「这件单品本身是否合理」，不做搭配数量统计。
    任一条件不满足时，即使衣橱里能凑出组合也应明确告知原因，
    而不是用空搭配列表让用户猜。
    """
    violations: list[dict] = []
    warmth = int(target.get("warmth_level") or 3)
    sub = target.get("sub_category") or ""
    category = normalize_category(target.get("category"))

    # 暖度与气温
    if temp is not None:
        ideal = _target_warmth_for(temp)
        if category not in ("鞋", "配饰") and abs(warmth - ideal) >= 2.0:
            violations.append({
                "rule_id": "F014",
                "message": f"{sub} 暖度 {warmth} 与 {temp:g}℃ 不匹配（该气温宜 {ideal:g} 档）",
            })
        if temp <= 5 and sub in COLD_FORBID:
            violations.append({
                "rule_id": "F001",
                "message": f"{temp:g}℃ 不宜穿 {sub}",
            })
        if temp >= 28 and sub in HOT_FORBID:
            violations.append({
                "rule_id": "F002",
                "message": f"{temp:g}℃ 穿 {sub} 过热",
            })
        if temp > 15 and warmth >= 5:
            violations.append({
                "rule_id": "F015",
                "message": f"极厚单品（暖度 {warmth}）在 {temp:g}℃ 不合常理",
            })
        if temp < 20 and warmth <= 1 and category not in ("配饰",):
            violations.append({
                "rule_id": "F016",
                "message": f"极薄单品（暖度 {warmth}）在 {temp:g}℃ 偏冷",
            })

    # 季节
    conflict = _season_conflict(effective_season(target), season)
    if conflict:
        violations.append({"rule_id": "F-SEASON", "message": conflict})

    # 场合
    if occasion in ("面试", "正式") and sub in FORMAL_FORBID:
        violations.append({
            "rule_id": "F003",
            "message": f"正式场合不宜搭配 {sub}",
        })
    if occasion == "运动" and sub in SPORT_FORBID:
        violations.append({
            "rule_id": "F004",
            "message": f"运动场合不宜搭配 {sub}",
        })

    return {"passed": not violations, "violations": violations}


# ---------------------------------------------------------------- 阶段 1：结构 / 功能 / 饱和度
# 2026-12-02（D1 拍板 A）：CORE_CATS 排除鞋/外套/配饰。换包、换鞋属于
# 组合膨胀，不该被算成新的穿搭骨架；新外套虽然显著改变保暖与场景能力，
# 也由 functional_coverage_delta 衡量，不塞进 core 指标。
# 不变式 I1/I2：以下全部由已有的 with_target / closet_only / closet 做
# O(n) 后处理，不调用任何新的引擎枚举，也不修改 engine.py。
CORE_CATS = {"上装", "下装", "连衣裙", "套装"}
STRUCTURE_CATS = set(CORE_CATS)
FUNCTION_CATS = {"外套", "鞋", "配饰"}
_CONCRETE_SEASONS = {"春秋", "春", "夏", "秋", "冬"}
# 阶段 2：全衣橱功能库存的规范场景（来自 clothing_meta.json，读一次缓存）
@lru_cache(maxsize=1)
def _canonical_occasions() -> tuple[str, ...]:
    try:
        from app.config import RULES_DIR
        meta = json.loads((RULES_DIR / "clothing_meta.json").read_text(encoding="utf-8"))
        return tuple(str(x).strip() for x in meta.get("occasion", []) if str(x).strip())
    except Exception:
        return ("日常", "上课", "通勤", "面试", "出游", "旅游", "运动", "约会", "正式", "居家")


_FORMALITY_SLOTS = ("低", "中", "高")
_ADDED_KEYS = ("season_added", "occasion_added", "formality_added",
              "color_added", "warmth_added")

# 二级品类 → 主功能维度（字段规格 §2.2）。connectable_items 只作辅助信号，
# 不参与 has_clear_function_gap：它几乎恒非空，会让所有包都被误判
# 「补上了明确功能缺口」，进而被 R4 抬成建议购买。
_MAIN_DIM_GROUPS = [
    ({"包包", "首饰", "墨镜", "腰带"}, {"occasion_added", "color_added"}),
    ({"围巾", "手套", "帽子"}, {"warmth_added", "season_added", "color_added"}),
    ({"袜子"}, {"season_added", "color_added"}),
    ({"羽绒服", "棉服", "大衣", "冲锋衣"},
     {"warmth_added", "season_added", "occasion_added"}),
    ({"风衣", "夹克", "开衫", "西装外套", "皮衣"},
     {"season_added", "formality_added", "occasion_added"}),
    ({"皮鞋", "乐福鞋", "单鞋", "靴子"},
     {"formality_added", "occasion_added", "season_added"}),
    ({"运动鞋", "帆布鞋", "凉鞋", "拖鞋"}, {"occasion_added", "season_added"}),
    ({"衬衫", "T恤", "针织衫", "毛衣", "卫衣", "背心", "吊带", "马甲", "打底衫"},
     {"occasion_added", "formality_added", "season_added"}),
    ({"长裤", "短裤", "牛仔裤", "运动裤", "西裤", "打底裤", "半身裙", "背带裤"},
     {"formality_added", "season_added", "color_added"}),
    ({"连衣裙", "连体裤", "背带裙", "西装套装", "运动套装", "休闲套装"},
     {"occasion_added", "formality_added", "season_added"}),
]


def _main_dims(sub: str, category: str) -> set[str]:
    for subs, dims in _MAIN_DIM_GROUPS:
        if sub in subs:
            return set(dims)
    # 二级未知（含 SUB_UNKNOWN）或枚举外：按一级品类给保守默认
    if category in FUNCTION_CATS:
        return {"season_added", "warmth_added", "occasion_added", "color_added"}
    return {"occasion_added", "formality_added", "season_added"}


def _core_key(outfit: dict, *, drop_target: bool = False) -> tuple:
    """服装骨架指纹：只取 CORE_CATS 内的单品 id，排序后成元组去重。"""
    ids = []
    for it in outfit.get("items", []):
        if drop_target and it.get("item_id") == TARGET_ID:
            continue
        if normalize_category(it.get("category")) in CORE_CATS:
            ids.append(str(it.get("item_id") or ""))
    return tuple(sorted(ids))


def _structure_increment(target: dict, with_target: list[dict]) -> tuple[int | None, bool]:
    """new_outfit_core_count：功能组返回 (None, True)，禁止显示 0。"""
    cat = normalize_category(target.get("category"))
    if cat not in STRUCTURE_CATS:
        return None, True
    cores = {k for k in (_core_key(o) for o in with_target) if k}
    return len(cores), False


def _form_bucket(v) -> str:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n <= 2:
        return "低"
    if n == 3:
        return "中"
    return "高"


def _functional_delta(target: dict, closet: list[dict],
                      with_target: list[dict]) -> dict:
    """功能增量：5 个 *_added 集合差 + 可连接单品；结构化对象，不压成分数。"""
    cat = normalize_category(target.get("category"))
    sub_raw = norm_sub_category(target.get("sub_category"))
    level2 = sub_raw if (sub_raw and sub_raw != SUB_UNKNOWN) else None

    if level2:
        baseline = [i for i in closet
                    if normalize_category(i.get("category")) == cat
                    and norm_sub_category(i.get("sub_category")) == level2]
        if len(baseline) >= 3:
            baseline_group = "level2"
        else:
            baseline = [i for i in closet if normalize_category(i.get("category")) == cat]
            baseline_group = "level1_fallback"
    else:
        baseline = [i for i in closet if normalize_category(i.get("category")) == cat]
        baseline_group = "level1"

    # 季节：四季视为覆盖全部具体季节，避免「衣橱有四季款」仍误报缺口
    base_seasons: set[str] = set()
    for i in baseline:
        s = normalize_season(i.get("season"))
        if s == "四季":
            base_seasons |= _CONCRETE_SEASONS
        elif s:
            base_seasons.add(s)
    t_season = normalize_season(target.get("season"))
    season_added = ([t_season] if t_season and t_season in _CONCRETE_SEASONS
                    and t_season not in base_seasons else [])

    t_occ = {str(x).strip() for x in (target.get("occasion") or []) if str(x).strip()}
    base_occ: set[str] = set()
    for i in baseline:
        base_occ |= {str(x).strip() for x in (i.get("occasion") or []) if str(x).strip()}
    occasion_added = sorted(t_occ - base_occ)

    t_form = _form_bucket(target.get("formality_level"))
    base_form = {_form_bucket(i.get("formality_level")) for i in baseline} - {""}
    formality_added = [t_form] if t_form and t_form not in base_form else []

    t_color = normalize_color(target.get("color"))
    base_colors = {normalize_color(i.get("color")) for i in baseline} - {""}
    color_added: list[str] = []
    if t_color and t_color not in base_colors:
        color_added.append(t_color)
    t_br = str(target.get("color_brightness") or "").strip()
    base_br = {str(i.get("color_brightness") or "").strip() for i in baseline} - {""}
    if t_br and t_br not in base_br:
        color_added.append(t_br)

    t_warm = warmth_bucket(effective_warmth(target))
    base_warm = {warmth_bucket(effective_warmth(i)) for i in baseline}
    warmth_added = [t_warm] if t_warm not in base_warm else []

    connectable: dict[str, set[str]] = {}
    for o in with_target:
        for it in o.get("items", []):
            if it.get("item_id") == TARGET_ID:
                continue
            c = normalize_category(it.get("category")) or "其他"
            connectable.setdefault(c, set()).add(str(it.get("item_id") or ""))
    connectable_items = {k: len(v) for k, v in sorted(connectable.items())}
    connectable_cores = {k for k in (_core_key(o, drop_target=True)
                                    for o in with_target) if k}

    delta = {
        "baseline_group": baseline_group,
        "baseline_size": len(baseline),
        "season_added": season_added,
        "occasion_added": occasion_added,
        "formality_added": formality_added,
        "color_added": color_added,
        "warmth_added": warmth_added,
        "connectable_items": connectable_items,
        "connectable_core_count": len(connectable_cores),
    }
    added_keys = {k for k in _ADDED_KEYS if delta[k]}
    dims = _main_dims(level2 or "", cat)
    delta["main_dims"] = sorted(dims)
    delta["has_clear_function_gap"] = bool(added_keys & dims)
    delta["functional_low"] = not added_keys
    return delta


def _category_saturation(target: dict, closet: list[dict], season: str,
                         goal: str = "balanced") -> dict:
    """品类库存压力：相对用户自身分布，无绝对件数阈值。

    SUB_UNKNOWN 哨兵时 level2_* 全为 None，functional_peer_count 不计算。
    wearable_count 阶段 3 起优先读结构化 status（ok/wash/off），
    老数据无 status 时回落 tags（清洗中/暂不可穿），两条口径都容错。

    阶段 4：倍率算法与 sample_ok 不变，只按用户衣橱目标换分档倍率。
    目标只影响 pressure 标签，不改重复度阈值、不改 R1–R9 规则顺序。
    """
    cat = normalize_category(target.get("category"))
    sub_raw = norm_sub_category(target.get("sub_category"))
    level2 = sub_raw if (sub_raw and sub_raw != SUB_UNKNOWN) else None
    total = len(closet)
    same1 = [i for i in closet if normalize_category(i.get("category")) == cat]
    level1_total = len(same1)
    level1_share = round(level1_total / total, 4) if total else None

    wearable_count = 0
    for i in same1:
        # 阶段 3：status 优先；老数据没有 status 时回落 tags，保证迁移前后口径一致
        st = str(i.get("status") or "").strip().lower()
        if st in ("wash", "off"):
            continue
        if st != "ok":
            tags = [str(t) for t in (i.get("tags") or [])]
            if "清洗中" in tags or "暂不可穿" in tags:
                continue
        if (season_similarity(i.get("season"), season) or 0) <= 0:
            continue
        wearable_count += 1

    level2_total = None
    level2_share = None
    functional_peer_count = None
    peer_examples: list[str] = []
    if level2:
        same2 = [i for i in same1 if norm_sub_category(i.get("sub_category")) == level2]
        level2_total = len(same2)
        level2_share = round(level2_total / level1_total, 4) if level1_total else None
        t_occ = {str(x).strip() for x in (target.get("occasion") or []) if str(x).strip()}
        t_br = str(target.get("color_brightness") or "").strip()
        for i in same2:
            i_occ = {str(x).strip() for x in (i.get("occasion") or []) if str(x).strip()}
            if t_occ and not (t_occ & i_occ):
                continue
            if (season_similarity(i.get("season"), season) or 0) <= 0:
                continue
            if t_br and str(i.get("color_brightness") or "").strip() != t_br:
                continue
            peer_examples.append(str(i.get("name") or "同类单品"))
        functional_peer_count = len(peer_examples)

    # 该用户自身「各二级品类占其一级品类的比例」的中位数
    shares: list[float] = []
    for c in {normalize_category(i.get("category")) for i in closet}:
        group = [i for i in closet if normalize_category(i.get("category")) == c]
        if not group:
            continue
        counts: dict[str, int] = {}
        for i in group:
            s = norm_sub_category(i.get("sub_category"))
            if not s or s == SUB_UNKNOWN:
                continue
            counts[s] = counts.get(s, 0) + 1
        shares.extend(n / len(group) for n in counts.values())
    shares.sort()
    if shares:
        n = len(shares)
        median = shares[n // 2] if n % 2 else (shares[n // 2 - 1] + shares[n // 2]) / 2
    else:
        median = 0.0

    sample_ok = level1_total >= 5
    pressure_ratio = None
    if sample_ok and level2 and level2_share is not None and median > 0:
        pressure_ratio = round(level2_share / median, 2)
    # 阶段 4：同一个倍率，按用户目标换成不同的分档标签。
    pressure = pressure_from_ratio(pressure_ratio, goal)
    cfg = goal_config(goal)

    return {
        "level1": cat,
        "level2": level2,
        "level1_total": level1_total,
        "level2_total": level2_total,
        "level1_share": level1_share,
        "level2_share": level2_share,
        "wearable_count": wearable_count,
        "functional_peer_count": functional_peer_count,
        "peer_examples": peer_examples[:3],
        "median_level2_share": round(median, 4),
        "pressure_ratio": pressure_ratio,
        "pressure": pressure,
        "sample_ok": sample_ok,
        "sub_unknown": level2 is None,
        # 阶段 4：把「按什么口径判的」显式返回，供前端展示与回归断言
        "goal": goal,
        "goal_label": goal_label(goal),
        "high_threshold": cfg["high"],
        "medium_threshold": cfg["medium"],
        "pressure_basis": threshold_text(goal),
    }


def _functional_inventory(target: dict, closet: list[dict], season: str) -> dict:
    """阶段 2：全衣橱功能库存盘点（场景 / 季节 / 正式度）。

    与阶段 1 的 functional_coverage_delta（同二级/一级品类 baseline 的集合差）
    严格分离：这里回答「我的整个衣橱在这三个维度上各有多少件、新品落在
    哪几档、这些档位是空白还是稀缺」，不压成分数，**不参与 R1–R9 结论**。

    - 规范场景取 clothing_meta.json；衣橱/新品里出现但不在规范集的值原样保留，
      不丢弃（用户自定义场景仍有意义），但统计「空白档」只看规范集。
    - 季节：新品写「四季」视为覆盖全部具体季节（与阶段 1 同口径）；
      inventory 统计规范季节，避免把「四季」本身当成一个可比较档位。
    - 稀缺（thin）：该档件数 >0 且 < 该用户「实际出现过的档位」件数中位数；样本 <5 件
      时 sample_ok=False，thin 一律不报，避免 3 件衣橱里 2 件日常被判「丰富」。
    - 可穿口径：tags 含「清洗中/暂不可穿」的件数单列 wearable_count，
      不参与空白/稀缺判定（库存是「有没有」，可穿是「现在能不能穿」）。
    """
    canon_occ = _canonical_occasions()
    canon_season = ("春秋", "春", "夏", "秋", "冬")
    sample_ok = len(closet) >= 5

    def _slot_counts(values: list[str], slots: tuple[str, ...],
                     *, canon_only: bool) -> tuple[dict, list[float]]:
        """统计每个槽位的件数；返回 (inventory, 用于中位数的件数列表)。

        中位数只取「衣橱实际出现过」的档位件数：把从未出现的空档 0 也算进去
        会把中位数压成 0，thin 判定将永远不触发（实测 M4 暴露）。
        """
        from collections import Counter
        counter = Counter(v for v in values if v)
        inv: dict[str, dict] = {s: {"count": counter.get(s, 0)} for s in slots}
        if not canon_only:
            for v, n in counter.items():
                if v not in inv:
                    inv[v] = {"count": n}  # 非规范值保留展示，但不进空白/稀缺判定
        med_vals = [float(n) for n in counter.values() if n > 0]
        return inv, med_vals

    def _median(vals: list[float]) -> float:
        if not vals:
            return 0.0
        s = sorted(vals)
        n = len(s)
        return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2

    # ---- 场景 ----
    occ_values: list[str] = []
    for i in closet:
        occ_values.extend(str(x).strip() for x in (i.get("occasion") or []) if str(x).strip())
    t_occ = [str(x).strip() for x in (target.get("occasion") or []) if str(x).strip()]
    occ_inv, occ_med = _slot_counts(occ_values, canon_occ, canon_only=False)
    occ_median = _median(occ_med)

    # ---- 季节 ----
    sea_values: list[str] = []
    for i in closet:
        s = normalize_season(i.get("season"))
        if s == "四季":
            sea_values.extend(canon_season)
        elif s:
            sea_values.append(s)
    t_sea_raw = normalize_season(target.get("season"))
    if t_sea_raw == "四季":
        t_sea = list(canon_season)
    else:
        t_sea = [t_sea_raw] if t_sea_raw else []
    sea_inv, sea_med = _slot_counts(sea_values, canon_season, canon_only=True)
    sea_median = _median(sea_med)

    # ---- 正式度 ----
    form_values = [_form_bucket(i.get("formality_level")) for i in closet]
    form_values = [x for x in form_values if x]
    t_form = _form_bucket(target.get("formality_level"))
    form_inv, form_med = _slot_counts(form_values, _FORMALITY_SLOTS, canon_only=True)
    form_median = _median(form_med)

    def _describe(inv: dict, targets: list[str], median: float,
                  canon: tuple[str, ...]) -> dict:
        target_slots = [s for s in dict.fromkeys(targets) if s]
        empty = [s for s in target_slots if s in canon and inv.get(s, {}).get("count", 0) == 0]
        thin = ([s for s in target_slots if s in canon and 0 < inv.get(s, {}).get("count", 0) < median]
                if sample_ok and median > 0 else [])
        return {
            "target_slots": target_slots,
            "empty_slots": empty,           # 全衣橱完全没有 → 真空白
            "thin_slots": thin,             # 有但低于自身中位数 → 相对稀缺
            "median_count": round(median, 2),
            "inventory": {s: inv.get(s, {"count": 0}) for s in target_slots},
        }

    result = {
        "scope": "whole_wardrobe",  # 明示与 functional_coverage_delta 的 baseline 区别
        "wardrobe_size": len(closet),
        "sample_ok": sample_ok,
        "occasion": _describe(occ_inv, t_occ, occ_median, canon_occ),
        "season": _describe(sea_inv, t_sea, sea_median, canon_season),
        "formality": _describe(form_inv, [t_form] if t_form else [], form_median, _FORMALITY_SLOTS),
    }
    result["has_blank_slot"] = any(result[d]["empty_slots"] for d in ("occasion", "season", "formality"))
    result["has_thin_slot"] = any(result[d]["thin_slots"] for d in ("occasion", "season", "formality"))
    return result


def _purchase_value(*, duplicate, self_check, saturation, delta,
                    structure_count, structure_na, matchable_count,
                    closet_only_count, closet_size, wardrobe_gap,
                    target, user_reasons, goal: str = "balanced") -> dict:
    """R1–R9 有序命中。I5：不读取任何「组合数 / 核心数」的单一阈值。

    matchable_count == 0 是「完全搭不上」的事实判定（沿用旧语义），
    不是数量阈值；R8b 是对规格 R8 的必要补充，避免 0 套无缺口时
    被 R9 误判成「建议购买」。

    阶段 4：goal 只改变 saturation.pressure 的分档倍率，R1–R9 的顺序与
    判重阈值一律不动；结论文案会点名本次按哪种衣橱目标判的。
    """
    score = float(duplicate.get("score") or 0.0)
    pressure = saturation.get("pressure")
    gap = wardrobe_gap or []
    goal_code = resolve_goal(goal, saturation.get("goal"))
    basis = f"按「{goal_label(goal_code)}」口径（{threshold_text(goal_code)}）"
    reasons: list[dict] = []

    def hit(rule_id: str, level: str, text: str) -> str:
        reasons.append({"rule_id": rule_id, "text": text})
        return level

    if not self_check.get("passed", True):  # R1
        msgs = "；".join(v["message"] for v in self_check.get("violations", []))
        level = hit("R1", "不建议购买", f"这件单品在当前条件下本身不合适：{msgs}")
    elif score >= 0.7:  # R2
        level = hit("R2", "不建议购买",
                    f"与衣橱同类单品重复度 {score:.2f}（高度重复），再买利用率会很低")
    elif score >= 0.5:  # R3
        level = hit("R3", "谨慎购买",
                    f"重复度 {score:.2f}（部分重复），建议确认穿着场景后再决定")
    elif delta["has_clear_function_gap"] and pressure == "high":  # R4
        level = hit("R4", "建议购买",
                    basis + "，该二级品类库存压力高，但新品补上了明确的场景/季节/功能缺口")
    elif ((structure_count == 0 or structure_na) and delta["functional_low"]
          and pressure == "high"):  # R5
        level = hit("R5", "不建议购买",
                    basis + "，结构与功能增量都低，且该二级品类已经饱和")
    elif pressure == "high" and score < 0.5:  # R6
        level = hit("R6", "可购买但非刚需",
                    basis + "，该品类已偏多；新品重复度低、有风格价值，但实用增量有限")
    elif matchable_count == 0 and closet_size == 0:  # 空衣橱首评
        level = hit("R8e", "谨慎购买",
                    "你的衣橱还没有衣物，暂时无法判断这件单品能搭配几套，建议先添加基础款")
    elif (matchable_count == 0
          and normalize_category(target.get("category")) == "套装"):  # 套装兜底
        level = hit("R8s", "谨慎购买",
                    "套装按整套参与搭配，系统暂不把它与衣橱里其它单品组合枚举，建议结合场合自行判断")
    elif matchable_count == 0 and gap:  # R8
        level = hit("R8", "谨慎购买",
                    "这件单品本身没问题，但衣橱还缺 " + "、".join(gap[:3]) + "，暂时组不出合法搭配")
    elif matchable_count == 0:  # R8b：事实判定，非数量阈值
        level = hit("R8b", "不建议购买", "无法与现有衣橱组成合法搭配，买回去大概率闲置")
    else:  # R9
        level = hit("R9", "建议购买", "重复度低、品类不过饱和，可正常纳入衣橱")

    # R7 硬约束：用户理由只追加展示文案，绝不进入 level 计算
    # （既不在上述任何分支条件里，也不修改 level 变量）
    if user_reasons:
        reasons.append({
            "rule_id": "R7",
            "text": "你填写的理由：" + "、".join(user_reasons) + "（仅记录你的偏好，不影响系统结论）",
        })

    signals = {
        "duplicate": {"score": score, "level": duplicate.get("level")},
        "saturation": {
            "pressure": pressure,
            "pressure_ratio": saturation.get("pressure_ratio"),
            "level1_total": saturation.get("level1_total"),
            "level2_total": saturation.get("level2_total"),
            "level2_share": saturation.get("level2_share"),
            "sample_ok": saturation.get("sample_ok"),
            # 阶段 4：结论口径可追溯
            "goal": goal_code,
            "goal_label": goal_label(goal_code),
            "high_threshold": goal_config(goal_code)["high"],
            "medium_threshold": goal_config(goal_code)["medium"],
        },
        "structure": {
            "value": structure_count,
            "not_applicable": structure_na,
            "note": "含本品的去重骨架数，仅作诊断，不代表新增价值",
        },
        "functional": {
            "baseline_group": delta.get("baseline_group"),
            "added_dims": [k for k in _ADDED_KEYS if delta.get(k)],
            "has_clear_function_gap": delta.get("has_clear_function_gap"),
            "connectable_core_count": delta.get("connectable_core_count"),
        },
        "gap": gap,
    }
    return {
        "level": level,
        "wardrobe_goal": goal_code,
        "signals": signals,
        "reasons": reasons,
        "user_reasons": list(user_reasons or []),
        "diagnostics": {
            "matchable_count": matchable_count,
            "closet_only_count": closet_only_count,
            "combo_number_note": "原始组合数已降级为内部诊断，不参与购买结论",
        },
    }


def _build_suggestion_text(pv: dict, duplicate: dict, saturation: dict,
                            partner_names: list[str],
                            wardrobe_gap: list[str]) -> str:
    """结论文案：用可解释的规则理由 + 库存事实，不再强调「可搭 X 万套」。"""
    score = float(duplicate.get("score") or 0.0)
    parts = [f"重复度 {score:.2f}（{duplicate.get('level') or '—'}）"]
    if saturation.get("level2") and saturation.get("level2_total") is not None:
        share = saturation.get("level2_share")
        parts.append(
            f"衣橱现有 {saturation['level1']} {saturation['level1_total']} 件，"
            f"其中 {saturation['level2']} {saturation['level2_total']} 件"
            + (f"（占该一级品类 {share * 100:.0f}%）"
               if isinstance(share, (int, float)) else "")
        )
    elif saturation.get("sub_unknown"):
        parts.append(
            f"衣橱现有 {saturation['level1']} {saturation['level1_total']} 件"
            "（二级品类未确认，只按一级品类统计）"
        )
    parts.extend(r["text"] for r in pv["reasons"])
    if partner_names:
        parts.append("可与 " + "、".join(partner_names[:3]) + " 搭配")
    if wardrobe_gap:
        parts.append("衣橱缺少：" + "、".join(wardrobe_gap[:3]))
    return "；".join(parts) + "。"


# 2026-12-02 阶段 1：旧 _suggestion()（K-PREF-03「重复度<0.5 且 组合数≥3」）
# 已整体移除。它把 20884 这类组合数直接顶成「建议购买」，是本次升级的
# 首要根因；结论现由 _purchase_value() 的 R1–R9 有序规则给出。
# 保留 matchable_count 字段仅为历史记录兼容与内部诊断，不参与结论。


@router.post("/evaluate", response_model=schemas.APIResponse)
def evaluate(req: schemas.PurchaseEvaluateRequest, request: Request, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.user_id == req.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")

    # 阶段 4：衣橱目标。请求里带了就只影响本次（可试不同口径），
    # 否则跟随用户资料里的长期设置；两者都没有时回落 balanced。
    goal = resolve_goal(req.wardrobe_goal, getattr(user, "wardrobe_goal", None))
    goal_source = (
        "本次指定" if req.wardrobe_goal
        else ("资料设置" if normalize_wardrobe_goal(getattr(user, "wardrobe_goal", None))
              else "默认口径")
    )

    target = _build_target(req.target_item)
    rows = db.query(ClothingItem).filter(ClothingItem.user_id == req.user_id).all()
    closet = [_closet_item(row) for row in rows]

    # 季节留空时按拟购单品暖度推断（旧实现的 `or infer_season` 分支因
    # normalize_season("") 恒返回「四季」而是死代码，从未生效）
    temp, temp_source = _resolve_temperature(req, target)
    raw_season = (req.season or "").strip()
    season = normalize_season(raw_season) if raw_season else infer_season(int(target["warmth_level"]))
    occasion = (target.get("occasion") or ["通勤"])[0] or "通勤"

    engine = request.app.state.engine
    recommendation_profile, profile_source = utils.recommendation_profile(
        user.profile_prefs or {}, user.styles or [], closet
    )
    ctx = RecommendContext(
        user_id=req.user_id,
        occasion=occasion,
        weather_temp=temp,
        weather_rain=None,
        temp_pref={},
        constraints={},
        shown_outfit_ids=[],
        body_shape=user.body_shape or "匀称",
        long_term_prefs={
            "color": user.pref_color,
            "style": user.pref_style,
            "comfort": user.pref_comfort,
            "occasion": user.pref_occasion,
            "fabric": user.pref_fabric,
        },
        user_profile=recommendation_profile,
        profile_source=profile_source,
    )

    # 枚举 + 硬过滤（与推荐链路同一套规则），再按「是否包含目标单品」分离
    all_items = closet + [target]
    outfits = engine._enumerate(all_items)
    legal = [o for o in outfits if engine._hard_filter(o, ctx)]
    with_target = [
        o for o in legal if any(it.get("item_id") == TARGET_ID for it in o["items"])
    ]
    closet_only = [
        o for o in legal if not any(it.get("item_id") == TARGET_ID for it in o["items"])
    ]

    # 目标单品缺席校验：只有真正包含它的搭配才计入 matchable_count
    for outfit in with_target:
        outfit["score"], outfit["score_details"] = engine._score(outfit, ctx)
        outfit["visual_scores"] = engine._visual_scores(outfit)  # 视觉影子分，不并入 score
    with_target.sort(key=lambda x: x["score"], reverse=True)
    top = engine._diversify(with_target, top_k=4)
    for outfit in top:
        outfit["reason"] = engine._generate_reason(outfit, ctx)
        outfit["outfit_id"] = outfit["fingerprint"]

    best_matches = []
    for outfit in top:
        payload = engine._to_response(outfit)
        payload["includes_target"] = True
        payload["items"] = [
            {**it, "is_target": it.get("item_id") == TARGET_ID}
            for it in payload["items"]
        ]
        payload["partners"] = [
            {"item_id": it["item_id"], "name": it["name"], "category": it["category"]}
            for it in outfit["items"]
            if it.get("item_id") != TARGET_ID
        ]
        best_matches.append(payload)

    partner_names: list[str] = []
    for outfit in top:
        for it in outfit["items"]:
            if it.get("item_id") != TARGET_ID and it["name"] not in partner_names:
                partner_names.append(it["name"])

    duplicate = duplicate_analysis(target, closet)
    nearest = duplicate.get("nearest_item") or {}
    self_check = _target_self_check(target, temp, occasion, season)

    matchable_count = len(with_target)

    # 衣橱缺口诊断（2026-11-22 实测修正）：旧实现只检查「上装/下装/鞋」
    # 三个大类是否存在，健康衣橱恒为空数组，导致结论让用户「补齐缺失
    # 单品」却从不说缺什么。改为同时检查低温区的保暖能力缺口。
    closet_categories = {normalize_category(i["category"]) for i in closet}
    wardrobe_gap = [
        category for category in ("上装", "下装", "鞋")
        if category not in closet_categories
    ]
    if matchable_count == 0 and temp is not None and temp <= 10:
        warm_lower = any(
            normalize_category(i["category"]) == "下装"
            and int(effective_warmth(i)) >= 4
            for i in closet
        )
        warm_upper = any(
            normalize_category(i["category"]) == "上装"
            and int(effective_warmth(i)) >= 4
            for i in closet
        )
        warm_outer = any(
            normalize_category(i["category"]) == "外套"
            and int(effective_warmth(i)) >= 4
            for i in closet
        )
        # 拟购单品本身若就是该类保暖单品，不算衣橱缺口
        target_is_warm_outer = (
            normalize_category(target["category"]) == "外套"
            and int(target.get("warmth_level") or 3) >= 4
        )
        if not warm_lower:
            wardrobe_gap.append("保暖下装（加绒裤/厚长裤，暖度≥4）")
        if not warm_upper:
            wardrobe_gap.append("保暖内搭（厚针织/毛衣，暖度≥4）")
        if not warm_outer and not target_is_warm_outer:
            wardrobe_gap.append("厚外套（羽绒服/厚大衣，暖度≥4）")

    # 2026-11-23 补齐：季节性品类缺口。0 套但品类都存在时（如夏天
    # 衣橱全是冬装），指出目标季节下缺哪个「可穿品类」，不再只报
    # 保暖缺口——短裤事故实测：28℃ 全冬装衣橱组不出夏搭，gap 仍为空。
    if matchable_count == 0 and not wardrobe_gap:
        t_season = normalize_season(target.get("season") or season)
        if t_season and t_season != "四季":

            def wearable(item: dict) -> bool:
                """该单品在目标季节是否可穿（季节兼容即可，F011 类硬禁交给枚举）。"""
                return (season_similarity(item.get("season"), t_season) or 0) > 0

            # 拟购品类不算缺（它自己就是来补缺的）
            t_cat = normalize_category(target["category"])
            for cat, label in (("上装", "夏季/应季上装"), ("下装", "应季下装"), ("鞋", "应季鞋")):
                if cat == t_cat:
                    continue
                if not any(
                    normalize_category(i["category"]) == cat and wearable(i)
                    for i in closet
                ):
                    wardrobe_gap.append(f"{label}（{t_season}季可穿）")
                    break  # 报最关键的一个缺口即可，避免堆砌

    # 购前价值不仅看「能否搭」，也看新增的搭配骨架、覆盖的场景和替代风险。
    target_cores = {outfit_core_signature(o) for o in with_target}
    existing_cores = {outfit_core_signature(o) for o in closet_only}
    new_core_count = len(target_cores - existing_cores)
    partner_categories = sorted({
        normalize_category(it.get("category")) for o in with_target for it in o["items"]
        if it.get("item_id") != TARGET_ID
    })
    coverage = {
        "new_outfit_cores": new_core_count,
        "partner_categories": partner_categories,
        "partner_category_count": len(partner_categories),
        "replacement_risk": "高" if duplicate["score"] >= 0.7 else ("中" if duplicate["score"] >= 0.5 else "低"),
        "profile_source": profile_source,
    }

    # ------------------------------------------------------------ 阶段 1：四类字段
    # 全部由已有的 with_target / closet_only / closet 做 O(n) 后处理，
    # 不调用任何新的引擎枚举、不修改 engine.py（I1/I2）。
    # 组合数 matchable_count 从此降级为 diagnostics，不再决定结论（I3/I5）。
    structure_count, structure_na = _structure_increment(target, with_target)
    functional_delta = _functional_delta(target, closet, with_target)
    category_saturation = _category_saturation(target, closet, season, goal=goal)
    user_reasons = list(req.user_reasons or [])
    purchase_value = _purchase_value(
        duplicate=duplicate,
        self_check=self_check,
        saturation=category_saturation,
        delta=functional_delta,
        structure_count=structure_count,
        structure_na=structure_na,
        matchable_count=matchable_count,
        closet_only_count=len(closet_only),
        closet_size=len(closet),
        wardrobe_gap=wardrobe_gap,
        target=target,
        user_reasons=user_reasons,
        goal=goal,
    )
    suggestion_level = purchase_value["level"]
    suggestion = _build_suggestion_text(
        purchase_value, duplicate, category_saturation,
        partner_names, wardrobe_gap,
    )

    # 城市填了却查不到天气时，明确告知已降级，避免用户误以为是实时天气
    temperature_note = ""
    city_input = (req.city or "").strip()
    if city_input and not temp_source.startswith("weather:"):
        temperature_note = (
            f"城市「{city_input}」未能识别，已改用按季节估算的气温，非实时天气；"
            f"可手动填写气温或换一个城市。"
        )

    result_data = {
        "can_match": matchable_count > 0,
        "matchable_count": matchable_count,
        "closet_only_count": len(closet_only),
        "matchable_count_meaning": "含目标单品的合法组合数（仅内部诊断，不参与购买结论；不受 Top 截断影响）",
        "partner_count": len(partner_names),
        "partners": partner_names[:6],
        "duplicate_score": duplicate["score"],
        "duplicate_level": duplicate["level"],
        "nearest_item": nearest or None,
        "shared_attributes": duplicate["shared_attributes"][:6],
        "same_category_count": duplicate["same_category_count"],
        "comparable_dims": duplicate.get("comparable_dims", []),
        "suggestion_level": suggestion_level,
        "suggestion": suggestion,
        "temperature": temp,
        "temperature_source": temp_source,
        "temperature_note": temperature_note,
        "eval_context": {"season": req.season, "temperature": req.temperature, "city": req.city},
        "season": season,
        "occasion": occasion,
        "target_check": self_check,
        "wardrobe_gap": wardrobe_gap,
        "outfit_increment": coverage,
        # 2026-12-02 阶段 1：四类新字段（全部新增，旧记录靠前端 || 兜底）
        "new_outfit_core_count": structure_count,
        "new_outfit_core_not_applicable": structure_na,
        "new_outfit_core_note": "含本品的去重骨架数，仅作诊断，不代表新增价值",
        "functional_coverage_delta": functional_delta,
        "category_saturation": category_saturation,
        # 阶段 4：本次采用的衣橱目标与来源（旧记录无字段，前端直接忽略）
        "wardrobe_goal": goal,
        "wardrobe_goal_label": goal_label(goal),
        "wardrobe_goal_source": goal_source,
        # 阶段 2：全衣橱功能库存盘点（只展示/诊断，不参与 R1–R9 结论）
        "functional_inventory": _functional_inventory(target, closet, season),
        "purchase_value": purchase_value,
        "best_matches": best_matches,
        "rules_basis": {
            "duplicate": "K-ALG-05 分层加权；≥0.7 高度重复，0.5~0.7 部分重复，<0.5 可新增",
            "suggestion": "阶段 1 R1–R9 有序规则；原始组合数已移出结论（仅 diagnostics）",
            "core_cats": "D1=A：{上装,下装,连衣裙,套装}，排除鞋/外套/配饰；功能组结构增量不适用",
            "wardrobe_goal": "阶段4：衣橱目标只改 category_saturation.pressure 分档倍率；判重阈值与 R1–R9 规则不变",
        },
    }

    # 2026-11-22 实测修正：旧实现每次评估都新增一行，同一件衣服连点
    # 5 次就堆 5 条历史。同「单品签名 + 评估条件」的重复评估改为复用
    # 最近一条记录并覆盖结论，同时累计 eval_count，避免历史无限膨胀。
    signature = "|".join(str(x) for x in (
        target.get("name"), target.get("category"), target.get("sub_category"),
        target.get("color"), req.season, req.temperature, req.city,
        "|".join(user_reasons),  # 理由不同视为不同评估，避免覆盖掉用户的填写
        goal,  # 阶段4：目标不同视为不同口径的评估，避免旧结论被覆盖
    ))
    context = result_data["eval_context"]
    existing = (
        db.query(PurchaseEvaluation)
        .filter(PurchaseEvaluation.user_id == req.user_id)
        .order_by(PurchaseEvaluation.created_at.desc())
        .limit(30)
        .all()
    )
    prev = None
    for r in existing:
        if (r.result or {}).get("_signature") == signature and (
            r.result or {}
        ).get("eval_context") == context:
            prev = r
            break

    result_data["_signature"] = signature
    if prev is not None:
        count = int((prev.result or {}).get("eval_count") or 1) + 1
        result_data["eval_count"] = count
        prev.target_item = target
        prev.result = result_data
        prev.created_at = datetime.utcnow()
        record = prev
    else:
        result_data["eval_count"] = 1
        record = PurchaseEvaluation(
            evaluation_id=utils.gen_id("e"),
            user_id=req.user_id,
            target_item=target,
            result=result_data,
        )
        db.add(record)
    db.commit()

    return ok(data={
        "evaluation_id": record.evaluation_id,
        "target_item": target,
        "result": result_data,
        "created_at": record.created_at.isoformat(),
    })


@router.get("/history", response_model=schemas.APIResponse)
def evaluate_history(
    user_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    q = db.query(PurchaseEvaluation).filter(PurchaseEvaluation.user_id == user_id)
    total = q.count()
    records = q.order_by(PurchaseEvaluation.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return ok(data={
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            {
                "evaluation_id": r.evaluation_id,
                "target_item": r.target_item,
                "result": r.result,
                "created_at": r.created_at.isoformat(),
            }
            for r in records
        ],
    })


@router.delete("/{evaluation_id}", response_model=schemas.APIResponse)
def delete_evaluation(
    evaluation_id: str,
    user_id: str,
    db: Session = Depends(get_db),
):
    record = (
        db.query(PurchaseEvaluation)
        .filter(
            PurchaseEvaluation.evaluation_id == evaluation_id,
            PurchaseEvaluation.user_id == user_id,
        )
        .first()
    )
    if not record:
        raise HTTPException(status_code=404, detail="评估记录不存在")
    db.delete(record)
    db.commit()
    return ok(data={"deleted": evaluation_id})
