# -*- coding: utf-8 -*-
"""数据库层：SQLite + SQLAlchemy。

- 7 张表对应计划书 8.2 节数据模型
- 启动时自动建表
- JSON 字段统一用 JSON 字符串存储，Pydantic 模型负责校验
"""
from datetime import datetime

from sqlalchemy import JSON, Column, DateTime, Float, ForeignKey, Integer, String, create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship, sessionmaker

from app import config

Base = declarative_base()
engine = create_engine(
    config.DATABASE_URL,
    connect_args={"check_same_thread": False} if config.DATABASE_URL.startswith("sqlite") else {},
    echo=False,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def get_db():
    """FastAPI Depends 用生成器。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class User(Base):
    """用户表。"""

    __tablename__ = "users"

    user_id = Column(String, primary_key=True, index=True)
    nickname = Column(String, nullable=False)
    avatar = Column(String, default="")

    # 登录凭证：username 唯一（应用层保证），password_hash 为不可逆摘要
    username = Column(String, index=True, default="")
    password_hash = Column(String, default="")

    # 体型
    body_shape = Column(String, default="")
    height_cm = Column(Integer, default=0)
    weight_kg = Column(Integer, default=0)
    shoulder_width = Column(String, default="")
    waist = Column(String, default="")
    hip = Column(String, default="")

    # 资料扩展：常用城市 / 性别 / 常用风格（多选，JSON 数组）
    city = Column(String, default="")
    gender = Column(String, default="")
    styles = Column(JSON, default=list)

    # 长期偏好 1-10
    pref_color = Column(Integer, default=5)
    pref_style = Column(Integer, default=5)
    pref_comfort = Column(Integer, default=5)
    pref_occasion = Column(Integer, default=5)
    pref_fabric = Column(Integer, default=5)

    # 动态用户画像（2026-11-24）： festivals / occasions / fabric 等多项偏好，
    # 由反馈递进更新并带时间衰减；chat.py / feedback.py 依赖此字段。
    profile_prefs = Column(JSON, default=dict)

    # 阶段 4（2026-12-02）：衣橱目标，决定购前评估 category_saturation
    # 的 pressure 分档倍率。code 见 app/wardrobe_goals.py；老库默认 balanced。
    wardrobe_goal = Column(String, default="balanced")

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ClothingItem(Base):
    """衣物单品表。"""

    __tablename__ = "clothing_items"

    item_id = Column(String, primary_key=True, index=True)
    user_id = Column(String, index=True, nullable=False)
    name = Column(String, nullable=False)
    category = Column(String, nullable=False)  # 上装/下装/外套/鞋/连衣裙/配饰
    sub_category = Column(String, nullable=False)

    color = Column(String, default="")
    color_brightness = Column(String, default="")
    season = Column(String, default="四季")
    fit_snug = Column(String, default="")
    fit_silhouette = Column(String, default="")
    fabric = Column(String, default="")
    style = Column(String, default="")
    occasion = Column(JSON, default=list)  # ["通勤", "上课"]

    warmth_level = Column(Integer, default=3)  # 1-5
    formality_level = Column(Integer, default=3)  # 1-5

    image_url = Column(String, default="")
    tags = Column(JSON, default=list)

    # 阶段 3（2026-12-02）：结构化穿着状态/频次。
    # status: ok=可穿 / wash=清洗中 / off=暂不可穿（沿用前端既有 code，不另造枚举）
    # last_worn: ISO 日期字符串 YYYY-MM-DD，空串表示从未记录
    status = Column(String, default="ok")
    wear_count = Column(Integer, default=0)
    last_worn = Column(String, default="")

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ChatSession(Base):
    """对话会话表。"""

    __tablename__ = "chat_sessions"

    session_id = Column(String, primary_key=True, index=True)
    user_id = Column(String, index=True, nullable=False)
    status = Column(String, default="active")  # active / ended

    occasion = Column(String, default="")
    weather_city = Column(String, default="")
    weather_temp = Column(Float, default=22.0)
    # 2026-11-30：早晚温差单独存。低温硬规则只看这里，不用代表温度替代。
    weather_temp_min = Column(Float, nullable=True)
    weather_temp_max = Column(Float, nullable=True)
    weather_rain = Column(String, default="未知")
    # 降雨概率（0-100）：比天气文案更可靠，用于判断是否需要避雨鞋履
    weather_rain_prob = Column(Float, nullable=True)
    weather_source = Column(String, default="")  # passed / realtime / unavailable

    temp_pref_color = Column(String, default="")  # 亮色/暗色
    temp_pref_style = Column(String, default="")  # 基础款/设计款

    constraints = Column(JSON, default=dict)  # {exclude_colors: [], replace: []}
    shown_outfit_ids = Column(JSON, default=list)
    remaining_count = Column(Integer, default=10)

    messages = relationship("ChatMessage", back_populates="session", lazy="selectin", order_by="ChatMessage.created_at")

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ChatMessage(Base):
    """对话消息表。"""

    __tablename__ = "chat_messages"

    message_id = Column(String, primary_key=True, index=True)
    session_id = Column(String, ForeignKey("chat_sessions.session_id"), index=True, nullable=False)
    role = Column(String, nullable=False)  # user / agent
    action = Column(String, default="free_text")
    content = Column(String, default="")
    outfits = Column(JSON, default=list)  # [outfit_id, ...]
    payload = Column(JSON, default=dict)  # 原始请求/响应载荷

    session = relationship("ChatSession", back_populates="messages")

    created_at = Column(DateTime, default=datetime.utcnow)


class FeedbackRecord(Base):
    """反馈记录表。"""

    __tablename__ = "feedback_records"

    record_id = Column(String, primary_key=True, index=True)
    user_id = Column(String, index=True, nullable=False)
    session_id = Column(String, index=True, default="")
    outfit_id = Column(String, default="")
    rating = Column(Integer, default=1)  # 2=喜欢 1=一般 0=不喜欢
    tags = Column(JSON, default=list)
    comment = Column(String, default="")
    # 2.3 偏好可撤销：记录这条反馈对 5 维偏好造成的增量，撤销时可精确回退
    evidence = Column(JSON, default=dict)

    created_at = Column(DateTime, default=datetime.utcnow)


class PurchaseEvaluation(Base):
    """购前评估记录表。"""

    __tablename__ = "purchase_evaluations"

    evaluation_id = Column(String, primary_key=True, index=True)
    user_id = Column(String, index=True, nullable=False)
    target_item = Column(JSON, default=dict)
    result = Column(JSON, default=dict)

    created_at = Column(DateTime, default=datetime.utcnow)


class OutfitRecord(Base):
    """搭配方案记录表（用于会话内去重与历史回溯）。"""

    __tablename__ = "outfit_records"

    outfit_id = Column(String, primary_key=True, index=True)
    user_id = Column(String, index=True, nullable=False)
    session_id = Column(String, index=True, nullable=False)
    items = Column(JSON, default=list)  # [{item_id, category, name, image_url}]
    score = Column(Float, default=0.0)
    reason_summary = Column(String, default="")
    reason_points = Column(JSON, default=list)
    is_diff = Column(Integer, default=1)  # 0/1

    created_at = Column(DateTime, default=datetime.utcnow)


class FashionInspo(Base):
    """时尚资讯灵感图（多源 RSS 采集）。

    只存 RSS 自带的标题、链接、图片本地路径与从条目提取的中文标签，
    不转载正文。图片下载到 data/uploads/inspo/，由 /uploads 静态挂载对外提供。
    """
    __tablename__ = "fashion_inspo"

    inspo_id = Column(String, primary_key=True, index=True)
    source = Column(String, default="")       # vogue / elle / bazaar / ...
    title = Column(String, default="")
    link = Column(String, default="")
    image_path = Column(String, default="")   # /uploads/inspo/xxx.jpg
    image_url = Column(String, default="")    # 原始 CDN 地址，用于去重
    summary = Column(String, default="")      # RSS description 摘要
    tags = Column(JSON, default=list)         # 中文标签：颜色/风格/单品
    batch = Column(String, default="")        # 采集批次 YYYY-MM
    fetched_at = Column(DateTime, default=datetime.utcnow)
    # 首页「时尚资讯」板块：把资讯改写成中文主题 + 一句看点 + 逐条图文详解。
    # 由 LLM 生成后写回缓存；无 key / 失败时前端降级显示标签。
    zh_title = Column(String, default="")
    zh_summary = Column(String, default="")
    # [{"label": "看点", "text": "..."}, {"label": "美学逻辑", "text": "..."}, ...]
    zh_detail = Column(JSON, default=list)


class FashionDailyPick(Base):
    """每日精选：一天只推一条，纯审美积累，不与用户衣橱挂钩。

    当天采集失败时保留上一日的 pick，前端始终有内容可看。
    """
    __tablename__ = "fashion_daily_pick"

    day = Column(String, primary_key=True)    # YYYY-MM-DD
    inspo_id = Column(String, index=True, nullable=False)
    picked_at = Column(DateTime, default=datetime.utcnow)


def _ensure_user_columns():
    """轻量迁移：给已存在的 users 表补齐新增列（SQLite 不支持 ADD COLUMN IF NOT EXISTS）。"""
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("users")}
    wanted = {
        "city": "VARCHAR",
        "gender": "VARCHAR",
        "styles": "JSON",
        "username": "VARCHAR",
        "password_hash": "VARCHAR",
        "profile_prefs": "JSON",
        # 阶段 4：老账号也必须有目标字段；显式给默认值，避免 NULL 在响应里
        # 变成 null 让前端误以为用户设置了「未知目标」。
        "wardrobe_goal": "VARCHAR DEFAULT 'balanced'",
    }
    with engine.begin() as conn:
        for name, coltype in wanted.items():
            if name not in existing:
                conn.execute(text(f'ALTER TABLE users ADD COLUMN {name} {coltype}'))


def _ensure_session_columns():
    """轻量迁移：给已存在的 chat_sessions 表补齐新增列。"""
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    if "chat_sessions" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("chat_sessions")}
    wanted = {
        "weather_rain_prob": "FLOAT",
        "weather_temp_min": "FLOAT",
        "weather_temp_max": "FLOAT",
    }
    with engine.begin() as conn:
        for name, coltype in wanted.items():
            if name not in existing:
                conn.execute(text(f'ALTER TABLE chat_sessions ADD COLUMN {name} {coltype}'))


def _ensure_inspo_columns():
    """给已存在的 fashion_inspo 表补中文主题 / 图文详解列（老库迁移）。"""
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    if "fashion_inspo" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("fashion_inspo")}
    wanted = {"zh_title": "VARCHAR", "zh_summary": "VARCHAR", "zh_detail": "JSON"}
    with engine.begin() as conn:
        for name, coltype in wanted.items():
            if name not in existing:
                conn.execute(text(f'ALTER TABLE fashion_inspo ADD COLUMN {name} {coltype}'))


def _ensure_clothing_columns():
    """阶段 3 迁移：给老库 clothing_items 补 status / wear_count / last_worn。

    四条硬约束（Vivian 的「一步到位」要求）：
    1. **幂等**：SQLite 没有 ADD COLUMN IF NOT EXISTS，先 inspect 再补；重复执行不报错。
    2. **从 tags 回填 status**：老库把「清洗中/暂不可穿」写在 tags 里（JSON 数组）。
       必须用 Python `json.loads` 解析后比较，不能用 SQL LIKE——SQLAlchemy 的 JSON 类型
       把中文写成 `\\u6e17\\u6d17\\u4e2d` 转义，LIKE '%清洗中%' 永远匹配不到（实测踩坑）。
       迁移后 status 取值为 ok/wash/off，**保留 tags 原样**（不删历史，前端与购前
       评估仍可读 tags 兼容未迁移数据）。
    3. **只回填一次**：用 `schema_migrations` 标记表记录，防止用户后来主动改回 ok
       时被旧 tags 反复覆盖。标记表缺失时补做一次回填，兼容「列已加但回填没做」的库。
    4. **不猜历史穿着数据**：wear_count 默认 0、last_worn 默认空串，不做伪精确回填。
    """
    import json
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    if "clothing_items" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("clothing_items")}
    with engine.begin() as conn:
        if "status" not in existing:
            conn.execute(text("ALTER TABLE clothing_items ADD COLUMN status VARCHAR DEFAULT 'ok'"))
        if "wear_count" not in existing:
            conn.execute(text("ALTER TABLE clothing_items ADD COLUMN wear_count INTEGER DEFAULT 0"))
        if "last_worn" not in existing:
            conn.execute(text("ALTER TABLE clothing_items ADD COLUMN last_worn VARCHAR DEFAULT ''"))

        # 标记表：精确一次回填，且能补做「列已存在但回填未执行」的历史遗留
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name VARCHAR PRIMARY KEY, applied_at DATETIME)"
        ))
        done = conn.execute(text(
            "SELECT 1 FROM schema_migrations WHERE name='clothing_status_backfill_v1'"
        )).fetchone()
        if done:
            return

        rows = conn.execute(text("SELECT item_id, tags, status FROM clothing_items")).fetchall()
        for item_id, tags_raw, status in rows:
            if status and status != "ok":
                continue  # 用户已确认过状态，不覆盖
            try:
                parsed = json.loads(tags_raw or "[]")
                tags = [str(x) for x in parsed] if isinstance(parsed, list) else []
            except (TypeError, ValueError):
                tags = []
            new_status = None
            if "清洗中" in tags:
                new_status = "wash"
            elif "暂不可穿" in tags:
                new_status = "off"
            if new_status:
                conn.execute(text(
                    "UPDATE clothing_items SET status=:s WHERE item_id=:i"
                ), {"s": new_status, "i": item_id})
        conn.execute(text(
            "INSERT INTO schema_migrations (name, applied_at) "
            "VALUES ('clothing_status_backfill_v1', CURRENT_TIMESTAMP)"
        ))


def init_db():
    """启动时建表，并补齐历史库缺失的新列。"""
    Base.metadata.create_all(bind=engine)
    _ensure_user_columns()
    _ensure_session_columns()
    _ensure_inspo_columns()
    _ensure_clothing_columns()

# ---------- 轻量 schema 迁移（2.3 新增 evidence 列） ----------
def _ensure_columns() -> None:
    """老库补列。create_all 不会给已存在的表加列，这里显式 ALTER 一次。"""
    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            rows = [r for r in conn.execute(text("PRAGMA table_info(feedback_records)"))]
            cols = [r[1] for r in rows]
            if cols and "evidence" not in cols:
                conn.execute(text("ALTER TABLE feedback_records ADD COLUMN evidence JSON"))
                conn.commit()
            rows = [r for r in conn.execute(text("PRAGMA table_info(chat_sessions)"))]
            scols = [r[1] for r in rows]
            if scols and "weather_source" not in scols:
                conn.execute(text("ALTER TABLE chat_sessions ADD COLUMN weather_source VARCHAR DEFAULT ''"))
                conn.commit()
    except Exception:
        pass
    


_ensure_columns()
