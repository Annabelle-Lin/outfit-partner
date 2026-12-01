# -*- coding: utf-8 -*-
"""真实 AI 对话链路审计（只读，隔离临时库，不污染真实库）。

复制真实用户 u_699853bb 的衣橱到临时 SQLite，走 TestClient 完整 HTTP 栈：
  建会话 → 发消息，逐轮打印 agent 的 action / content / outfits。

覆盖对话产品经理关心的流程节点：
  D1 不提供场合 → 是否主动追问
  D2 澄清回答「日常 + 12~23℃」→ 是否出方案且无季节错配
  D3 自定义场合（看演唱会）→ 是否能落位不卡死
  D4 排除色「不要黑色」
  D5 旅游流程「去北京玩3天」
  D6 改单品「第二套的鞋换成靴子」
  D7 域外问题拒答

LLM 文案走真实配置；为可控关闭 LLM 时用环境变量 NO_LLM=1。
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DB = os.path.join(tempfile.mkdtemp(), "audit_dialogue.db")
os.environ["DATABASE_URL"] = f"sqlite:///{DB}"
if os.environ.get("NO_LLM") == "1":
    os.environ.pop("DEEPSEEK_API_KEY", None)
    os.environ.pop("ZHIPU_API_KEY", None)

import sqlite3  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app.config import DB_PATH as REAL_DB  # noqa: E402
from app.db import SessionLocal, init_db, User, ClothingItem  # noqa: E402
from app.agent.engine import rule_repo, RecommendEngine  # noqa: E402
from app.security import issue_token  # noqa: E402

init_db()
rule_repo.load()
app.state.engine = RecommendEngine(rule_repo)  # 手动初始化（绕过 lifespan）
client = TestClient(app)

# 从真实库文件（独立连接）读用户与衣橱，再写进隔离库
src = sqlite3.connect(str(REAL_DB))
src.row_factory = sqlite3.Row
real_user = dict(src.execute("SELECT * FROM users WHERE user_id='u_699853bb'").fetchone())
real_items = [dict(r) for r in src.execute(
    "SELECT * FROM clothing_items WHERE user_id='u_699853bb'")]
src.close()

db = SessionLocal()
user_kwargs = {k: real_user.get(k) for k in (
    "nickname", "avatar", "body_shape", "height_cm", "weight_kg", "shoulder_width",
    "waist", "hip", "city", "gender", "pref_color", "pref_style", "pref_comfort",
    "pref_occasion", "pref_fabric") if real_user.get(k) is not None}
user_kwargs["nickname"] = "审计用户"
db.add(User(user_id="audit_u", **user_kwargs))
for r in real_items:
    db.add(ClothingItem(
        item_id=r["item_id"], user_id="audit_u", name=r.get("name"),
        category=r.get("category"), sub_category=r.get("sub_category"),
        color=r.get("color"), color_brightness=r.get("color_brightness"),
        season=r.get("season"), fit_snug=r.get("fit_snug"),
        fit_silhouette=r.get("fit_silhouette"), fabric=r.get("fabric"),
        style=r.get("style"), occasion=r.get("occasion"),
        warmth_level=r.get("warmth_level"), formality_level=r.get("formality_level"),
        image_url=r.get("image_url"), tags=r.get("tags"),
    ))
db.commit()
db.close()
print(f"隔离库已复制衣橱 {len(real_items)} 件", flush=True)

HDR = {"Authorization": "Bearer " + issue_token("audit_u")}


def show(label, resp, max_items=4):
    d = resp.json().get("data") or {}
    print(f"\n【{label}】 status={resp.status_code} action={d.get('action')} "
          f"remaining={d.get('remaining_count')} llm={d.get('llm_enabled')} "
          f"degraded={d.get('degraded')}/{d.get('degraded_reason', '')[:40]}")
    print("  content:", str(d.get("content", ""))[:180])
    if d.get("clarify"):
        print("  clarify:", d["clarify"].get("question"), "| options:", d["clarify"].get("options"))
    outs = d.get("outfits") or []
    print(f"  outfits={len(outs)}")
    for n, o in enumerate(outs[:max_items], 1):
        names = [it.get("name") or it.get("item_id") for it in o.get("items", [])]
        print(f"    Top{n} score={o.get('score')} :", " / ".join(str(x)[:14] for x in names))
    return d


def new_session(**kw):
    body = {"user_id": "audit_u"}
    body.update(kw)
    r = client.post("/api/v1/chat/session", json=body, headers=HDR)
    if r.status_code != 200:
        print("建会话失败", r.status_code, r.text[:200], flush=True)
        return None
    return r.json()["data"]["session_id"]


def say(sid, text, action="auto", weather=None):
    payload = {"text": text}
    if weather:
        payload["weather"] = weather
    return client.post(f"/api/v1/chat/{sid}/message",
                       json={"action": action, "payload": payload}, headers=HDR)


print("\n" + "=" * 70)
print("D1 不提供场合，直接说「帮我搭一套」")
print("=" * 70)
sid = new_session()
if sid:
    d = show("D1 首句", say(sid, "帮我搭一套"))
    print("  >>> 期望 action=clarify 且问场合")

    print("\n" + "=" * 70)
    print("D2 回答澄清：日常 + 12~23℃")
    print("=" * 70)
    d2 = show("D2 答日常", say(sid, "日常"))
    if d2.get("action") == "clarify":
        d2 = show("D2 答温度", say(sid, "12-23℃"))
    print("  >>> 期望出 3 套，且无吊带/围巾")

    print("\n" + "=" * 70)
    print("D3 自定义场合（看演唱会）")
    print("=" * 70)
    sid3 = new_session()
    show("D3a 首句", say(sid3, "帮我搭一套"))
    show("D3b 自定义", say(sid3, "看演唱会"))
    print("  >>> 期望不卡在澄清循环")

    print("\n" + "=" * 70)
    print("D4 排除色「不要黑色」")
    print("=" * 70)
    sid4 = new_session()
    show("D4a 首句", say(sid4, "通勤 22度 帮我搭"))
    d4 = show("D4b 不要黑", say(sid4, "不要黑色"))
    print("  >>> 期望重算后无黑色单品")

    print("\n" + "=" * 70)
    print("D5 旅游「去北京玩3天」")
    print("=" * 70)
    sid5 = new_session()
    show("D5a 旅游", say(sid5, "想去旅游"))
    show("D5b 城市", say(sid5, "北京玩3天"))
    print("  >>> 期望拉北京未来天气出方案")

    print("\n" + "=" * 70)
    print("D6 改单品「第二套的鞋换成靴子」")
    print("=" * 70)
    sid6 = new_session()
    show("D6a 首句", say(sid6, "日常 18度 搭一套"))
    d6 = show("D6b 换鞋", say(sid6, "第二套的鞋换成靴子"))
    print("  >>> 期望 action=refine，出改良方案")

    print("\n" + "=" * 70)
    print("D7 域外问题拒答")
    print("=" * 70)
    sid7 = new_session()
    show("D7 域外", say(sid7, "帮我写一段Python快排代码"))
    print("  >>> 期望 action=off_topic 或知识域外拒答")

    print("\n" + "=" * 70)
    print("D8 点名具体单品「毛线帽」（2026-11-30 实测回归）")
    print("=" * 70)
    sid8 = new_session()
    w8 = {"temp": 12, "temp_min": 8, "temp_max": 16, "rain": "无降雨",
          "rain_probability": 0, "source": "open-meteo", "city": "厦门"}
    show("D8a 首句", say(sid8, "通勤 12度 搭一套", weather=w8))
    d8a = show("D8b 吐槽帽子", say(sid8, "第一套不错，但是西装配毛线帽总感觉有点怪怪的", weather=w8))
    d8b = show("D8c 明确换帽", say(sid8, "把毛线帽换掉", weather=w8))
    for label, data in (("D8b", d8a), ("D8c", d8b)):
        ok = data.get("action") == "refine" and len(data.get("outfits") or []) <= 1
        print(f"  >>> {label} 期望 action=refine 且不再出 3 套：{'PASS' if ok else 'FAIL'}")
        assert ok, f"{label} 退化成重新推荐：{data.get('action')}/{len(data.get('outfits') or [])}"

print("\n对话审计完成（隔离库，未污染真实数据）", flush=True)
