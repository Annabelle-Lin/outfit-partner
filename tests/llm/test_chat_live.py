# -*- coding: utf-8 -*-
"""真实 LLM 的 Agent 端到端测试（live）。

走完整 HTTP 栈，只替换「天气」为会话快照；意图裁决、知识检索、知识问答、
推荐文案全部使用真实模型与真实规则引擎，用来确认：

    auto 消息 -> 真实 classify -> 路由 -> 真实引擎/知识库 -> 真实 reply/ask

默认不执行；RUN_LIVE_LLM=1 且显式指定 tests/llm 时才运行。
"""
import pytest

pytestmark = pytest.mark.live


class TestRecommendEndToEnd:
    def test_auto_message_returns_llm_written_outfits(
            self, wardrobe_user, make_session, send_message):
        user = wardrobe_user["user"]
        session_id = make_session(user)

        data = send_message(user, session_id, "auto",
                            {"text": "通勤怎么穿"})

        assert data["action"] == "recommend"
        assert len(data["outfits"]) == 3
        assert all(outfit["items"] for outfit in data["outfits"])
        # 真实文案而不是模型失败后的模板兜底
        assert data["content"] != "为你推荐 3 套搭配："
        assert len(data["content"]) >= 30

    def test_second_round_uses_llm_and_excludes_shown(
            self, wardrobe_user, make_session, send_message):
        user = wardrobe_user["user"]
        session_id = make_session(user)

        first = send_message(user, session_id, "auto",
                             {"text": "通勤怎么穿"})
        second = send_message(user, session_id, "auto",
                              {"text": "再换一套"})

        assert second["action"] == "recommend"
        assert second["outfits"]
        first_ids = {o["outfit_id"] for o in first["outfits"]}
        second_ids = {o["outfit_id"] for o in second["outfits"]}
        assert first_ids.isdisjoint(second_ids)
        assert len(second["content"]) >= 10


class TestKnowledgeEndToEnd:
    def test_auto_knowledge_uses_real_llm_answer(
            self, wardrobe_user, make_session, send_message):
        user = wardrobe_user["user"]
        session_id = make_session(user)

        data = send_message(user, session_id, "auto",
                            {"text": "三色原则是什么"})

        assert data["action"] == "knowledge"
        # 有真实 key 时不应走「检索摘录」降级
        assert data["answer_source"] == "llm"
        assert data["degraded"] is False
        assert data["passages"]
        assert len(data["content"]) >= 20
        assert "三" in data["content"] or "颜色" in data["content"]
