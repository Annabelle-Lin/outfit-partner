# -*- coding: utf-8 -*-
"""地域气候修正模块单元测试（L1 纯函数）。

覆盖：体感温度优先、湿度/风速/纬度折算、各项封顶与合计封顶、
脏数据降级、天气快照归一化、防风折扣语义。
"""
from types import SimpleNamespace

import pytest

from app.agent import climate as cl


class TestClimateDelta:
    def test_apparent_temperature_takes_priority(self):
        """有体感温度时直接用 temp - apparent，不再叠加启发式分项。"""
        d = cl.climate_delta(18, humidity=99, wind_kmh=60, lat=50,
                             apparent_temp=14)
        assert d["source"] == "apparent"
        assert d["total"] == 4.0
        assert d["humid"] == d["wind"] == d["lat"] == 0.0

    def test_apparent_temperature_is_clipped(self):
        """体感温差允许范围 -2~8℃，极端值不放大。"""
        assert cl.climate_delta(20, apparent_temp=0)["total"] == 8.0
        assert cl.climate_delta(20, apparent_temp=30)["total"] == -2.0

    def test_baseline_weather_has_no_correction(self):
        d = cl.climate_delta(22, humidity=cl.HUMID_BASELINE,
                             wind_kmh=cl.WIND_BASELINE, lat=cl.LAT_BASELINE)
        assert d == {"total": 0.0, "humid": 0.0, "wind": 0.0,
                     "lat": 0.0, "source": "heuristic"}

    def test_humidity_adds_damp_cold(self):
        """湿度每高出基线 1% 折算 0.12℃，高湿上海湿冷被显式建模。"""
        d = cl.climate_delta(20, humidity=80)
        assert d["humid"] == pytest.approx(3.0)  # (80-55)*0.12=3.0，正好封顶
        assert d["total"] == 3.0
        assert d["source"] == "heuristic"

    def test_humidity_is_capped(self):
        assert cl.climate_delta(20, humidity=100)["humid"] == cl.DELTA_HUMID_MAX

    def test_wind_adds_penetration(self):
        d = cl.climate_delta(20, wind_kmh=28)
        assert d["wind"] == pytest.approx(3.0)  # (28-8)*0.15
        assert d["total"] == 3.0

    def test_wind_is_capped(self):
        assert cl.climate_delta(20, wind_kmh=200)["wind"] == cl.DELTA_WIND_MAX

    def test_latitude_penalty_and_southern_rebate(self):
        north = cl.climate_delta(20, lat=50)
        south = cl.climate_delta(20, lat=20)
        assert north["lat"] == 3.0
        assert south["lat"] == -1.0
        # 南方低纬修正为负，但总修正不会为负
        assert south["total"] == 0.0

    def test_total_delta_is_capped(self):
        d = cl.climate_delta(10, humidity=100, wind_kmh=100, lat=60)
        assert d["total"] == cl.DELTA_TOTAL_MAX
        assert d["total"] <= 8.0

    def test_missing_temperature_returns_empty(self):
        assert cl.climate_delta(None) == {
            "total": 0.0, "humid": 0.0, "wind": 0.0, "lat": 0.0, "source": "none"}

    def test_dirty_values_do_not_raise(self):
        """天气回包里的脏值按未知处理，绝不打断推荐主链路。"""
        d = cl.climate_delta("abc", humidity="x", wind_kmh="", lat="--")
        assert d["source"] == "none"
        assert cl.climate_delta(20, humidity="x", wind_kmh=None)["total"] == 0.0


class TestSnapshot:
    def test_no_temperature_returns_none(self):
        assert cl.snapshot_from_weather(None) is None
        assert cl.snapshot_from_weather({}) is None
        assert cl.snapshot_from_weather({"temp": None}) is None

    def test_snapshot_normalizes_open_meteo_aliases(self):
        snap = cl.snapshot_from_weather({
            "temp": 12,
            "relative_humidity_2m": 85,
            "wind_speed_10m": 30,
            "apparent_temperature": 8,
            "latitude": 31.2,
        }, city="上海")
        assert snap["city"] == "上海"
        assert snap["temp"] == 12.0
        assert snap["humidity"] == 85.0
        assert snap["wind_kmh"] == 30.0
        assert snap["apparent_temp"] == 8.0
        assert snap["latitude"] == 31.2
        assert snap["delta"]["source"] == "apparent"
        assert snap["delta"]["total"] == 4.0

    def test_snapshot_uses_heuristic_without_apparent(self):
        snap = cl.snapshot_from_weather(
            {"temp": 20, "humidity": 80, "wind_kmh": 8, "latitude": 30},
            city="杭州")
        assert snap["delta"]["source"] == "heuristic"
        assert snap["delta"]["total"] == 3.0

    def test_snapshot_accepts_plain_dict_city(self):
        snap = cl.snapshot_from_weather({"temp": 18, "city": "福州"})
        assert snap["city"] == "福州"
        assert snap["delta"]["total"] == 0.0


class TestWindproofFactor:
    @pytest.mark.parametrize("name", ["冲锋衣", "防风外套", "硬壳夹克", "机能风衣"])
    def test_keyword_items_are_fully_windproof(self, name):
        assert cl.windproof_factor({"name": name}) == 1.0

    def test_ordinary_outerwear_gets_discount(self):
        assert cl.windproof_factor({"name": "羊毛大衣"}) == cl.WINDPROOF_FACTOR

    def test_supports_object_attributes(self):
        item = SimpleNamespace(name="普通风衣", sub_category="风衣",
                               fabric="混纺", category="外套")
        assert cl.windproof_factor(item) == cl.WINDPROOF_FACTOR
        item2 = SimpleNamespace(name="冲锋衣", sub_category="冲锋衣",
                                fabric="化纤", category="外套")
        assert cl.windproof_factor(item2) == 1.0
