# -*- coding: utf-8 -*-
"""安全模块与通用工具单元测试（L1 纯函数）。

覆盖：PBKDF2 密码摘要、HMAC 登录 token、ID 生成、反馈标签解析、
偏好增量与幂等重算、动态画像的衰减/裁剪/冷启动。
"""
import base64
import json
from datetime import datetime, timedelta

import pytest

from app import security, utils


class TestPassword:
    def test_hash_and_verify_roundtrip(self):
        stored = security.hash_password("secret123")
        assert stored.startswith("pbkdf2_sha256$")
        assert "secret123" not in stored
        assert security.verify_password("secret123", stored) is True
        assert security.verify_password("wrong-password", stored) is False

    def test_hashes_are_salted(self):
        assert security.hash_password("same") != security.hash_password("same")

    @pytest.mark.parametrize("stored", ["", "garbage", "md5$1$aa$bb",
                                        "pbkdf2_sha256$bad$aa$bb"])
    def test_malformed_hash_is_rejected(self, stored):
        assert security.verify_password("secret123", stored) is False

    def test_empty_password_is_rejected(self):
        assert security.verify_password("", security.hash_password("x")) is False


class TestToken:
    def test_token_roundtrip(self):
        token = security.issue_token("u_123")
        assert security.parse_token(token) == "u_123"

    def test_expired_token_is_rejected(self):
        assert security.parse_token(security.issue_token("u_123", ttl=-1)) is None

    def test_tampered_token_is_rejected(self):
        token = security.issue_token("u_123")
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        user_id, exp, sig = raw.rsplit(".", 2)
        forged = f"{user_id}x.{exp}.{sig}".encode("utf-8")
        bad = base64.urlsafe_b64encode(forged).decode("ascii")
        assert security.parse_token(bad) is None

    @pytest.mark.parametrize("token", ["", "not-base64!!", "abc.def.ghi"])
    def test_garbage_token_is_rejected(self, token):
        assert security.parse_token(token) is None


class TestBasicUtils:
    def test_gen_id_shape_and_uniqueness(self):
        a = utils.gen_id("u")
        b = utils.gen_id("u")
        assert a.startswith("u_") and len(a) == 10
        assert a != b

    def test_clamp(self):
        assert utils.clamp(12, 1, 10) == 10
        assert utils.clamp(-3, 1, 10) == 1
        assert utils.clamp(5, 1, 10) == 5


class TestCommentTags:
    def test_multi_intent_comment(self):
        tags = utils.parse_comment_to_tags("这件袖子太长，颜色也有点艳")
        assert tags == ["颜色不喜欢", "版型不合适"]

    def test_fabric_comment(self):
        assert utils.parse_comment_to_tags("面料有点扎人，还起球") == ["面料不舒服"]

    @pytest.mark.parametrize("text", [None, "", "   ", 123])
    def test_empty_or_invalid_comment(self, text):
        assert utils.parse_comment_to_tags(text) == []


class TestPreferenceDelta:
    def test_plain_rating_without_tags_keeps_legacy_behavior(self):
        assert utils.preference_delta(2) == {k: 1 for k in utils.PREF_KEYS}
        assert utils.preference_delta(0) == {k: -1 for k in utils.PREF_KEYS}
        assert utils.preference_delta(1) == {k: 0 for k in utils.PREF_KEYS}

    def test_tagged_feedback_only_moves_named_dimension(self):
        delta = utils.preference_delta(0, ["颜色不喜欢"])
        assert delta["color"] == -2
        assert all(delta[k] == 0 for k in utils.PREF_KEYS if k != "color")

    def test_like_with_tag_is_positive(self):
        delta = utils.preference_delta(2, ["版型不合适"])
        assert delta["style"] == 2

    def test_neutral_with_tag_is_weak_negative(self):
        delta = utils.preference_delta(1, ["太正式"])
        assert delta["occasion"] == -1

    def test_unknown_tag_falls_back_to_global(self):
        assert utils.preference_delta(2, ["不存在的标签"]) == {
            k: 1 for k in utils.PREF_KEYS}


class TestRecomputePreferences:
    def test_sum_and_clamp(self):
        records = [
            {"evidence": {"delta": {"color": 2, "style": -1}}},
            {"evidence": {"delta": {"color": 1}}},
        ]
        prefs = utils.recompute_preferences(records)
        assert prefs["color"] == 8
        assert prefs["style"] == 4
        assert prefs["comfort"] == 5
        assert all(1 <= v <= 10 for v in prefs.values())

    def test_undone_record_is_ignored(self):
        records = [
            {"evidence": {"delta": {"color": 2}}},
            {"evidence": {"delta": {"color": -2}, "undone": True}},
        ]
        assert utils.recompute_preferences(records)["color"] == 7

    def test_clamped_to_bounds(self):
        records = [{"evidence": {"delta": {"color": 50, "style": -50}}}]
        prefs = utils.recompute_preferences(records)
        assert prefs["color"] == 10
        assert prefs["style"] == 1

    def test_empty_records_are_neutral(self):
        assert utils.recompute_preferences([]) == {k: 5 for k in utils.PREF_KEYS}


class TestProfile:
    def test_profile_attrs_normalizes_fabric_and_limits_dims(self):
        attrs = utils.profile_attrs([{
            "category": "上装", "sub_category": "衬衫", "color": "藏青",
            "fabric": "羊毛", "style": "简约", "fit_snug": "合身",
            "warmth_level": 3,
        }])
        assert "color:藏蓝" in attrs
        assert "fabric:毛" in attrs
        assert "style:简约" in attrs
        assert "fit_snug:合身" in attrs
        assert not any(a.startswith("category:") for a in attrs)

    def test_decay_weight_half_life(self):
        now = datetime(2026, 12, 4, 12, 0, 0)
        assert utils.decay_weight(4, None, now) == 4.0
        assert utils.decay_weight(4, (now - timedelta(days=30)).isoformat(), now) == pytest.approx(2.0)
        assert utils.decay_weight(4, "not-a-date", now) == 4.0

    def test_apply_profile_delta_add_and_remove(self):
        now = datetime(2026, 12, 4, 12, 0, 0)
        p = utils.apply_profile_delta({}, {"color:蓝"}, +1, now)
        assert p["color"]["蓝"]["w"] == 1
        p = utils.apply_profile_delta(p, {"color:蓝"}, -1, now)
        assert p == {}

    def test_apply_profile_delta_clamps_and_ignores_bad_attrs(self):
        p = {}
        for _ in range(8):
            p = utils.apply_profile_delta(p, {"style:简约"}, +1)
        assert p["style"]["简约"]["w"] == 5
        p = utils.apply_profile_delta(p, {"unknown:值", "color:"}, +1)
        assert set(p) == {"style"}

    def test_apply_profile_delta_keeps_top_five(self):
        p = {}
        for color in ["黑", "白", "灰", "蓝", "红", "绿"]:
            p = utils.apply_profile_delta(p, {f"color:{color}"}, +1)
        assert len(p["color"]) == 5

    def test_effective_profile_threshold_and_decay(self):
        now = datetime(2026, 12, 4, 12, 0, 0)
        old = (now - timedelta(days=30)).isoformat()
        profile = {
            "color": {
                "蓝": {"w": 2, "last": now.isoformat()},
                "红": {"w": 1, "last": now.isoformat()},
                "灰": {"w": 4, "last": old},
            }
        }
        eff = utils.effective_profile(profile, now)
        assert eff["color"]["蓝"] == 2.0
        assert eff["color"]["灰"] == 2.0
        assert "红" not in eff["color"]

    def test_recommendation_profile_prefers_feedback(self):
        profile = {"color": {"蓝": {"w": 3, "last": None}}}
        result, source = utils.recommendation_profile(profile, ["简约"], [])
        assert source == "feedback"
        assert result["color"]["蓝"] == 3.0

    def test_recommendation_profile_cold_start(self):
        closet = [
            {"name": "蓝衬衫", "category": "上装", "color": "蓝",
             "style": "简约", "fabric": "棉"},
            {"name": "蓝外套", "category": "外套", "color": "蓝",
             "style": "简约", "fabric": "棉"},
        ]
        result, source = utils.recommendation_profile({}, ["简约"], closet)
        assert source == "cold_start"
        assert result["style"]["简约"] == 1.5
        assert result["color"]["蓝"] == 1.2

    def test_recommendation_profile_none(self):
        assert utils.recommendation_profile({}, [], []) == ({}, "none")
