# -*- coding: utf-8 -*-
"""Agent 编排链路测试（L2）。

从一次 HTTP 消息进入开始，验证 Agent 的「任务执行 + 工具调用 + 降级」全链路：

    auto 消息 -> LLM 意图裁决（llm.classify）-> 意图路由
        ├─ recommend：天气快照 -> 规则引擎 -> 文案生成（llm.reply）
        ├─ knowledge：BM25 检索（kb.search）-> 无 key 时摘录降级
        └─ off_topic：能力边界拒答

外部依赖全部由 conftest 的 fake_tools / fake_kb 替换，调用记录写入
reports/agent_trace.json，作为可复查的工具调用证据。
"""
import pytest

from app.api import chat


# ---------------------------------------------------------------------------
# 意图路由：auto -> 分类器 -> 对应任务链
# ---------------------------------------------------------------------------
class TestIntentRouting:
    def test_auto_routes_recommend_and_runs_tool_chain(
            self, wardrobe_user, make_session, send_message,
            fake_tools, tool_trace):
        fake_tools.classify_result = {
            "domain": "in", "intent": "recommend", "slots": {}}
        session_id = make_session(wardrobe_user["user"])

        data = send_message(wardrobe_user["user"], session_id,
                            "auto", {"text": "帮我搭一套通勤装"})

        assert data["action"] == "recommend"
        assert len(data["outfits"]) == 3
        for outfit in data["outfits"]:
            assert outfit["outfit_id"]
            assert outfit["items"]
            assert outfit["score"] > 0
            assert outfit["reason"]["summary"]
        # 推荐文案来自（假）LLM 工具，而不是机械模板
        assert fake_tools.reply_text in data["content"]

        names = tool_trace.names()
        assert "llm.classify" in names
        assert "llm.reply" in names
        # 文案工具拿到的是本轮真实方案数与天气
        reply_events = [e for e in tool_trace.events if e["tool"] == "llm.reply"]
        assert reply_events[-1]["outfits"] == 3
        assert reply_events[-1]["weather_temp"] == 18

    def test_auto_routes_knowledge_to_bm25(
            self, user, make_session, send_message, fake_tools,
            fake_kb, tool_trace):
        fake_tools.classify_result = {
            "domain": "in", "intent": "knowledge", "slots": {}}
        session_id = make_session(user)
        # 进程内环境无 LLM key：知识问答应走「检索 + 摘录」降级路径
        assert chat.config.is_llm_enabled() is False

        data = send_message(user, session_id, "auto",
                            {"text": "三色原则是什么"})

        assert data["action"] == "knowledge"
        assert data["answer_source"] == "passages"
        assert data["degraded"] is True
        assert data["degraded_reason"] == "no_key"
        assert data["passages"]
        assert "三色原则" in data["content"]
        search_events = [e for e in tool_trace.events if e["tool"] == "kb.search"]
        assert search_events
        assert search_events[0]["query"] == "三色原则是什么"

    def test_auto_routes_off_topic_to_refusal(
            self, user, make_session, send_message, fake_tools):
        fake_tools.classify_result = {
            "domain": "out", "intent": "off_topic", "slots": {}}
        session_id = make_session(user)

        data = send_message(user, session_id, "auto",
                            {"text": "今天股票行情怎么样"})

        assert data["action"] == "off_topic"
        assert "穿搭顾问" in data["content"]
        assert data["outfits"] == []


# ---------------------------------------------------------------------------
# 知识问答工具链：LLM 可用 / 不可用的两条分支
# ---------------------------------------------------------------------------
class TestKnowledgeToolPath:
    def test_llm_answer_is_used_when_model_enabled(
            self, monkeypatch, user, make_session, send_message,
            fake_tools, fake_kb, tool_trace):
        monkeypatch.setattr(chat.config, "is_llm_enabled", lambda: True)
        fake_tools.answer = {"answer": "  三色原则：全身主色不超过三种。  "}
        session_id = make_session(user)

        data = send_message(user, session_id, "knowledge",
                            {"text": "三色原则是什么"})

        assert data["answer_source"] == "llm"
        assert data["degraded"] is False
        assert data["content"] == "三色原则：全身主色不超过三种。"
        assert "kb.search" in tool_trace.names()
        ask_events = [e for e in tool_trace.events if e["tool"] == "llm.ask"]
        assert ask_events
        assert ask_events[0]["passages"] >= 1

    def test_persona_answer_skips_retrieval(
            self, user, make_session, send_message, fake_tools,
            fake_kb, tool_trace):
        session_id = make_session(user)

        data = send_message(user, session_id, "knowledge",
                            {"text": "你是谁"})

        # 人设问答由路由层直接改判为 persona，固定答案，不检索、不调模型
        assert data["action"] == "persona"
        assert data["content"]
        assert "kb.search" not in tool_trace.names()
        assert "llm.ask" not in tool_trace.names()


# ---------------------------------------------------------------------------
# 推荐任务执行：多轮、历史方案排除、会话持久化
# ---------------------------------------------------------------------------
class TestRecommendExecution:
    def test_recommend_persists_user_and_agent_messages(
            self, client, wardrobe_user, make_session, send_message):
        session_id = make_session(wardrobe_user["user"])
        send_message(wardrobe_user["user"], session_id, "recommend",
                     {"text": "通勤怎么穿"})

        resp = client.get(f"/api/v1/chat/{session_id}",
                          headers=wardrobe_user["user"]["headers"])
        body = resp.json()
        assert body["code"] == 0, body
        messages = body["data"]["messages"]
        assert [m["role"] for m in messages] == ["user", "agent"]
        assert messages[0]["action"] == "recommend"
        assert messages[1]["action"] == "recommend"

    def test_second_round_excludes_shown_outfits(
            self, wardrobe_user, make_session, send_message):
        session_id = make_session(wardrobe_user["user"])
        first = send_message(wardrobe_user["user"], session_id, "recommend",
                             {"text": "通勤怎么穿"})
        second = send_message(wardrobe_user["user"], session_id, "recommend",
                              {"text": "通勤再搭一套"})

        first_ids = {o["outfit_id"] for o in first["outfits"]}
        second_ids = {o["outfit_id"] for o in second["outfits"]}
        assert second_ids
        assert first_ids.isdisjoint(second_ids)

    def test_extreme_cold_surfaces_climate_alert(
            self, wardrobe_user, make_session, send_message):
        cold = {
            "city": "哈尔滨", "temp": -10, "temp_min": -15, "temp_max": -8,
            "rain": "无", "rain_probability": 0, "source": "passed",
        }
        session_id = make_session(wardrobe_user["user"], weather=cold)
        data = send_message(wardrobe_user["user"], session_id, "recommend",
                           {"text": "通勤怎么穿"})

        alert = data.get("climate_alert")
        assert alert is not None
        assert alert["city"] == "哈尔滨"
        assert alert["gap"] >= 8.0
        assert alert["need_truth"] > alert["max_capacity"]
        assert "保暖" in alert["message"]


# ---------------------------------------------------------------------------
# 澄清槽位：缺场合先反问，回答后回到推荐
# ---------------------------------------------------------------------------
class TestClarifyLoop:
    def test_missing_occasion_triggers_clarify(
            self, wardrobe_user, make_session, send_message):
        session_id = make_session(wardrobe_user["user"])

        data = send_message(wardrobe_user["user"], session_id, "recommend",
                            {"text": "帮我搭一套吧"})

        assert data["action"] == "clarify"
        assert data["clarify"]["missing"] == ["occasion"]
        assert "场合" in data["content"]
        assert data["outfits"] == []

    def test_clarify_answer_returns_to_recommend(
            self, wardrobe_user, make_session, send_message, fake_tools):
        session_id = make_session(wardrobe_user["user"])
        send_message(wardrobe_user["user"], session_id, "recommend",
                     {"text": "帮我搭一套吧"})

        data = send_message(wardrobe_user["user"], session_id, "auto",
                            {"text": "聚会"})

        assert data["action"] == "recommend"
        assert len(data["outfits"]) == 3
        assert fake_tools.reply_text in data["content"]


# ---------------------------------------------------------------------------
# 天气 / 域外 / 未知动作：边界分支
# ---------------------------------------------------------------------------
class TestPeripheralActions:
    def test_weather_action_uses_session_snapshot_without_fetch(
            self, user, make_session, send_message, fake_tools, tool_trace):
        session_id = make_session(user)

        data = send_message(user, session_id, "weather",
                            {"text": "今天天气怎么样"})

        assert data["action"] == "weather"
        assert "18" in data["content"]
        assert "测试市" in data["content"]
        # 会话已有天气快照，不应再调用外部天气工具
        assert "weather.fetch" not in tool_trace.names()

    def test_off_topic_action_returns_capability_boundary(
            self, user, make_session, send_message):
        session_id = make_session(user)

        data = send_message(user, session_id, "off_topic", {})

        assert data["action"] == "off_topic"
        assert "遂遂子" in data["content"]
        assert data["outfits"] == []

    def test_unknown_action_falls_back_to_echo(
            self, user, make_session, send_message):
        session_id = make_session(user)

        data = send_message(user, session_id, "totally_unknown_action", {})

        assert data["action"] == "echo"
        assert data["outfits"] == []
        assert data["content"]


# ---------------------------------------------------------------------------
# 降级：文案模型失败时规则引擎结果仍然可用
# ---------------------------------------------------------------------------
class TestDegradation:
    def test_recommend_survives_reply_model_failure(
            self, wardrobe_user, make_session, send_message, fake_tools):
        fake_tools.reply_text = None
        session_id = make_session(wardrobe_user["user"])

        data = send_message(wardrobe_user["user"], session_id, "recommend",
                            {"text": "通勤怎么穿"})

        assert data["action"] == "recommend"
        assert len(data["outfits"]) == 3
        # 模板兜底，不把空文案抛给前端
        assert data["content"] == "为你推荐 3 套搭配："
