"""O gate G2 sobre a semana sintética: cada incidente tem de dar o resultado que o contrato promete."""
import re
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import pytest

from fake_lake import FakeLake
from silver.catalog import load_catalog
from silver.g2 import evaluate
from silver.run import GateFailed, run_hour
from silver.transform import transform


@pytest.fixture(scope="module")
def reports(week):
    """{(dt, hora): Report} de todas as horas da semana."""
    by_hour = defaultdict(list)
    for path, data in week[1].items():
        m = re.search(r"dt=(\S+?)/hour=(\d+)/", path)
        by_hour[(m[1], int(m[2]))].append(data)
    catalog, out = load_catalog(), {}
    with tempfile.TemporaryDirectory() as tmp:
        for (dt, hh), blobs in sorted(by_hour.items()):
            files = []
            for i, blob in enumerate(blobs):
                files.append(Path(tmp) / f"b{i}.parquet")
                files[-1].write_bytes(blob)
            silver = Path(tmp) / "s.parquet"
            transform(files, silver, catalog)
            out[(dt, hh)] = evaluate(silver, datetime.fromisoformat(f"{dt}T{hh:02d}:00:00+00:00"), catalog)
    return out


def rules(report):
    return {(f.id, f.severity, f.asset) for f in report.findings}


def test_normal_hours_are_clean(reports):
    noisy = {k for k, r in reports.items() if r.status != "pass"}
    assert noisy == {("2026-11-01", 3), ("2026-11-02", 10), ("2026-11-03", 12), ("2026-11-03", 13),
                     ("2026-11-06", 9), ("2026-11-08", 0)}          # só os incidentes (e a hora final incompleta da fixture)


def test_comms_gap_fails_on_completeness(reports):
    r = reports[("2026-11-02", 10)]
    assert r.status == "fail" and ("G2-01", "blocker", "CHILLER-01") in rules(r)


def test_spike_is_only_a_warning(reports):
    r = reports[("2026-11-01", 3)]
    assert r.status == "warn" and {x[:2] for x in rules(r)} == {("G2-03", "warn")}


def test_clock_skew_is_only_a_warning(reports):
    for hour in (12, 13):
        r = reports[("2026-11-03", hour)]
        assert r.status == "warn" and ("G2-07", "warn", None) in rules(r)


def test_stuck_sensor_is_a_warning_on_that_tag(reports):
    r = reports[("2026-11-06", 9)]
    assert r.status == "warn" and ("G2-06", "warn", "MOTOR-01") in rules(r)
    assert "vibration_rms" in r.summary


def test_an_asset_stopped_all_hour_is_not_a_stuck_sensor(reports):
    """Parado, os sinais de processo do motor ficam a 0 e sem linhas: não é um sensor preso (ADR-019, D11)."""
    r = reports[("2026-11-07", 3)]                    # o motor está parado das 02:00 às 04:00
    assert r.status == "pass", r.summary


def test_a_silent_process_tag_while_the_asset_rotates_still_warns(tmp_path):
    """Se outro sinal de processo do ativo mexeu, a máquina rodou: um sinal calado continua a ser suspeito."""
    import duckdb
    catalog = load_catalog()
    silver = tmp_path / "s.parquet"
    duckdb.sql(f"""COPY (SELECT a AS asset_id, t AS tag_name, 'GOOD' AS quality, [] :: VARCHAR[] AS dq_flags,
                    TIMESTAMPTZ '2026-11-07 03:00:00+00' + INTERVAL (m) MINUTE AS ingest_ts,
                    TIMESTAMPTZ '2026-11-07 03:00:00+00' + INTERVAL (m) MINUTE AS ts_utc,
                    TIMESTAMPTZ '2026-11-07 03:00:00+00' + INTERVAL (m) MINUTE AS server_ts,
                    1.0 AS value_double, NULL :: BOOLEAN AS value_bool, NULL :: VARCHAR AS value_str,
                    a || t || m AS bronze_event_id
                  FROM (VALUES ('MOTOR-01', 'speed_rpm'), ('MOTOR-01', 'device_clock'), ('MOTOR-01', 'winding_temp'))
                       v(a, t), range(60) r(m)) TO '{silver}' (FORMAT parquet)""")
    report = evaluate(silver, datetime.fromisoformat("2026-11-07T03:00:00+00:00"),
                      [t for t in catalog if t.asset == "MOTOR-01"])
    silent = {f.detail.split()[0] for f in report.findings if f.id == "G2-06"}
    assert {"torque", "current", "vibration_rms", "power_kw"} <= silent


def test_the_attestation_binds_the_gate_result_to_the_file_checksum(reports):
    import json
    att = json.loads(reports[("2026-11-02", 10)].attestation({"silver/x.parquet": "abc"}))
    assert att["gate"] == "G2" and att["status"] == "fail" and att["files"] == {"silver/x.parquet": "abc"}
    assert any(r["id"] == "G2-01" and r["severity"] == "blocker" for r in att["rules"])


def test_a_blocked_hour_never_reaches_main_but_leaves_its_branch_and_the_proof(week):
    lake = FakeLake()
    lake.load_bronze(week[1])
    before = dict(lake.branches["main"]["committed"])
    with pytest.raises(GateFailed):
        run_hour(lake, datetime.fromisoformat("2026-11-02T10:00:00+00:00"))
    assert lake.branches["main"]["committed"] == before                          # o main não mudou
    branch = lake.branches["silver-2026-11-02-10"]["committed"]                  # o branch ficou para autópsia
    assert "silver/dt=2026-11-02/hour=10/data.parquet" in branch
    assert b'"status": "fail"' in branch["_gates/g2/dt=2026-11-02/hour=10.json"]   # com a prova do gate


def _silver_of(week, dt, hh, tmp):
    blobs = [data for path, data in week[1].items() if f"dt={dt}/hour={hh:02d}/" in path]
    files = []
    for i, blob in enumerate(blobs):
        files.append(Path(tmp) / f"b{i}.parquet")
        files[-1].write_bytes(blob)
    silver = Path(tmp) / "s.parquet"
    transform(files, silver, load_catalog())
    return silver


def _with_extra_row(silver, server_shift_us):
    """Acrescenta uma cópia de uma leitura analógica com outro valor, no MESMO source_ts (o relógio de 1 s do
    equipamento), com o server_ts deslocado de server_shift_us."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from datetime import timedelta
    rows = pq.read_table(silver).to_pylist()
    row = next(r for r in rows if r["value_double"] is not None and r["quality"] == "GOOD")
    extra = dict(row, value_double=row["value_double"] + 1.0, bronze_event_id=row["bronze_event_id"] + "-x",
                 server_ts=row["server_ts"] + timedelta(microseconds=server_shift_us))
    pq.write_table(pa.Table.from_pylist(rows + [extra], schema=pq.read_schema(silver)), silver)


def test_two_true_readings_in_the_same_second_are_not_a_conflict(week):
    """ADR-018: o source_ts tem a precisão do relógio do equipamento (1 s); o server_ts (ms) desempata."""
    with tempfile.TemporaryDirectory() as tmp:
        silver = _silver_of(week, "2026-11-01", 5, tmp)
        _with_extra_row(silver, 900_000)                                  # chegou 0,9 s depois
        report = evaluate(silver, datetime.fromisoformat("2026-11-01T05:00:00+00:00"), load_catalog())
        assert not any(f.id == "G2-02" for f in report.findings)


def test_same_instant_and_same_server_time_with_two_values_is_still_a_warning(week):
    with tempfile.TemporaryDirectory() as tmp:
        silver = _silver_of(week, "2026-11-01", 5, tmp)
        _with_extra_row(silver, 0)                                        # a MESMA leitura com dois valores
        report = evaluate(silver, datetime.fromisoformat("2026-11-01T05:00:00+00:00"), load_catalog())
        assert ("G2-02", "warn", None) in rules(report)


# ─── G2-08: sensor preso com valor constante (info aditivo, 2026-12-23) ────────────────────────────────

G2_08_HOUR = datetime.fromisoformat("2026-11-07T03:00:00+00:00")
MOTOR_VIBRATION = ("MOTOR-01", "vibration_rms")
MOTOR_SPEED = ("MOTOR-01", "speed_rpm")
MOTOR_WINDING = ("MOTOR-01", "winding_temp")
PUMP_FLOW = ("PUMP-01", "flow_rate")


def _g208_series(asset, tag, values, quality="GOOD"):
    """Amostras `(asset, tag, minuto, valor, qualidade)`, uma por minuto consecutivo."""
    return [(asset, tag, minute, float(value), quality) for minute, value in enumerate(values)]


def _g208_report(tmp_path, samples, tags):
    """Escreve uma silver mínima e avalia só as tags pedidas, para isolar o G2-08 de outros findings."""
    from datetime import timedelta, timezone

    import pyarrow as pa
    import pyarrow.parquet as pq

    start = datetime(2026, 11, 7, 3, tzinfo=timezone.utc)
    rows = []
    for i, (asset, tag, minute, value, quality) in enumerate(samples):
        ts = start + timedelta(minutes=minute)
        rows.append({"asset_id": asset, "tag_name": tag, "quality": quality, "dq_flags": [],
                     "ingest_ts": ts, "ts_utc": ts, "server_ts": ts, "value_double": value,
                     "value_bool": None, "value_str": None,
                     "bronze_event_id": f"{asset}/{tag}/{minute}/{quality}/{i}"})
    schema = pa.schema([
        ("asset_id", pa.string()), ("tag_name", pa.string()), ("quality", pa.string()),
        ("dq_flags", pa.list_(pa.string())),
        ("ingest_ts", pa.timestamp("us", tz="UTC")), ("ts_utc", pa.timestamp("us", tz="UTC")),
        ("server_ts", pa.timestamp("us", tz="UTC")), ("value_double", pa.float64()),
        ("value_bool", pa.bool_()), ("value_str", pa.string()), ("bronze_event_id", pa.string()),
    ])
    silver = tmp_path / "s.parquet"
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), silver)
    catalog = [t for t in load_catalog() if (t.asset, t.tag) in tags]
    assert len(catalog) == len(tags), "a fixture pede uma tag que não existe no catálogo"
    return evaluate(silver, G2_08_HOUR, catalog)


def _g208_findings(report, tag=None):
    return [f for f in report.findings if f.id == "G2-08" and (tag is None or f.detail.startswith(f"{tag}:"))]


def test_g208_constant_value_while_asset_rotates_is_info_only(tmp_path):
    """Com apenas as duas tags no catálogo, o único finding é G2-08/info e o status global tem de ser pass."""
    samples = (_g208_series(*MOTOR_VIBRATION, [5.0] * 60)
               + _g208_series(*MOTOR_SPEED, [1000 + m * 7 for m in range(60)]))
    report = _g208_report(tmp_path, samples, {MOTOR_VIBRATION, MOTOR_SPEED})
    found = _g208_findings(report, "vibration_rms")
    assert len(found) == 1 and found[0].severity == "info" and found[0].asset == "MOTOR-01"
    assert [f.id for f in report.findings] == ["G2-08"], report.summary
    assert report.status == "pass"


@pytest.mark.parametrize("minutes,expected", [(6, 0), (7, 1)])
def test_g208_candidate_reading_boundary(tmp_path, minutes, expected):
    """A tag candidata precisa de 7 linhas GOOD; 6 não chegam, mesmo com outro sinal a mover-se."""
    samples = (_g208_series(*MOTOR_VIBRATION, [5.0] * minutes)
               + _g208_series(*MOTOR_SPEED, [1000 + m * 7 for m in range(60)]))
    report = _g208_report(tmp_path, samples, {MOTOR_VIBRATION, MOTOR_SPEED})
    assert len(_g208_findings(report, "vibration_rms")) == expected


@pytest.mark.parametrize("proof_values,expected", [([1000], 0), ([1000, 1007], 1)])
def test_g208_proof_of_movement_does_not_inherit_candidate_minimum(tmp_path, proof_values, expected):
    """A prova precisa de >1 valor distinto, não de 7 linhas: 2 leituras GOOD já provam movimento."""
    samples = (_g208_series(*MOTOR_VIBRATION, [5.0] * 60)
               + _g208_series(*MOTOR_SPEED, proof_values))
    report = _g208_report(tmp_path, samples, {MOTOR_VIBRATION, MOTOR_SPEED})
    assert len(_g208_findings(report, "vibration_rms")) == expected


def test_g208_candidate_as_the_only_signal_does_not_prove_itself_moved(tmp_path):
    samples = _g208_series(*MOTOR_VIBRATION, [5.0] * 60)
    report = _g208_report(tmp_path, samples, {MOTOR_VIBRATION})
    assert not _g208_findings(report)


def test_g208_asset_stopped_all_hour_does_not_fire(tmp_path):
    samples = (_g208_series(*MOTOR_VIBRATION, [5.0] * 60)
               + _g208_series(*MOTOR_SPEED, [0.0] * 60))
    report = _g208_report(tmp_path, samples, {MOTOR_VIBRATION, MOTOR_SPEED})
    assert not _g208_findings(report)


def test_g208_non_moves_with_run_candidate_does_not_fire(tmp_path):
    samples = (_g208_series(*MOTOR_WINDING, [65.0] * 60)
               + _g208_series(*MOTOR_SPEED, [1000 + m * 7 for m in range(60)]))
    report = _g208_report(tmp_path, samples, {MOTOR_WINDING, MOTOR_SPEED})
    assert not _g208_findings(report, "winding_temp")


def test_g208_movement_only_in_a_non_process_tag_does_not_count_as_proof(tmp_path):
    samples = (_g208_series(*MOTOR_VIBRATION, [5.0] * 60)
               + _g208_series(*MOTOR_WINDING, [65.0 + m * 0.1 for m in range(60)]))
    report = _g208_report(tmp_path, samples, {MOTOR_VIBRATION, MOTOR_WINDING})
    assert not _g208_findings(report)


def test_g208_movement_in_another_asset_does_not_count_as_proof(tmp_path):
    samples = (_g208_series(*MOTOR_VIBRATION, [5.0] * 60)
               + _g208_series(*PUMP_FLOW, [100 + m * 3 for m in range(60)]))
    report = _g208_report(tmp_path, samples, {MOTOR_VIBRATION, PUMP_FLOW})
    assert not _g208_findings(report)


def test_g208_varying_candidate_does_not_fire(tmp_path):
    samples = (_g208_series(*MOTOR_VIBRATION, [5.0 + m * 0.1 for m in range(60)])
               + _g208_series(*MOTOR_SPEED, [1000 + m * 7 for m in range(60)]))
    report = _g208_report(tmp_path, samples, {MOTOR_VIBRATION, MOTOR_SPEED})
    assert not _g208_findings(report)


@pytest.mark.parametrize("quality", ["BAD", "UNCERTAIN"])
def test_g208_non_good_variation_does_not_hide_a_constant_good_candidate(tmp_path, quality):
    """Variação em linhas BAD/UNCERTAIN é ignorada: as 60 linhas GOOD continuam constantes."""
    samples = (_g208_series(*MOTOR_VIBRATION, [5.0] * 60)
               + _g208_series(*MOTOR_SPEED, [1000 + m * 7 for m in range(60)])
               + _g208_series(*MOTOR_VIBRATION, [999.0, 888.0], quality=quality))
    report = _g208_report(tmp_path, samples, {MOTOR_VIBRATION, MOTOR_SPEED})
    assert len(_g208_findings(report, "vibration_rms")) == 1


def test_g208_non_good_variation_does_not_count_as_proof_of_movement(tmp_path):
    samples = (_g208_series(*MOTOR_VIBRATION, [5.0] * 60)
               + _g208_series(*MOTOR_SPEED, [1000, 1007], quality="BAD"))
    report = _g208_report(tmp_path, samples, {MOTOR_VIBRATION, MOTOR_SPEED})
    assert not _g208_findings(report)
