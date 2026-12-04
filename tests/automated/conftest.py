# -*- coding: utf-8 -*-
"""自动化测试公共夹具。

设计原则：
1. **不碰真实环境**：项目根目录下的 .env 可能配置了真实 LLM / 智谱 key，
   进程启动时 app.config._load_dotenv() 只补充「环境里没有」的键。因此这里
   在 import app 之前先把相关键置空，保证测试全程不发起任何外部模型调用。
2. **不碰开发数据库**：DATABASE_URL 指向临时目录下的独立 SQLite，测试结束清理。
3. **走完整 HTTP 栈**：TestClient 直接打 FastAPI 路由，认证中间件、Pydantic
   校验、SQLAlchemy 持久化全部参与，不用绕过接口直调函数。
4. **外部依赖可替换**：LLM / 天气 / 知识库检索通过 fixture 替换为可记录的假实现，
   既保证确定性，又能留下「Agent 调用了哪些工具」的证据链。
"""
from __future__ import annotations

import json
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

# ---------------------------------------------------------------------------
# 必须在 import app.* 之前固定环境变量
# ---------------------------------------------------------------------------
_TMP_DIR = Path(tempfile.mkdtemp(prefix="wardrobe_pytest_"))
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP_DIR / 'test.db').as_posix()}"
os.environ["AUTH_SECRET"] = "wardrobe-automated-test-secret"
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
os.environ["QWEATHER_KEY"] = ""
os.environ["WARDROBE_RECOMMEND_CACHE"] = "0"
os.environ["CHAT_QUOTA_ENABLED"] = "0"
os.environ.setdefault("ENGINE_LAYERING", "1")
os.environ.setdefault("WARDROBE_CLIMATE_MODIFIER", "1")

from fastapi.testclient import TestClient  # noqa: E402

from app.agent.engine import RecommendEngine, rule_repo  # noqa: E402
from app.agent.kb import KnowledgeIndex  # noqa: E402
from app.api import chat  # noqa: E402
from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402

REPORTS_DIR = ROOT / "reports"
REPORTS_DIR.mkdir(exist_ok=True)


# ---------------------------------------------------------------------------
# 测试数据：一套覆盖上装/下装/外套/鞋/配饰的确定衣橱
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


class ToolTrace:
    """记录 Agent 在单个用例中调用过哪些外部工具。

    事件同时汇入会话级 sink，用例结束后统一落盘为 reports/agent_trace.json，
    作为「工具调用」环节的可复查证据。
    """

    def __init__(self, test_id: str = "", sink: list[dict] | None = None) -> None:
        self.test_id = test_id
        self.events: list[dict] = []
        self.sink = sink

    def record(self, tool: str, **detail) -> None:
        event = {"tool": tool, **detail}
        self.events.append(event)
        if self.sink is not None:
            self.sink.append({"test": self.test_id, **event})

    def names(self) -> list[str]:
        return [e["tool"] for e in self.events]


@pytest.fixture(scope="session", autouse=True)
def bootstrap_app():
    """手动完成 lifespan 中的初始化；TestClient 不用 with，避免触发网络预热。"""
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
def trace_sink():
    return []


@pytest.fixture
def tool_trace(request, trace_sink):
    return ToolTrace(request.node.nodeid, trace_sink)


@pytest.fixture
def user_factory(client):
    """注册一个独立用户，返回 user_id / token / 认证头。"""

    def _make(prefix: str = "tester") -> dict:
        nickname = f"{prefix}_{uuid.uuid4().hex[:10]}"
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
def user(user_factory):
    return user_factory()


@pytest.fixture
def add_items(client):
    """向指定用户批量录入衣物，返回入库后的完整对象列表。"""

    def _add(user_info: dict, items: list[dict] | None = None) -> list[dict]:
        created = []
        for raw in items or SAMPLE_ITEMS:
            resp = client.post(
                f"/api/v1/clothing?user_id={user_info['user_id']}",
                json=raw,
                headers=user_info["headers"],
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["code"] == 0, body
            created.append(body["data"])
        return created

    return _add


@pytest.fixture
def wardrobe_user(user, add_items):
    """带完整示例衣橱的用户。"""
    return {"user": user, "items": add_items(user)}


@pytest.fixture
def make_session(client):
    """创建对话会话；默认传入 18℃ 的确定天气，不触发真实天气接口。"""

    def _make(user_info: dict, occasion: str = "通勤", weather: dict | None = None,
              scene: str = "") -> str:
        payload = {
            "user_id": user_info["user_id"],
            "occasion": occasion,
            "weather": weather or {
                "city": "测试市",
                "temp": 18,
                "temp_min": 14,
                "temp_max": 20,
                "rain": "无",
                "rain_probability": 0,
                "source": "passed",
            },
            "scene": scene,
        }
        resp = client.post("/api/v1/chat/session", json=payload,
                           headers=user_info["headers"])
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


class FakeTools:
    """可配置的假工具集，用于替换 LLM / 天气 / 知识库检索。

    - classify：模拟 DeepSeek 结构化裁决（域 + 意图 + 槽位）
    - ask：模拟知识问答，默认返回 None，检验 BM25 降级路径
    - llm_reply：模拟推荐文案生成
    - fetch_weather：模拟天气接口
    - kb_search：模拟知识库检索
    """

    def __init__(self, trace: ToolTrace) -> None:
        self.trace = trace
        self.classify_result = {"domain": "in", "intent": "recommend", "slots": {}}
        self.answer = None
        self.reply_text = "【测试文案】已按天气和衣橱为你搭好。"
        self.weather = {
            "city": "测试市", "temp": 18, "temp_min": 14, "temp_max": 20,
            "rain": "无", "rain_probability": 0, "source": "open-meteo",
            "humidity": 60, "wind_kmh": 9, "apparent_temp": 17.5,
            "latitude": 26.0,
        }
        self.passages = [{
            "title": "三色原则",
            "text": "全身主色不超过三种，主色占 60% 左右。",
            "source": "服装配色原理",
            "score": 1.0,
        }]

    # ---- 工具实现 ----
    def classify(self, text, context=None):
        self.trace.record("llm.classify", text=text, context=bool(context))
        return dict(self.classify_result)

    def check_domain(self, text):
        self.trace.record("llm.check_domain", text=text)
        return None

    def ask(self, query, passages=None, history=None, context=None, timeout=None):
        self.trace.record("llm.ask", query=query, passages=len(passages or []))
        return self.answer

    def llm_reply(self, user_text, weather_info, outfits, history=None,
                  accessories=None, timeout=None):
        self.trace.record(
            "llm.reply",
            user_text=user_text,
            outfits=len(outfits or []),
            weather_temp=(weather_info or {}).get("temp"),
        )
        return self.reply_text

    def fetch_weather(self, city):
        self.trace.record("weather.fetch", city=city)
        return dict(self.weather, city=city)

    def kb_search(self, query, top_k: int = 5):
        self.trace.record("kb.search", query=query, top_k=top_k)
        return list(self.passages[:top_k])


@pytest.fixture
def fake_tools(monkeypatch, tool_trace):
    """替换 chat 模块的外部工具；知识库检索按用例需要再挂载。"""
    tools = FakeTools(tool_trace)
    chat._JUDGE_CACHE.clear()
    monkeypatch.setattr(chat, "classify", tools.classify)
    monkeypatch.setattr(chat, "check_domain", tools.check_domain)
    monkeypatch.setattr(chat, "ask", tools.ask)
    monkeypatch.setattr(chat, "llm_reply", tools.llm_reply)
    monkeypatch.setattr(chat, "_fetch_weather", tools.fetch_weather)
    return tools


@pytest.fixture
def fake_kb(monkeypatch, fake_tools):
    """替换 app.state.kb.search，保留真实索引对象用于 stats。"""
    kb = app.state.kb
    monkeypatch.setattr(kb, "search", fake_tools.kb_search)
    return fake_tools


@pytest.fixture(scope="session", autouse=True)
def dump_agent_trace(trace_sink):
    """把本轮测试收集到的工具调用证据写到 reports/agent_trace.json。"""
    yield
    (REPORTS_DIR / "agent_trace.json").write_text(
        json.dumps(trace_sink, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
