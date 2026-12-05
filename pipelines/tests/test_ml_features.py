"""Features e etiquetas do ML (ADR-027 passo 4), e a auditoria de leakage do DoD da Fase 8: para um instante t, mudar
(ou apagar) todos os dados depois de t não pode mudar nenhuma feature de t."""
import random
from datetime import date, datetime, timedelta, timezone

import pyarrow as pa
import pyarrow.compute as pc
import pytest

from ml import features, labels

UTC = timezone.utc
T0 = datetime(2026, 1, 5, tzinfo=UTC)
HOURS = 96
GAP = T0 + timedelta(hours=40)                     # uma hora em falta (um G2 recusado): as janelas são por tempo


def _hours():
    return [T0 + timedelta(hours=h) for h in range(HOURS) if T0 + timedelta(hours=h) != GAP]


def gold(seed: int = 1):
    """Um gold sintético (as colunas do gold verdadeiro), com valores ao acaso: a auditoria não depende dos dados."""
    rng = random.Random(seed)
    th, ah = [], []
    for asset, signals in features.SIGNALS.items():
        for h in _hours():
            run = rng.choice((3600, 3600, 3600, 1800, 0))
            ah.append({"asset_id": asset, "hour_utc": h, "run_s": run, "fault_s": 0 if run else rng.choice((0, 600)),
                       "no_data_s": 0, "failures": rng.choice((0, 0, 0, 1)), "alarms": rng.choice((None, 0, 2))})
            for s in signals:
                lo = rng.uniform(0, 100)
                th.append({"asset_id": asset, "tag_name": s, "hour_utc": h, "mean_value": lo + 1,
                           "min_value": lo, "max_value": lo + rng.uniform(0, 3)})
    days = [date(2026, 1, 5) + timedelta(days=d) for d in range(20)]
    kd = [{"asset_id": a, "production_date": d, "start_utc": datetime.combine(d, datetime.min.time(), UTC) + timedelta(hours=6),
           "end_utc": datetime.combine(d + timedelta(days=1), datetime.min.time(), UTC) + timedelta(hours=6), "run_s": 86400, "coverage": 1.0, "availability": rng.uniform(0.9, 1),
           "efficiency": rng.uniform(0.5, 0.7), "kwh_per_m3": rng.uniform(0.1, 0.13), "cop": rng.uniform(4, 5)}
          for a in features.ASSETS for d in days if d != date(2026, 1, 12)]
    ts = pa.timestamp("us", "UTC")
    return (pa.Table.from_pylist(th, schema=pa.schema([("asset_id", pa.string()), ("tag_name", pa.string()), ("hour_utc", ts),
                                                       ("mean_value", pa.float64()), ("min_value", pa.float64()), ("max_value", pa.float64())])),
            pa.Table.from_pylist(ah, schema=pa.schema([("asset_id", pa.string()), ("hour_utc", ts), ("run_s", pa.int64()),
                                                       ("fault_s", pa.int64()), ("no_data_s", pa.int64()), ("failures", pa.int64()),
                                                       ("alarms", pa.int64())])),
            pa.Table.from_pylist(kd, schema=pa.schema([("asset_id", pa.string()), ("production_date", pa.date32()), ("start_utc", ts), ("end_utc", ts),
                                                       ("run_s", pa.int64()), ("coverage", pa.float64()), ("availability", pa.float64()),
                                                       ("efficiency", pa.float64()), ("kwh_per_m3", pa.float64()), ("cop", pa.float64())])))


def _scramble(table: pa.Table, column: str, cutoff, seed: int) -> pa.Table:
    """Troca por lixo todos os valores numéricos das linhas com `column >= cutoff` (as chaves ficam)."""
    rng = random.Random(seed)
    future = pc.greater_equal(table[column], pa.scalar(cutoff, table.schema.field(column).type)).to_pylist()
    cols = {}
    for name in table.schema.names:
        values = table[name].to_pylist()
        if pa.types.is_floating(table.schema.field(name).type) or (pa.types.is_integer(table.schema.field(name).type)):
            kind = float if pa.types.is_floating(table.schema.field(name).type) else int
            values = [kind(rng.uniform(-1e4, 1e4)) if f else v for v, f in zip(values, future)]
        cols[name] = pa.array(values, table.schema.field(name).type)
    return pa.table(cols, schema=table.schema)


def _drop_future(table: pa.Table, column: str, cutoff) -> pa.Table:
    return table.filter(pc.less(table[column], pa.scalar(cutoff, table.schema.field(column).type)))


def _rows_before(table: pa.Table, key: str, cutoff) -> list[dict]:
    return _drop_future(table, key, cutoff).to_pylist()


@pytest.mark.parametrize("cut_h", [10, 41, 70])
@pytest.mark.parametrize("asset", features.ASSETS)
def test_hourly_features_do_not_see_the_future(asset, cut_h):
    th, ah, _ = gold()
    t = T0 + timedelta(hours=cut_h)
    reference = _rows_before(features.hourly(th, ah, asset), "hour_utc", t)
    scrambled = features.hourly(_scramble(th, "hour_utc", t, 7), _scramble(ah, "hour_utc", t, 8), asset)
    dropped = features.hourly(_drop_future(th, "hour_utc", t), _drop_future(ah, "hour_utc", t), asset)
    assert reference and _rows_before(scrambled, "hour_utc", t) == reference
    assert _rows_before(dropped, "hour_utc", t) == reference


def minutes(seed: int = 3) -> pa.Table:
    """Um fact_tag_minute sintético dos precursores (só as primeiras 30 horas, para ser rápido)."""
    rng = random.Random(seed)
    rows = [{"asset_id": a, "tag_name": s, "minute_utc": T0 + timedelta(minutes=m), "mean_value": rng.uniform(0, 50)}
            for a, sigs in features.PRECURSORS.items() for s in sigs for m in range(30 * 60) if rng.random() > 0.02]
    return pa.Table.from_pylist(rows, schema=pa.schema([("asset_id", pa.string()), ("tag_name", pa.string()),
                                                        ("minute_utc", pa.timestamp("us", "UTC")), ("mean_value", pa.float64())]))


@pytest.mark.parametrize("cut_m", [10 * 60, 17 * 60 + 30, 25 * 60 + 59])     # também a meio de uma hora
@pytest.mark.parametrize("asset", sorted(features.PRECURSORS))
def test_minute_features_do_not_see_the_future(asset, cut_m):
    """As features dos minutos (passo 7) só usam minutos da própria hora: mudar os minutos a partir de t não muda
    nenhuma linha cuja hora fechou até t (a hora de t, se ainda não fechou, pode mudar: a decisão é no fim dela)."""
    th, ah, _ = gold()
    tm = minutes()
    t = T0 + timedelta(minutes=cut_m)
    closed = T0 + timedelta(hours=cut_m // 60)              # as horas inteiras antes de t
    reference = _rows_before(features.hourly(th, ah, asset, tm), "hour_utc", closed)
    scrambled = features.hourly(th, ah, asset, _scramble(tm, "minute_utc", t, 9))
    dropped = features.hourly(th, ah, asset, _drop_future(tm, "minute_utc", t))
    assert any(r["vibration_rms__last15"] is not None for r in reference)
    assert _rows_before(scrambled, "hour_utc", closed) == reference
    assert _rows_before(dropped, "hour_utc", closed) == reference


@pytest.mark.parametrize("asset", features.ASSETS)
def test_daily_features_do_not_see_the_future(asset):
    _, _, kd = gold()
    t = date(2026, 1, 15)
    reference = _rows_before(features.daily(kd, asset), "production_date", t)
    assert reference
    assert _rows_before(features.daily(_scramble(kd, "production_date", t, 3), asset), "production_date", t) == reference
    assert _rows_before(features.daily(_drop_future(kd, "production_date", t), asset), "production_date", t) == reference


def test_windows_are_by_time_not_by_rows():
    """Depois da hora em falta, "as últimas 6 h" têm 5 horas de dados, não 6 linhas que recuam até mais atrás."""
    th, ah, _ = gold()
    f = {r["hour_utc"]: r for r in features.hourly(th, ah, "PUMP-01").to_pylist()}
    after = GAP + timedelta(hours=1)
    flow = [f[h]["flow_rate"] for h in (after - timedelta(hours=i) for i in range(6)) if h in f]
    assert len(flow) == 5 and f[after]["flow_rate__m6"] == pytest.approx(sum(flow) / 5)
    assert f[after]["flow_rate__d1"] is None                     # a hora anterior não existe: sem variação
    assert f[after]["as_of"] == after + timedelta(hours=1)


def test_no_feature_is_a_label_or_comes_from_the_truth():
    th, ah, kd = gold()
    names = features.feature_names(features.hourly(th, ah, "MOTOR-01")) + features.feature_names(features.daily(kd, "MOTOR-01"))
    forbidden = ("label", "event", "next", "lead", "truth", "wear", "bias", "noise", "drift", "state")
    assert not [n for n in names if any(w in n for w in forbidden)]


def _truth():
    iso = lambda h: (T0 + timedelta(hours=h)).isoformat()  # noqa: E731
    return [
        {"asset": "PUMP-01", "kind": "drift", "start": iso(20), "end": iso(31), "ramp_end": iso(30.5), "params": {}},
        {"asset": "PUMP-01", "kind": "trip", "start": iso(50), "end": iso(51), "ramp_end": None, "params": {"random": True}},
        {"asset": "PUMP-01", "kind": "sensor_bias", "start": iso(60), "end": iso(84), "ramp_end": None,
         "params": {"signal": "flow_rate", "pct_per_day": 2.0}},
        {"asset": "PUMP-01", "kind": "wear", "start": iso(0), "end": iso(24 * 12), "ramp_end": iso(24 * 10),
         "params": {"loss": 0.1, "hold_s": 172800}},
        {"asset": "PUMP-01", "kind": "sensor_bias", "start": iso(24 * 14), "end": iso(24 * 15), "ramp_end": None,
         "params": {"signal": "outlet_pressure", "pct_per_day": 1.0}},           # entra no rendimento da bomba
    ]


def test_t1_label_is_the_6h_window_before_a_drift_fault():
    th, ah, _ = gold()
    f = features.hourly(th, ah, "PUMP-01")
    lab = {r["hour_utc"]: r for r in labels.hourly(f, _truth(), t2_signal="bearing_temp").to_pylist()}
    fault = T0 + timedelta(hours=30.5)
    positive = sorted(h for h, r in lab.items() if r["t1_label"])
    # decisão no fim da hora (as_of = h + 1): o fim tem de estar entre 6 h e 15 min antes da falha
    assert positive == [T0 + timedelta(hours=h) for h in range(24, 30)]
    assert all(lab[h]["t1_event"] == fault for h in positive)
    assert not any(r["t1_label"] for h, r in lab.items() if h >= T0 + timedelta(hours=40))   # o trip aleatório não conta
    # dentro da rampa (começou às 20 h) mas a mais de 6 h da falha: nem positivo nem negativo — não conta
    assert sorted(h for h, r in lab.items() if r["t1_ignore"]) == [T0 + timedelta(hours=h) for h in range(20, 24)]
    assert not any(r["t1_ignore"] and r["t1_label"] for r in lab.values())
    nxt = {r["hour_utc"]: r for r in f.to_pylist()}
    h = T0 + timedelta(hours=5)
    assert lab[h]["t2_next"] == nxt[h + timedelta(hours=1)]["bearing_temp"]
    assert lab[GAP - timedelta(hours=1)]["t2_next"] is None                    # a hora seguinte falta


def test_sensor_and_wear_labels_follow_the_truth():
    th, ah, kd = gold()
    s = labels.sensors(features.hourly(th, ah, "PUMP-01"), _truth(), ("flow_rate", "bearing_temp"))
    rows = {(r["hour_utc"], r["signal"]): r for r in s.to_pylist()}
    h = T0 + timedelta(hours=71)                                             # 12 h depois do início (as_of = 72)
    assert rows[(h, "flow_rate")]["bias_active"] and not rows[(h, "bearing_temp")]["bias_active"]
    assert rows[(h, "flow_rate")]["bias_offset"] == pytest.approx(0.02 * 500 * 0.5)
    assert not rows[(T0 + timedelta(hours=50), "flow_rate")]["bias_active"]
    run = {r["hour_utc"]: r["run_frac"] for r in features.hourly(th, ah, "PUMP-01").to_pylist()}
    biased = [r for r in s.to_pylist() if r["bias_active"] and r["signal"] == "flow_rate"]
    assert biased and all(r["bias_visible"] == (run[r["hour_utc"]] > 0) for r in biased)   # parado, o caudal lê 0,0
    d = {r["production_date"]: r for r in labels.daily(features.daily(kd, "PUMP-01"), _truth()).to_pylist()}
    first = d[date(2026, 1, 5)]                                              # fim do dia: 06-01 06:00 = 30 h de 240
    assert first["wear_active"] and first["wear_loss"] == pytest.approx(0.1 * 30 / 240)
    assert d[date(2026, 1, 20)]["wear_active"] is False and d[date(2026, 1, 20)]["wear_loss"] == 0.0
    # sem wear, mas a pressão de saída (que entra no rendimento) descalibrada: o KPI muda por outra razão — não conta
    assert [k for k, r in sorted(d.items()) if r["t4_ignore"]] == [date(2026, 1, 18), date(2026, 1, 19)]
