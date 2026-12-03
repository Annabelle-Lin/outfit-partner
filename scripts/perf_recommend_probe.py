# -*- coding: utf-8 -*-
"""推荐链路性能探针（只读实验，不写业务库、不改业务代码）。

用法（项目根目录，Python 3.11 + 已装依赖）：
    PYTHONPATH=. C:/Python311/python.exe scripts/perf_recommend_probe.py --mode stages --repeat 10
    PYTHONPATH=. C:/Python311/python.exe scripts/perf_recommend_probe.py --mode matrix
    PYTHONPATH=. C:/Python311/python.exe scripts/perf_recommend_probe.py --mode llm

输出为 JSON，便于贴进报告；也可用 --out 落盘。
注意：stages/matrix 模式会清空 LLM KEY 环境变量，避免实验里误触网络调用；
llm 模式需要 .env 里 KEY 有效，计时含真实网络往返。
"""
import argparse
import inspect
import json
import os
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ap = argparse.ArgumentParser()
ap.add_argument("--mode", choices=("stages", "matrix", "llm"), default="stages")
ap.add_argument("--repeat", type=int, default=10)
ap.add_argument("--user-id", default="u_699853bb")
ap.add_argument("--temp", type=float, default=22.0, help="代表温度（叠穿门控用）")
ap.add_argument("--tmin", type=float, default=15.0)
ap.add_argument("--tmax", type=float, default=26.0)
ap.add_argument("--occasion", default="")
ap.add_argument("--db", default="sqlite:///C:/Users/31032/.wardrobe/wardrobe.db")
ap.add_argument("--out", default="")
args = ap.parse_args()

os.environ["DATABASE_URL"] = args.db
if args.mode != "llm":
    os.environ["DEEPSEEK_API_KEY"] = ""
    os.environ["ZHIPU_API_KEY"] = ""

import app.agent.engine as E  # noqa: E402
from app.agent.engine import RecommendContext, RecommendEngine, rule_repo  # noqa: E402
from app.db import SessionLocal, ClothingItem  # noqa: E402

rule_repo.load()
ENGINE = RecommendEngine(rule_repo)


def _percentile(vals, p):
    if not vals:
        return None
    v = sorted(vals)
    k = (len(v) - 1) * p
    f = int(k)
    c = min(f + 1, len(v) - 1)
    return round(v[f] + (v[c] - v[f]) * (k - f), 1)


def _summary(vals):
    return {
        "n": len(vals),
        "p50_ms": _percentile(vals, 0.50),
        "p95_ms": _percentile(vals, 0.95),
        "min_ms": round(min(vals), 1) if vals else None,
        "max_ms": round(max(vals), 1) if vals else None,
        "mean_ms": round(statistics.mean(vals), 1) if vals else None,
    }


def load_items(user_id):
    db = SessionLocal()
    rows = db.query(ClothingItem).filter(ClothingItem.user_id == user_id).all()
    db.close()
    return [{
        "item_id": i.item_id, "name": i.name, "category": i.category,
        "sub_category": i.sub_category, "color": i.color,
        "color_brightness": i.color_brightness, "season": i.season,
        "fit_snug": i.fit_snug, "fit_silhouette": i.fit_silhouette,
        "fabric": i.fabric, "style": i.style, "occasion": i.occasion or [],
        "warmth_level": i.warmth_level, "formality_level": i.formality_level,
        "image_url": i.image_url, "tags": i.tags or [],
    } for i in rows]


ALL_ITEMS = load_items(args.user_id)
print(f"# user={args.user_id} items={len(ALL_ITEMS)} mode={args.mode}", file=sys.stderr)


def make_ctx(occasion=None, temp=None, tmin=None, tmax=None):
    return RecommendContext(
        user_id=args.user_id,
        occasion=args.occasion if occasion is None else occasion,
        weather_temp=args.temp if temp is None else temp,
        weather_temp_min=args.tmin if tmin is None else tmin,
        weather_temp_max=args.tmax if tmax is None else tmax,
        weather_rain="无降雨", weather_rain_prob=0,
        temp_pref={}, constraints={}, shown_outfit_ids=[], rejected_cores=[],
        body_shape=None, long_term_prefs={}, user_profile={}, profile_source="none",
    )


STATS = defaultdict(lambda: {"total": 0.0, "n": 0})


def install_probes():
    """对真实 RecommendEngine 方法插桩，累计总耗时与调用次数。"""
    names = (
        "_iter_combos", "_reject_reason_from_facts", "_reject_reason",
        "_trim_warm_accessories_facts", "_combo_from_facts",
        "_score", "_visual_scores", "_rank_score", "_diversify",
        "_generate_reason",
    )
    for name in names:
        orig = getattr(E.RecommendEngine, name)
        # staticmethod 经过 getattr 已解包成普通函数，不能再塞 self 进去。
        is_static = isinstance(inspect.getattr_static(E.RecommendEngine, name), staticmethod)
        if name == "_iter_combos":
            def gen_w(*a, _orig=orig, _n=name, _static=is_static, **kw):
                s = time.perf_counter()
                try:
                    yield from _orig(*a, **kw)
                finally:
                    st = STATS[_n]
                    st["total"] += (time.perf_counter() - s) * 1000
                    st["n"] += 1
            setattr(E.RecommendEngine, name, gen_w)
        elif is_static:
            def w(*a, _orig=orig, _n=name, **kw):
                s = time.perf_counter()
                try:
                    return _orig(*a, **kw)
                finally:
                    st = STATS[_n]
                    st["total"] += (time.perf_counter() - s) * 1000
                    st["n"] += 1
            # 必须用 staticmethod 包回去，否则实例访问时会再注入一次 self。
            setattr(E.RecommendEngine, name, staticmethod(w))
        else:
            def w(self, *a, _orig=orig, _n=name, **kw):
                s = time.perf_counter()
                try:
                    return _orig(self, *a, **kw)
                finally:
                    st = STATS[_n]
                    st["total"] += (time.perf_counter() - s) * 1000
                    st["n"] += 1
            setattr(E.RecommendEngine, name, w)


def run_stages():
    install_probes()
    samples = []
    counts = {}
    for i in range(args.repeat):
        STATS.clear()
        t0 = time.perf_counter()
        res = ENGINE.recommend(make_ctx(), ALL_ITEMS)
        total = (time.perf_counter() - t0) * 1000
        row = {"total_ms": round(total, 1), "outfits": len(res.get("outfits", []))}
        for k, v in STATS.items():
            row[k] = round(v["total"], 1)
            counts[k] = v["n"] // args.repeat if v["n"] % args.repeat == 0 else v["n"]
        samples.append(row)
        print(f"  stage run {i + 1}/{args.repeat}: {total:.0f} ms", file=sys.stderr)
    out = {
        "config": {"user": args.user_id, "items": len(ALL_ITEMS),
                   "occasion": args.occasion, "temp": args.temp,
                   "tmin": args.tmin, "tmax": args.tmax,
                   "repeat": args.repeat},
        "totals": _summary([r["total_ms"] for r in samples]),
        "stages": {
            k: _summary([r[k] for r in samples])
            for k in samples[0] if k not in ("total_ms", "outfits")
        },
        "avg_call_counts_per_run": counts,
        "raw": samples,
        "note": "_rank_score 累计含 sort 与 _diversify 内部调用，勿与 _diversify 相加。",
    }
    return out


def sample_items(items, n):
    """按品类比例取样，保证每个大类至少 1 件，避免小规模样本品类缺失导致空结果。"""
    if n >= len(items):
        return list(items)
    by = defaultdict(list)
    for it in items:
        by[it["category"]].append(it)
    ratio = {"上装": .30, "下装": .20, "鞋": .12, "外套": .12,
             "配饰": .16, "连衣裙": .05, "套装": .05}
    chosen, seen = [], set()
    for cat, frac in ratio.items():
        pool = by.get(cat, [])
        if not pool:
            continue
        cnt = max(1, min(len(pool), round(n * frac)))
        for it in pool[:cnt]:
            if it["item_id"] not in seen:
                seen.add(it["item_id"])
                chosen.append(it)
    for it in items:
        if len(chosen) >= n:
            break
        if it["item_id"] not in seen:
            seen.add(it["item_id"])
            chosen.append(it)
    return chosen[:n]


def run_matrix():
    rows = []
    for size in (20, 40, 60, 80, 95):
        items = sample_items(ALL_ITEMS, size)
        for wname, temp, tmin, tmax in (
            ("cold", 5.0, 0.0, 10.0),
            ("mild", 22.0, 15.0, 26.0),
            ("hot", 31.0, 26.0, 35.0),
        ):
            for sname, occ in (("home", ""), ("chat", "日常")):
                t0 = time.perf_counter()
                res = ENGINE.recommend(make_ctx(occ, temp, tmin, tmax), items)
                ms = (time.perf_counter() - t0) * 1000
                row = {"size": len(items), "weather": wname, "scene": sname,
                       "ms": round(ms, 1), "outfits": len(res.get("outfits", []))}
                rows.append(row)
                print(f"  {size:3d} {wname:5s} {sname:4s}: {ms:8.1f} ms / {row['outfits']} 套",
                      file=sys.stderr)
    return {
        "raw": rows,
        "across_configs": _summary([r["ms"] for r in rows]),
        "by_size": {
            str(sz): _summary([r["ms"] for r in rows if r["size"] == sz])
            for sz in (20, 40, 60, 80, 95)
        },
        "note": "每个配置只跑 1 次，p50/p95 是跨 30 个配置的分布，不是同配置重复分布。",
    }


def run_llm():
    from app.agent import llm
    weather = {"city": "福州", "temp": 22.0, "temp_min": 15.0,
               "temp_max": 26.0, "rain": "无降雨", "rain_probability": 0}
    outfits = [{"score": 72.0, "reason": {"summary": "测试", "points": []},
                "items": [{"name": "黑色长袖衬衫", "category": "上装",
                           "sub_category": "衬衫", "color": "黑", "warmth_level": 2,
                           "fabric": "棉", "style": "基础款"},
                          {"name": "黑色直筒牛仔裤", "category": "下装",
                           "sub_category": "牛仔裤", "color": "黑", "warmth_level": 2,
                           "fabric": "棉", "style": "休闲"},
                          {"name": "黑色乐福鞋", "category": "鞋",
                           "sub_category": "乐福鞋", "color": "黑", "warmth_level": 2,
                           "fabric": "皮", "style": "基础款"}]}]
    intent, reply, failures = [], [], []
    for q in ("今天穿什么好", "帮我看看有什么适合我的搭配", "推荐一套通勤穿搭"):
        for _ in range(3):
            s = time.perf_counter()
            try:
                v = llm.classify_intent(q, timeout=8)
                if v is None:
                    failures.append("intent")
            except Exception:
                failures.append("intent")
            intent.append((time.perf_counter() - s) * 1000)
    for _ in range(6):
        s = time.perf_counter()
        try:
            v = llm.reply("给我推荐一套穿搭", weather, outfits, timeout=8)
            if v is None:
                failures.append("reply")
        except Exception:
            failures.append("reply")
        reply.append((time.perf_counter() - s) * 1000)
    return {
        "llm_intent": _summary(intent),
        "llm_reply": _summary(reply),
        "failures": failures,
        "timeout_used_s": 8,
        "note": "计时含真实网络往返；失败会快速返回，因此 p95 可能低于 8s 上限。",
    }


result = {"stages": run_stages, "matrix": run_matrix, "llm": run_llm}[args.mode]()
text = json.dumps(result, ensure_ascii=False, indent=2)
if args.out:
    Path(args.out).write_text(text, encoding="utf-8")
    print(f"written to {args.out}", file=sys.stderr)
print(text)
