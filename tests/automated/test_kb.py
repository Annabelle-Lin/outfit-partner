# -*- coding: utf-8 -*-
"""BM25 知识检索单元测试（L1）。

知识库是 Agent 的「检索工具」：推荐链路之外的穿搭原理问答依赖它。
这些用例验证索引构建、检索字段契约、同义词扩展与 top_k 约束。
"""
import pytest

from app import config
from app.agent.kb import KnowledgeIndex


@pytest.fixture(scope="module")
def kb():
    return KnowledgeIndex().load()


class TestIndexLoading:
    def test_index_is_ready(self, kb):
        stats = kb.stats()
        assert stats["ready"] is True
        assert stats["docs"] >= 3
        assert stats["chunks"] >= stats["docs"]

    def test_optional_dependencies_enabled(self, kb):
        """项目依赖已包含 jieba / rank-bm25，测试环境应启用真实 BM25。"""
        stats = kb.stats()
        assert stats["bm25_enabled"] is True
        assert stats["jieba_enabled"] is True

    def test_chunks_have_provenance(self, kb):
        for chunk in kb.chunks[:20]:
            assert chunk["doc"]
            assert chunk["title"]
            # source 允许为空（文档本身未标注出处），但字段必须存在
            assert isinstance(chunk["source"], str)
            assert chunk["text"].strip()


class TestSearch:
    def test_search_returns_ranked_passages(self, kb):
        hits = kb.search("三色原则", top_k=3)
        assert hits
        first = hits[0]
        assert {"doc", "title", "source", "text", "score"}.issubset(first)
        assert first["score"] > 0
        assert hits == sorted(hits, key=lambda h: h["score"], reverse=True)

    def test_search_respects_top_k(self, kb):
        assert len(kb.search("穿搭", top_k=2)) <= 2
        assert len(kb.search("穿搭", top_k=1)) <= 1

    def test_empty_query_returns_nothing(self, kb):
        assert kb.search("", top_k=3) == []

    def test_unrelated_query_returns_nothing(self, kb):
        assert kb.search("量子纠缠火箭发动机", top_k=3) == []

    def test_chinese_synonym_expansion(self, kb):
        """「大衣」通过同义词扩展召回「外套/风衣」相关片段。"""
        expanded = kb._expand_synonyms("大衣")
        assert "外套" in expanded
        assert "风衣" in expanded

    def test_no_synonym_hit_returns_empty_expansion(self, kb):
        assert kb._expand_synonyms("完全无关的句子") == ""

    def test_hybrid_config_is_observable(self, kb):
        assert isinstance(config.KB_HYBRID_ENABLED, bool)
        assert kb.stats()["hybrid_enabled"] == config.KB_HYBRID_ENABLED
