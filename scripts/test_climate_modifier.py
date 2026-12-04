# -*- coding: utf-8 -*-
"""地域气候修正专项门禁（灰度开关 WARDROBE_CLIMATE_MODIFIER=1）。

三条产品红线全部锁死：
  1. 告警极端化：真实气温 < 0℃ 且 need_truth - 衣橱最大可达 >= 8℃ 才弹；
     上海 15℃ 小雨、北京 5℃ 微风都不许出现任何买衣服提醒。
  2. 防风软着陆：风速 < 20km/h 折扣恒为 1.0；大风只对非防风外层打 0.88 折，
     普通大衣不能因此被踢出 Top3。
  3. 参数可配置：经验系数全部来自 climate.py 顶部常量/环境变量。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_climate_modifier.py
"""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["WARDROBE_CLIMATE_MODIFIER"] = "1"  # 必须在 import app 之前锁定
DB_FILE = os.path.join(tempfile.mkdtemp(), "climate_modifier.db")
os.environ["DATABASE_URL"] = f"sqlite:///{DB_FILE}"

from fastapi.testclient import TestClient  # noqa: E402

import app.agent.climate as climate  # noqa: E402
from app.main import app  # noqa: E402
import app.api.chat as chat  # noqa: E402
import app.agent.llm as llm  # noqa: E402
from app.agent.engine import (  # noqa: E402
    RecommendContext, RecommendEngine, rule_repo, _build_item_facts,
)
from app.db import init_db, SessionLocal, User, ClothingItem  # noqa: E402
from app.security import issue_token  # noqa: E402

PASS, FAIL = [], []


def ck(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   {str(detail)[:150]}" if detail else ""))


def item(iid, name, category, sub, warmth, formality=3, color="米", fabric="羊毛"):
    return {
        "item_id": iid, "name": name, "category": category, "sub_category": sub,
        "color": color, "warmth_level": warmth, "formality_level": formality,
        "season": "冬", "fabric": fabric, "style": "基础款", "tags": [], "image_url": "",
    }


# ------------------------------------------------------------------ 纯函数
print("=" * 72)
print("C1 经验系数可配置 + 湿冷/大风/纬度修正")
print("=" * 72)
ck("C1a 灰度开关已锁定", climate.CLIMATE_MODIFIER is True)
d = climate.climate_delta(15, humidity=80, wind_kmh=0, lat=31.2)
ck("C1b 上海湿冷 +3.2℃（湿 3.0 + 纬 0.2）",
   d["humid"] == 3.0 and d["wind"] == 0.0 and d["total"] == 3.2, d)
d2 = climate.climate_delta(5, humidity=40, wind_kmh=30, lat=40)
ck("C1c 北京大风 +4.8℃（风 3.3 + 纬 1.5）",
   d2["wind"] == 3.3 and d2["lat"] == 1.5 and d2["total"] == 4.8, d2)
d3 = climate.climate_delta(-20, humidity=70, wind_kmh=30, lat=45.8, apparent_temp=-28)
ck("C1d 体感温度优先且封顶 8℃", d3["source"] == "apparent" and d3["total"] == 8.0, d3)
ck("C1e 无气温时不折算", climate.climate_delta(None, humidity=90)["total"] == 0.0)
ck("C1f 折扣系数在 0.85~0.9（温和）",
   0.85 <= climate.WINDPROOF_FACTOR <= 0.9, climate.WINDPROOF_FACTOR)
ck("C1g 大风门槛 20km/h", climate.WINDPROOF_WIND_START == 20.0)
ck("C1h 告警门槛 8℃ / 0℃", climate.ALERT_GAP == 8.0 and climate.ALERT_TEMP_CEIL == 0.0)

print()
print("=" * 72)
print("C2 防风折扣软着陆：微风不扣、大风只扣非防风外层")
print("=" * 72)
coat = item("c1", "米色毛呢大衣", "外套", "大衣", 5, fabric="羊毛")
shell = item("c2", "黑色防风冲锋衣", "外套", "冲锋衣", 3, fabric="聚酯纤维")
ordinary_f = _build_item_facts(coat)
shell_f = _build_item_facts(shell)
ck("C2a 微风 5km/h：普通大衣不扣",
   RecommendEngine._wind_discount([ordinary_f], {"wind_kmh": 5}) == 1.0)
ck("C2b 无风：普通大衣不扣",
   RecommendEngine._wind_discount([ordinary_f], {"wind_kmh": 0}) == 1.0)
ck("C2c 大风 30km/h：普通大衣 0.88 折",
   RecommendEngine._wind_discount([ordinary_f], {"wind_kmh": 30}) == climate.WINDPROOF_FACTOR)
ck("C2d 大风：防风冲锋衣不扣",
   RecommendEngine._wind_discount([_build_item_facts(shell)], {"wind_kmh": 30}) == 1.0)
ck("C2e 无外层时不扣",
   RecommendEngine._wind_discount([], {"wind_kmh": 30}) == 1.0)
ck("C2f 灰度关闭时不扣",
   RecommendEngine._wind_discount([ordinary_f], None) == 1.0)

init_db()
rule_repo.load()
ENGINE = RecommendEngine(rule_repo)

print()
print("=" * 72)
print("C3 need_truth / need_fit 分离")
print("=" * 72)
harbin_snap = climate.snapshot_from_weather(
    {"temp": -20, "humidity": 60, "wind_kmh": 10, "apparent_temp": -28},
    "哈尔滨", 45.8)
need_fit, need_truth, delta = ENGINE._effective_need(-20, harbin_snap)
ck("C3a need_fit 封顶 20℃（极寒仍出得了图）", need_fit <= climate.FIT_NEED_CAP, need_fit)
ck("C3a2 封顶值可配置", climate.FIT_NEED_CAP == 20.0, climate.FIT_NEED_CAP)
ck("C3b need_truth 诚实（>=50℃）", need_truth >= 50.0, need_truth)
ck("C3c 两者必须分开", need_truth - need_fit >= 30.0, (need_fit, need_truth))
base = ENGINE._warmth_need(-20)
ck("C3d 无快照时回落旧公式", ENGINE._effective_need(-20, None)[0] == base)

# ------------------------------------------------------------------ 引擎
WARDROBE = [
    item("top1", "灰色厚毛衣", "上装", "厚毛衣", 4),
    item("bot1", "深蓝牛仔裤", "下装", "牛仔裤", 3),
    item("shoe1", "白色运动鞋", "鞋", "运动鞋", 2),
    item("coat1", "米色毛呢大衣", "外套", "大衣", 5),
    item("acc1", "灰色围巾", "配饰", "围巾", 3),
]


def make_ctx(temp, t_min, t_max, snap, occasion="日常"):
    return RecommendContext(
        user_id="climate_unit", occasion=occasion,
        weather_temp=temp, weather_temp_min=t_min, weather_temp_max=t_max,
        weather_rain="无降雨", climate=snap,
    )


print()
print("=" * 72)
print("C4 反向用例：上海 15℃ 小雨无风 —— 不扣分、不告警")
print("=" * 72)
sh_snap = climate.snapshot_from_weather(
    {"temp": 15, "humidity": 80, "wind_kmh": 0, "apparent_temp": None},
    "上海", 31.2)
sh_ctx = make_ctx(15, 12, 18, sh_snap)
facts = tuple(_build_item_facts(i) for i in WARDROBE)
ck("C4a 无风时 effective_degrees 等于原始之和",
   ENGINE._effective_degrees(facts, sh_snap)
   == sum(f.degrees for f in facts if f.counts_warmth))
ck("C4b 上海不触发告警", ENGINE._climate_alert(sh_ctx, 15.0) is None)
sh_res = ENGINE.recommend(sh_ctx, WARDROBE)
ck("C4c 上海正常出 Top3", len(sh_res.get("outfits", [])) >= 1, len(sh_res.get("outfits", [])))
ck("C4d 上海结果无 climate_alert", "climate_alert" not in sh_res)

print()
print("=" * 72)
print("C5 反向用例：北京 5℃ 微风 —— 普通厚大衣不被误杀")
print("=" * 72)
bj_snap = climate.snapshot_from_weather(
    {"temp": 5, "humidity": 40, "wind_kmh": 8, "apparent_temp": None},
    "北京", 39.9)
bj_ctx = make_ctx(5, 2, 9, bj_snap)
ck("C5a 微风折扣 1.0", ENGINE._wind_discount([_build_item_facts(coat)], bj_snap) == 1.0)
outfit = RecommendEngine._combo_from_facts(facts)
ck("C5b 两条硬过滤路径原因码一致",
   ENGINE._reject_reason_original(outfit, bj_ctx) == ENGINE._reject_reason_from_facts(facts, bj_ctx))
bj_res = ENGINE.recommend(bj_ctx, WARDROBE)
bj_names = [it["name"] for o in bj_res.get("outfits", []) for it in o["items"]]
ck("C5c 普通大衣仍在 Top3 中", any("大衣" in n for n in bj_names), bj_names)
ck("C5d 北京不触发告警", ENGINE._climate_alert(bj_ctx, 15.0) is None)

print()
print("=" * 72)
print("C6 正向用例：哈尔滨极寒 —— 衣橱保暖极值告警")
print("=" * 72)
hb_ctx = make_ctx(-20, -25, -15, harbin_snap)
hb_res = ENGINE.recommend(hb_ctx, WARDROBE)
alert = hb_res.get("climate_alert")
ck("C6a 触发硬告警", isinstance(alert, dict), alert)
if alert:
    ck("C6b gap >= 8℃", alert["gap"] >= 8.0, alert["gap"])
    ck("C6c need_truth 诚实且带城市", alert["need_truth"] >= 50 and alert["city"] == "哈尔滨", alert)
    ck("C6d 文案明确建议当地补装备", "建议到当地补" in alert["message"], alert["message"])
ck("C6e 临界 gap 7.9 不触发", ENGINE._climate_alert(hb_ctx, need_truth - 7.9) is None)
ck("C6f 0℃ 以上即使差 20℃ 也不触发",
   ENGINE._climate_alert(make_ctx(5, 2, 9, harbin_snap), 0.0) is None)

# ------------------------------------------------------------------ E2E
print()
print("=" * 72)
print("C7 端到端：旅游到哈尔滨出方案时，前端拿到结构化告警")
print("=" * 72)
llm._post_json = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("climate test: LLM offline"))
FORECASTS = []


def fake_forecast(dest, days, timeout=None):
    FORECASTS.append((dest, days))
    if dest == "哈尔滨":
        days_data = {"date": "2026-12-04", "temp_min": -25, "temp_max": -15,
                     "rain_probability": 0, "weather_code": 3,
                     "apparent_temp": -28, "wind_kmh": 25}
    else:
        days_data = {"date": "2026-12-04", "temp_min": 12, "temp_max": 18,
                     "rain_probability": 60, "weather_code": 61,
                     "apparent_temp": None, "wind_kmh": 0}
    return {"city": dest, "source": "open-meteo-forecast", "latitude": 45.8 if dest == "哈尔滨" else 31.2,
            "days": [dict(days_data) for _ in range(max(1, days))]}


chat._fetch_forecast = fake_forecast
chat._fetch_weather = lambda city, timeout=None: {
    "city": city, "temp": 18.8, "temp_min": 15, "temp_max": 22,
    "rain": "无降雨", "rain_probability": 0, "humidity": 60, "wind_kmh": 5,
    "apparent_temp": 18.5, "latitude": 30.3, "source": "open-meteo"}

_db = SessionLocal()
_db.add(User(user_id="climate_dbg", nickname="climate", city="杭州"))
for i in WARDROBE:
    _db.add(ClothingItem(item_id=i["item_id"], user_id="climate_dbg", name=i["name"],
                         category=i["category"], sub_category=i["sub_category"],
                         color=i["color"], warmth_level=i["warmth_level"],
                         formality_level=i["formality_level"], season=i["season"],
                         fabric=i["fabric"], style=i["style"], image_url="", tags=[]))
_db.commit()
_db.close()

app.state.engine = ENGINE
client = TestClient(app)
HDR = {"Authorization": "Bearer " + issue_token("climate_dbg")}


def new_session(weather=None):
    body = {"user_id": "climate_dbg"}
    if weather:
        body["weather"] = weather
    return client.post("/api/v1/chat/session", json=body, headers=HDR).json()["data"]["session_id"]


def say(sid, text, weather=None):
    payload = {"text": text}
    if weather:
        payload["weather"] = weather
    return client.post(f"/api/v1/chat/{sid}/message", json={
        "action": "auto", "payload": payload}, headers=HDR).json()["data"]


def state(sid):
    row = sqlite3.connect(DB_FILE).execute(
        "SELECT constraints FROM chat_sessions WHERE session_id=?", (sid,)).fetchone()
    return json.loads(row[0] or "{}")


sid_hb = new_session()
say(sid_hb, "今天穿什么？")
say(sid_hb, "旅游")
r_hb = say(sid_hb, "哈尔滨")
ck("C7a 哈尔滨出方案", r_hb.get("action") == "recommend" and len(r_hb.get("outfits") or []) >= 1,
   f"{r_hb.get('action')}/{len(r_hb.get('outfits') or [])}")
ck("C7b 前端拿到 climate_alert", isinstance(r_hb.get("climate_alert"), dict), r_hb.get("climate_alert"))
ck("C7c 文案有前置硬提醒", "【保暖不足提醒】" in str(r_hb.get("content")), r_hb.get("content"))
ck("C7d 预报查的是目的地", bool(FORECASTS) and FORECASTS[-1][0] == "哈尔滨", FORECASTS)
s_hb = state(sid_hb)
ck("C7e 告警落库", isinstance(s_hb.get("climate_alert"), dict), s_hb.get("climate_alert"))
ck("C7f 气候快照落目的地", (s_hb.get("climate") or {}).get("city") == "哈尔滨", s_hb.get("climate"))

print()
print("=" * 72)
print("C8 端到端反向：上海 15℃ 小雨无风 —— 不弹任何提醒")
print("=" * 72)
SH_W = {"city": "上海", "temp": 15, "temp_min": 12, "temp_max": 18,
        "rain": "小雨", "rain_probability": 60, "humidity": 80, "wind_kmh": 0,
        "apparent_temp": None, "source": "open-meteo"}
sid_sh = new_session(SH_W)
say(sid_sh, "今天穿什么？")
r_sh = say(sid_sh, "日常", SH_W)
ck("C8a 上海出方案", r_sh.get("action") == "recommend" and len(r_sh.get("outfits") or []) >= 1,
   f"{r_sh.get('action')}/{len(r_sh.get('outfits') or [])}")
ck("C8b 无 climate_alert", r_sh.get("climate_alert") is None, r_sh.get("climate_alert"))
ck("C8c 文案无买衣服提醒", "保暖不足提醒" not in str(r_sh.get("content")), r_sh.get("content"))
s_sh = state(sid_sh)
ck("C8d 会话无告警字段", "climate_alert" not in s_sh, s_sh)

print()
print("=" * 72)
print("C9 端到端反向：北京 5℃ 微风 —— 普通大衣进 Top3")
print("=" * 72)
BJ_W = {"city": "北京", "temp": 5, "temp_min": 2, "temp_max": 9,
        "rain": "无降雨", "rain_probability": 0, "humidity": 40, "wind_kmh": 8,
        "apparent_temp": None, "source": "open-meteo"}
sid_bj = new_session(BJ_W)
say(sid_bj, "今天穿什么？")
r_bj = say(sid_bj, "日常", BJ_W)
bj_e2e_names = [it["name"] for o in (r_bj.get("outfits") or []) for it in o["items"]]
ck("C9a 北京出方案", r_bj.get("action") == "recommend" and len(r_bj.get("outfits") or []) >= 1,
   f"{r_bj.get('action')}/{len(r_bj.get('outfits') or [])}")
ck("C9b 普通大衣在 Top3", any("大衣" in n for n in bj_e2e_names), bj_e2e_names)
ck("C9c 北京无告警", r_bj.get("climate_alert") is None, r_bj.get("climate_alert"))

print()
print("=" * 72)
print("C10 状态隔离：同一会话哈尔滨 -> 上海，告警必须被彻底清掉")
print("=" * 72)
HB_W = {"city": "哈尔滨", "temp": -20, "temp_min": -25, "temp_max": -15,
        "rain": "无降雨", "rain_probability": 0, "humidity": 60, "wind_kmh": 25,
        "apparent_temp": -28, "latitude": 45.8, "source": "open-meteo"}
sid_flip = new_session(HB_W)
say(sid_flip, "今天穿什么？", HB_W)
r_flip_hb = say(sid_flip, "日常", HB_W)
ck("C10a 哈尔滨这轮触发告警", isinstance(r_flip_hb.get("climate_alert"), dict),
   r_flip_hb.get("climate_alert"))
ck("C10b 哈尔滨文案带硬提醒", "【保暖不足提醒】" in str(r_flip_hb.get("content")),
   r_flip_hb.get("content"))
s_flip_hb = state(sid_flip)
ck("C10c 告警已落库", isinstance(s_flip_hb.get("climate_alert"), dict), s_flip_hb)

r_flip_sh = say(sid_flip, "今天穿什么？", SH_W)
ck("C10d 上海这轮确实走了推荐", r_flip_sh.get("action") == "recommend",
   r_flip_sh.get("action"))
ck("C10e 切回上海后 API 无告警", r_flip_sh.get("climate_alert") is None,
   r_flip_sh.get("climate_alert"))
ck("C10f 切回上海后文案无硬提醒", "保暖不足提醒" not in str(r_flip_sh.get("content")),
   r_flip_sh.get("content"))
s_flip_sh = state(sid_flip)
ck("C10g 会话中的告警字段被彻底删除", "climate_alert" not in s_flip_sh, s_flip_sh)
ck("C10h 气候快照已切到上海", (s_flip_sh.get("climate") or {}).get("city") == "上海",
   s_flip_sh.get("climate"))

print()
print("=" * 72)
print(f"结果：{len(PASS)} PASS / {len(FAIL)} FAIL")
if FAIL:
    for name in FAIL:
        print("  FAIL:", name)
    sys.exit(1)
