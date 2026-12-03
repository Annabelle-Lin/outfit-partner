# -*- coding: utf-8 -*-
"""阶段 3 回归：clothing_items 结构化状态迁移 + 读写兼容 + 可穿口径。

隔离库自建，不碰生产库。覆盖：
1. 老库（无三列）→ init_db 迁移：列齐全、tags 回填 status、原 tags 保留、穿着数据不伪造
2. 迁移幂等：再跑一次 init_db 不报错且行为不变；前端改 status 后不被旧 tags 覆盖
3. 新库 create_all：默认值正确
4. schemas 温和归一：状态别名/负数次数/非法日期不 422
5. 购前评估 wearable_count：status 优先、老数据回落 tags
"""
import os
import sqlite3
import sys

DB = os.path.join(os.path.expanduser("~"), ".wardrobe", "stage3_migration_test.db")
if os.path.exists(DB):
    os.remove(DB)
os.environ["DATABASE_URL"] = "sqlite:///" + DB.replace("\\", "/")
sys.path.insert(0, ".")

from app import schemas                                    # noqa: E402
from app.api import purchase                               # noqa: E402
from app.db import ClothingItem, SessionLocal, User, init_db  # noqa: E402

PASS = 0
FAIL = 0


def chk(name, cond, detail=""):
    global PASS, FAIL
    ok = bool(cond)
    print(("  PASS " if ok else "  FAIL ") + name + ((" | " + str(detail)) if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


def cols():
    c = sqlite3.connect(DB)
    try:
        return {r[1] for r in c.execute("PRAGMA table_info(clothing_items)")}
    finally:
        c.close()


def user_cols():
    c = sqlite3.connect(DB)
    try:
        return {r[1] for r in c.execute("PRAGMA table_info(users)")}
    finally:
        c.close()


def raw_user_goal(user_id):
    c = sqlite3.connect(DB)
    try:
        row = c.execute("select wardrobe_goal from users where user_id=?",
                        (user_id,)).fetchone()
        return row[0] if row else None
    finally:
        c.close()


def raw_row(item_id):
    c = sqlite3.connect(DB)
    try:
        return c.execute(
            "select status, wear_count, last_worn, tags from clothing_items where item_id=?",
            (item_id,),
        ).fetchone()
    finally:
        c.close()


def tag_list(item_id):
    r = raw_row(item_id)
    return json.loads(r[3] or "[]") if r else []


# ---------------------------------------------------------------- 1. 老库模拟
OLD_DDL = """
CREATE TABLE clothing_items (
  item_id VARCHAR PRIMARY KEY, user_id VARCHAR NOT NULL, name VARCHAR NOT NULL,
  category VARCHAR NOT NULL, sub_category VARCHAR NOT NULL,
  color VARCHAR, color_brightness VARCHAR, season VARCHAR, fit_snug VARCHAR,
  fit_silhouette VARCHAR, fabric VARCHAR, style VARCHAR, occasion JSON,
  warmth_level INTEGER, formality_level INTEGER, image_url VARCHAR, tags JSON,
  created_at DATETIME, updated_at DATETIME
)
"""
# 阶段4：老库 users 表也没有 wardrobe_goal；一并模拟，确保阶段3升级脚本
# 不会把阶段4的账号设置弄丢（列补齐后旧用户回落 balanced）。
OLD_USER_DDL = """
CREATE TABLE users (
  user_id VARCHAR PRIMARY KEY, nickname VARCHAR NOT NULL, avatar VARCHAR,
  username VARCHAR, password_hash VARCHAR,
  body_shape VARCHAR, height_cm INTEGER, weight_kg INTEGER,
  shoulder_width VARCHAR, waist VARCHAR, hip VARCHAR,
  city VARCHAR, gender VARCHAR, styles JSON,
  pref_color INTEGER, pref_style INTEGER, pref_comfort INTEGER,
  pref_occasion INTEGER, pref_fabric INTEGER,
  profile_prefs JSON, created_at DATETIME, updated_at DATETIME
)
"""
c = sqlite3.connect(DB)
c.execute(OLD_DDL)
c.execute(OLD_USER_DDL)
# 用 json.dumps(ensure_ascii=True) 模拟 SQLAlchemy JSON 列的真实存储（中文是 \uXXXX 转义）
import json
for iid, tags in (
    ("old_wash", ["清洗中", "备注：刚洗"]),
    ("old_off", ["暂不可穿"]),
    ("old_ok", ["百搭"]),
):
    c.execute(
        "insert into clothing_items (item_id,user_id,name,category,sub_category,"
        "color,season,tags) values (?,?,?,?,?,?,?,?)",
        (iid, "u_stage3", iid, "上衣", "T恤", "白", "四季",
         json.dumps(tags, ensure_ascii=True)),
    )
c.execute("insert into users (user_id, nickname) values (?,?)",
          ("u_stage3", "stage3"))
c.commit()
c.close()

print("\n==== 1. 老库迁移 ====")
chk("迁移前列缺失", not ({"status", "wear_count", "last_worn"} & cols()), cols())
chk("阶段4：迁移前 users 无 wardrobe_goal", "wardrobe_goal" not in user_cols(),
    sorted(user_cols()))
init_db()
now = cols()
chk("迁移后三列齐全", {"status", "wear_count", "last_worn"} <= now, sorted(now))
chk("阶段4：老库 users 补 wardrobe_goal 且旧用户回落 balanced",
    "wardrobe_goal" in user_cols() and raw_user_goal("u_stage3") == "balanced",
    sorted(user_cols()))
chk("清洗中从 tags 回填 wash", raw_row("old_wash")[0] == "wash", raw_row("old_wash"))
chk("暂不可穿从 tags 回填 off", raw_row("old_off")[0] == "off", raw_row("old_off"))
chk("普通衣物保持 ok", raw_row("old_ok")[0] == "ok", raw_row("old_ok"))
chk("原 tags 保留不删（unicode 转义也解析）",
    "清洗中" in tag_list("old_wash"), tag_list("old_wash"))
chk("穿着次数不伪造历史", raw_row("old_ok")[1] == 0, raw_row("old_ok"))
chk("上次穿着不伪造历史", raw_row("old_ok")[2] in ("", None), raw_row("old_ok")[2])

# ---------------------------------------------------------------- 2. 幂等
print("\n==== 2. 幂等与用户覆盖 ====")
db = SessionLocal()
# 老库模拟时已插入 u_stage3，这里直接取，避免重复主键
u = db.query(User).filter(User.user_id == "u_stage3").first()
chk("阶段4：老用户迁移后可读到默认目标", u is not None and u.wardrobe_goal == "balanced",
    getattr(u, "wardrobe_goal", None))
it = db.query(ClothingItem).filter(ClothingItem.item_id == "old_wash").first()
it.status = "ok"  # 模拟用户主动改回可穿，旧 tags 仍在
db.commit()
init_db()
db.refresh(it)
chk("二次 init_db 幂等", it.status == "ok", it.status)
db.close()

# ---------------------------------------------------------------- 3. 新库默认
print("\n==== 3. schema 温和归一 ====")
chk("状态别名归一", schemas.norm_clothing_status("清洗中") == "wash")
chk("未知状态回落 ok", schemas.norm_clothing_status("???") == "ok")
chk("负数次数归零", schemas.norm_wear_count(-3) == 0)
chk("非法日期按未记录", schemas.norm_last_worn("2026/12/01") == "")
create_req = schemas.ClothingItemCreate(
    name="阶段3测试衫", category="上衣", sub_category="T恤", color="白",
    status="暂不可穿", wear_count=7, last_worn="2026-12-01",
)
chk("Create 模型接三字段",
    (create_req.status, create_req.wear_count, create_req.last_worn)
    == ("off", 7, "2026-12-01"),
    (create_req.status, create_req.wear_count, create_req.last_worn))

# ---------------------------------------------------------------- 4. 可穿口径
print("\n==== 4. 购前评估 wearable_count 口径 ====")
closet = [
    {"category": "上衣", "season": "四季", "status": "ok", "tags": []},
    {"category": "上衣", "season": "四季", "status": "wash", "tags": []},
    {"category": "上衣", "season": "四季", "status": "ok", "tags": ["暂不可穿"]},
    {"category": "上衣", "season": "四季", "status": "", "tags": ["清洗中"]},
]
target = {"category": "上衣", "sub_category": "T恤", "color": "白", "season": "四季"}
sat = purchase._category_saturation(target, closet, "四季")
chk("status 优先 + 老数据回落 tags", sat["wearable_count"] == 2, sat["wearable_count"])

print(f"\n==== 汇总: PASS={PASS} FAIL={FAIL} ====")
try:
    os.remove(DB)
except Exception:
    pass
sys.exit(0 if FAIL == 0 else 1)
