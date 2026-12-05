"""Avarias raras ao acaso no simulador ao vivo (faults.py, ADR-027 passo 9) e o diário da verdade (GET /truth)."""
import json
import urllib.request
from collections import Counter

import pytest

from ot_simulator import faults as fl
from ot_simulator.clock import FakeClock
from ot_simulator.control import start_control
from ot_simulator.model import Plant
from ot_simulator.plan import load_plan
from ot_simulator.spec import DEVICES

DAY = 86400.0
RATES = {"drift": 1.0, "wear": 1.0, "sensor_bias": 1.0}        # o mundo do histórico


def run(days: float, rates=RATES, seed=3, step=60.0):
    clock = FakeClock()
    plant = Plant(DEVICES, clock, seed=seed, plan=load_plan("builtin"), random_faults=rates)
    for _ in range(int(days * DAY / step)):
        clock.advance(step)
        plant.step()
    return plant, clock


def test_rates_parse_and_refuse_nonsense():
    assert fl.parse_rates("drift=1, wear=0.5") == {"drift": 1.0, "wear": 0.5}
    assert fl.parse_rates("") == {} and fl.parse_rates("drift=0") == {}
    with pytest.raises(ValueError):
        fl.parse_rates("trip=1")
    with pytest.raises(ValueError):
        fl.parse_rates("drift=-1")


def test_faults_happen_at_about_the_asked_rate_with_the_history_parameters():
    plant, _ = run(34, rates={"drift": 1, "wear": 3, "sensor_bias": 3})   # dentro da janela do diário (35 dias)
    truth = plant.engine.journal()
    kinds = Counter((t["kind"], t["asset"]) for t in truth)
    for asset in fl.DRIFT_ASSETS:                       # 1.ª em 1–4 dias, depois a cada ~4 dias (2–6 + a rampa): ~8
        assert 5 <= kinds[("drift", asset)] <= 12, kinds
    assert ("drift", "CHILLER-01") not in kinds          # o chiller não tem precursores
    for t in truth:
        if t["kind"] == "drift":
            assert 2 * 3600 <= t["ramp_end"] - t["start"] <= 10 * 3600 and 2 <= t["params"]["shape"] <= 4
        if t["kind"] == "wear":
            assert 0.06 <= t["params"]["loss"] <= 0.15 and t["end"] > t["ramp_end"] >= t["start"] + 14 * DAY
    assert sum(t["kind"] in ("wear", "sensor_bias") for t in truth) >= 2


def test_drift_follows_the_history_spacing_never_two_in_a_row():
    """Como o gerador: a seguinte só 2–6 dias depois do fim da rampa (Poisson dava derivas seguidas e 40 % mais)."""
    plant, _ = run(34, rates={"drift": 1})
    for asset in fl.DRIFT_ASSETS:
        d = sorted((t["start"], t["ramp_end"]) for t in plant.engine.journal() if t["asset"] == asset and t["kind"] == "drift")
        assert d and all(2 * DAY <= b[0] - a[1] <= 6 * DAY + 1 for a, b in zip(d, d[1:])), asset


def test_the_journal_forgets_after_35_days():
    plant, clock = run(60, rates={"drift": 10.0})
    assert min(t["start"] for t in plant.engine.journal()) >= clock.time() - 36 * DAY     # limpa ao entrar um novo


def test_long_episodes_never_overlap_and_leave_normal_days_between():
    plant, _ = run(34, rates={"wear": 4, "sensor_bias": 6})
    for asset in fl.SPECS:
        spans = sorted((t["start"], t["end"]) for t in plant.engine.journal()
                       if t["asset"] == asset and t["kind"] in ("wear", "sensor_bias"))
        assert all(a[1] + fl.CLEAR_DAYS * DAY <= b[0] for a, b in zip(spans, spans[1:])), asset


def test_one_drift_at_a_time_per_asset():
    plant, _ = run(30, rates={"drift": 20.0})           # muito mais do que o normal: tem de esperar pela falha
    for asset in fl.DRIFT_ASSETS:
        spans = sorted((t["start"], t["end"]) for t in plant.engine.journal() if t["asset"] == asset)
        assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:])), asset


def test_the_truth_journal_keeps_what_ended_and_is_served_over_http():
    plant, clock = run(3, rates={"drift": 10.0})
    finished = [t for t in plant.engine.journal() if t["end"] is not None and t["end"] < clock.time()]
    assert finished                                      # acabou, mas continua no diário (o /scenarios esquece)
    server = start_control(plant, "127.0.0.1", 0)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/truth", timeout=5) as r:
            served = json.loads(r.read())
    finally:
        server.shutdown()
    assert {t["id"] for t in served["items"]} == {t["id"] for t in plant.engine.journal()}
    assert all(t["start"] > 1_000_000_000 for t in served["items"])  # hora real (epoch), não o relógio monotónico
    assert served["boot"] <= served["now"]                           # o coletor sabe se o simulador reiniciou


def test_no_random_faults_unless_asked():
    plant, _ = run(30, rates=None)
    assert plant.faults is None and not [t for t in plant.engine.journal() if t["params"].get("random") is True
                                         and t["kind"] in ("drift", "wear", "sensor_bias")]
