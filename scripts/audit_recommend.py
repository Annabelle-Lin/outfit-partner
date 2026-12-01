# -*- coding: utf-8 -*-
"""穿搭合理性 + 时尚感审计（只读，不改库、不改业务代码）。

用真实衣橱（u_699853bb，76 件）直接驱动推荐引擎，覆盖：
  1. 温度与季节（复现 12~23℃ 吊带+围巾 bug、极寒、酷暑、雨天）
  2. 场合（通勤/面试/运动/休闲）
  3. 配饰温度分类（丝巾 vs 围巾）
  4. 外套必须有内搭
  5. 排除色、临时偏好
  6. Top3 多样性与时尚感（配色/材质/风格/正式度冲突）

输出每套的单品明细与理由，供人工判读。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.pop("DEEPSEEK_API_KEY", None)
os.environ.pop("ZHIPU_API_KEY", None)

from app.agent.engine import rule_repo, RecommendEngine, RecommendContext  # noqa: E402
from app.db import SessionLocal, ClothingItem  # noqa: E402

rule_repo.load()
ENGINE = RecommendEngine(rule_repo)

db = SessionLocal()
ITEMS = [{
    "item_id": i.item_id, "name": i.name, "category": i.category,
    "sub_category": i.sub_category, "color": i.color,
    "color_brightness": i.color_brightness, "season": i.season,
    "fit_snug": i.fit_snug, "fit_silhouette": i.fit_silhouette,
    "fabric": i.fabric, "style": i.style, "occasion": i.occasion or [],
    "warmth_level": i.warmth_level, "formality_level": i.formality_level,
    "tags": i.tags or [],
} for i in db.query(ClothingItem).filter(ClothingItem.user_id == "u_699853bb").all()]
db.close()
BY_ID = {it["item_id"]: it for it in ITEMS}

print(f"衣橱件数 = {len(ITEMS)}")


def run(title, **ctx_kw):
    ctx = RecommendContext(user_id="u_699853bb", **ctx_kw)
    res = ENGINE.recommend(ctx, ITEMS)
    outs = res.get("outfits", [])
    print("\n" + "=" * 78)
    print(f"【{title}】  {ctx_kw}")
    print("=" * 78)
    if not outs:
        print("  !! 空结果：", res.get("reason", "")[:150])
        return []
    for n, o in enumerate(outs, 1):
        print(f"  Top{n}  主分={o['score']}  rank={round(ENGINE._rank_score(o), 2)}")
        for it in o["items"]:
            d = BY_ID.get(it["item_id"], {})
            print(f"     - {str(d.get('name'))[:20]:22} [{d.get('category')}/{d.get('sub_category')}] "
                  f"色={d.get('color')} 暖={d.get('warmth_level')} 正式={d.get('formality_level')} "
                  f"季={d.get('season')} 料={d.get('fabric')} 风格={d.get('style')}")
        rs = o.get("reason", {})
        print("     理由:", str(rs.get("summary", ""))[:120])
    return outs


def flag(outs, cond, msg):
    hit = [i + 1 for i, o in enumerate(outs) if cond(o)]
    print(f"  >>> {'⚠ 命中' if hit else '✓ 未命中'}: {msg}" + (f"  Top{hit}" if hit else ""))


def has_sub(o, subs):
    return any((BY_ID.get(i["item_id"], {}).get("sub_category")) in subs for i in o["items"])


def has_name(o, kws):
    return any(any(k in str(BY_ID.get(i["item_id"], {}).get("name") or "") for k in kws)
               for i in o["items"])


# ---------- 1. 温度与季节 ----------
# 复现截图：最低 12 / 最高 23，代表温度取均温 17.5
o1 = run("S1 12~23℃ 日常（复现截图场景）",
         occasion="日常", weather_temp=17.5, weather_temp_min=12, weather_temp_max=23)
flag(o1, lambda o: has_sub(o, {"吊带", "背心", "短裤", "凉鞋"}), "低温出现夏装")
flag(o1, lambda o: has_sub(o, {"围巾", "手套"}) and has_sub(o, {"吊带", "短袖", "T恤"}), "保暖配饰+夏装")
flag(o1, lambda o: has_name(o, ("外套", "大衣", "风衣", "夹克", "羽绒服", "西装"))
     and not has_sub(o, {"打底衫", "T恤", "衬衫", "毛衣", "针织衫", "卫衣", "Polo衫", "连衣裙"}),
     "有外套无内搭")

run("S2 3~8℃ 严寒 通勤", occasion="通勤", weather_temp=5.5, weather_temp_min=3, weather_temp_max=8)
run("S3 29~34℃ 酷暑 休闲", occasion="休闲", weather_temp=31, weather_temp_min=29, weather_temp_max=34)
run("S4 18~25℃ 雨天通勤", occasion="通勤", weather_temp=21.5, weather_temp_min=18,
    weather_temp_max=25, weather_rain="小雨", weather_rain_prob=80)

# ---------- 2. 场合 ----------
o5 = run("S5 面试 22℃", occasion="面试", weather_temp=22, weather_temp_min=18, weather_temp_max=24)
flag(o5, lambda o: has_sub(o, {"拖鞋", "卫衣", "运动裤", "短裤"}), "正式场合出现强休闲单品")

run("S6 运动 22℃", occasion="运动", weather_temp=22, weather_temp_min=18, weather_temp_max=24)
run("S7 约会 15~22℃", occasion="约会", weather_temp=18.5, weather_temp_min=15, weather_temp_max=22)

# ---------- 3. 排除色 ----------
o8 = run("S8 排除黑色 20℃", occasion="日常", weather_temp=20, weather_temp_min=16,
         weather_temp_max=24, constraints={"exclude_colors": ["黑"]})
flag(o8, lambda o: any((BY_ID.get(i["item_id"], {}).get("color") or "") == "黑" for i in o["items"]),
     "排除黑色后仍出现黑色单品")

# ---------- 4. 配饰温度分类 ----------
o9 = run("S9 26℃ 高温禁止保暖配饰", occasion="日常", weather_temp=26,
         weather_temp_min=22, weather_temp_max=29)
flag(o9, lambda o: has_sub(o, {"围巾", "手套", "帽子"}), "≥22℃ 仍出现保暖配饰")

print("\n审计完成（未修改任何业务数据）")
