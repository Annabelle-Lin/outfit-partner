# -*- coding: utf-8 -*-
"""出差目的地槽位回归：锁死「今天穿什么 → 出差」必须追问目的地。

2026-12-03 业务漏洞：用户在澄清卡点「出差」后，系统直接拿当前城市天气出方案。
杭州 18.8℃ 与哈尔滨可能相差几十度，错题会直接误导出行穿搭。

本门禁覆盖：
  1. 点「出差」→ 主动问「你要去哪里出差呀？」，写 waiting_slots=['destination']；
  2. 给异地城市 → 用目的地预报出方案，清掉等待态，不再问场合；
  3. 「就本地出差 / 本地城市名」→ 不出城，继续用本地天气；
  4. 出方案后普通提问不被拉回目的地澄清。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_business_trip_destination.py
"""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DB_FILE = os.path.join(tempfile.mkdtemp(), "business_trip_destination.db")
os.environ["DATABASE_URL"] = f"sqlite:///{DB_FILE}"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
import app.api.chat as chat  # noqa: E402
import app.agent.llm as llm  # noqa: E402
from app.config import DB_PATH as REAL_DB  # noqa: E402
from app.db import init_db, SessionLocal, User, ClothingItem  # noqa: E402
from app.agent.engine import rule_repo, RecommendEngine  # noqa: E402
from app.security import issue_token  # noqa: E402

PASS, FAIL = [], []
FORECAST_CALLS = []


def ck(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   {str(detail)[:150]}" if detail else ""))


# 强制离线 + 假预报，避免外网和 LLM 欠费影响确定性
def _offline(*args, **kwargs):
    raise RuntimeError("test_business_trip_destination: LLM 强制离线")


llm._post_json = _offline


def _fake_forecast(dest, days, timeout=None):
    FORECAST_CALLS.append((dest, days))
    rep = 12 if dest in ("西安", "哈尔滨") else 19
    return {
        "city": dest, "source": "open-meteo",
        "days": [{"date": "2026-12-04", "temp": rep, "temp_min": rep - 4,
                  "temp_max": rep + 4, "rain": "无降雨", "rain_probability": 0}
                 for _ in range(days)],
    }


chat._fetch_forecast = _fake_forecast

init_db()
rule_repo.load()
app.state.engine = RecommendEngine(rule_repo)

_src = sqlite3.connect(REAL_DB)
_src.row_factory = sqlite3.Row
_items = [dict(r) for r in _src.execute(
    "SELECT * FROM clothing_items WHERE user_id='u_699853bb' LIMIT 40")]
_src.close()
_db = SessionLocal()
_db.add(User(user_id="biz_dbg", nickname="dbg", city="杭州"))
for r in _items:
    _db.add(ClothingItem(
        item_id=r["item_id"], user_id="biz_dbg", name=r["name"],
        category=r["category"], sub_category=r["sub_category"], color=r["color"],
        color_brightness=r["color_brightness"], season=r["season"], fit_snug=r["fit_snug"],
        fit_silhouette=r["fit_silhouette"], fabric=r["fabric"], style=r["style"],
        occasion=r["occasion"], warmth_level=r["warmth_level"],
        formality_level=r["formality_level"], image_url=r["image_url"], tags=r["tags"]))
_db.commit()
_db.close()

client = TestClient(app)
HDR = {"Authorization": "Bearer " + issue_token("biz_dbg")}
LOCAL_W = {"temp": 18.8, "temp_min": 15, "temp_max": 22,
           "rain": "无降雨", "rain_probability": 0,
           "source": "open-meteo", "city": "杭州"}


def new_session():
    return client.post("/api/v1/chat/session", json={"user_id": "biz_dbg"},
                       headers=HDR).json()["data"]["session_id"]


def say(sid, text):
    return client.post(f"/api/v1/chat/{sid}/message", json={
        "action": "auto", "payload": {"text": text, "weather": LOCAL_W}}, headers=HDR).json()["data"]


def state(sid):
    row = sqlite3.connect(DB_FILE).execute(
        "SELECT occasion,weather_city,constraints,shown_outfit_ids FROM chat_sessions WHERE session_id=?",
        (sid,)).fetchone()
    return {"occasion": row[0], "city": row[1],
            "constraints": json.loads(row[2] or "{}"), "shown": len(json.loads(row[3] or "[]"))}


print("=" * 72)
print("B1 今天穿什么 → 出差：必须追问目的地，不许用杭州天气直接出方案")
print("=" * 72)
sid = new_session()
r1 = say(sid, "今天穿什么？")
ck("B1a 首轮问场合", r1.get("action") == "clarify" and "场合" in str(r1.get("content")),
   r1.get("action"))
r2 = say(sid, "出差")
ck("B1b 点出差→问目的地", r2.get("action") == "clarify" and "你要去哪里出差呀" in str(r2.get("content")),
   f"{r2.get('action')}/{r2.get('content')}")
ck("B1c 没有直接出卡片", not (r2.get("outfits") or []), len(r2.get("outfits") or []))
ck("B1d clarify 槽位是 destination",
   (r2.get("clarify") or {}).get("missing") == ["destination"], r2.get("clarify"))
ck("B1e waiting_slots 落库", (r2.get("clarify") or {}).get("slots") == ["destination"],
   (r2.get("clarify") or {}).get("slots"))
s = state(sid)
ck("B1f 出差场合已落位", s["occasion"] == "出差", s["occasion"])
ck("B1g destination_pending 已落库", s["constraints"].get("destination_pending") is True,
   s["constraints"])
ck("B1h waiting_slots 已落库", s["constraints"].get("waiting_slots") == ["destination"],
   s["constraints"])
ck("B1i travel_pending 等待城市", s["constraints"].get("travel_pending") is True, s["constraints"])

print()
print("=" * 72)
print("B2 给异地城市：用目的地天气出方案，状态一次性闭环")
print("=" * 72)
FORECAST_CALLS.clear()
r3 = say(sid, "西安")
ck("B2a 给城市后出方案（核心）", r3.get("action") == "recommend" and len(r3.get("outfits") or []) >= 1,
   f"{r3.get('action')}/{len(r3.get('outfits') or [])}")
ck("B2b 不再问场合", "场合" not in str(r3.get("content")), r3.get("content"))
ck("B2c 不再问城市", "哪个城市" not in str(r3.get("content")), r3.get("content"))
ck("B2d 预报查的是目的地", bool(FORECAST_CALLS) and FORECAST_CALLS[-1][0] == "西安",
   FORECAST_CALLS)
s = state(sid)
ck("B2e 天气落在目的地", s["city"] == "西安", s["city"])
ck("B2f 出差场合保留", s["occasion"] == "出差", s["occasion"])
ck("B2g destination_confirmed 落库", s["constraints"].get("destination_confirmed") is True,
   s["constraints"])
ck("B2h destination_pending 清零", s["constraints"].get("destination_pending") is False,
   s["constraints"])
ck("B2i waiting_slots 清除", "waiting_slots" not in s["constraints"], s["constraints"])
ck("B2j travel_pending 清零", s["constraints"].get("travel_pending") is False, s["constraints"])
ck("B2k clarify_pending 清除", "clarify_pending" not in s["constraints"], s["constraints"])
ck("B2l 方案已持久化", s["shown"] >= 1, s["shown"])

r4 = say(sid, "今天穿什么？")
ck("B2m 出方案后不被拉回目的地澄清", r4.get("action") == "recommend",
   f"{r4.get('action')}/{r4.get('content')}")

print()
print("=" * 72)
print("B3 本地出差兜底：就本地出差 / 直接给本地城市名")
print("=" * 72)
for label, answer in (("B3 就本地出差", "就本地出差"), ("B4 直接说杭州", "杭州")):
    sid_l = new_session()
    say(sid_l, "今天穿什么？")
    say(sid_l, "出差")
    r_l = say(sid_l, answer)
    ck(f"{label} 继续出方案", r_l.get("action") == "recommend" and len(r_l.get("outfits") or []) >= 1,
       f"{r_l.get('action')}/{len(r_l.get('outfits') or [])}")
    s_l = state(sid_l)
    ck(f"{label} 仍用本地天气", s_l["city"] == "杭州", s_l["city"])
    ck(f"{label} 标记本地出差", s_l["constraints"].get("destination_is_local") is True,
       s_l["constraints"])
    ck(f"{label} 等待态全清", s_l["constraints"].get("destination_confirmed") is True
       and s_l["constraints"].get("travel_pending") is False
       and "waiting_slots" not in s_l["constraints"], s_l["constraints"])

print()
print("=" * 72)
print("B5 首句自带目的地：不追问，直接查目的地天气")
print("=" * 72)
FORECAST_CALLS.clear()
sid5 = new_session()
r5 = say(sid5, "明天去哈尔滨出差，穿什么")
ck("B5a 直接出方案", r5.get("action") == "recommend" and len(r5.get("outfits") or []) >= 1,
   f"{r5.get('action')}/{len(r5.get('outfits') or [])}")
ck("B5b 查的是哈尔滨", bool(FORECAST_CALLS) and FORECAST_CALLS[-1][0] == "哈尔滨", FORECAST_CALLS)
s5 = state(sid5)
ck("B5c 目的地天气落库", s5["city"] == "哈尔滨", s5["city"])
ck("B5d 出差场合保留", s5["occasion"] == "出差", s5["occasion"])
ck("B5e 目的地已确认", s5["constraints"].get("destination_confirmed") is True, s5["constraints"])

print()
print("=" * 72)
print(f"结果：PASS={len(PASS)}  FAIL={len(FAIL)}")
print("=" * 72)
sys.exit(1 if FAIL else 0)
