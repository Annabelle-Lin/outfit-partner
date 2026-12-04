# -*- coding: utf-8 -*-
"""真实 LLM 测试层（live）。

与 tests/automated 严格隔离：
- 不 import tests/automated/conftest.py，不会清空 .env 里的 API key；
- 默认不执行：只有设置 RUN_LIVE_LLM=1 才收集运行，否则全部 skip；
- 数据库强制指向临时 SQLite，不碰开发库；
- 天气使用会话传入的快照，不请求真实天气接口。

运行：
    $env:RUN_LIVE_LLM="1"
    .venv\\Scripts\\python.exe -m pytest tests/llm -v
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在 import app.* 之前固定数据库与开关；不要清空 LLM key。
_TMP_DIR = Path(tempfile.mkdtemp(prefix="wardrobe_live_"))
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP_DIR / 'live.db').as_posix()}"
os.environ["WARDROBE_RECOMMEND_CACHE"] = "0"
os.environ["CHAT_QUOTA_ENABLED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import config  # noqa: E402
from app.agent import llm  # noqa: E402
from app.agent.engine import RecommendEngine, RecommendContext, rule_repo  # noqa: E402
from app.agent.kb import KnowledgeIndex  # noqa: E402
from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402

LIVE_ENABLED = os.environ.get("RUN_LIVE_LLM") == "1"
ASSET_DIR = Path(__file__).resolve().parent / "assets"


def pytest_collection_modifyitems(config, items):
    if LIVE_ENABLED:
        return
    skip = pytest.mark.skip(
        reason="live LLM 测试未开启：设置 RUN_LIVE_LLM=1 后再运行")
    for item in items:
        item.add_marker(skip)


# ---------------------------------------------------------------------------
# 测试数据
# ---------------------------------------------------------------------------
SAMPLE_ITEMS = [
    dict(name="白衬衫", category="上衣", sub_category="衬衫", color="白",
         season="四季", fabric="棉", style="简约", fit_snug="合身",
         fit_silhouette="直筒", warmth_level=2, formality_level=4),
    dict(name="黑T恤", category="上衣", sub_category="T恤", color="黑",
         season="夏", fabric="棉", style="休闲", fit_snug="合身",
         fit_silhouette="直筒", warmth_level=1, formality_level=2),
    dict(name="蓝色牛仔裤", category="下装", sub_category="牛仔裤", color="蓝",
         season="四季", fabric="牛仔", style="休闲", fit_snug="合身",
         fit_silhouette="直筒", warmth_level=2, formality_level=3),
    dict(name="灰色西裤", category="下装", sub_category="西裤", color="灰",
         season="四季", fabric="混纺", style="通勤", fit_snug="合身",
         fit_silhouette="直筒", warmth_level=2, formality_level=5),
    dict(name="米色半身裙", category="下装", sub_category="半身裙", color="米",
         season="春秋", fabric="混纺", style="甜美", fit_snug="合身",
         fit_silhouette="A字", warmth_level=2, formality_level=3),
    dict(name="黑色羽绒服", category="外套", sub_category="羽绒服", color="黑",
         season="冬", fabric="化纤", style="休闲", fit_snug="宽松",
         fit_silhouette="直筒", warmth_level=5, formality_level=3),
    dict(name="卡其风衣", category="外套", sub_category="风衣", color="卡其",
         season="春秋", fabric="混纺", style="通勤", fit_snug="合身",
         fit_silhouette="直筒", warmth_level=3, formality_level=4),
    dict(name="白色帆布鞋", category="鞋", sub_category="帆布鞋", color="白",
         season="四季", fabric="棉", style="休闲", fit_snug="合身",
         fit_silhouette="直筒", warmth_level=1, formality_level=2),
    dict(name="黑色皮鞋", category="鞋", sub_category="皮鞋", color="黑",
         season="四季", fabric="皮革", style="通勤", fit_snug="合身",
         fit_silhouette="直筒", warmth_level=2, formality_level=5),
    dict(name="灰色围巾", category="配饰", sub_category="围巾", color="灰",
         season="冬", fabric="毛", style="简约", fit_snug="",
         fit_silhouette="", warmth_level=3, formality_level=3),
    dict(name="黑色托特包", category="配饰", sub_category="包包", color="黑",
         season="四季", fabric="皮革", style="通勤", fit_snug="",
         fit_silhouette="", warmth_level=1, formality_level=4),
]


def _engine_item(i, name, cat, sub, color, warmth, formality,
                 season="四季", fabric="混纺", style="简约"):
    return dict(item_id=i, name=name, category=cat, sub_category=sub,
                color=color, season=season, fabric=fabric, style=style,
                fit_snug="合身", fit_silhouette="直筒",
                warmth_level=warmth, formality_level=formality, image_url="")


ENGINE_WARDROBE = [
    _engine_item("e01", "白衬衫", "上装", "衬衫", "白", 2, 4, fabric="棉"),
    _engine_item("e02", "黑T恤", "上装", "T恤", "黑", 1, 2,
                 season="夏", style="休闲"),
    _engine_item("e03", "蓝色牛仔裤", "下装", "牛仔裤", "蓝", 2, 3,
                 fabric="牛仔", style="休闲"),
    _engine_item("e04", "灰色西裤", "下装", "西裤", "灰", 2, 5, style="通勤"),
    _engine_item("e05", "黑色羽绒服", "外套", "羽绒服", "黑", 5, 3,
                 season="冬", fabric="化纤", style="休闲"),
    _engine_item("e06", "卡其风衣", "外套", "风衣", "卡其", 3, 4,
                 season="春秋", style="通勤"),
    _engine_item("e07", "白色帆布鞋", "鞋", "帆布鞋", "白", 1, 2,
                 fabric="棉", style="休闲"),
    _engine_item("e08", "黑色皮鞋", "鞋", "皮鞋", "黑", 2, 5,
                 fabric="皮革", style="通勤"),
]

WEATHER = {
    "city": "测试市", "temp": 18, "temp_min": 14, "temp_max": 20,
    "rain": "无", "rain_probability": 0, "source": "passed",
}


# ---------------------------------------------------------------------------
# 应用 / HTTP
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session", autouse=True)
def bootstrap_app():
    rule_repo.load()
    init_db()
    app.state.engine = RecommendEngine(rule_repo)
    app.state.kb = KnowledgeIndex().load()
    yield
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


@pytest.fixture(scope="session")
def client(bootstrap_app):
    return TestClient(app)


@pytest.fixture(scope="session")
def live_llm():
    if not config.is_llm_enabled():
        pytest.skip("未配置 DEEPSEEK_API_KEY，跳过文本 LLM 测试")
    return llm


@pytest.fixture(scope="session")
def live_vision():
    if not config.is_vision_enabled():
        pytest.skip("未配置 ZHIPU_API_KEY，跳过视觉模型测试")
    return llm


@pytest.fixture(scope="session")
def outfit_photo_b64():
    path = ASSET_DIR / "sample_clothing.jpg"
    if not path.exists():
        pytest.skip(f"缺少视觉测试图片：{path}")
    import base64
    return base64.b64encode(path.read_bytes()).decode()


@pytest.fixture(scope="session")
def engine_outfits():
    """真实规则引擎产出的方案，供 reply 测试使用（不经过 HTTP）。"""
    engine = RecommendEngine(rule_repo)
    ctx = RecommendContext(
        user_id="live_engine", occasion="通勤",
        weather_temp=18, weather_temp_min=14, weather_temp_max=20,
    )
    result = engine.recommend(ctx, ENGINE_WARDROBE)
    assert result["outfits"], result.get("reason")
    return result["outfits"]


@pytest.fixture
def user_factory(client):
    def _make(prefix: str = "live") -> dict:
        nickname = f"{prefix}_{uuid.uuid4().hex[:8]}"
        resp = client.post("/api/v1/user/register", json={
            "nickname": nickname,
            "username": nickname,
            "password": "secret123",
        })
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["code"] == 0, body
        data = body["data"]
        return {
            "user_id": data["user"]["user_id"],
            "nickname": nickname,
            "token": data["token"],
            "headers": {"Authorization": f"Bearer {data['token']}"},
        }

    return _make


@pytest.fixture
def add_items(client):
    def _add(user_info: dict, items: list[dict] | None = None) -> list[dict]:
        created = []
        for raw in items or SAMPLE_ITEMS:
            resp = client.post(
                f"/api/v1/clothing?user_id={user_info['user_id']}",
                json=raw, headers=user_info["headers"])
            assert resp.status_code == 200, resp.text
            created.append(resp.json()["data"])
        return created

    return _add


@pytest.fixture
def wardrobe_user(user_factory, add_items):
    user = user_factory("live")
    return {"user": user, "items": add_items(user)}


@pytest.fixture
def make_session(client):
    def _make(user_info: dict, weather: dict | None = None) -> str:
        resp = client.post("/api/v1/chat/session", json={
            "user_id": user_info["user_id"],
            "occasion": "通勤",
            "weather": weather or WEATHER,
        }, headers=user_info["headers"])
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["code"] == 0, body
        return body["data"]["session_id"]

    return _make


@pytest.fixture
def send_message(client):
    def _send(user_info: dict, session_id: str, action: str,
              payload: dict | None = None) -> dict:
        resp = client.post(
            f"/api/v1/chat/{session_id}/message",
            json={"action": action, "payload": payload or {}},
            headers=user_info["headers"],
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["code"] == 0, body
        return body["data"]

    return _send
