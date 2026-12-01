# -*- coding: utf-8 -*-
"""冷启动画像 + 可解释理由分块 专项验证（2026-11-24 Vivian 改动）。

验证点：
1. recommendation_profile 三种来源：feedback / cold_start / none
2. 有反馈画像时不混入 styles/衣橱推测
3. 冷启动权重真的进入 S003 打分（不是注释说的"只打破同分"）
4. _generate_reason 的 sections 按来源分块，空块被过滤，旧 points 保留
5. 真实衣橱跑通，reason 结构完整
"""
import sys, os, sqlite3
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.pop("DEEPSEEK_API_KEY", None)
os.environ.pop("ZHIPU_API_KEY", None)

from app import utils
from app.agent.engine import rule_repo, RecommendEngine, RecommendContext

rule_repo.load()
PASS, FAIL = [], []


def ck(name, cond, got=None):
    (PASS if cond else FAIL).append(name)
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond or got is None else f"  got={got}"))


def item(name, color, style, fabric="棉"):
    return {"category": "上装", "sub_category": "T恤", "name": name,
            "color": color, "style": style, "fabric": fabric,
            "warmth_level": 2, "formality_level": 2, "season": "四季",
            "fit_snug": "合身", "fit_silhouette": "常规"}


print("=" * 68)
print("1. recommendation_profile 三来源")
print("=" * 68)

p, src = utils.recommendation_profile({}, [], [])
ck("空输入 → none", src == "none" and p == {}, (src, p))

p, src = utils.recommendation_profile({}, ["简约", "运动", "  "], [])
ck("有 styles → cold_start", src == "cold_start", src)
ck("styles 各给 1.5", p.get("style") == {"简约": 1.5, "运动": 1.5}, p)
ck("空白 style 被跳过", "  " not in str(p), p)

fb = {"color": {"蓝": {"w": 4, "last": datetime.utcnow().isoformat(timespec="seconds")}}}
p, src = utils.recommendation_profile(fb, ["街头"], [item("a", "黑", "运动")])
ck("有反馈 → feedback", src == "feedback", src)
ck("反馈画像不混入 styles 推测", "街头" not in str(p), p)
ck("反馈画像不混入衣橱推测", list(p.get("color", {})) == ["蓝"], p)

closet = [item("a", "蓝", "简约"), item("b", "蓝", "简约"), item("c", "红", "休闲")]
p, src = utils.recommendation_profile({}, [], closet)
ck("重复属性(蓝×2)进冷启动", p.get("color", {}).get("蓝", 0) >= 1.2, p)
ck("单次属性(红×1)不进", "红" not in (p.get("color") or {}), p)
ck("重复 style 也进冷启动", p.get("style", {}).get("简约", 0) >= 1.2, p)
ck("冷启动权重上限 1.2", all(v <= 1.2 for vals in p.values() for v in vals.values()), p)

print()
print("=" * 68)
print("2. 冷启动权重真的进 S003")
print("=" * 68)

eng = RecommendEngine(rule_repo)
ctx_a = RecommendContext(user_id="u", occasion="日常", weather_temp=22.0,
                         user_profile={"style": {"简约": 1.5}}, profile_source="cold_start")
ctx_b = RecommendContext(user_id="u", occasion="日常", weather_temp=22.0,
                         user_profile={"style": {"运动": -1.5}}, profile_source="cold_start")
ctx_none = RecommendContext(user_id="u", occasion="日常", weather_temp=22.0)

scheme = {"items": [item("简约T", "白", "简约")],
          "colors": ["白"], "warmth": 0}
# 补齐引擎打分需要的字段
def mk_outfit(it):
    return {"items": [it], "colors": [it["color"]], "warmth": 0,
            "layers": set(), "styles": [it["style"]], "formal": 2,
            "fabric": "棉", "sub_cats": ["T恤"], "seasons": ["四季"]}

o_simple = mk_outfit(item("简约T", "白", "简约"))
o_sport = mk_outfit(item("运动T", "白", "运动"))
s_simple_a, _ = eng._score(o_simple, ctx_a)
s_simple_n, _ = eng._score(o_simple, ctx_none)
s_sport_b, _ = eng._score(o_sport, ctx_b)
s_sport_n, _ = eng._score(o_sport, ctx_none)
ck("命中 +1.5 权重 → 加分 0.6", abs((s_simple_a - s_simple_n) - 0.6) < 0.11,
   round(s_simple_a - s_simple_n, 2))
ck("命中 -1.5 权重 → 扣分 0.6", abs((s_sport_b - s_sport_n) + 0.6) < 0.11,
   round(s_sport_b - s_sport_n, 2))

print()
print("=" * 68)
print("3. sections 按来源分块")
print("=" * 68)

o_simple["score"], o_simple["score_details"] = eng._score(o_simple, ctx_none)
r_none = eng._generate_reason(o_simple, ctx_none)
ck("旧 points 仍在（兼容）", isinstance(r_none.get("points"), list) and len(r_none["points"]) > 0)
ck("none 来源无个性化块", not any(s["type"] == "personalization" for s in r_none["sections"]),
   [s["type"] for s in r_none["sections"]])

r_fb = eng._generate_reason(o_simple, ctx_a)  # profile_source=cold_start
ck("cold_start 有个性化块", any(s["type"] == "personalization" for s in r_fb["sections"]))
ck("cold_start 文案含低置信度说明",
   any("低置信度" in t for s in r_fb["sections"] if s["type"] == "personalization" for t in s["items"]))

ctx_fb = RecommendContext(user_id="u", occasion="日常", weather_temp=22.0, profile_source="feedback")
r_fb2 = eng._generate_reason(o_simple, ctx_fb)
ck("feedback 文案含历史反馈",
   any("历史反馈" in t for s in r_fb2["sections"] if s["type"] == "personalization" for t in s["items"]))
ck("有约束块", any(s["type"] == "constraints" for s in r_fb2["sections"]))
ck("空块被过滤", all(s["items"] for s in r_fb2["sections"]))
ck("加分块排除 S008 保暖",
   all("保暖" not in t for s in r_fb2["sections"] if s["type"] == "advantages" for t in s["items"]))

print()
print("=" * 68)
print("4. 真实衣橱跑通")
print("=" * 68)

con = sqlite3.connect(os.path.expanduser("~/.wardrobe/wardrobe.db"))
con.row_factory = sqlite3.Row
rows = con.execute("SELECT * FROM clothing_items WHERE user_id='u_699853bb'").fetchall()
items = [dict(r) for r in rows]
ck("衣橱有数据", len(items) > 20, len(items))

for label, styles in [("无填写", []), ("填写简约", ["简约"])]:
    prof, source = utils.recommendation_profile({}, styles, items)
    ctx = RecommendContext(user_id="u", occasion="日常", weather_temp=22.0,
                           user_profile=prof, profile_source=source)
    res = eng.recommend(ctx, items)
    tops = res["outfits"]
    ck(f"{label}: 出 3 套", len(tops) == 3, len(tops))
    ck(f"{label}: reason 带 sections",
       all(isinstance(o.get("reason"), dict) and "sections" in o["reason"] for o in tops))
    ck(f"{label}: 来源={source}", source in ("cold_start", "feedback"), source)

print()
print("=" * 68)
print(f"结果：{len(PASS)} PASS / {len(FAIL)} FAIL")
if FAIL:
    print("失败项：", FAIL)
    sys.exit(1)
