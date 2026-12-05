"""A inferência de hora a hora (ADR-027 passo 8): o gold provisório é o gold, as previsões saem dos modelos aprovados, e
o registo dos modelos (publicar ≠ aprovar)."""
import copy
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from fixture_gold import SATURDAY, SUNDAY
from gold.run import run_day
from ml import live, registry

UTC = timezone.utc


class Constant:
    """Um "modelo" de brincar, com a interface do scikit-learn (e que se consegue guardar com joblib)."""
    def __init__(self, value):
        self.value = value

    def predict_proba(self, x):
        return np.array([[1 - self.value, self.value]] * len(x))

    def predict(self, x):
        return np.full(len(x), self.value)


def _models(t1_score=0.7, t1_threshold=0.5, t2_delta=1.5):
    t1 = {"kind": "T1", "models": {a: Constant(t1_score) for a in ("PUMP-01", "MOTOR-01")},
          "info": {a: {"threshold": t1_threshold, "features": ["vibration_rms", "vibration_rms__slope30"]}
                   for a in ("PUMP-01", "MOTOR-01")}}
    t2 = {"kind": "T2", "models": {"PUMP-01": Constant(t2_delta)},
          "info": {"PUMP-01": {"signal": "bearing_temp", "features": ["bearing_temp"]}}}
    return {"T1": (t1, {"version": "v1"}), "T2": (t2, {"version": "v1"})}


@pytest.fixture(scope="module")
def lake_sat(gold_lake):
    lake = copy.deepcopy(gold_lake[0])
    run_day(lake, SATURDAY)                         # o gold de sábado existe; o de domingo ainda não
    return lake


def test_provisional_gold_is_the_gold(lake_sat):
    """O gold provisório (calculado na hora, sem commit) tem de ser igual ao que a gold_daily calcula depois."""
    lake = copy.deepcopy(lake_sat)
    with tempfile.TemporaryDirectory() as tmp:
        provisional, was_provisional = live.gold_for(lake, lake.resolve("main"), SUNDAY, Path(tmp))
    assert was_provisional
    run_day(lake, SUNDAY)
    with tempfile.TemporaryDirectory() as tmp:
        official, was_provisional = live.gold_for(lake, lake.resolve("main"), SUNDAY, Path(tmp))
    assert not was_provisional
    for table in live.TABLES:
        assert provisional[table].to_pylist() == official[table].to_pylist(), table


def test_predictions_follow_the_approved_models(lake_sat):
    hour = datetime(SUNDAY.year, SUNDAY.month, SUNDAY.day, 13, tzinfo=UTC)   # os dois a funcionar (paragens planeadas às 6–9h e 10–11h)
    r = live.predict_hour(copy.deepcopy(lake_sat), hour, _models())
    assert r.provisional_days == [SUNDAY.isoformat()]          # sábado vem do main, domingo é provisório
    t1 = {x["asset_id"]: x for x in r.rows if x["task"] == "T1"}
    assert set(t1) == {"PUMP-01", "MOTOR-01"}                  # o chiller não tem modelo do T1
    assert all(x["alarm"] and x["score"] == pytest.approx(0.7) and x["provisional"] for x in t1.values())
    (t2,) = [x for x in r.rows if x["task"] == "T2"]
    assert t2["predicted"] == pytest.approx(t2["current"] + 1.5)
    assert t2["as_of"] == hour + timedelta(hours=1)
    quiet = live.predict_hour(copy.deepcopy(lake_sat), hour, _models(t1_score=0.2))
    assert not any(x["alarm"] for x in quiet.rows if x["task"] == "T1")


def test_no_prediction_for_an_hour_the_asset_did_not_run(lake_sat):
    """O fixture tem o chiller parado domingo das 00h às 06h (paragem planeada): sem linha, como no treino."""
    hour = datetime(SUNDAY.year, SUNDAY.month, SUNDAY.day, 3, tzinfo=UTC)
    models = _models()
    models["T1"][0]["models"]["CHILLER-01"] = Constant(0.9)
    models["T1"][0]["info"]["CHILLER-01"] = {"threshold": 0.5, "features": ["power_kw"]}
    r = live.predict_hour(copy.deepcopy(lake_sat), hour, models)
    assert not [x for x in r.rows if x["asset_id"] == "CHILLER-01"]


def test_publishing_is_not_approving(lake_sat):
    lake = copy.deepcopy(lake_sat)
    payload, _ = _models()["T1"]
    assert registry.publish(lake, "T1", payload, {"data_ref": "x", "code_commit": "y"}) == "v1"
    assert registry.load(lake, "T1") is None                   # publicado, mas ninguém aprovou
    assert registry.publish(lake, "T1", payload, {"data_ref": "x", "code_commit": "z"}) == "v2"
    registry.approve(lake, "T1", "v1")
    loaded, card = registry.load(lake, "T1")
    assert card["version"] == "v1" and card["code_commit"] == "y"
    assert loaded["models"]["PUMP-01"].predict_proba(np.zeros((1, 2)))[0, 1] == pytest.approx(0.7)
    with pytest.raises(ValueError):
        registry.approve(lake, "T1", "v9")
