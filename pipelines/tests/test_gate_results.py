"""Os resultados do G2 e do G3 no PostgreSQL do BI (ADR-023, Q1), com as condições da revisão independente:
escrita idempotente por partição, `merged` e `ref` depois do merge, o `fail` com o nome do branch, e um `sync` que
reconcilia com o lakeFS (também depois de um restauro). Precisa de um Postgres (SERVING_TEST_DSN)."""
import os
import uuid
from datetime import datetime, timezone

import psycopg
import pytest

from fake_lake import FakeLake
from fixture_gold import SATURDAY
from gold.run import run_day
from silver import gate_results
from silver.gate_results import GateResults
from silver.run import GateFailed, run_hour

DSN = os.environ.get("SERVING_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="sem Postgres de teste (SERVING_TEST_DSN)")

NORMAL, GAP = datetime(2026, 11, 3, 9, tzinfo=timezone.utc), datetime(2026, 11, 2, 10, tzinfo=timezone.utc)


@pytest.fixture
def results(monkeypatch):
    schema = "t" + uuid.uuid4().hex[:10] + "_quality"
    r = GateResults(DSN, schema=schema)
    monkeypatch.setenv("SERVING_DATABASE_URL", DSN)
    monkeypatch.setattr(gate_results, "from_env", lambda: r)      # a corrida grava no esquema do teste
    monkeypatch.delenv("OPENMETADATA_URL", raising=False)
    yield r
    with psycopg.connect(DSN, autocommit=True) as db:
        db.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


@pytest.fixture
def lake(week):
    lake = FakeLake()
    lake.load_bronze({p: d for p, d in week[1].items() if "dt=2026-11-03" in p and "hour=0" in p
                      or "dt=2026-11-02/hour=10" in p})
    return lake


def q(r, sql, *args):
    with psycopg.connect(DSN) as db:
        return db.execute(sql.format(s=r.s), args).fetchall()


def test_a_passing_hour_is_recorded_as_merged_with_the_main_commit(lake, results):
    run_hour(lake, NORMAL)
    [(status, merged, ref, path)] = q(results, "SELECT status, merged, ref, path FROM {s}.gate_runs")
    assert status in ("pass", "warn") and merged and path == "_gates/g2/dt=2026-11-03/hour=09.json"
    assert ref == lake.resolve("main")                                    # o commit onde a prova ficou


def test_running_the_same_hour_twice_keeps_the_same_rows(lake, results):
    run_hour(lake, NORMAL)
    before = q(results, "SELECT count(*) FROM {s}.gate_runs UNION ALL SELECT count(*) FROM {s}.gate_findings")
    run_hour(lake, NORMAL)
    assert q(results, "SELECT count(*) FROM {s}.gate_runs UNION ALL SELECT count(*) FROM {s}.gate_findings") == before


def test_a_failed_hour_is_recorded_with_its_branch_and_the_rules(lake, results):
    with pytest.raises(GateFailed):
        run_hour(lake, GAP)
    [(status, merged, ref)] = q(results, "SELECT status, merged, ref FROM {s}.gate_runs")
    assert (status, merged, ref) == ("fail", False, "silver-2026-11-02-10")
    rules = q(results, "SELECT rule, severity, detail FROM {s}.gate_findings WHERE severity = 'blocker'")
    assert rules and all(r[1] == "blocker" and r[2] for r in rules)


def test_the_pipeline_never_fails_because_of_the_quality_database(lake, monkeypatch):
    monkeypatch.setattr(gate_results, "from_env", lambda: GateResults("postgresql://x@127.0.0.1:1/x?connect_timeout=1"))
    assert run_hour(lake, NORMAL).g2_status in ("pass", "warn")          # o erro de ligação fica num aviso


def test_sync_rebuilds_everything_from_the_lake_after_a_restore(lake, results):
    """Como depois de restaurar um dump antigo: as tabelas vazias (ou atrasadas) voltam a ficar iguais ao lakeFS,
    incluindo o fail que ficou no branch por juntar; e um segundo sync não muda nada."""
    run_hour(lake, NORMAL)
    with pytest.raises(GateFailed):
        run_hour(lake, GAP)
    full = q(results, "SELECT gate, partition, status, merged, ref, checksum FROM {s}.gate_runs ORDER BY 1, 2")
    findings = q(results, "SELECT count(*) FROM {s}.gate_findings")
    with psycopg.connect(DSN, autocommit=True) as db:
        db.execute(f"TRUNCATE {results.s}.gate_runs CASCADE")
    assert results.sync(lake) == {"main": 1, "branches": 1}
    assert q(results, "SELECT gate, partition, status, merged, ref, checksum FROM {s}.gate_runs ORDER BY 1, 2") == full
    assert q(results, "SELECT count(*) FROM {s}.gate_findings") == findings
    assert results.sync(lake) == {"main": 0, "branches": 0}              # idempotente: nada a reler


def test_sync_reloads_a_partition_that_changed_on_main(lake, results):
    run_hour(lake, NORMAL)
    path = "_gates/g2/dt=2026-11-03/hour=09.json"
    with psycopg.connect(DSN, autocommit=True) as db:                     # finge uma cópia antiga (outro checksum)
        db.execute(f"UPDATE {results.s}.gate_runs SET checksum = 'antigo', status = 'warn'")
    assert results.sync(lake)["main"] == 1
    [(checksum,)] = q(results, "SELECT checksum FROM {s}.gate_runs")
    assert checksum == lake.checksum("main", path)


def test_a_failed_reevaluation_is_newer_than_the_older_proof_on_main(lake, results):
    """O main tem a prova da 1.ª corrida; uma reavaliação falhou e ficou num branch. O sync não a esconde."""
    run_hour(lake, NORMAL)
    with psycopg.connect(DSN, autocommit=True) as db:
        db.execute(f"UPDATE {results.s}.gate_runs SET status = 'fail', merged = false, ref = 'silver-2026-11-03-09'")
    assert results.sync(lake) == {"main": 0, "branches": 0}
    assert q(results, "SELECT status, merged FROM {s}.gate_runs") == [("fail", False)]


def test_the_gold_day_is_recorded_too(gold_lake, results):
    import copy
    lake = copy.deepcopy(gold_lake[0])
    run_day(lake, SATURDAY)
    [(gate, partition, merged)] = q(results, "SELECT gate, partition, merged FROM {s}.gate_runs WHERE gate = 'G3'")
    assert (partition, merged) == (SATURDAY.isoformat(), True)
    starts = q(results, "SELECT partition_start FROM {s}.gate_runs WHERE gate = 'G3'")
    assert starts[0][0] == datetime(SATURDAY.year, SATURDAY.month, SATURDAY.day, tzinfo=timezone.utc)
