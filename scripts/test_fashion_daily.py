# -*- coding: utf-8 -*-
"""「每日一条」时尚审美资讯回归测试（替代旧的多条/衣橱命中契约）。

运行：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_fashion_daily.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from app.db import FashionDailyPick, FashionInspo, SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.security import issue_token  # noqa: E402

PASS = FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  OK   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}")


db = SessionLocal()
user = db.query(__import__("app.db", fromlist=["User"]).User).first()
token = issue_token(user.user_id)
headers = {"Authorization": "Bearer " + token}
client = TestClient(app)

print("=" * 64)
print("1. 接口：每日只返回一条")
print("=" * 64)
r = client.get("/api/v1/fashion/inspo", headers=headers)
check("接口 200", r.status_code == 200)
body = r.json()
check("code=0", body.get("code") == 0)
data = body.get("data") or {}
check("mode=daily", data.get("mode") == "daily")
check("total=1", data.get("total") == 1)
check("items 只有一条", len(data.get("items") or []) == 1)
check("item 与 items[0] 一致", data.get("item") == (data.get("items") or [None])[0])
check("带日期", bool(data.get("day")))

item = data.get("item") or {}
print()
print("=" * 64)
print("2. 内容：具体、成段、中文")
print("=" * 64)
check("中文主题非空", bool(item.get("title")) and not all(ord(c) < 128 for c in item["title"]))
check("一句话看点非空", bool(item.get("summary")) and len(item["summary"]) >= 15)
detail = item.get("detail") or []
check("三段详解", len(detail) == 3)
check("三段标签正确", [d.get("label") for d in detail] == ["看点", "美学逻辑", "借鉴方式"])
check("每段都有实质内容", all(len(d.get("text") or "") >= 20 for d in detail))
check("三段不重复", len({d.get("text") for d in detail}) == 3)
check("不展示英文八卦标题", "raw_title" in item and item.get("raw_title") != item.get("title"))

print()
print("=" * 64)
print("3. 去衣橱化：不看命中、不按用户变化")
print("=" * 64)
check("无 wardrobe_hits 字段", "wardrobe_hits" not in item)
check("无 gender 字段", "gender" not in item)
other = client.get("/api/v1/fashion/inspo?limit=12&user_id=" + user.user_id,
                   headers=headers).json()
check("带用户参数结果不变", other.get("data", {}).get("item") == item)

print()
print("=" * 64)
print("4. 大图与原文链接")
print("=" * 64)
check("有原文链接", bool(item.get("link", "").startswith("http")))
check("有配图路径", bool(item.get("image")))
check("来源已标注", bool(item.get("source")))
if item.get("image"):
    p = ROOT / "data" / "uploads" / "inspo" / Path(item["image"]).name
    check("配图文件存在", p.exists())
    if p.exists():
        with Image.open(p) as im:
            w, h = im.size
        check("配图够大（宽>=600 且高>=700）", w >= 600 and h >= 700)
        print(f"       实际尺寸 {w}x{h}")

print()
print("=" * 64)
print("5. 每日精选表")
print("=" * 64)
pick = db.query(FashionDailyPick).order_by(FashionDailyPick.day.desc()).first()
check("存在精选记录", bool(pick))
check("精选指向的资讯存在", bool(db.query(FashionInspo)
                             .filter(FashionInspo.inspo_id == pick.inspo_id).first()))
check("接口返回的就是精选那条", pick.inspo_id == item.get("inspo_id"))

db.close()
print()
print(f"结果：{PASS} PASS / {FAIL} FAIL")
sys.exit(1 if FAIL else 0)
