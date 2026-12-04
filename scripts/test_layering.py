# -*- coding: utf-8 -*-
"""分层叠穿门禁（2026-12-03，Vivian 拍板后新建）。

老契约（test_recommend_equivalence / test_honest_weather_copy）把
ENGINE_LAYERING 写死 0；本门禁写死 1，专门验收叠穿新增语义：

  1. 两条枚举路径都只在「低温 + 真实体感缺口 ≥2℃ + core 是 inner/middle」时挂层；
  2. F023 同层唯一：outer ≤1、middle ≤1、inner ≤2，且 category=外套 一律算 outer
     （堵住「羽绒服 + 防晒服」这种关键词漏网的两件外套）；
  3. F009 低温 cap 从 +2.5 放宽到 +4.0，deg=20 的补温组合能过；
  4. S013/S014 复活，k=2 时允许「打底衫 + 衬衫」两层 inner；
  5. 3℃ Top3 真的出现叠穿，且体感比灰度关闭更高；
  6. 灰度关闭时逐字节冻结：不再枚举叠穿、F023 不生效。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_layering.py
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
# 本门禁自己锁开关，不依赖调用方环境（老门禁锁 0、本门禁锁 1）
os.environ["ENGINE_LAYERING"] = "1"
os.environ["ENGINE_LAYER_K"] = "1"
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "layering.db"))

import app.agent.engine as E  # noqa: E402
from app.agent.engine import (  # noqa: E402
    RecommendContext, RecommendEngine, _build_item_facts, rule_repo,
)

rule_repo.load()
ENG = RecommendEngine(rule_repo)

_pass = 0
_fail = 0


def check(name, cond, detail=""):
    global _pass, _fail
    if cond:
        _pass += 1
    else:
        _fail += 1
        print(f"FAIL {name}" + (f"  {detail}" if detail else ""))


def I(iid, name, cat, sub, color, warmth=2, form=3, style="基础款"):
    return {
        "item_id": iid, "name": name, "category": cat, "sub_category": sub,
        "color": color, "color_brightness": "暗色", "warmth_level": warmth,
        "formality_level": form, "season": "四季", "fabric": "棉", "style": style,
        "image_url": "img/" + iid + ".png",
    }


# 小衣橱：内搭×2 / 中层×2 / 外层×3（含关键词漏网的防晒服）/ 围巾 / 下装 / 鞋
ITEMS = [
    I("t_base", "黑色打底衫", "上装", "打底衫", "黑", warmth=2),
    I("t_shirt", "黑色长袖衬衫", "上装", "衬衫", "黑", warmth=2, form=4, style="通勤"),
    I("t_knit", "米色针织衫", "上装", "针织衫", "米", warmth=4),
    I("t_sweater", "黑色厚毛衣", "上装", "毛衣", "黑", warmth=4, style="休闲"),
    I("o_coat", "黑色长款大衣", "外套", "大衣", "黑", warmth=5, form=4, style="通勤"),
    I("o_puffer", "深蓝羽绒服", "外套", "羽绒服", "蓝", warmth=5, style="休闲"),
    I("o_sun", "蓝色防晒服", "外套", "防晒服", "蓝", warmth=1),
    I("a_scarf", "米色围巾", "配饰", "围巾", "米", warmth=3),
    I("b_pants", "黑色西裤", "下装", "西裤", "黑", warmth=2, form=4, style="通勤"),
    I("s_shoes", "黑色皮鞋", "鞋", "皮鞋", "黑", warmth=2, form=4, style="通勤"),
]
BY_ID = {i["item_id"]: i for i in ITEMS}


def ctx_at(t, **kw):
    cfg = dict(
        user_id="layering_u", occasion="", weather_temp=t,
        weather_temp_min=t - 5, weather_temp_max=t + 4,
        weather_rain="无降雨", weather_rain_prob=0, temp_pref={},
        constraints={}, shown_outfit_ids=[], rejected_cores=[],
        body_shape=None, long_term_prefs={}, user_profile={},
        profile_source="none",
    )
    cfg.update(kw)
    return RecommendContext(**cfg)


def deg_of(ids):
    return sum(E._item_degrees(BY_ID[i]) for i in ids
               if E._counts_for_warmth(BY_ID[i]))


def reject(ids, ctx):
    combo = [BY_ID[i] for i in ids]
    r1 = ENG._reject_reason(ENG._trial_outfit(combo), ctx)
    facts = tuple(_build_item_facts(i) for i in combo)
    r2 = ENG._reject_reason_from_facts(facts, ctx)
    check("双路径拒绝口径一致", r1 == r2, f"{ids}: {r1} vs {r2}")
    return r1


def multi_top_facts(combos):
    """facts 元组里 category=上装 的件数 ≥2，即为叠穿组合。"""
    return sum(1 for f in combos if sum(1 for x in f if x.cat == "上装") >= 2)


def multi_top_outfits(outfits):
    return sum(1 for o in outfits if sum(
        1 for i in o["items"]
        if E.normalize_category(i["category"]) == "上装") >= 2)


def main():
    check("模块开关已置 1", E.ENGINE_LAYERING is True, str(E.ENGINE_LAYERING))
    check("默认 K=1", E.ENGINE_LAYER_K == 1, str(E.ENGINE_LAYER_K))

    c3 = ctx_at(3.0)
    c11 = ctx_at(12.0)
    c_warm_core = ctx_at(10.5)

    # ---- 1. 门控：低温触发，温和天/缺口不足不触发 ----
    cold = list(ENG._iter_bounded_combos(ITEMS, c3))
    warm = list(ENG._iter_bounded_combos(ITEMS, c11))
    warm_core = list(ENG._iter_bounded_combos(ITEMS, c_warm_core))
    cold_n = multi_top_facts(cold)
    check("3℃ 枚举出叠穿层", cold_n > 0, str(cold_n))
    check("12℃ 完全不叠穿", multi_top_facts(warm) == 0)
    # 10.5℃ 虽在温度门内，但 core 已够暖（体感 ≥24），缺口 <2℃ 不叠
    check("缺口<2℃ 不叠穿", multi_top_facts(warm_core) == 0)

    # 全量路径（bucket=0）也必须同步语义
    full = list(ENG._iter_combos(ITEMS, c3))
    check("全量路径也支持叠穿", multi_top_facts(full) > 0)
    check("全量路径无重复组合",
          len({tuple(sorted(x.item_id for x in f)) for f in full}) == len(full))

    # ---- 2. F023 防呆 ----
    check("两件外套被拦", reject(["o_puffer", "o_coat", "t_knit", "b_pants", "s_shoes"], c3) == "F023")
    check("两件毛衣被拦", reject(["t_knit", "t_sweater", "o_puffer", "b_pants", "s_shoes"], c3) == "F023")
    check("羽绒服+防晒服被拦", reject(["o_puffer", "o_sun", "t_knit", "b_pants", "s_shoes"], c3) == "F023")
    check("打底衫+衬衫(两层inner)放行",
          reject(["t_base", "t_shirt", "o_puffer", "b_pants", "s_shoes"], c3) is None)

    # ---- 3. F009 低温放宽：deg=20 的补温组合能过 ----
    layered_ids = ["t_base", "t_knit", "o_puffer", "a_scarf", "b_pants", "s_shoes"]
    layered_deg = deg_of(layered_ids)
    check("叠穿补温 deg=20", layered_deg == 20.0, str(layered_deg))
    check("3℃ deg=20 不再被 F009 拦", reject(layered_ids, c3) is None)
    check("3℃ 体感 23℃ 仍诚实标偏凉",
          E.RecommendEngine._feel_label(3.0 + layered_deg) == "偏凉")

    # ---- 4. S013/S014 复活；k=2 两层 inner ----
    res3 = ENG.recommend(c3, ITEMS)
    outfits = res3.get("outfits", [])
    check("3℃ 有推荐", bool(outfits), str(res3.get("reason", "")))
    layered_top = [o for o in outfits if sum(
        1 for i in o["items"] if E.normalize_category(i["category"]) == "上装") >= 2]
    check("3℃ Top3 出现叠穿", bool(layered_top), str(len(layered_top)))
    if layered_top:
        # _to_response 不暴露 score_details，按 item_id 还原原始 outfit 重算打分
        raw_items = [BY_ID[i["item_id"]] for i in layered_top[0]["items"]]
        _, details = ENG._score(ENG._trial_outfit(raw_items), c3)
        rule_ids = [d["rule_id"] for d in details]
        check("S013 洋葱式复活", "S013" in rule_ids, str(rule_ids))
        check("S014 三明治复活", "S014" in rule_ids, str(rule_ids))
        weather = next((p["text"] for p in layered_top[0]["reason"]["points"]
                        if p["type"] == "weather"), "")
        summary = layered_top[0]["reason"]["summary"]
        check("叠穿文案禁舒适线", "贴近 26℃ 舒适线" not in weather, weather)
        check("叠穿文案说体感", "体感约" in weather, weather)
        check("叠穿摘要带分级", "体感约" in summary, summary)

    # 默认 k=1 也必须能生成「打底衫 + 衬衫」两套 inner 叠穿
    two_inner = [f for f in cold if sum(1 for x in f if x.layer == "inner") >= 2]
    check("支持两层 inner 叠穿", bool(two_inner), str(len(two_inner)))
    if two_inner:
        check("两层 inner 过 F023",
              ENG._reject_reason_from_facts(two_inner[0], c3) is None)

    # k=2 是「每 core 挂 2 个备选变体」，不是把 2 层同时堆到一套
    old_k = E.ENGINE_LAYER_K
    E.ENGINE_LAYER_K = 2
    try:
        k2 = list(ENG._iter_bounded_combos(ITEMS, c3))
        check("k=2 变体数增加", multi_top_facts(k2) > cold_n,
              f"{multi_top_facts(k2)} > {cold_n}")
    finally:
        E.ENGINE_LAYER_K = old_k

    # ---- 5. 灰度关闭逐字节冻结 ----
    E.ENGINE_LAYERING = False
    try:
        off = list(ENG._iter_bounded_combos(ITEMS, c3))
        check("灰度关闭不枚举叠穿", multi_top_facts(off) == 0)
        check("灰度关闭 F023 失效",
              reject(["o_puffer", "o_coat", "t_knit", "b_pants", "s_shoes"], c3) != "F023")
        check("灰度关闭 deg=20 仍被 F009 拦",
              reject(layered_ids, c3) == "F009")
        off_res = ENG.recommend(c3, ITEMS)
        check("灰度关闭 Top3 无叠穿",
              multi_top_outfits(off_res.get("outfits", [])) == 0)
    finally:
        E.ENGINE_LAYERING = True

    # ---- 6. 体感确实补足 ----
    def feel_top(res):
        if not res.get("outfits"):
            return None
        o = res["outfits"][0]
        return 3.0 + sum(E._item_degrees(i) for i in o["items"]
                         if E._counts_for_warmth(i))
    check("新卡片体感高于旧卡片",
          feel_top(res3) is not None and feel_top(off_res) is not None
          and feel_top(res3) > feel_top(off_res),
          f"{feel_top(res3)} vs {feel_top(off_res)}")

    print(f"\n分层叠穿：{_pass} PASS / {_fail} FAIL")
    return 1 if _fail else 0


if __name__ == "__main__":
    sys.exit(main())
