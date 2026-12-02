# -*- coding: utf-8 -*-
"""「换个包」替换回归门禁（2026-12-01）。

固化两个真实事故：
  1. 锁定方案里明明有「黑色托特包」，LLM 槽位带出「黑色托特包（配饰）」后
     被 _ref_supported 误判为无字面支撑，最后回「这套里没有它」；
  2. 用户说「换个包」应该替换方案里的包，而不是补一件/报错。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_refine_bag.py
"""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 强制离线：这个门禁测的是本地兜底路径，不能让 .env 里的 key 触发网络调用
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "test_refine_bag.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.db import SessionLocal, init_db, User, ClothingItem, ChatSession  # noqa: E402
from app.agent.engine import RecommendEngine, rule_repo  # noqa: E402
from app.security import issue_token  # noqa: E402
from app.config import DB_PATH as REAL_DB  # noqa: E402
from app.api.chat import (  # noqa: E402
    _detect_refine, _ref_supported, _merge_llm_slots,
)

PASS, FAIL = [], []


def ck(name: str, cond: bool, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   {str(detail)[:130]}" if detail else ""))


print("=" * 72)
print("L1  指代与槽位纯函数")
print("=" * 72)

text = "换个包，这个包太正式了"
ck("「换个包」识别为 refine", (_detect_refine(text) or {}).get("category") == "配饰")
ck("「换个包」带出包袋子品类",
   (_detect_refine(text) or {}).get("sub_category") == "包包", _detect_refine(text))
ck("「这个包太正式了」也算 refine",
   (_detect_refine("这个包太正式了") or {}).get("category") == "配饰")

for ref in ("黑色托特包", "黑色托特包（配饰）", "棕色斜挎包"):
    ck(f"「换个包」支撑「{ref}」", _ref_supported(text, ref))
ck("「毛线帽」不支撑「米色针织围巾」",
   not _ref_supported("毛线帽怪怪的", "米色针织围巾"))
ck("「毛线帽」不支撑「黑色棒球帽」",
   not _ref_supported("把毛线帽换掉", "黑色棒球帽"))
ck("「毛线帽」支撑「黑色毛线帽」", _ref_supported("毛线帽怪怪的", "黑色毛线帽"))
ck("无品类指代按颜色解析", _ref_supported("那顶黑的", "黑色毛线帽"))

print()
print("=" * 72)
print("L2  端到端：锁定方案 + 换包")
print("=" * 72)

init_db()
rule_repo.load()
app.state.engine = RecommendEngine(rule_repo)
client = TestClient(app)

src = sqlite3.connect(str(REAL_DB))
src.row_factory = sqlite3.Row
want = ("浅蓝牛津纺衬衫", "卡其色阔腿裤", "黑色乐福鞋", "黑色托特包",
        "棕色斜挎包", "黑色链条单肩包")
rows = [dict(r) for r in src.execute(
    "SELECT * FROM clothing_items WHERE user_id='u_699853bb' AND name IN (%s)"
    % ",".join("?" * len(want)), want)]
src.close()
by_name = {r["name"]: r for r in rows}
ck("测试单品齐全", len(by_name) == len(want), sorted(by_name))
if len(by_name) != len(want):
    print("缺少单品，后续 L2 跳过")
    sys.exit(1)

FIELDS = ("item_id", "user_id", "name", "category", "sub_category", "color",
          "color_brightness", "season", "fit_snug", "fit_silhouette", "fabric",
          "style", "occasion", "warmth_level", "formality_level", "image_url", "tags")
db = SessionLocal()
db.add(User(user_id="bag_u", nickname="换包测试", city="厦门"))
for name, r in by_name.items():
    db.add(ClothingItem(**{k: r.get(k) for k in FIELDS if k in r} | {"user_id": "bag_u"}))
db.commit()
db.close()

HDR = {"Authorization": "Bearer " + issue_token("bag_u")}
# 固定天气快照：回归不能依赖真实天气（厦门夜里降到 13.7°C 时锁定方案会不达标）
TEST_WEATHER = {"city": "厦门", "temp": 22.0, "temp_min": 15.0, "temp_max": 25.0,
                "rain": "无降雨", "rain_probability": 0, "source": "open-meteo"}
r = client.post("/api/v1/chat/session",
                json={"user_id": "bag_u", "weather": TEST_WEATHER}, headers=HDR)
sid = r.json()["data"]["session_id"]


def _item(name):
    r = by_name[name]
    return {"item_id": r["item_id"], "name": r["name"],
            "category": r["category"], "sub_category": r["sub_category"],
            "color": r["color"], "season": r.get("season"),
            "warmth_level": r.get("warmth_level"), "formality_level": r.get("formality_level")}


locked = {
    "outfit_id": "o_bag_test",
    "items": [_item(n) for n in ("浅蓝牛津纺衬衫", "卡其色阔腿裤", "黑色乐福鞋", "黑色托特包")],
    "score": 73.5,
}
db = SessionLocal()
sess = db.query(ChatSession).filter(ChatSession.session_id == sid).first()
sess.constraints = {**(sess.constraints or {}), "locked_outfit": locked}
db.commit()
db.close()

# LLM 槽位带括号大类标注时，必须解析回方案里的真实单品
db = SessionLocal()
sess = db.query(ChatSession).filter(ChatSession.session_id == sid).first()
merged = _merge_llm_slots(
    {"text": text, "refine": _detect_refine(text)}, "refine",
    {"target_ref": "黑色托特包（配饰）"}, db, "bag_u", locked)
db.close()
ck("带括号的槽位解析成真实单品",
   (merged.get("refine") or {}).get("name_hint") == "黑色托特包",
   merged.get("refine"))

r = client.post(f"/api/v1/chat/{sid}/message",
                json={"action": "auto", "payload": {"text": text}}, headers=HDR)
data = r.json().get("data") or {}
outfits = data.get("outfits") or []
content = data.get("content") or ""
ck("动作是 refine", data.get("action") == "refine", data.get("action"))
ck("返回 1 套修改方案", len(outfits) == 1, len(outfits))
ck("回复明确说了替换", "换成了" in content, content)

if outfits:
    names = [it.get("name") for it in (outfits[0].get("items") or [])]
    ck("原托特包已被换掉", "黑色托特包" not in names, names)
    ck("换成了另一只包",
       any(n in names for n in ("棕色斜挎包", "黑色链条单肩包")), names)
    ck("其余 3 件保持不变",
       all(n in names for n in ("浅蓝牛津纺衬衫", "卡其色阔腿裤", "黑色乐福鞋")), names)

print()
print("=" * 72)
print(f"结果：PASS={len(PASS)}  FAIL={len(FAIL)}")
print("=" * 72)
if FAIL:
    print("\n以下换包回归未通过：")
    for f in FAIL:
        print("  - " + f)
    sys.exit(1)
print("\n换包回归全绿，可以进入功能验收。")
