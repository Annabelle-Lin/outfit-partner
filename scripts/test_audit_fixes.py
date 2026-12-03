# -*- coding: utf-8 -*-
"""7 项审计问题的回归锁（2026-11-30）。

对应 docs/AI对话测试报告_2026-11-30.md 的优先级清单：
  P0-1 旅游裸问被判域外
  P0-2 运动场景推牛仔夹克/针织开衫/百褶裙/乐福鞋
  P1-3 改单品文案与结果脱节
  P1-4 17-20℃ 推大衣/冲锋衣
  P1-5 面试出现 FL=2 与帽子
  P2-6 风格一致性（鞋履调性）
  P2-7 实时天气最低温竞态（缺 min 时同步补取）

不污染真实库；只测引擎与纯函数，天气竞态用 monkeypatch 验证分支。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.pop("DEEPSEEK_API_KEY", None)
os.environ.pop("ZHIPU_API_KEY", None)

from app.api.chat import (  # noqa: E402
    _is_pure_travel_short, _detect_other_name_call, _detect_refine, _classify_intent_rules,
)
from app.agent.llm import (  # noqa: E402
    _claim_swap_not_in_outfits, _unsupported_action_claim, _parse_slots,
)
from app.agent.engine import rule_repo, RecommendEngine, RecommendContext  # noqa: E402
from app.db import SessionLocal, ClothingItem  # noqa: E402

rule_repo.load()
ENGINE = RecommendEngine(rule_repo)
PASS, FAIL = [], []


def ck(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   {str(detail)[:100]}" if detail else ""))


def load_items():
    db = SessionLocal()
    out = [{
        "item_id": i.item_id, "name": i.name, "category": i.category,
        "sub_category": i.sub_category, "color": i.color,
        "color_brightness": i.color_brightness, "season": i.season,
        "fit_snug": i.fit_snug, "fit_silhouette": i.fit_silhouette,
        "fabric": i.fabric, "style": i.style, "occasion": i.occasion or [],
        "warmth_level": i.warmth_level, "formality_level": i.formality_level,
        "tags": i.tags or [],
    } for i in db.query(ClothingItem).filter(ClothingItem.user_id == "u_699853bb").all()]
    db.close()
    return out


ITEMS = load_items()
BY_ID = {it["item_id"]: it for it in ITEMS}

print("=" * 72)
print("P0-1  旅游裸问不再被判域外")
print("=" * 72)
for text in ("旅游", "想去旅游", "看演唱会", "我想去旅行", "周末去玩", "出差", "聚会"):
    ck(f"放行纯出行「{text}」", _is_pure_travel_short(text))
for text in ("旅游攻略怎么写", "推荐旅游目的地", "哪里好玩", "旅游地景点介绍", "明天去厦门玩3天"):
    ck(f"不放行域外「{text}」", not _is_pure_travel_short(text))
# 真凶路径：4 字纯出行句被 _detect_other_name_call 误判「喊别的名字」→ off_topic
for text in ("想去旅游", "看演唱会", "旅游"):
    ck(f"「{text}」不被误判呼唤名字", not _detect_other_name_call(text))
for text in ("小米", "小冻", "李教授"):
    ck(f"「{text}」仍是呼唤名字", _detect_other_name_call(text))

print()
print("=" * 72)
print("P0-2  运动场景不再推非运动单品")
print("=" * 72)
ctx_sport = RecommendContext(user_id="u", occasion="运动",
                             weather_temp=22, weather_temp_min=18, weather_temp_max=24)
outs = ENGINE.recommend(ctx_sport, ITEMS).get("outfits", [])
ck("运动场景有候选", len(outs) >= 1, f"count={len(outs)}")
bad_sport = ("牛仔夹克", "针织开衫", "百褶裙", "乐福鞋", "皮鞋", "凉鞋", "毛衣", "大衣")
for o in outs:
    names = [BY_ID.get(i["item_id"], {}).get("name", "") for i in o["items"]]
    ck("运动无" + "/".join(bad_sport), not any(any(b in n for b in bad_sport) for n in names), names)

print()
print("=" * 72)
print("P1-3  文案声称换单品但方案没有 → 拦截")
print("=" * 72)
outs_p = [{"items": [{"name": "黑色皮鞋"}, {"name": "白色T恤"}]}]
ck("拦「换成靴子」幻觉", _claim_swap_not_in_outfits("第二套换成靴子没问题", outs_p))
ck("拦「换成红色大衣」幻觉", _claim_swap_not_in_outfits("已换成红色大衣", outs_p))
ck("放行真实「换成皮鞋」", not _claim_swap_not_in_outfits("已经换成皮鞋了", outs_p))
ck("放行无换单品声称", not _claim_swap_not_in_outfits("这套很适合通勤", outs_p))

print()
print("=" * 72)
print("P1-4  17-20℃ 不推大衣/冲锋衣")
print("=" * 72)
for temp, tmin, tmax in ((17.5, 12, 23), (20, 16, 24)):
    o = ENGINE.recommend(RecommendContext(user_id="u", occasion="日常", weather_temp=temp,
                         weather_temp_min=tmin, weather_temp_max=tmax), ITEMS).get("outfits", [])
    names = [BY_ID.get(i["item_id"], {}).get("name", "") for out in o for i in out["items"]]
    ck(f"{temp}℃ 无大衣/棉服/冲锋衣", not any(any(b in n for b in ("大衣", "棉服", "冲锋衣", "羽绒服")) for n in names), names[:5])

print()
print("=" * 72)
print("P1-5  面试无 FL≤2 单品与帽子")
print("=" * 72)
o = ENGINE.recommend(RecommendContext(user_id="u", occasion="面试", weather_temp=22,
                     weather_temp_min=18, weather_temp_max=24), ITEMS).get("outfits", [])
ck("面试有候选", len(o) >= 1, f"count={len(o)}")
for out in o:
    items = [BY_ID.get(i["item_id"], {}) for i in out["items"]]
    ck("面试无 FL≤2", all((it.get("formality_level") or 0) > 2 for it in items),
       [(it.get("name"), it.get("formality_level")) for it in items])
    ck("面试无帽子", not any("帽" in str(it.get("name") or "") or "帽" in str(it.get("sub_category") or "") for it in items))

print()
print("=" * 72)
print("P2-6  鞋履调性罚分生效")
print("=" * 72)
def mk(name, cat, sub, fl, fabric=""):
    return {"name": name, "category": cat, "sub_category": sub,
            "formality_level": fl, "fabric": fabric, "item_id": name}

cases = [
    ("正装上运动鞋", [mk("西装外套", "外套", "西装外套", 4), mk("西裤", "下装", "西裤", 4),
                  mk("运动鞋", "鞋", "运动鞋", 2)], True),
    ("休闲装上皮鞋", [mk("浅蓝衬衫", "上衣", "衬衫", 4, "棉"), mk("运动裤", "下装", "运动裤", 1),
                  mk("黑皮鞋", "鞋", "皮鞋", 3)], True),
    ("冲锋衣配拖鞋", [mk("白冲锋衣", "外套", "冲锋衣", 3, "化纤"), mk("白T", "上衣", "T恤", 2),
                  mk("灰拖鞋", "鞋", "拖鞋", 1)], True),
    ("协调通勤不罚", [mk("衬衫", "上衣", "衬衫", 4), mk("西裤", "下装", "西裤", 4),
                   mk("皮鞋", "鞋", "皮鞋", 3)], False),
]
for name, items, should_penalize in cases:
    delta, _ = ENGINE._visual_v005({"items": items})
    ck(f"{name}: {'罚' if should_penalize else '不罚'}", (delta < 0) == should_penalize, delta)

print()
print("=" * 72)
print("P2-7  缺最低温时同步补取（用 monkeypatch 验分支）")
print("=" * 72)
import app.api.chat as chat_mod
class FakeSession:
    session_id = "s_fake"
    weather_city = "厦门"
    weather_temp = 22.0
    weather_temp_min = None
    weather_temp_max = None
    weather_rain = "未知"
    weather_rain_prob = None
    weather_source = "realtime"
class FakeUser:
    city = "厦门"
chat_mod._WEATHER_REFRESH_CACHE.clear()
called = {"n": 0}
def fake_fetch(city):
    called["n"] += 1
    return {"city": city, "temp": 22.9, "temp_min": 11.9, "temp_max": 23.0,
            "rain": "无降雨", "rain_probability": 0, "source": "open-meteo"}
orig = chat_mod._fetch_weather
chat_mod._fetch_weather = fake_fetch
try:
    s = FakeSession()
    chat_mod._refresh_session_weather(None, s, FakeUser())
    ck("缺 min 时同步取天气", called["n"] == 1, called)
    ck("最低温被补齐", s.weather_temp_min == 11.9 and s.weather_temp_max == 23.0,
       (s.weather_temp_min, s.weather_temp_max))
    # 已有 min/max 且缓存命中 → 直接用缓存，不取天气
    from datetime import datetime
    called["n"] = 0
    s3 = FakeSession()
    s3.weather_temp_min = 12.0
    s3.weather_temp_max = 23.0
    chat_mod._WEATHER_REFRESH_CACHE[s3.session_id] = (
        datetime.now(), "厦门", 22.0, "未知", None, "realtime", 12.0, 23.0)
    chat_mod._refresh_session_weather(None, s3, FakeUser())
    ck("已有 min/max 且缓存命中不取天气", called["n"] == 0, called)
finally:
    chat_mod._fetch_weather = orig

print()
print("=" * 72)
print("P1-8  点名具体单品（毛线帽）的微调不再退化成重新推荐")
print("=" * 72)
phrases = (
    ("第一套不错，但是西装配毛线帽总感觉有点怪怪的", 1),
    ("毛线帽怪怪的", None),
    ("把毛线帽换掉", None),
    ("把毛线帽换成其他配饰", None),
)
for text, idx in phrases:
    info = _detect_refine(text)
    ck(f"识别微调「{text}」", info is not None, info)
    ck(f"  定位帽子子类", bool(info) and info.get("sub_category") == "帽子", info)
    ck(f"  带出点名单品", bool(info) and info.get("name_hint") == "毛线帽", info)
    ck(f"  套号解析={idx}", bool(info) and info.get("index") == idx, info)
    ck(f"  不再被判成锁定/推荐", _classify_intent_rules(text) == "refine",
       _classify_intent_rules(text))
# 泛类词不应该被当成 name_hint（「黑色毛线帽」不含「帽子」）
ck("泛类词「帽子」不带 name_hint",
   (_detect_refine("这帽子不太搭") or {}).get("name_hint") is None)
# 引擎：点名换帽子时，同套里的围巾等其他配饰必须保留
ctx_hat = RecommendContext(user_id="u", occasion="日常",
                           weather_temp=12, weather_temp_min=8, weather_temp_max=16)
# 用原始 ITEMS 还原基底：推荐响应经 _to_response 裁剪，不带 sub_category，
# 而下面的构造必须按最小品类去重。
base = [BY_ID[o["item_id"]] for o in ENGINE.recommend(ctx_hat, ITEMS)["outfits"][0]["items"]]
beanie = BY_ID.get("i_fa20c59867")
scarf = BY_ID.get("i_00ea3260db")
if beanie and scarf:
    # Top3 允许随引擎策略变化：基底可能已自带另一顶帽子/另一条围巾。
    # 先按最小品类清掉这两类，再放入本用例指定的帽子与围巾；否则构造出
    # 「一套两条围巾」的非法基底，测的就不是点名替换逻辑了。
    base = [i for i in base if i.get("sub_category") not in ("帽子", "围巾")]
    base += [beanie, scarf]
    res = ENGINE.refine(base, "配饰", ITEMS, ctx_hat,
                        sub_category="帽子", name_hint="毛线帽")
    ck("点名替换有结果", bool(res.get("outfit")), res.get("reason"))
    if res.get("outfit"):
        new_names = [i.get("name") for i in res["outfit"]["items"]]
        ck("只拿掉毛线帽", res.get("from_name") == beanie["name"], res.get("from_name"))
        ck("换成另一顶帽子", "帽" in str(res.get("to_name") or ""), res.get("to_name"))
        ck("围巾等其他配饰保留", scarf["name"] in new_names, new_names)
        ck("其余单品一件不少", len(res["outfit"]["items"]) == len(base),
           (len(base), len(res["outfit"]["items"])))

print()
print("=" * 72)
print("P1-9  文案动作声称必须有执行事实支撑")
print("=" * 72)
for text in ("已经换成皮鞋了", "我给你换了双靴子", "已添加一顶帽子",
             "把围巾换成了丝巾", "已经去掉了外套"):
    ck(f"拦完成态声称「{text}」", _unsupported_action_claim(text))
for text in ("建议把鞋换成靴子", "换成靴子会更利落", "这套很适合通勤",
             "如果换成黑色会怎样"):
    ck(f"放行非声称「{text}」", not _unsupported_action_claim(text))

print()
print("=" * 72)
print("P1-10  结构化槽位白名单")
print("=" * 72)
slots = _parse_slots({"index": "2", "target_ref": "  黑色毛线帽 ",
                      "to_ref": None, "color": "黑", "days": 3,
                      "city": "厦门", "bad": "x"})
ck("索引转整数", slots.get("index") == 2, slots)
ck("字符串去空格", slots.get("target_ref") == "黑色毛线帽", slots)
ck("空值丢弃", "to_ref" not in slots, slots)
ck("未知键丢弃", "bad" not in slots, slots)
ck("天数/城市保留", slots.get("days") == 3 and slots.get("city") == "厦门", slots)
ck("非法索引丢弃", "index" not in _parse_slots({"index": 9}))

print()
print("=" * 72)
print(f"结果：PASS={len(PASS)}  FAIL={len(FAIL)}")
print("=" * 72)
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  -", f)
raise SystemExit(1 if FAIL else 0)
