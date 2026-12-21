# -*- coding: utf-8 -*-
from __future__ import annotations

from miner_flow_data import _total_verbrauch_kw
from control_algorithm.consumption_history import (
    _sample_betrieb_kw,
    integrate_base_miner_kwh_by_hour,
)


def test_total_verbrauch_is_wohnhaus():
    assert _total_verbrauch_kw(0.7) == 0.7
    assert _total_verbrauch_kw(None) is None


def test_sample_betrieb_uses_only_role_sum():
    assert _sample_betrieb_kw({"betrieb": 0, "line_verbrauch": 6.2}) == 0.0
    assert _sample_betrieb_kw({"betrieb": 4.5, "line_verbrauch": 6.2}) == 4.5
    assert _sample_betrieb_kw({"line_verbrauch": 6.2}) is None


def test_integrate_does_not_replace_zero_betrieb_with_line():
    samples = [
        {"m": 0, "betrieb": 0, "line_verbrauch": 2.0, "miner_kw": 0},
        {"m": 60, "betrieb": 0, "line_verbrauch": 2.0, "miner_kw": 0},
    ]
    total, miner, base = integrate_base_miner_kwh_by_hour(samples)
    assert total[0] == 0.0
    assert base[0] == 0.0
