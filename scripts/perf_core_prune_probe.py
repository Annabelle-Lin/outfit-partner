# -*- coding: utf-8 -*-
"""core 级预过滤探针：剪枝率 / 耗时收益 / Top3 等价性（2026-12-03）。

不改产品代码。在探针内实现「core 违规即跳过整棵派生树」的 recommend 变体：

  判据：core = (上装,下装,鞋) / (连衣裙,鞋) / (套装,鞋)，不含外套/配饰。
  若 core 自身被 _reject_reason_from_facts 拒绝，且原因 != F010，
  则它派生的 (1+O)(1+A) 个组合 100% 被同一规则拒绝 —— 整棵跳过。
  唯一例外 F010（保暖不足）：加外套/保暖配饰能把 degrees 救回阈值内，
  必须展开。

为什么安全（逐条核对 18 条规则，见总结）：除 F010 外，全部是
  - any 命中即拒（F003/F004/F015/F016/F017/F001/F002/F021/F013/F008/F012/F011）
  - 计数超限即拒（F005 颜色>3、F009 暖度>need+2.5）
  - 固定结构规则（F006/F007/F020/F014/F022 —— core 阶段本就不触发）
加单品只会让这些条件保持或更糟，不可能从「拒」翻成「过」。

用法：
  PYTHONPATH=. C:/Python311/python.exe scripts/perf_core_prune_probe.py
"""
import json
import os
import statistics
import sys
import time
from collections import Counter
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
os.environ.setdefault("DATABASE_URL", "sqlite:///" + str(ROOT / ".core_prune_probe.db"))

import app.agent.engine as E  # noqa: E402
from app.agent.engine import RecommendEngine, _build_item_facts  # noqa: E402

# 门禁模块：固定 31 件衣橱 + 12 场景 + 基线 JSON
sys.path.insert(0, str(ROOT / "scripts"))
import test_recommend_equivalence as EQ  # noqa: E402

ENG = EQ.ENG


def recommend_pruned(eng, ctx, items, stat=None, top3_sink=None):
    """剪枝版 recommend，除枚举段外逐行镜像原版（步骤 3~7 完全一致）。"""
    ctx.constraints = ctx.constraints or {}
    ctx.shown_outfit_ids = ctx.shown_outfit_ids or []
    ctx.temp_pref = ctx.temp_pref or {}
    ctx.long_term_prefs = ctx.long_term_prefs or {}

    rejected_by_rule = Counter()
    kept: list = []
    rescued: list = []
    st = {"pruned_cores": 0, "pruned_combos": 0, "examined": 0, "kept": 0}

    by_cat: dict = {}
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

    def handle(facts, why):
        if why is None:
            kept.append(eng._combo_from_facts(facts))
            return
        rejected_by_rule[why] += 1
        if why == "F019":
            trimmed = eng._trim_warm_accessories_facts(facts)
            if trimmed is not None and eng._reject_reason(trimmed, ctx) is None:
                rescued.append(trimmed)

    def process_core(core, derived):
        st["examined"] += 1
        why_core = eng._reject_reason_from_facts(core, ctx)
        if why_core is not None and why_core != "F010":
            st["pruned_cores"] += 1
            st["pruned_combos"] += 1 + len(derived)
            return
        # core 已判定，复用结果，不重复判定
        handle(core, why_core)
        for f in derived:
            st["examined"] += 1
            handle(f, eng._reject_reason_from_facts(f, ctx))

    # 方案 A：上装+下装+鞋
    for t, b, s in product(tops, bottoms, shoes):
        core = (t, b, s)
        derived = []
        for o in outerwears:
            derived.append((o,) + core)
        for a in accessories:
            derived.append(core + (a,))
        for o in outerwears:
            for a in accessories:
                derived.append((o,) + core + (a,))
        process_core(core, derived)

    # 方案 B：连衣裙+鞋
    for d, s in product(dresses, shoes):
        core = (d, s)
        derived = []
        for o in outerwears:
            derived.append((o,) + core)
        for a in accessories:
            derived.append(core + (a,))
        for o in outerwears:
            for a in accessories:
                derived.append((o,) + core + (a,))
        process_core(core, derived)

    # 方案 C：套装+鞋
    for su, s in product(suits, shoes):
        core = (su, s)
        derived = [core + (a,) for a in accessories]
        process_core(core, derived)

    outfits = kept + rescued
    st["kept"] = len(outfits)
    if stat is not None:
        stat.update(st)
    if not outfits:
        return {"outfits": [], "reason": eng._diagnose_empty(ctx, rejected_by_rule)}

    shown_fingerprints = set(ctx.shown_outfit_ids)
    outfits = [o for o in outfits if o["fingerprint"] not in shown_fingerprints]
    rejected = set(ctx.rejected_cores or [])
    if rejected:
        outfits = [o for o in outfits if E.outfit_core_signature(o) not in rejected]
    if not outfits:
        return {"outfits": [], "reason": (
            "符合今天天气的搭配都看过了（或和你说过不喜欢的组合很像）。"
            "可以换个场合/偏好再试，或者往衣橱补几件新单品。")}

    for o in outfits:
        o["score"], o["score_details"] = eng._score(o, ctx)
        o["visual_scores"] = eng._visual_scores(o)
    outfits.sort(key=eng._rank_score, reverse=True)
    top3 = eng._diversify(outfits, top_k=3)
    for o in top3:
        o["reason"] = eng._generate_reason(o, ctx)
        o["outfit_id"] = o["fingerprint"]
    if top3_sink is not None:
        top3_sink.extend(top3)
    return {"outfits": [eng._to_response(o) for o in top3]}


def top3_signature(top3_raw):
    """与门禁 build_signature 完全相同的 Top3 签名口径。"""
    out = []
    for o in top3_raw:
        ordered = sorted(o["items"], key=lambda x: E._cat_rank(x.get("category")))
        out.append({
            "fingerprint": o.get("outfit_id") or o["fingerprint"],
            "item_ids": [it["item_id"] for it in ordered],
            "score": o["score"],
            "score_details": o.get("score_details", []),
            "visual_scores": o.get("visual_scores", []),
            "reason": o.get("reason"),
            "degraded_note": o.get("degraded_note", ""),
        })
    return out


def part_equivalence():
    """12 场景：剪枝版 Top3 / 空结果 reason 是否逐字节等于基线。"""
    base = json.loads(EQ.BASELINE.read_text(encoding="utf-8"))
    rows = []
    for name, cfg in EQ.SCENARIOS:
        sink = []
        stat = {}
        t = time.perf_counter()
        res = recommend_pruned(ENG, EQ._ctx(cfg), EQ.ITEMS, stat=stat, top3_sink=sink)
        ms = (time.perf_counter() - t) * 1000
        sig = top3_signature(sink)
        top3_ok = json.dumps(sig, ensure_ascii=False, sort_keys=True) == \
            json.dumps(base[name]["top3"], ensure_ascii=False, sort_keys=True)
        empty_ok = res.get("reason", "") == base[name]["empty_reason"]
        rows.append({
            "scenario": name,
            "top3_equal": top3_ok,
            "empty_reason_equal": empty_ok,
            "pruned_cores": stat["pruned_cores"],
            "pruned_combos": stat["pruned_combos"],
            "examined": stat["examined"],
            "ms": round(ms, 1),
        })
    return rows


def _load_real_items(db_path=None):
    """只读副本直接读取，避免被门禁模块的空库污染 DATABASE_URL。"""
    import sqlite3
    db_path = db_path or "C:/Users/31032/wardrobe_profile_readonly.db"
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cols = ("item_id name category sub_category color color_brightness season "
            "fit_snug fit_silhouette fabric style occasion warmth_level "
            "formality_level image_url tags").split()
    rows = con.execute(
        "select " + ",".join(cols) + " from clothing_items where user_id=?",
        ("u_699853bb",)).fetchall()
    con.close()
    out = []
    for r in rows:
        d = {c: r[c] for c in cols}
        for c in ("occasion", "tags"):
            if isinstance(d[c], str):
                try:
                    d[c] = json.loads(d[c])
                except (ValueError, TypeError):
                    d[c] = []
            d[c] = d[c] or []
        out.append(d)
    return out


def part_speed(repeat=3):
    """95 件真实衣橱：原版 vs 剪枝版耗时与剪枝率。"""
    items = _load_real_items()

    def mkctx():
        return E.RecommendContext(
            user_id="u_699853bb", occasion="", weather_temp=22.0,
            weather_temp_min=15.0, weather_temp_max=26.0,
            weather_rain="无降雨", weather_rain_prob=0, temp_pref={},
            constraints={"scene": "home"}, shown_outfit_ids=[],
            rejected_cores=[], body_shape=None, long_term_prefs={},
            user_profile={}, profile_source="none")

    orig_ms, prune_ms, stats = [], [], []
    for _ in range(repeat):
        t = time.perf_counter()
        r0 = ENG.recommend(mkctx(), items)
        orig_ms.append((time.perf_counter() - t) * 1000)
        st = {}
        t = time.perf_counter()
        r1 = recommend_pruned(ENG, mkctx(), items, stat=st)
        prune_ms.append((time.perf_counter() - t) * 1000)
        stats.append(st)
    id0 = [o["outfit_id"] for o in r0["outfits"]]
    id1 = [o["outfit_id"] for o in r1["outfits"]]
    return {
        "items": len(items),
        "orig_ms": [round(x, 1) for x in orig_ms],
        "pruned_ms": [round(x, 1) for x in prune_ms],
        "orig_p50": round(statistics.median(orig_ms), 1),
        "pruned_p50": round(statistics.median(prune_ms), 1),
        "speedup": round(statistics.median(orig_ms) / max(statistics.median(prune_ms), 0.1), 2),
        "top3_ids_equal": id0 == id1,
        "orig_ids": id0,
        "pruned_ids": id1,
        "prune_stats": stats[-1],
    }


def main():
    print("=" * 72)
    print("PART 1  12 场景 Top3 等价性（剪枝版 vs 基线）")
    print("=" * 72)
    rows = part_equivalence()
    for r in rows:
        flag = "OK" if (r["top3_equal"] and r["empty_reason_equal"]) else "DIFF"
        print(f"  {flag:4s} {r['scenario']:24s} "
              f"剪枝core={r['pruned_cores']:3d} 跳过组合={r['pruned_combos']:5d} "
              f"判定次数={r['examined']:5d} {r['ms']:7.1f}ms")
    n_ok = sum(1 for r in rows if r["top3_equal"] and r["empty_reason_equal"])
    print(f"  => Top3+空结果 逐字节一致：{n_ok}/{len(rows)}")

    print()
    print("=" * 72)
    print("PART 2  95 件真实衣橱耗时（3 次取中位）")
    print("=" * 72)
    sp = part_speed(repeat=3)
    print(json.dumps(sp, ensure_ascii=False, indent=2))

    out = ROOT / "output" / "perf_core_prune_20261203.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(
        {"equivalence": rows, "speed": sp}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print(f"\n写入 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
