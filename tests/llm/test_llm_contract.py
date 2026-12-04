# -*- coding: utf-8 -*-
"""真实大模型契约测试（live）。

只断言「契约」，不比对具体措辞：模型输出具有随机性，测试关注
- 意图裁决的 domain / intent / slots 是否合法；
- 知识回答是否基于传入片段、是否被清洗成可排版文本；
- 推荐文案是否基于真实方案、是否编造未执行的动作；
- 视觉识别是否返回可入库的品类与颜色。

运行见 tests/llm/conftest.py 顶部说明（需要 RUN_LIVE_LLM=1）。
"""
import pytest

from app.agent.llm import _claim_swap_not_in_outfits, _unsupported_action_claim

pytestmark = pytest.mark.live

WEATHER = {
    "city": "测试市", "temp": 18, "temp_min": 14, "temp_max": 20,
    "rain": "无", "rain_probability": 0,
}

PASSAGES = [{
    "doc": "服装配色原理",
    "title": "三色原则",
    "text": "全身主色不超过三种，主色约占 60%，辅助色约 30%，点缀色约 10%。",
    "source": "服装配色原理",
    "score": 1.0,
}]

CATEGORIES = {"上装", "下装", "外套", "连衣裙", "鞋", "配饰"}


class TestClassifyContract:
    def test_recommend_intent(self, live_llm):
        result = live_llm.classify("帮我搭一套通勤装", timeout=30)
        assert result is not None, "模型调用失败：检查 key / 网络 / 额度"
        assert result["domain"] == "in"
        assert result["intent"] == "recommend"
        assert isinstance(result["slots"], dict)

    def test_off_topic_is_rejected(self, live_llm):
        result = live_llm.classify("今天股票行情怎么样", timeout=30)
        assert result is not None
        assert result["domain"] == "out"
        assert result["intent"] == "off_topic"
        assert result["slots"] == {}

    def test_travel_extracts_city_and_days(self, live_llm):
        result = live_llm.classify("周末去厦门玩3天穿什么", timeout=30)
        assert result is not None
        assert result["domain"] == "in"
        assert result["intent"] == "travel"
        assert "厦门" in result["slots"].get("city", "")
        assert result["slots"].get("days") == 3


class TestAskContract:
    def test_answer_uses_passages_and_is_clean(self, live_llm):
        result = live_llm.ask("三色原则是什么", PASSAGES, timeout=45)
        assert result is not None, "模型调用失败：检查 key / 网络 / 额度"
        answer = result["answer"]
        assert len(answer) >= 20
        assert "三" in answer or "颜色" in answer
        # 引用来源随结果返回，正文由 normalize_answer_text 清洗
        assert result["sources"][0]["title"] == "三色原则"
        assert "参考来源" not in answer
        assert not any(line.strip().startswith("|") for line in answer.splitlines())
        assert len(answer) <= 1200


class TestReplyContract:
    def test_reply_is_grounded_and_has_no_fake_action(
            self, live_llm, engine_outfits):
        text = live_llm.reply("通勤怎么穿", WEATHER, engine_outfits, timeout=45)
        assert text is not None, "文案模型调用失败或触发幻觉护栏"
        assert len(text) >= 20
        # 文案必须能从本轮方案/天气中找到依据
        tokens = {it["name"] for o in engine_outfits for it in o["items"]}
        tokens |= {it.get("color", "") for o in engine_outfits for it in o["items"]}
        tokens |= {"18", "℃", "通勤"}
        tokens.discard("")
        assert any(token and token in text for token in tokens), text
        # 本轮没有执行换装动作，文案不得声称「已换成/已添加」
        assert not _unsupported_action_claim(text), text
        assert not _claim_swap_not_in_outfits(text, engine_outfits), text


class TestVisionContract:
    def test_returns_clothing_fields(self, live_vision, outfit_photo_b64):
        result = live_vision.analyze_image(outfit_photo_b64, "image/jpeg")
        assert result is not None, "视觉模型调用失败：检查 ZHIPU key / 图片大小"
        assert result.get("category") in CATEGORIES, result
        assert result.get("color")
        assert result.get("sub_category")
        # 说明：GLM-4V-Flash 对 season/fabric 枚举并不总是严格
        # （实测可能返回「春夏」「丝绸」），因此这里只锁定可入库的品类与颜色。
