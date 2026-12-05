"""O gerador do histórico do ML (tools/ml_history.py, ADR-027 passo 3): o agendamento dos cenários e a corrida em
memória (sem lakeFS)."""
import json
from datetime import date

from fake_lake import FakeLake
from ml_history import CLEAR_DAYS, DAY, DRIFT_ASSETS, MAX_BIAS, MAX_BIAS_DEFAULT, SPECS, MemLake, generate, older_than, plan_scenarios


def test_the_plan_is_fixed_by_the_seed():
    assert plan_scenarios(27, 180) == plan_scenarios(27, 180)
    assert plan_scenarios(27, 180) != plan_scenarios(28, 120)


def test_the_plan_has_enough_known_events_for_each_task():
    plan = plan_scenarios(27, 180)
    by = lambda kind: [e for e in plan if e["kind"] == kind]  # noqa: E731
    for asset in DRIFT_ASSETS:                                   # T1: ~20 avarias por ativo com precursores
        assert len([e for e in by("drift") if e["asset"] == asset]) >= 15
    assert {e["asset"] for e in by("wear")} == set(SPECS)          # T4: todos os ativos se desgastam pelo menos uma vez
    assert len(by("sensor_bias")) >= 5                             # T5
    assert by("noise_burst") and by("spike") and by("sensor_stuck")
    assert all(0 <= e["start_s"] < 180 * DAY for e in plan)


def test_wear_and_sensor_bias_never_overlap_and_leave_normal_days_between():
    plan = plan_scenarios(27, 180)
    for asset in SPECS:
        spans = sorted((e["start_s"], e["start_s"] + e["duration_s"] + e["params"].get("hold_s", 0))
                       for e in plan if e["asset"] == asset and e["kind"] in ("wear", "sensor_bias"))
        # com dias normais pelo meio: sem eles não há "normal" para aprender (no v2 o chiller tinha 15 em 119)
        assert all(a[1] + CLEAR_DAYS * DAY <= b[0] for a, b in zip(spans, spans[1:])), asset


def test_sensor_bias_stays_inside_the_valid_range():
    for e in plan_scenarios(27, 180):
        if e["kind"] == "sensor_bias":
            sig = SPECS[e["asset"]].signal(e["params"]["signal"])
            offset = e["params"]["pct_per_day"] / 100 * (sig.eu_max - sig.eu_min) * e["duration_s"] / DAY
            assert sig.eu_min <= sig.nominal + offset <= sig.eu_max, e
            # e não passa do teto: +80 % no binário do motor dava um rendimento medido > 1 (o G3-03 bloqueava o dia)
            cap = MAX_BIAS.get((e["asset"], e["params"]["signal"]), MAX_BIAS_DEFAULT) * abs(sig.nominal)
            assert abs(offset) <= cap * 1.001, e           # (a taxa é guardada com 3 casas decimais)


def test_memlake_resolves_like_the_fake_lake_and_forgets_without_breaking_tags():
    fake, mem = FakeLake(), MemLake()
    files = {"silver/dt=2026-01-05/hour=00/data.parquet": b"a", "_releases/x/manifest.json": b"{}"}
    for lake in (fake, mem):
        lake.load_bronze(dict(files))
    assert mem.resolve("main") == fake.resolve("main") == mem.resolve("main")
    mem.create_tag("gold-v1.0.0_202601060240", "main")
    mem.forget(older_than({"silver/": date(2026, 1, 6)}))
    assert mem.list("main", "silver/") == []
    assert mem.read("gold-v1.0.0_202601060240", "_releases/x/manifest.json") == b"{}"   # a tag continua a ler-se


def test_two_days_go_through_silver_gold_and_releases():
    m = generate(2, 27)
    assert sum(m["gates"]["g2"].values()) == 2 * 24 + 2 and "fail" not in m["gates"]["g2"]
    assert m["gates"]["g3"] == {"pass": 2} and m["gates"]["blocked"] == []
    assert m["releases"] == 2 and m["last_release"] == "gold-v1.0.0_202601070240"
    assert json.loads(json.dumps(m["truth"]))                       # a verdade é JSON
    assert all(t["start"].startswith("2026-01-0") for t in m["truth"])
