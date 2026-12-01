# -*- coding: utf-8 -*-
"""「同一最小品类最多一件」回归门禁（2026-12-01）。

固化真实事故：锁定方案里已有「黑色链条单肩包」，用户说「再加个配饰」，
augment 只排除了已在方案里的 item_id，于是又加了一只「黑色托特包」，
一套里出现两个包。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_outfit_uniqueness.py
"""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 强制离线：测本地兜底链路，不让 .env 里的 key 触发网络调用
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "test_outfit_uniqueness.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.db import SessionLocal, init_db, User, ClothingItem, ChatSession  # noqa: E402
from app.agent.engine import (  # noqa: E402
    RecommendContext, RecommendEngine, minimal_category_key, minimal_category_keys,
    rule_repo,
)
from app.api.chat import _detect_add  # noqa: E402
from app.config import DB_PATH as REAL_DB  # noqa: E402
from app.security import issue_token  # noqa: E402

PASS, FAIL = [], []


def ck(name: str, cond: bool, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   {str(detail)[:130]}" if detail else ""))


rule_repo.load()
eng = RecommendEngine(rule_repo)

print("=" * 72)
print("L1  最小品类归一与 F022 硬规则")
print("=" * 72)

ck("托特包/链条包的子品类键是「包包」",
   minimal_category_key({"sub_category": "包包"}) == "包包")
ck("阔腿裤归一成长裤",
   minimal_category_keys([{"sub_category": "阔腿裤"}, {"sub_category": "长裤"}]) == ["长裤", "长裤"])
ck("缺子品类的历史数据不参与判定",
   minimal_category_keys([{"sub_category": ""}, {"sub_category": None}]) == [])


def it(iid, name, cat, sub, warmth=2):
    return {"item_id": iid, "name": name, "category": cat, "sub_category": sub,
            "color": "黑", "warmth_level": warmth, "formality_level": 3,
            "season": "四季", "image_url": ""}


def outfit(items):
    return {"items": items, "fingerprint": "_".join(i["item_id"] for i in items),
            "categories": {i["category"] for i in items},
            "sub_categories": {i["sub_category"] for i in items},
            "colors": [i.get("color", "") for i in items if i.get("color")]}


ctx = RecommendContext(user_id="uniq_u", weather_temp=23.0,
                       weather_temp_min=15.0, weather_temp_max=25.0,
                       occasion="日常")
bag1 = it("b1", "黑色托特包", "配饰", "包包")
bag2 = it("b2", "黑色链条单肩包", "配饰", "包包")
shirt = it("s1", "浅蓝牛津纺衬衫", "上装", "衬衫", 2)
pants = it("p1", "卡其色阔腿裤", "下装", "长裤", 2)
shoes = it("h1", "黑色乐福鞋", "鞋", "乐福鞋", 2)
glasses = it("g1", "黑色方框墨镜", "配饰", "墨镜")

ck("两只不同包 → F022",
   eng._reject_reason(outfit([shirt, pants, shoes, bag1, bag2]), ctx) == "F022",
   eng._reject_reason(outfit([shirt, pants, shoes, bag1, bag2]), ctx))
ck("包 + 墨镜 → 不触发 F022",
   eng._reject_reason(outfit([shirt, pants, shoes, bag1, glasses]), ctx) != "F022",
   eng._reject_reason(outfit([shirt, pants, shoes, bag1, glasses]), ctx))
ck("「再加个配饰」识别为 augment",
   (_detect_add("再加个配饰") or {}).get("category") == "配饰",
   _detect_add("再加个配饰"))

base = [shirt, pants, shoes, bag2]
all_items = base + [bag1, glasses]
res = eng.augment(base, "配饰", all_items, ctx)
added = (res.get("outfit") or {}).get("items") or []
added_names = {i["name"] for i in added}
ck("augment 仍加出一件", bool(res.get("outfit")), res.get("reason"))
ck("加配饰不会再加第二只包",
   len([i for i in added if i["sub_category"] == "包包"]) == 1, added_names)
ck("补的是其他最小品类", "黑色方框墨镜" in added_names, added_names)

only_bags = eng.augment(base, "配饰", base + [bag1], ctx)
ck("全是包时明确拒绝添加", only_bags.get("outfit") is None, only_bags.get("reason"))
ck("拒绝提示点名品类与换包入口",
   "包包" in (only_bags.get("reason") or "") and "换个包" in (only_bags.get("reason") or ""),
   only_bags.get("reason"))

print()
print("=" * 72)
print("L2  端到端：锁定方案 + 「再加个配饰」")
print("=" * 72)

init_db()
app.state.engine = eng
client = TestClient(app)

src = sqlite3.connect(str(REAL_DB))
src.row_factory = sqlite3.Row
want = ("浅蓝牛津纺衬衫", "卡其色阔腿裤", "黑色乐福鞋", "黑色链条单肩包",
        "黑色托特包", "棕色斜挎包", "黑色方框墨镜", "简约腕表", "黑色棒球帽")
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
db.add(User(user_id="uniq_u", nickname="唯一性测试", city="厦门"))
for name, r in by_name.items():
    db.add(ClothingItem(**{k: r.get(k) for k in FIELDS if k in r} | {"user_id": "uniq_u"}))
db.commit()
db.close()


def _item(name):
    r = by_name[name]
    return {"item_id": r["item_id"], "name": r["name"],
            "category": r["category"], "sub_category": r["sub_category"],
            "color": r["color"], "season": r.get("season"),
            "warmth_level": r.get("warmth_level"),
            "formality_level": r.get("formality_level")}


HDR = {"Authorization": "Bearer " + issue_token("uniq_u")}
# 固定天气快照：回归不能依赖真实天气（夜里降温会让锁定方案不达标）
TEST_WEATHER = {"city": "厦门", "temp": 22.0, "temp_min": 15.0, "temp_max": 25.0,
                "rain": "无降雨", "rain_probability": 0, "source": "open-meteo"}
sid = client.post("/api/v1/chat/session",
                  json={"user_id": "uniq_u", "weather": TEST_WEATHER},
                  headers=HDR).json()["data"]["session_id"]
locked = {
    "outfit_id": "o_uniq_test",
    "items": [_item(n) for n in ("浅蓝牛津纺衬衫", "卡其色阔腿裤",
                                 "黑色乐福鞋", "黑色链条单肩包")],
    "score": 73.5,
}
db = SessionLocal()
sess = db.query(ChatSession).filter(ChatSession.session_id == sid).first()
sess.constraints = {**(sess.constraints or {}), "locked_outfit": locked}
db.commit()
db.close()

r = client.post(f"/api/v1/chat/{sid}/message",
                json={"action": "auto", "payload": {"text": "再加个配饰"}}, headers=HDR)
data = r.json().get("data") or {}
outfits = data.get("outfits") or []
content = data.get("content") or ""
ck("动作是 augment", data.get("action") == "augment", data.get("action"))
ck("返回 1 套修改方案", len(outfits) == 1, len(outfits))
ck("回复说加了东西", "加了" in content, content)

if outfits:
    names = [i.get("name") for i in (outfits[0].get("items") or [])]
    bag_names = [n for n in names if by_name[n]["sub_category"] == "包包"]
    ck("整套只剩一只包", len(bag_names) == 1, (names, bag_names))
    ck("原有的链条单肩包保留", "黑色链条单肩包" in names, names)
    ck("新增件不是包",
       any(n in names for n in ("黑色方框墨镜", "简约腕表", "黑色棒球帽")), names)
    ck("其余三件不变",
       all(n in names for n in ("浅蓝牛津纺衬衫", "卡其色阔腿裤", "黑色乐福鞋")), names)

print()
print("=" * 72)
print(f"结果：PASS={len(PASS)}  FAIL={len(FAIL)}")
print("=" * 72)
if FAIL:
    print("\n以下唯一性回归未通过：")
    for f in FAIL:
        print("  - " + f)
    sys.exit(1)
print("\n最小品类唯一性全绿，可以进入功能验收。")
