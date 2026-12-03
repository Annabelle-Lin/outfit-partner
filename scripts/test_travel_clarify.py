# -*- coding: utf-8 -*-
"""旅游澄清闭环回归：锁死「问城市 → 给城市 → 出方案」不许回退到问场合。

2026-12-03 实测死循环：首轮「今天穿什么？」写 clarify_pending=[occasion]，
点「旅游」选项时只转 travel、没落位场合；补完城市转 recommend 后
_clarify_needs 又判缺场合 → 再问场合 → 用户再点「旅游」→ 又问城市，无限闭环。
另有一个独立缺陷：旅游分支原地改 session.constraints 子串，污染 SQLAlchemy
原始值快照，travel_pending 永远清不掉。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_travel_clarify.py
"""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DB_FILE = os.path.join(tempfile.mkdtemp(), "travel_clarify.db")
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


def ck(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   {str(detail)[:150]}" if detail else ""))


# 确定性：LLM 失败走离线兜底；假预报避免外网
def _offline(*args, **kwargs):
    raise RuntimeError("test_travel_clarify: LLM 强制离线")


llm._post_json = _offline
chat._fetch_forecast = lambda dest, days, timeout=None: {
    "city": dest, "source": "open-meteo",
    "days": [{"date": "2026-12-04", "temp": 12, "temp_min": 8, "temp_max": 16,
              "rain": "无降雨", "rain_probability": 0} for _ in range(days)],
}

init_db()
rule_repo.load()
app.state.engine = RecommendEngine(rule_repo)

_src = sqlite3.connect(REAL_DB)
_src.row_factory = sqlite3.Row
_items = [dict(r) for r in _src.execute(
    "SELECT * FROM clothing_items WHERE user_id='u_699853bb' LIMIT 40")]
_src.close()
_db = SessionLocal()
_db.add(User(user_id="travel_dbg", nickname="dbg", city="厦门"))
for r in _items:
    _db.add(ClothingItem(
        item_id=r["item_id"], user_id="travel_dbg", name=r["name"],
        category=r["category"], sub_category=r["sub_category"], color=r["color"],
        color_brightness=r["color_brightness"], season=r["season"], fit_snug=r["fit_snug"],
        fit_silhouette=r["fit_silhouette"], fabric=r["fabric"], style=r["style"],
        occasion=r["occasion"], warmth_level=r["warmth_level"],
        formality_level=r["formality_level"], image_url=r["image_url"], tags=r["tags"]))
_db.commit()
_db.close()

client = TestClient(app)
HDR = {"Authorization": "Bearer " + issue_token("travel_dbg")}
USER_W = {"temp": 22, "temp_min": 18, "temp_max": 25,
          "rain": "无降雨", "rain_probability": 0,
          "source": "open-meteo", "city": "厦门"}


def new_session():
    return client.post("/api/v1/chat/session", json={"user_id": "travel_dbg"},
                       headers=HDR).json()["data"]["session_id"]


def say(sid, text):
    return client.post(f"/api/v1/chat/{sid}/message", json={
        "action": "auto", "payload": {"text": text, "weather": USER_W}}, headers=HDR).json()["data"]


def state(sid):
    row = sqlite3.connect(DB_FILE).execute(
        "SELECT occasion,weather_city,constraints,shown_outfit_ids FROM chat_sessions WHERE session_id=?",
        (sid,)).fetchone()
    import json
    return {"occasion": row[0], "city": row[1],
            "constraints": json.loads(row[2] or "{}"), "shown": len(json.loads(row[3] or "[]"))}


print("=" * 72)
print("T1 死循环序列：今天穿什么？ → 旅游 → 西安")
print("=" * 72)
sid = new_session()
r1 = say(sid, "今天穿什么？")
ck("T1a 首轮问场合", r1.get("action") == "clarify" and "场合" in str(r1.get("content")), r1.get("action"))
r2 = say(sid, "旅游")
ck("T1b 点旅游选项→问城市", "城市" in str(r2.get("content")), r2.get("content"))
r3 = say(sid, "西安")
ck("T1c 给城市后直接出方案（核心）", r3.get("action") == "recommend" and len(r3.get("outfits") or []) >= 1,
   f"{r3.get('action')}/{len(r3.get('outfits') or [])}")
ck("T1d 不再问场合", "场合" not in str(r3.get("content")), r3.get("content"))
s = state(sid)
ck("T1e travel_pending 已落库清零", s["constraints"].get("travel_pending") is False, s["constraints"])
ck("T1f clarify_pending 已清除", "clarify_pending" not in s["constraints"], s["constraints"])
ck("T1g occasion_confirmed 已落库", s["constraints"].get("occasion_confirmed") is True, s["constraints"])
ck("T1h 旅游天气落在目的地", s["city"] == "西安", s["city"])
ck("T1i 方案已持久化", s["shown"] >= 1, s["shown"])

print()
print("=" * 72)
print("T2 出方案后继续提问不得被拉回旅游澄清")
print("=" * 72)
r4 = say(sid, "今天穿什么？")
ck("T2a 普通推荐不再问城市", r4.get("action") == "recommend", f"{r4.get('action')}/{r4.get('content')}")
ck("T2b 普通推荐不再问场合", "场合" not in str(r4.get("content")), r4.get("content"))

print()
print("=" * 72)
print("T3 旅游链路保留用户自带场合（出差不许被改成旅游）")
print("=" * 72)
sid3 = new_session()
say(sid3, "我想去北京出差三天，穿什么")
s3 = state(sid3)
ck("T3a 出差场合保留", s3["occasion"] == "出差", s3["occasion"])
ck("T3b 出差也标记确认过", s3["constraints"].get("occasion_confirmed") is True, s3["constraints"])
ck("T3c 出差也清掉等待态", s3["constraints"].get("travel_pending") is False, s3["constraints"])

print()
print("=" * 72)
print("T4 JSON 写入通用加固：constraints / shown_outfit_ids 不得静默丢更新")
print("=" * 72)
sid4 = new_session()
_db = SessionLocal()
s4 = _db.query(chat.ChatSession).filter_by(session_id=sid4).first()
# 先写入基线并用新 session 重载，才能模拟「原始值快照已被污染」的脏场景
chat._set_constraint(s4, "base", 0)
chat._append_shown_outfits(s4, ["o_base"])
_db.commit()
_db.close()
_db = SessionLocal()
s4 = _db.query(chat.ChatSession).filter_by(session_id=sid4).first()
polluted = s4.constraints or {}
polluted["polluted_in_place"] = True
chat._set_constraint(s4, "explicit_key", 1)
shown_polluted = s4.shown_outfit_ids or []
shown_polluted.append("o_polluted")
chat._append_shown_outfits(s4, ["o_new", "o_new"])
_db.commit()
_db.close()
s4_state = state(sid4)
ck("T4a flag_modified 救回被污染的 constraints",
   s4_state["constraints"].get("explicit_key") == 1
   and s4_state["constraints"].get("polluted_in_place") is True, s4_state["constraints"])
ck("T4b shown_outfit_ids 追加+去重全部落库",
   "o_polluted" in json.loads(sqlite3.connect(DB_FILE).execute(
       "SELECT shown_outfit_ids FROM chat_sessions WHERE session_id=?", (sid4,)).fetchone()[0] or "[]")
   and json.loads(sqlite3.connect(DB_FILE).execute(
       "SELECT shown_outfit_ids FROM chat_sessions WHERE session_id=?", (sid4,)).fetchone()[0] or "[]").count("o_new") == 1,
   s4_state["shown"])

print()
print("=" * 72)
print(f"结果：PASS={len(PASS)}  FAIL={len(FAIL)}")
print("=" * 72)
sys.exit(1 if FAIL else 0)
