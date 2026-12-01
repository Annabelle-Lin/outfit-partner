# -*- coding: utf-8 -*-
"""时尚资讯接口专项验证（2026-11-30）。

验证点：
1. GET /api/v1/fashion/inspo 返回中文主题，不显示英文八卦标题
2. 衣橱命中排序：有命中单品的资讯排前
3. 性别过滤：相反性别的图不推给已知性别用户
4. 原文链接保留、缓存字段读库、降级 fallback
5. 前端渲染所需字段齐全
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DB = os.path.join(tempfile.mkdtemp(), "fashion_test.db")
os.environ["DATABASE_URL"] = f"sqlite:///{DB}"
os.environ.pop("DEEPSEEK_API_KEY", None)
os.environ.pop("ZHIPU_API_KEY", None)

from fastapi.testclient import TestClient

from app.db import init_db, SessionLocal, User, ClothingItem, FashionInspo, SessionLocal as SL
from app.main import app

init_db()
client = TestClient(app)
PASS, FAIL = [], []


def ck(name, cond, got=None):
    (PASS if cond else FAIL).append(name)
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond or got is None else f"  got={got}"))


# 注册拿 token（鉴权中间件要求 /api/v1 下全部带 token）
reg = client.post("/api/v1/user/register", json={
    "nickname": "测试用户", "username": "fashion_tester", "password": "test123456"
})
if reg.status_code != 200 or reg.json().get("code") != 0:
    print("注册失败：", reg.status_code, str(reg.json())[:200])
    sys.exit(1)
reg_data = reg.json()["data"]
uid = reg_data["user"]["user_id"]
hdr = {"Authorization": f"Bearer {reg_data['token']}"}

db = SessionLocal()
u = db.query(User).filter(User.user_id == uid).first()
u.gender, u.city, u.styles = "female", "福州", ["简约"]
db.add_all([
    ClothingItem(item_id="i1", user_id=uid, name="酒红针织衫", category="上装",
                 sub_category="针织衫", color="酒红", style="简约", fabric="针织",
                 warmth_level=3, season="秋冬", image_url="/uploads/1.jpg"),
    ClothingItem(item_id="i2", user_id=uid, name="黑色西装裤", category="下装",
                 sub_category="西装裤", color="黑", style="通勤", fabric="混纺",
                 warmth_level=2, season="四季", image_url="/uploads/2.jpg"),
])
db.add_all([
    FashionInspo(inspo_id="a", source="vogue", title="Jennifer Lopez Matches Her Manicure",
                 link="https://vogue.com/a", image_path="/uploads/inspo/a.jpg",
                 tags=["红色", "酒红", "上装"], batch="2026-11",
                 zh_title="酒红上衣点睛搭配", zh_summary="这季用酒红上装配基础色下装。"),
    FashionInspo(inspo_id="b", source="elle", title="Best Wedding Dresses for Every Ceremony",
                 link="https://elle.com/b", image_path="/uploads/inspo/b.jpg",
                 tags=["婚礼"], batch="2026-11",
                 zh_title="婚礼宾客穿搭思路", zh_summary="轻盈材质配柔和色调。"),
    FashionInspo(inspo_id="c", source="elle", title="Men's Fall Layering Guide",
                 link="https://elle.com/c", image_path="/uploads/inspo/c.jpg",
                 tags=["秋季", "男装"], batch="2026-11",
                 zh_title="秋季男装叠穿指南", zh_summary="内搭衬衫外罩针织衫。"),
    FashionInspo(inspo_id="d", source="vogue", title="Black Friday Sale Arrives Early",
                 link="https://vogue.com/d", image_path="/uploads/inspo/d.jpg",
                 tags=["黑色"], batch="2026-11",
                 zh_title="", zh_summary=""),  # 无缓存，测降级
])
db.commit()
db.close()

print("=" * 68)
print("1. 接口基础与中文化")
print("=" * 68)
r = client.get("/api/v1/fashion/inspo", headers=hdr, params={"limit": 12})
ck("接口 200", r.status_code == 200, r.status_code)
body = r.json()
ck("code=0", body.get("code") == 0, body.get("code"))
items = (body.get("data") or {}).get("items") or []
ck("返回条目非空", len(items) > 0, len(items))
ck("标题均为中文（无英文八卦标题）",
   all("Jennifer" not in it.get("title", "") and "Wedding" not in it.get("title", "")
       for it in items))
ck("每条有 summary/解读", all(it.get("summary") for it in items))
ck("每条有原文链接", all(it.get("link", "").startswith("https://") for it in items))
ck("每条有配图路径", all(it.get("image") for it in items))
ck("每条有来源与批次", all(it.get("source") in ("Vogue", "ELLE") and it.get("batch") for it in items))

print()
print("=" * 68)
print("2. 衣橱命中排序")
print("=" * 68)
r2 = client.get("/api/v1/fashion/inspo", headers=hdr, params={"limit": 12, "user_id": uid})
items2 = (r2.json().get("data") or {}).get("items") or []
by_id = {it["inspo_id"]: it for it in items2}
ck("命中酒红上衣的条目有 wardrobe_hits>0",
   "a" in by_id and by_id["a"]["wardrobe_hits"] > 0,
   by_id.get("a", {}).get("wardrobe_hits"))
order = [it["inspo_id"] for it in items2]
ck("命中条目排在纯婚礼八卦之前",
   "a" in order and "b" in order and order.index("a") < order.index("b"), order)

print()
print("=" * 68)
print("3. 性别过滤")
print("=" * 68)
ck("女用户不收男装资讯", "c" not in by_id, order)
r3 = client.get("/api/v1/fashion/inspo", headers=hdr, params={"limit": 12})
items3 = (r3.json().get("data") or {}).get("items") or []
ck("未指定用户时不做性别过滤",
   any(it["inspo_id"] == "c" for it in items3))

print()
print("=" * 68)
print("4. 降级与字段")
print("=" * 68)
d = by_id.get("d") or next((it for it in items3 if it["inspo_id"] == "d"), {})
ck("无缓存时按标签降级为中文标题",
   d.get("title") and "黑色" in d["title"] and "Black Friday" not in d["title"],
   d.get("title"))
ck("降级仍有解读", bool(d.get("summary")))
ck("frontend 字段齐全",
   all(k in (items3[0] if items3 else {}) for k in
       ("title", "summary", "source", "batch", "tags", "image", "link", "wardrobe_hits")))

print()
print("=" * 68)
print(f"结果：{len(PASS)} PASS / {len(FAIL)} FAIL")
if FAIL:
    print("失败项：", FAIL)
    sys.exit(1)
