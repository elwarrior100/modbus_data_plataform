from silver.audit import audit


class Log:
    """Um histórico pequeno: cada commit com pais, metadados e o que mudou."""
    def __init__(self, commits):
        self.c = commits

    def commits_since(self, ref, since):
        return [c for c in self.c if c["created"] >= since]

    def changed_paths(self, parent, commit):
        return next(c["changes"] for c in self.c if c["id"] == commit)


def commit(id, meta, changes, msg="x", parents=("p",), created=100.0):
    return {"id": id, "created": created, "metadata": meta, "parents": list(parents), "message": msg, "changes": changes}


def test_the_pipelines_own_commits_pass():
    r = audit(Log([
        commit("s", {"bronze_files": "3"}, [("added", "silver/dt=2026-12-10/hour=10/data.parquet"), ("added", "_gates/g2/x.json")]),
        commit("g", {"gold_version": "1"}, [("changed", "gold/kpi_asset_shift/dt=2026-12-09/data.parquet")]),
        commit("r", {"release": "gold-v1"}, [("added", "_releases/gold-v1/manifest.json")]),
        commit("p", {"release": "gold-v1", "frozen": "false"}, [("changed", "_releases/LATEST_STABLE")]),
        commit("m", {"ml_task": "t1"}, [("added", "ml/models/t1/v2/model.joblib")]),
        commit("l", {"ml_predictions": "2026-12-09"}, [("added", "ml/predictions/dt=2026-12-09/data.parquet")]),
        commit("b", {}, [("added", "bronze/dt=2026-12-10/hour=10/x.parquet")]),
        commit("ret", {"retention": "silver"}, [("removed", "silver/dt=2026-09-01/hour=00/data.parquet")], msg="retenção: silver"),
        commit("merge", {}, [("changed", "_releases/LATEST_STABLE")], parents=("a", "b")),   # merges não contam
    ]), since=0)
    assert r.findings == [] and r.commits == 8


def test_a_write_without_the_owners_mark_is_found():
    r = audit(Log([
        commit("x1", {"bronze_files": "1"}, [("changed", "_releases/LATEST_STABLE")], msg="silver: 2026-12-10 hora 10"),
        commit("x2", {}, [("changed", "ml/models/t1/v1/model.joblib")]),
        commit("x3", {}, [("removed", "gold/kpi_asset_shift/dt=2026-12-01/data.parquet")]),
    ]), since=0)
    assert [(f.commit, f.path) for f in r.findings] == [
        ("x1", "_releases/LATEST_STABLE"), ("x2", "ml/models/t1/v1/model.joblib"),
        ("x3", "gold/kpi_asset_shift/dt=2026-12-01/data.parquet")]
    assert "gold.release" in r.findings[0].line()


def test_the_hooks_bypass_is_always_shown_even_when_legitimate():
    r = audit(Log([commit("h", {"gates_installer": "true"}, [("changed", "_lakefs_actions/g2.yaml")])]), since=0)
    assert r.findings == [] and r.hooks_reinstalled == ["h"]


def test_old_commits_are_left_out():
    r = audit(Log([commit("old", {}, [("changed", "gold/x")], created=10.0)]), since=50)
    assert r.commits == 0 and r.findings == []


def test_the_audit_is_recorded_for_the_alarm():
    """Precisa de um Postgres (SERVING_TEST_DSN), como os outros testes do quality."""
    import os
    import uuid
    import pytest
    dsn = os.environ.get("SERVING_TEST_DSN")
    if not dsn:
        pytest.skip("sem Postgres de teste (SERVING_TEST_DSN)")
    import psycopg
    from silver.audit import record
    schema = "t" + uuid.uuid4().hex[:10] + "_quality"
    r = audit(Log([commit("x", {}, [("changed", "gold/x")]), commit("h", {"gates_installer": "true"}, [])]), since=0)
    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute(f"CREATE SCHEMA {schema}")
        try:
            record(r, dsn, 26, schema=schema)
            row = db.execute(f"SELECT commits, findings, hooks_reinstalled, detail FROM {schema}.lake_audit").fetchone()
            assert row[:3] == (2, 1, 1) and "gold/x" in row[3]["findings"][0]
        finally:
            db.execute(f"DROP SCHEMA {schema} CASCADE")
