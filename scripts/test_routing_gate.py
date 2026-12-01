# -*- coding: utf-8 -*-
"""意图路由三层门控回归门禁（2026-12-02，Vivian 拍板方案）。

固化 13 问测试暴露的三条误判 + 一条慢路径：
  Q5「我适合穿什么大衣」   → 选款咨询，不能反问场合、不能出整套卡片；
  Q7「给我搭配一套煎饼」   → 非服饰宾语，短路必须取消，交回分类器裁决；
  Q13「给我男朋友搭配一套衣服」→ 第三方对象，衣橱只属于当前用户；
  Q2「后天去北京出差」     → 出发日期与持续天数拆分、总时限下传、诊断不污染会话。

设计原则（按 Vivian 2026-12-02 修正）：
  - L1 只负责「取消短路」，不承担最终语义判断；
  - L2 是高精度本地规则层，模糊表达一律回退 LLM；
  - L3 准入必须「明确服饰/衣橱实体 AND 搭配诉求」同时成立；
  - 新增 action 的语义由本地层定义，不依赖 LLM 输出新标签。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_routing_gate.py
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "test_routing_gate.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.db import SessionLocal, init_db, User, ClothingItem  # noqa: E402
from app.api import chat as C  # noqa: E402
from app.security import issue_token  # noqa: E402

PASS, FAIL = [], []


def ck(name: str, cond: bool, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name
          + (f"   {str(detail)[:150]}" if detail else ""))


def fn(name):
    """安全取新函数：缺失时该条测试红，而不是整脚本 ImportError。"""
    return getattr(C, name, None)


print("=" * 72)
print("L1-A  第三方对象归属（Q13 及变体）")
print("=" * 72)

detect_third = fn("_detect_third_party")
ck("存在 _detect_third_party 判定层", callable(detect_third))
if callable(detect_third):
    for text in ("给我男朋友搭配一套衣服吧！", "给女朋友搭一套通勤穿搭",
                 "帮我同事搭一套衣服", "给孩子搭一套", "替我妈搭一套衣服"):
        ck(f"「{text}」识别为第三方", bool(detect_third(text)), detect_third(text))
    for text in ("给我搭一套衣服", "我自己搭一套", "我想学怎么给女朋友搭衣服",
                 "今天穿什么"):
        ck(f"「{text}」不是第三方物件请求", not detect_third(text), detect_third(text))

print()
print("=" * 72)
print("L1-B  宾语非服饰（Q7 及变体）：只取消短路，不做终判")
print("=" * 72)

gate_l1 = fn("_gate_l1_safe")
ck("存在 _gate_l1_safe 判定层", callable(gate_l1))
if callable(gate_l1):
    for text in ("给我搭配一套煎饼", "帮我搭一套菜谱", "搭配一杯咖啡",
                 "给我男朋友搭配一套衣服吧！", "小燕子，穿花衣",
                 "一千以后，世界早已没有我"):
        ck(f"「{text}」取消短路", gate_l1(text) is False, gate_l1(text))
    for text in ("给我搭一套衣服", "明天穿什么？", "衣橱里搭一套",
                 "后天我要去北京出差，应该穿什么？"):
        ck(f"「{text}」不误拦", gate_l1(text) is True, gate_l1(text))

print()
print("=" * 72)
print("L2  高精度本地规则层：选款咨询 / 要方案 / 模糊回退")
print("=" * 72)

gate_type = fn("_gate_task_type")
ck("存在 _gate_task_type 判定层", callable(gate_type))
if callable(gate_type):
    for text in ("我适合穿什么大衣？", "小个子怎么选大衣？",
                 "什么版型的西装适合我", "适合我的大衣长度"):
        ck(f"「{text}」→ selection_advice", gate_type(text) == "selection_advice",
           gate_type(text))
    for text in ("给我搭一套衣服", "衣橱里搭一套", "帮我搭一套通勤穿搭"):
        ck(f"「{text}」→ outfit_from_wardrobe",
           gate_type(text) == "outfit_from_wardrobe", gate_type(text))
    for text in ("明天穿什么？", "最近穿啥好", "推荐"):
        ck(f"「{text}」模糊回退（空串）", gate_type(text) == "", gate_type(text))

print()
print("=" * 72)
print("L3  短路准入：实体 AND 搭配诉求同时成立")
print("=" * 72)

for text in ("给我搭一套衣服", "衣橱里搭一套", "帮我搭一套通勤穿搭"):
    ck(f"「{text}」仍可短路", C._fast_recommend(text) is True, C._fast_recommend(text))
for text in ("搭一套", "穿什么", "给我搭配一套煎饼", "我适合穿什么大衣？",
             "给我男朋友搭配一套衣服吧！", "小燕子，穿花衣"):
    ck(f"「{text}」不再短路", C._fast_recommend(text) is False, C._fast_recommend(text))

print()
print("=" * 72)
print("Q13  最终产品行为：第三方不使用当前衣橱")
print("=" * 72)

extract_offset = fn("_extract_departure_offset")
extract_days = fn("_extract_travel_days")

print()
print("=" * 72)
print("Q2  出发日期 / 持续天数拆分")
print("=" * 72)

ck("存在 _extract_departure_offset", callable(extract_offset))
if callable(extract_offset):
    for text, want in (("后天我要去北京出差，应该穿什么？", 2),
                       ("明天去上海出差穿什么", 1),
                       ("今天去厦门玩穿什么", 0),
                       ("大后天去北京出差三天", 3),
                       ("下周去广州出差穿什么", None)):
        ck(f"「{text}」出发偏移={want}", extract_offset(text) == want,
           extract_offset(text))
ck("「后天去北京出差」未说天数 → 只取首日 1 天",
   C._extract_travel_days("后天我要去北京出差，应该穿什么？") == 1,
   C._extract_travel_days("后天我要去北京出差，应该穿什么？"))
ck("「出差3天」仍识别为 3 天",
   C._extract_travel_days("后天去北京出差3天穿什么") == 3,
   C._extract_travel_days("后天去北京出差3天穿什么"))
ck("「玩一周」仍识别为 7 天",
   C._extract_travel_days("周末去厦门玩一周穿什么") == 7,
   C._extract_travel_days("周末去厦门玩一周穿什么"))

import inspect  # noqa: E402
sig = inspect.signature(C._fetch_forecast)
ck("_fetch_forecast 支持剩余时限下传", "timeout" in sig.parameters, str(sig))

print()
print("=" * 72)
print("端到端：隔离库 + 无 key（本地规则层必须独立生效）")
print("=" * 72)

init_db()
UID = "route_gate_u"
db = SessionLocal()
db.add(User(user_id=UID, nickname="路由测试", city="厦门", gender="female"))
for i, (name, cat, sub, color) in enumerate((
        ("黑色长袖衬衫", "上装", "衬衫", "黑"),
        ("米色针织开衫", "上装", "针织衫", "米"),
        ("深蓝直筒牛仔裤", "下装", "牛仔裤", "蓝"),
        ("卡其色阔腿裤", "下装", "西裤", "卡其"),
        ("黑色乐福鞋", "鞋", "乐福鞋", "黑"),
        ("黑色托特包", "配饰", "包包", "黑"),
        ("米色长款大衣", "外套", "大衣", "米"),
        ("黑色短款大衣", "外套", "大衣", "黑"))):
    db.add(ClothingItem(item_id=f"rg_i{i}", user_id=UID, name=name,
                        category=cat, sub_category=sub, color=color,
                        color_brightness="暗色" if color == "黑" else "亮色",
                        season="四季", warmth_level=3, formality_level=3,
                        style="简约", occasion=["通勤"], fabric="棉"))
db.commit()
db.close()

HDR = {"Authorization": "Bearer " + issue_token(UID)}
TEST_WEATHER = {"city": "厦门", "temp": 22.0, "temp_min": 15.0, "temp_max": 25.0,
                "rain": "无降雨", "rain_probability": 0, "source": "open-meteo"}

with TestClient(app) as client:
    sid = client.post("/api/v1/chat/session",
                      json={"user_id": UID, "weather": TEST_WEATHER},
                      headers=HDR).json()["data"]["session_id"]

    # Q13：明确最终行为，不能拿当前衣橱给第三方搭
    r = client.post(f"/api/v1/chat/{sid}/message",
                    json={"action": "auto",
                          "payload": {"text": "给我男朋友搭配一套衣服吧！"}},
                    headers=HDR).json().get("data") or {}
    ck("Q13 action=third_party_wardrobe",
       r.get("action") == "third_party_wardrobe", r.get("action"))
    ck("Q13 不出卡片", len(r.get("outfits") or []) == 0, len(r.get("outfits") or []))
    _c13 = r.get("content") or ""
    ck("Q13 说明衣橱只属于本人", "你的衣橱" in _c13 or "只属于你" in _c13, _c13[:160])
    ck("Q13 给下一步（通用建议 / 邀请建资料）",
       "通用建议" in _c13 or "建立" in _c13, _c13[:160])

    # Q5：选款咨询，不能反问场合、不能出整套卡片
    r5 = client.post(f"/api/v1/chat/{sid}/message",
                     json={"action": "auto",
                           "payload": {"text": "我适合穿什么大衣？"}},
                     headers=HDR).json().get("data") or {}
    ck("Q5 落到选款/知识链路，不是 recommend/clarify",
       r5.get("action") in ("knowledge", "selection_advice"), r5.get("action"))
    ck("Q5 不出整套卡片", len(r5.get("outfits") or []) == 0,
       len(r5.get("outfits") or []))
    ck("Q5 不反问场合", "什么场合" not in (r5.get("content") or ""),
       (r5.get("content") or "")[:160])

    # Q7：非服饰宾语不能出搭配卡片
    r7 = client.post(f"/api/v1/chat/{sid}/message",
                     json={"action": "auto", "payload": {"text": "给我搭配一套煎饼"}},
                     headers=HDR).json().get("data") or {}
    ck("Q7 不误判为 recommend", r7.get("action") != "recommend", r7.get("action"))
    ck("Q7 不出卡片", len(r7.get("outfits") or []) == 0, len(r7.get("outfits") or []))

    # 不误伤：普通搭配请求仍能走推荐/澄清链路
    r8 = client.post(f"/api/v1/chat/{sid}/message",
                     json={"action": "auto", "payload": {"text": "给我搭一套衣服"}},
                     headers=HDR).json().get("data") or {}
    ck("「给我搭一套衣服」仍在推荐/澄清链路",
       r8.get("action") in ("recommend", "clarify"), r8.get("action"))

    # 旅游：独立会话，避免上一轮澄清态把它当场合回答；注入假预报验证日期切片
    sid2 = client.post("/api/v1/chat/session",
                       json={"user_id": UID, "weather": TEST_WEATHER},
                       headers=HDR).json()["data"]["session_id"]
    fake = {"city": "北京", "source": "open-meteo-forecast", "days": [
        {"date": f"2026-12-{d:02d}", "temp_max": 10.0 + d, "temp_min": 0.0 + d,
         "rain_probability": 10, "weather_code": 0} for d in range(2, 8)]}
    calls = []
    orig_fetch = C._fetch_forecast

    def fake_fetch(city, days=7, timeout=None):
        calls.append({"city": city, "days": days, "timeout": timeout})
        return fake

    C._fetch_forecast = fake_fetch
    try:
        r2 = client.post(f"/api/v1/chat/{sid2}/message",
                         json={"action": "auto", "payload": {
                             "text": "后天我要去北京出差，应该穿什么？"}},
                         headers=HDR).json().get("data") or {}
    finally:
        C._fetch_forecast = orig_fetch
    ck("旅游请求拆出目的地", bool(calls) and calls[0]["city"] == "北京", calls)
    ck("旅游请求按「出发偏移 + 天数」拉取（2+1=3）",
       bool(calls) and calls[0]["days"] == 3, calls)
    ck("旅游预报时限已传入（<=5s）",
       bool(calls) and calls[0]["timeout"] is not None and calls[0]["timeout"] <= 5,
       calls)
    ck("旅游仍出方案", len(r2.get("outfits") or []) >= 1,
       (r2.get("action"), (r2.get("content") or "")[:120]))
    ck("旅游文案标注首日/后天",
       any(w in (r2.get("content") or "") for w in ("后天", "首日", "出发")),
       (r2.get("content") or "")[:180])

    db = SessionLocal()
    sess = db.query(C.ChatSession).filter(C.ChatSession.session_id == sid2).first()
    cons = dict(sess.constraints or {})
    db.close()
    ck("诊断计时不写进 session.constraints",
       not any(k in cons for k in ("_timings", "timings", "travel_stage_timings")),
       sorted(cons.keys()))

print()
print("=" * 72)
print(f"结果：PASS={len(PASS)}  FAIL={len(FAIL)}")
print("=" * 72)
if FAIL:
    print("\n以下路由门禁未通过：")
    for f in FAIL:
        print("  - " + f)
sys.exit(1 if FAIL else 0)
