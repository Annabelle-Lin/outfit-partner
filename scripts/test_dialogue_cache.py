# -*- coding: utf-8 -*-
"""AI 对话推荐缓存门禁（2026-12-03）。

固化三条语义：
  1. 同用户 + 同语义 ctx（不同 session / 不同 user_text）只跑一次引擎；
  2. 任何会改变引擎结果的会话状态（shown / rejected / 天气 / 场合）都换 key；
  3. 命中时文案按本轮 user_text 重新生成，绝不复用上一轮的回答。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_dialogue_cache.py
"""
import os
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 强制离线 + 隔离库（缓存库随 DATABASE_URL 派生，绝不串到生产缓存）
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "test_dialogue_cache.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.db import SessionLocal, init_db, User, ClothingItem  # noqa: E402
from app.agent.engine import RecommendEngine, rule_repo  # noqa: E402
from app.security import issue_token  # noqa: E402
from app.config import DB_PATH as REAL_DB  # noqa: E402
from app.api import chat as CH  # noqa: E402

PASS, FAIL = [], []


def ck(name: str, cond: bool, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name
          + (f"   {str(detail)[:140]}" if detail else ""))


print("=" * 72)
print("L1  key 语义：全覆盖影响引擎结果的字段")
print("=" * 72)


def _fixtures():
    items = [SimpleNamespace(item_id=f"t{i:02d}",
                             updated_at=datetime(2026, 12, 1, 10, 0, 0))
             for i in range(1, 6)]
    user = SimpleNamespace(
        user_id="u1", pref_color=5, pref_style=5, pref_comfort=5,
        pref_occasion=5, pref_fabric=5, body_shape="匀称", wardrobe_goal="balanced")
    session = SimpleNamespace(
        user_id="u1", occasion="通勤", constraints={}, shown_outfit_ids=[],
        weather_temp=22.0, weather_temp_min=15.0, weather_temp_max=26.0,
        weather_rain="无降雨", weather_rain_prob=0, weather_city="福州")
    return items, user, session


def _key(items=None, user=None, session=None, profile=None, source="rules"):
    items, user, session = items or _fixtures()[0], user or _fixtures()[1], session or _fixtures()[2]
    return CH._dialogue_cache_key(session, items, user, profile or {}, source, {})


items, user, session = _fixtures()
base = _key(items, user, session)
ck("对话 key 非空", base is not None)

home = SimpleNamespace(**vars(session))
home.constraints = {"scene": "home"}
ck("scene=home 不走对话 key", CH._dialogue_cache_key(home, items, user, {}, "rules", {}) is None)

for label, mutate in (
    ("user_id", lambda s: setattr(s, "user_id", "u2")),
    ("occasion", lambda s: setattr(s, "occasion", "约会")),
    ("weather_temp", lambda s: setattr(s, "weather_temp", 12.0)),
    ("weather_temp_min", lambda s: setattr(s, "weather_temp_min", 5.0)),
    ("weather_rain", lambda s: setattr(s, "weather_rain", "小雨")),
    ("weather_city", lambda s: setattr(s, "weather_city", "北京")),
    ("shown_outfit_ids", lambda s: setattr(s, "shown_outfit_ids", ["finger_1"])),
    ("rejected_cores", lambda s: setattr(s, "constraints", {"rejected_cores": ["c1"]})),
    ("locked_outfit", lambda s: setattr(s, "constraints", {"locked_outfit": {"outfit_id": "x"}})),
):
    s = SimpleNamespace(**vars(session))
    mutate(s)
    ck(f"{label} 变化 → 换 key", _key(items, user, s) != base)

u2 = SimpleNamespace(**vars(user))
u2.pref_color = 3
ck("长期偏好变化 → 换 key", _key(items, u2, session) != base)
ck("画像变化 → 换 key", _key(items, user, session, profile={"color": {"黑": 2.4}}) != base)
ck("画像来源变化 → 换 key", _key(items, user, session, source="llm") != base)
i2 = [SimpleNamespace(item_id=x.item_id, updated_at=datetime(2026, 12, 3)) for x in items]
ck("衣橱更新 → 换 key", _key(i2, user, session) != base)

s2 = SimpleNamespace(**vars(session))
s2.shown_outfit_ids = list(reversed(session.shown_outfit_ids))
ck("shown 顺序无关（引擎当集合用）", _key(items, user, s2) == base)

print()
print("=" * 72)
print("L2  端到端：同语义命中引擎、文案逐轮重生")
print("=" * 72)

init_db()
rule_repo.load()
app.state.engine = RecommendEngine(rule_repo)

# 文案打桩：把 user_text 写进返回值，直接观察是否串台
def _fake_reply(text, weather_info, outfits, history=None, accessories=None, timeout=None):
    return f"文案[{text}]/套数{len(outfits)}/历史{len(history or [])}"

CH.llm_reply = _fake_reply

# 引擎调用计数（真实引擎，样本衣橱很小，单次毫秒级）
real_recommend = app.state.engine.recommend
calls = []


def _counted(ctx, item_dicts):
    calls.append(1)
    return real_recommend(ctx, item_dicts)


app.state.engine.recommend = _counted

src = sqlite3.connect(str(REAL_DB))
src.row_factory = sqlite3.Row
rows = []
for cat, limit in (("上衣", 2), ("下装", 2), ("鞋", 2), ("配饰", 2), ("连衣装", 1)):
    rows += [dict(r) for r in src.execute(
        "SELECT * FROM clothing_items WHERE user_id=? AND category=? LIMIT ?",
        ("u_699853bb", cat, limit))]
src.close()
FIELDS = ("item_id", "user_id", "name", "category", "sub_category", "color",
          "color_brightness", "season", "fit_snug", "fit_silhouette", "fabric",
          "style", "occasion", "warmth_level", "formality_level", "image_url", "tags")
ck("样本衣橱齐全", len(rows) >= 8, len(rows))

db = SessionLocal()
db.add(User(user_id="dc_u", nickname="对话缓存测试", city="福州"))
for r in rows:
    db.add(ClothingItem(**{k: r.get(k) for k in FIELDS if k in r} | {"user_id": "dc_u"}))
db.commit()
db.close()

client = TestClient(app)
HDR = {"Authorization": "Bearer " + issue_token("dc_u")}
WEATHER = {"city": "福州", "temp": 22.0, "temp_min": 15.0, "temp_max": 25.0,
           "rain": "无降雨", "rain_probability": 0, "source": "passed"}


def _new_session():
    r = client.post("/api/v1/chat/session",
                    json={"user_id": "dc_u", "weather": WEATHER, "occasion": "日常"},
                    headers=HDR)
    assert r.status_code == 200, r.text
    return r.json()["data"]["session_id"]


def _ask(sid, text):
    return client.post(f"/api/v1/chat/{sid}/message",
                       json={"action": "recommend", "payload": {"text": text}},
                       headers=HDR).json().get("data") or {}


sid_a, sid_b = _new_session(), _new_session()
# 文本自带场合词，跳过主动澄清（澄清逻辑要求用户明确给过场合）
a = _ask(sid_a, "通勤推荐今天穿什么")
b = _ask(sid_b, "通勤今天穿什么好")
ck("两次推荐都出卡片", bool(a.get("outfits")) and bool(b.get("outfits")),
   (len(a.get("outfits") or []), len(b.get("outfits") or [])))
ck("同语义只跑 1 次引擎", len(calls) == 1, len(calls))
ck("两套卡片一致",
   {o["outfit_id"] for o in a["outfits"]} == {o["outfit_id"] for o in b["outfits"]})
ck("A 文案是本轮输入", "通勤推荐今天穿什么" in (a.get("content") or ""), a.get("content"))
ck("B 文案没有被 A 串台", "通勤今天穿什么好" in (b.get("content") or ""), b.get("content"))

# shown 状态改变 → 必须重跑引擎（换一批语义）
sid_c = _new_session()
db = SessionLocal()
s = db.query(CH.ChatSession).filter(CH.ChatSession.session_id == sid_c).first()
s.shown_outfit_ids = [o["outfit_id"] for o in a["outfits"]]
db.commit()
db.close()
c = _ask(sid_c, "通勤推荐今天穿什么")
ck("shown 非空 → 重跑引擎", len(calls) == 2, len(calls))

print()
print("=" * 72)
print(f"结果：{len(PASS)} PASS / {len(FAIL)} FAIL")
print("=" * 72)
sys.exit(1 if FAIL else 0)
