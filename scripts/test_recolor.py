# -*- coding: utf-8 -*-
"""「整体颜色单调 → 直接换 SKU」回归门禁（2026-12-01）。

固化两个真实事故：
  1. 用户说「整体颜色有些单调」，答案却是「已收到，请输入『推荐』…」；
  2. 随后输入「推荐」又被判成域外，回一段人设介绍，且界面根本没有推荐按钮。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_recolor.py
"""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "test_recolor.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.db import SessionLocal, init_db, User, ClothingItem, ChatSession  # noqa: E402
from app.agent.engine import (  # noqa: E402
    RecommendContext, RecommendEngine, minimal_category_key, normalize_category,
    rule_repo,
)
from app.api.chat import (  # noqa: E402
    _classify_intent, _classify_verdict, _detect_recolor, _is_bare_recommend,
)
from app.config import DB_PATH as REAL_DB  # noqa: E402
from app.security import issue_token  # noqa: E402

PASS, FAIL = [], []


def ck(name: str, cond: bool, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   {str(detail)[:130]}" if detail else ""))


print("=" * 72)
print("L1  意图识别与引擎换色")
print("=" * 72)

for text, intent in (("整体颜色有些单调", "recolor"), ("颜色太单调了", "recolor"),
                     ("换个颜色", "recolor"), ("颜色太深", "recolor"),
                     ("不要黑色", "recommend"), ("换成裙子", "refine"),
                     ("推荐", "recommend")):
    ck(f"「{text}」判为 {intent}", _classify_intent(text) == intent,
       _classify_intent(text))

ck("「整体颜色有些单调」不被 LLM 域外判断带偏",
   _classify_verdict("整体颜色有些单调")["domain"] == "in",
   _classify_verdict("整体颜色有些单调"))
ck("裸「推荐」短路走推荐", _is_bare_recommend("推荐") and _is_bare_recommend("再推荐"))
ck("点名色进入换色槽位",
   (_detect_recolor("换成蓝色") or {}).get("colors") == ["蓝"],
   _detect_recolor("换成蓝色"))

rule_repo.load()
eng = RecommendEngine(rule_repo)


def it(iid, name, cat, sub, color, bright, warmth=2):
    return {"item_id": iid, "name": name, "category": cat, "sub_category": sub,
            "color": color, "color_brightness": bright, "warmth_level": warmth,
            "formality_level": 3, "season": "四季"}


base = [it("a", "黑色长袖衬衫", "上装", "衬衫", "黑", "暗色"),
        it("b", "黑色直筒牛仔裤", "下装", "牛仔裤", "黑", "暗色"),
        it("c", "黑色乐福鞋", "鞋", "乐福鞋", "黑", "暗色"),
        it("d", "黑色托特包", "配饰", "包包", "黑", "暗色")]
all_items = base + [
    it("e", "米色亚麻衬衫", "上装", "衬衫", "米", "亮色"),
    it("f", "深蓝直筒牛仔裤", "下装", "牛仔裤", "蓝", "暗色"),
    it("g", "棕色斜挎包", "配饰", "包包", "棕", "暗色"),
    it("h", "米白色A字半身裙", "下装", "半身裙", "米", "亮色"),
]
ctx = RecommendContext(user_id="recolor_u", weather_temp=22,
                       weather_temp_min=15, weather_temp_max=25)
res = eng.recolor(base, all_items, ctx, "丰富")
changes = res.get("changes") or []
new_items = (res.get("outfit") or {}).get("items") or []
ck("换色返回单套方案", bool(res.get("outfit")), res.get("reason"))
ck("至少换掉一件 SKU", len(changes) >= 1, changes)
ck("最多换两件", len(changes) <= 2, changes)
by_id = {x["item_id"]: x for x in all_items}
for ch in changes:
    old = next(x for x in base if x["name"] == ch["from"])
    new = next(x for x in all_items if x["name"] == ch["to"])
    ck(f"{ch['from']}→{ch['to']} 同大类",
       normalize_category(old["category"]) == normalize_category(new["category"]))
    ck(f"{ch['from']}→{ch['to']} 同最小品类",
       minimal_category_key(old) == minimal_category_key(new))
    ck(f"{ch['from']}→{ch['to']} 颜色不同", old["color"] != new["color"])
ck("不会借换色把牛仔裤换成半身裙",
   all(x["name"] != "米白色A字半身裙" for x in new_items), [x["name"] for x in new_items])
ck("换色后仍只有一只包",
   len([x for x in new_items if x["sub_category"] == "包包"]) == 1,
   [x["name"] for x in new_items])

no_alt = [it("z1", "黑色Polo衫", "上装", "Polo衫", "黑", "暗色"),
          it("z2", "黑色西装裤", "下装", "西裤", "黑", "暗色"),
          it("z3", "黑色乐福鞋", "鞋", "乐福鞋", "黑", "暗色"),
          it("z4", "黑色托特包", "配饰", "包包", "黑", "暗色")]
no_res = eng.recolor(no_alt, no_alt, ctx, "丰富")
ck("无可换颜色时明确说明", no_res.get("outfit") is None
   and "同版型" in (no_res.get("reason") or ""), no_res.get("reason"))

print()
print("=" * 72)
print("L2  端到端：颜色单调 → 换 SKU；推荐 → 出卡片")
print("=" * 72)

init_db()
app.state.engine = eng
client = TestClient(app)

src = sqlite3.connect(str(REAL_DB))
src.row_factory = sqlite3.Row
want = ("黑色长袖衬衫", "黑色直筒牛仔裤", "黑色乐福鞋", "黑色托特包",
        "米色亚麻衬衫", "深蓝直筒牛仔裤", "棕色斜挎包", "米色休闲裤",
        "浅蓝牛津纺衬衫", "卡其色阔腿裤", "白色皮质运动鞋")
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
db.add(User(user_id="recolor_u", nickname="换色测试", city="厦门"))
for name, r in by_name.items():
    db.add(ClothingItem(**{k: r.get(k) for k in FIELDS if k in r} | {"user_id": "recolor_u"}))
db.commit()
db.close()


def _item(name):
    r = by_name[name]
    return {"item_id": r["item_id"], "name": r["name"],
            "category": r["category"], "sub_category": r["sub_category"],
            "color": r["color"], "season": r.get("season"),
            "warmth_level": r.get("warmth_level"),
            "formality_level": r.get("formality_level")}


HDR = {"Authorization": "Bearer " + issue_token("recolor_u")}
# 固定天气快照：回归不能依赖真实天气（夜里降温会让锁定方案不达标）
TEST_WEATHER = {"city": "厦门", "temp": 22.0, "temp_min": 15.0, "temp_max": 25.0,
                "rain": "无降雨", "rain_probability": 0, "source": "open-meteo"}
sid = client.post("/api/v1/chat/session",
                  json={"user_id": "recolor_u", "weather": TEST_WEATHER},
                  headers=HDR).json()["data"]["session_id"]
locked = {
    "outfit_id": "o_recolor_test",
    "items": [_item(n) for n in ("黑色长袖衬衫", "黑色直筒牛仔裤",
                                 "黑色乐福鞋", "黑色托特包")],
    "score": 73.5,
}
db = SessionLocal()
sess = db.query(ChatSession).filter(ChatSession.session_id == sid).first()
sess.constraints = {**(sess.constraints or {}), "locked_outfit": locked}
db.commit()
db.close()

r = client.post(f"/api/v1/chat/{sid}/message",
                json={"action": "auto", "payload": {"text": "整体颜色有些单调"}},
                headers=HDR)
data = r.json().get("data") or {}
outfits = data.get("outfits") or []
content = data.get("content") or ""
ck("动作是 recolor", data.get("action") == "recolor", data.get("action"))
ck("直接回一张新卡片", len(outfits) == 1, len(outfits))
ck("没有无用兜底文案", "请输入" not in content and "推荐按钮" not in content, content)
ck("回复说明换了什么", "换成" in content, content)

if outfits:
    names = [i.get("name") for i in (outfits[0].get("items") or [])]
    changed = [n for n in names if n not in
               ("黑色长袖衬衫", "黑色直筒牛仔裤", "黑色乐福鞋", "黑色托特包")]
    ck("至少有颜色不同的新 SKU", bool(changed), names)
    ck("仍是同最小品类替换",
       all(by_name[n]["sub_category"] in ("衬衫", "牛仔裤") for n in changed), changed)
    ck("原有乐福鞋保留", "黑色乐福鞋" in names, names)
    ck("整套只有一只包",
       len([n for n in names if by_name[n]["sub_category"] == "包包"]) == 1, names)

r = client.post(f"/api/v1/chat/{sid}/message",
                json={"action": "auto", "payload": {"text": "推荐"}}, headers=HDR)
data = r.json().get("data") or {}
ck("裸「推荐」走推荐/澄清链路",
   data.get("action") in ("recommend", "clarify"), data.get("action"))
if data.get("action") == "recommend":
    ck("推荐返回方案卡片", len(data.get("outfits") or []) >= 1,
       len(data.get("outfits") or []))
else:
    ck("缺场合温度时给可执行澄清",
       "先确认" in (data.get("content") or ""), data.get("content"))
ck("推荐不再回人设/域外/按钮文案",
   all(x not in (data.get("content") or "")
       for x in ("这个问题我就不硬答", "已收到", "推荐按钮")),
   data.get("content"))

print()
print("=" * 72)
print(f"结果：PASS={len(PASS)}  FAIL={len(FAIL)}")
print("=" * 72)
if FAIL:
    print("\n以下换色回归未通过：")
    for f in FAIL:
        print("  - " + f)
    sys.exit(1)
print("\n换色与推荐链路全绿，可以进入功能验收。")
