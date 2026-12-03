"""微观优化探针：验证 _score() 的慢是「单品级纯函数重算」还是「组合级 O(k^2)」。

实验 A：把单品级纯函数按 id(item) memo（模拟 _ItemFacts 快照字段被 _score 复用），
         验证结果逐字节一致 + 计时收益。
实验 B：把 color_neighbors/color_contrasts 的 list 值转 set（消除 O(k^2) 里的线性查找），
         验证结果一致 + 计时收益。

只读：不改产品代码，不改业务库。真实衣橱从只读副本加载。
"""
import sys, time, json, sqlite3, statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app.agent.engine as E

RO_DB = Path("C:/Users/31032/wardrobe_profile_readonly.db")
COLS = "item_id name category sub_category color color_brightness season fit_snug fit_silhouette fabric style occasion warmth_level formality_level image_url tags".split()


def load_items():
    con = sqlite3.connect(f"file:{RO_DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute("select " + ",".join(COLS) + " from clothing_items where user_id='u_699853bb'").fetchall()
    con.close()
    out = []
    for r in rows:
        d = {c: r[c] for c in COLS}
        for c in ("occasion", "tags"):
            if isinstance(d[c], str):
                try: d[c] = json.loads(d[c])
                except Exception: d[c] = []
            d[c] = d[c] or []
        out.append(d)
    return out


def make_ctx():
    return E.RecommendContext(
        user_id='u', occasion='', weather_temp=22.0,
        weather_temp_min=15.0, weather_temp_max=26.0,
        weather_rain='无降雨', weather_rain_prob=0,
        temp_pref={}, constraints={'scene': 'home'}, shown_outfit_ids=[],
        rejected_cores=[], body_shape=None, long_term_prefs={},
        user_profile={}, profile_source='none')


# ---- 纯函数 id-memo（key=(id(item), fname)），模拟预算字段 ----
_MEMO = {}
def patch_pure(funcs):
    saved = {}
    for name in funcs:
        orig = getattr(E, name)
        saved[name] = orig
        def make(o, nm):
            def w(item, *a, **kw):
                k = (id(item), nm, a, tuple(sorted(kw.items())))
                v = _MEMO.get(k)
                if v is None:
                    v = o(item, *a, **kw)
                    _MEMO[k] = v
                return v
            return w
        setattr(E, name, make(orig, name))
    return saved


PURE = ["_is_warm_accessory", "_counts_for_warmth", "_item_degrees",
        "_layer_of", "_item_text", "_pref_int", "_formal_int"]


def score_all(eng, kept, ctx, repeat=1):
    times = []
    last = None
    for _ in range(repeat):
        t = time.perf_counter()
        last = [eng._score(o, ctx) for o in kept]
        times.append((time.perf_counter() - t) * 1000)
    return times, last


def sig(scores):
    return [(s, tuple((d["rule_id"], d["delta"]) for d in det)) for s, det in scores]


def main():
    E.rule_repo.load()
    eng = E.RecommendEngine(E.rule_repo)
    items = load_items()
    ctx = make_ctx()

    kept = []
    for facts in eng._iter_combos(items):
        if eng._reject_reason_from_facts(facts, ctx) is None:
            kept.append(eng._combo_from_facts(facts))
    print(f"KEPT={len(kept)} ITEMS={len(items)}")

    # baseline
    base_t, base = score_all(eng, kept, ctx)
    print(f"[A0 baseline]      ms={[round(x,1) for x in base_t]} median={statistics.median(base_t):.1f}")

    # 实验 A：id-memo 单品级纯函数
    _MEMO.clear()
    saved = patch_pure(PURE)
    try:
        memo_t, memo = score_all(eng, kept, ctx)
    finally:
        for n, f in saved.items(): setattr(E, n, f)
    print(f"[A1 id-memo]       ms={[round(x,1) for x in memo_t]} median={statistics.median(memo_t):.1f}")
    print(f"    结果逐字节一致 = {sig(base) == sig(memo)}  memo_entries={len(_MEMO)}")
    print(f"    收益 = {statistics.median(base_t)/statistics.median(memo_t):.2f}x")

    # 实验 B：颜色邻居 list -> set
    repo = eng.repo
    nb, ct = repo.color_neighbors, repo.color_contrasts
    repo.color_neighbors = {k: set(v) for k, v in nb.items()}
    repo.color_contrasts = {k: set(v) for k, v in ct.items()}
    try:
        b_t, b_res = score_all(eng, kept, ctx)
    finally:
        repo.color_neighbors, repo.color_contrasts = nb, ct
    print(f"[B  color list->set] ms={[round(x,1) for x in b_t]} median={statistics.median(b_t):.1f}")
    print(f"    结果逐字节一致 = {sig(base) == sig(b_res)}")

    # 实验 C：A + B 叠加
    _MEMO.clear()
    saved = patch_pure(PURE)
    repo.color_neighbors = {k: set(v) for k, v in nb.items()}
    repo.color_contrasts = {k: set(v) for k, v in ct.items()}
    try:
        c_t, c_res = score_all(eng, kept, ctx)
    finally:
        for n, f in saved.items(): setattr(E, n, f)
        repo.color_neighbors, repo.color_contrasts = nb, ct
    print(f"[C  A+B]           ms={[round(x,1) for x in c_t]} median={statistics.median(c_t):.1f}")
    print(f"    结果逐字节一致 = {sig(base) == sig(c_res)}")
    print(f"    总收益 = {statistics.median(base_t)/statistics.median(c_t):.2f}x")


if __name__ == "__main__":
    main()
