# -*- coding: utf-8 -*-
"""季节/配饰/内搭规则专项回归（2026-11-30 Vivian 反馈）。

复现两个真实事故：
1. 代表温度 22.5℃ / 最低 12℃ 时，吊带 + 围巾穿过全部过滤；
2. 第三套只有外套、没有内搭。

同时覆盖补充建议要求：丝巾归装饰型、降级替换不整组淘汰、
augment/refine 不得绕过硬过滤、空结果给具体兜底提示。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.pop("DEEPSEEK_API_KEY", None)
os.environ.pop("ZHIPU_API_KEY", None)

from app.agent.engine import (  # noqa: E402
    RecommendContext, RecommendEngine, rule_repo,
    _counts_for_warmth, _item_degrees,
)
from app.agent.llm import _build_reply_prompt  # noqa: E402
from app.schemas import WeatherInfo  # noqa: E402

PASS, FAIL = [], []


def ck(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("   " + str(detail)[:130] if detail else ""))


rule_repo.load()
eng = RecommendEngine(rule_repo)


def item(cat, name="", sub="", warmth=2, **kw):
    base = {
        "item_id": kw.pop("item_id", "x"),
        "category": cat,
        "name": name,
        "sub_category": sub,
        "color": kw.pop("color", ""),
        "fabric": kw.pop("fabric", ""),
        "fit_silhouette": "",
        "fit_snug": "",
        "warmth_level": warmth,
        "formality_level": kw.pop("formality", 3),
        "season": kw.pop("season", "四季"),
        "occasion": [],
        "image_url": "",
        "tags": [],
    }
    base.update(kw)
    return base


def outfit(items):
    return {
        "items": items,
        "fingerprint": "_".join(i["item_id"] for i in items),
        "categories": {i["category"] for i in items},
        "sub_categories": {i.get("sub_category", "") for i in items},
        "colors": [i.get("color", "") for i in items if i.get("color")],
    }


def ctx(temp=22.0, tmin=None, tmax=None, **kw):
    return RecommendContext(
        user_id="u", occasion=kw.pop("occasion", ""),
        weather_temp=temp, weather_temp_min=tmin, weather_temp_max=tmax,
        **kw,
    )


# ---------------------------------------------------------- A 复现截图事故
print("\n== A 复现：12℃ 吊带 + 围巾 ==")
camisole = item("上装", "黑色吊带", "吊带", 1, item_id="a1")
skirt = item("下装", "格纹短裙", "短裙", 2, item_id="a2")
shoe = item("鞋", "白色运动鞋", "运动鞋", 1, item_id="a3")
scarf = item("配饰", "羊毛围巾", "围巾", 3, item_id="a4")
bad = outfit([camisole, skirt, shoe, scarf])

ck("A1 代表22.5/最低12 → F017 拦掉吊带套",
   eng._reject_reason(bad, ctx(22.5, 12, 23)) == "F017",
   eng._reject_reason(bad, ctx(22.5, 12, 23)))

knit = item("上装", "米色针织衫", "针织衫", 3, item_id="b1")
pants = item("下装", "深灰长裤", "长裤", 2, item_id="b2")
shoe2 = item("鞋", "黑色皮鞋", "皮鞋", 1, item_id="b3")
res = eng.recommend(ctx(22.5, 12, 23), [camisole, skirt, shoe, scarf, knit, pants, shoe2])
out_names = [it.get("name") for o in res.get("outfits", []) for it in o.get("items", [])]
ck("A2 引擎 Top3 不再出现吊带", bool(res.get("outfits")) and not any("吊带" in (n or "") for n in out_names),
   out_names)

# ---------------------------------------------------------- B F017 阈值
print("\n== B F017 最低温阈值 ==")
ck("B1 最低15℃ → 禁吊带", eng._reject_reason(bad, ctx(22, 15)) == "F017")
ck("B2 最低15.1℃ → 不再因 F017 禁吊带", eng._reject_reason(bad, ctx(22, 15.1)) != "F017")

tee = item("上装", "白色短袖T恤", "短袖", 2, item_id="c1")
tee_outfit = outfit([tee, pants, shoe2])
ck("B3 最低10℃ → 禁短袖", eng._reject_reason(tee_outfit, ctx(12, 10)) == "F017")
ck("B4 最低10.1℃ → 不再因 F017 禁短袖", eng._reject_reason(tee_outfit, ctx(12, 10.1)) != "F017")
ck("B5 无最低温字段 → 回落代表温度12℃仍禁吊带",
   eng._reject_reason(bad, ctx(12, None)) == "F017")

# ---------------------------------------------------------- C F018 配饰分类
print("\n== C F018 配饰温度分类 ==")
silk = item("配饰", "真丝丝巾", "丝巾", 3, item_id="d1")
ck("C1 围巾计入保暖且=3℃", _counts_for_warmth(scarf) and _item_degrees(scarf) == 3.0)
ck("C2 丝巾不计保暖、不再算3℃", not _counts_for_warmth(silk) and _item_degrees(silk) != 3.0)
warm_day = outfit([tee, pants, shoe2, scarf])
ck("C3 最低22℃ + 围巾 → F018", eng._reject_reason(warm_day, ctx(22, 22)) == "F018")
ck("C4 最低12℃ + 围巾 → 非F018", eng._reject_reason(bad, ctx(22, 12)) != "F018")
ck("C5 丝巾任何温度都非F018",
   eng._reject_reason(outfit([tee, pants, shoe2, silk]), ctx(22, 22)) != "F018")

# ---------------------------------------------------------- D F019 降级替换
print("\n== D F019 降级替换（不整组淘汰） ==")
mix = outfit([tee, pants, shoe2, scarf])
ck("D1 短袖+围巾 → 原因码 F019", eng._reject_reason(mix, ctx(19, 19)) == "F019")
res2 = eng.recommend(ctx(19, 19), [tee, pants, shoe2, scarf])
names2 = [it.get("name") for o in res2.get("outfits", []) for it in o.get("items", [])]
ck("D2 降级后保留短袖+Pants，不再有围巾",
   bool(res2.get("outfits")) and any("短袖" in (n or "") for n in names2)
   and not any("围巾" in (n or "") for n in names2), names2)
pts = [p.get("text", "") for o in res2.get("outfits", []) for p in o.get("reason", {}).get("points", [])]
ck("D3 理由如实说明摘掉了什么", any("去掉" in p and "围巾" in p for p in pts), pts[:3])

# ---------------------------------------------------------- E F020 内搭
print("\n== E F020 外套必须有内搭 ==")
coat = item("外套", "米色风衣", "风衣", 4, item_id="e1")
ck("E1 外套+下装+鞋无内搭 → F020",
   eng._reject_reason(outfit([coat, pants, shoe2]), ctx(15, 15)) == "F020")
fake_top = item("上装", "黑色羽绒服", "上装", 5, item_id="e2")
ck("E2 被标成上装的外套不能顶替内搭 → F020",
   eng._reject_reason(outfit([fake_top, pants, shoe2]), ctx(5, 5)) == "F020")
ck("E3 外套+上装+下装+鞋 → 非F020",
   eng._reject_reason(outfit([coat, knit, pants, shoe2]), ctx(15, 15)) != "F020")
onesie = item("连衣裙", "牛仔连体衣", "连体衣", 3, item_id="e3")
ck("E4 连体衣算自带内搭，不误杀",
   eng._reject_reason(outfit([coat, onesie, shoe2]), ctx(15, 15)) != "F020")
suit = item("套装", "西装套装", "套装", 3, item_id="e4")
ck("E5 套装算自带内搭，不误杀",
   eng._reject_reason(outfit([coat, suit, shoe2]), ctx(15, 15)) != "F020")

# ---------------------------------------------------------- F 兜底提示
print("\n== F 空结果兜底提示 ==")
# 枚举层不产生「外套+下装+鞋」，用被标成上装的外套复现「只有外套没内搭」
r3 = eng.recommend(ctx(5, 5), [fake_top, pants, shoe2])
ck("F1 缺内搭 → 提示点名内搭+建议添加",
   "内搭" in r3.get("reason", "") and "建议" in r3.get("reason", ""), r3.get("reason"))
r4 = eng.recommend(ctx(12, 12), [camisole, skirt, shoe])
ck("F2 全是夏装 → 提示点名夏装/最低温",
   ("夏装" in r4.get("reason", "") or "最低温" in r4.get("reason", "")), r4.get("reason"))
black_top = item("上装", "黑T", "T恤", 2, color="黑", item_id="f1")
black_pants = item("下装", "黑裤", "长裤", 2, color="黑", item_id="f2")
r5 = eng.recommend(ctx(22, 22, constraints={"exclude_colors": ["黑"]}),
                   [black_top, black_pants, shoe2])
ck("F3 排除色过多 → 提示点名排除颜色",
   "排除的颜色" in r5.get("reason", ""), r5.get("reason"))

# ---------------------------------------------------------- G augment/refine 过滤
print("\n== G augment/refine 不得绕过硬过滤 ==")
base = [tee.copy(), pants.copy(), shoe2.copy()]
for it in base:
    it["item_id"] = "g_" + it["item_id"]
gctx = ctx(19, 19)
a_scarf = eng.augment(base, "配饰", base + [scarf.copy()], gctx)
ck("G1 augment 加围巾被 F019 拦下", a_scarf.get("outfit") is None, a_scarf.get("reason"))
a_silk = eng.augment(base, "配饰", base + [silk.copy()], gctx)
ck("G2 augment 加丝巾可通过", a_silk.get("outfit") is not None, a_silk.get("reason"))

thick = item("上装", "厚羊毛衫", "毛衣", 5, item_id="g_thick")
rbase = [thick, pants.copy(), shoe2.copy()]
cold = ctx(12, 12)
r_refine_bad = eng.refine(rbase, "上装", rbase + [camisole.copy(), thick.copy()], cold)
ck("G3 refine 把厚衫换成吊带被 F017 拦下",
   r_refine_bad.get("outfit") is None, r_refine_bad.get("reason"))
alt = item("上装", "另一件厚毛衣", "毛衣", 5, item_id="g_alt")
r_refine_ok = eng.refine(rbase, "上装", rbase + [camisole.copy(), alt], cold)
ck("G4 refine 换成另一件厚衫可通过", r_refine_ok.get("outfit") is not None,
   r_refine_ok.get("reason"))

# ---------------------------------------------------------- H 数据链路 + Prompt
print("\n== H 温差进数据链路与提示词 ==")
w = WeatherInfo(city="福州", temp=22.5, temp_min=12, temp_max=23)
ck("H1 WeatherInfo 接收 temp_min/temp_max",
   w.temp_min == 12 and w.temp_max == 23)
c = ctx(22.5, 12, 23)
ck("H2 RecommendContext 携带温差",
   c.weather_temp_min == 12 and c.weather_temp_max == 23)
prompt = _build_reply_prompt("今天穿什么", {"city": "福州", "temp": 22.5, "temp_min": 12, "temp_max": 23}, [])
ck("H3 提示词写入最低温/最高温", "最低 12°C" in prompt and "最高 23°C" in prompt, prompt[:200])
ck("H4 提示词写入季节约束", "禁止把吊带" in prompt and "外套" in prompt and "丝巾" in prompt)

print("\n" + "=" * 64)
print(f"结果：PASS={len(PASS)}  FAIL={len(FAIL)}")
if FAIL:
    print("失败项：" + "、".join(FAIL))
raise SystemExit(1 if FAIL else 0)
