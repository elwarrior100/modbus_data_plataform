"""Recuperação do catálogo (ADR-026, P2a, passo 5): o que o lakeFS tem chega ao OpenMetadata numa só passagem, mesmo
que os envios do silver e do gold tenham falhado fora da janela; repetir não duplica; o OpenMetadata em baixo ou uma
parte com erro ficam visíveis em vez de se perderem."""
import copy
import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest

from fixture_gold import SATURDAY, SUNDAY
from gold import catalog_sync as cs
from gold import openmetadata as gold_om
from gold import release as rel
from gold.run import run_day
from silver import openmetadata as silver_om

UTC = timezone.utc
# a noite de segunda-feira: o gold de domingo foi feito às 02:40, a janela abre às 02:50, a tarefa corre às 03:05
NIGHT = datetime(2026, 11, 2, 3, 5, tzinfo=UTC)


class FakeClient:
    """Responde como o OpenMetadata; `existing` = resultados que já lá estão (o POST dá 409); `down` = sem ligação."""

    def __init__(self, existing=(), down=False, fail_on=None):
        self.calls, self.existing, self.down, self.fail_on = [], set(existing), down, fail_on

    def call(self, method, path, body=None, content_type="application/json"):
        if self.down:
            raise urllib.error.URLError("connection refused")
        if self.fail_on and self.fail_on in path:
            raise urllib.error.HTTPError(path, 500, "Server Error", {}, io.BytesIO(b"{}"))
        self.calls.append((method, path, body))
        if method == "POST" and "testCaseResults" in path:
            key = (path.rsplit("/", 1)[-1], body["timestamp"])
            if key in self.existing:
                raise urllib.error.HTTPError(path, 409, "Conflict", {}, io.BytesIO(b"{}"))
            self.existing.add(key)
        if path.startswith("/metadata/types/name/"):
            return {"id": "type-" + path.split("/")[4].split("?")[0], "customProperties": []}
        name = (body or {}).get("name", "") if isinstance(body, dict) else ""
        return {"id": "id-" + path.rsplit("/", 1)[-1], "name": name, "fullyQualifiedName": name or path,
                "columns": [{"name": "availability", "dataType": "DOUBLE"}, {"name": "shift", "dataType": "STRING"}],
                "data": []}

    def put(self, path, body):
        return self.call("PUT", path, body)

    def get(self, path):
        return self.call("GET", path)

    def results(self, rule_prefix):
        return [b for m, p, b in self.calls if m == "POST" and "testCaseResults" in p and f".{rule_prefix}" in p]


@pytest.fixture(scope="module")
def lake(gold_lake):
    """Sábado e domingo com gold e release; o LATEST_STABLE aponta para a de domingo."""
    lake = copy.deepcopy(gold_lake[0])
    run_day(lake, SATURDAY)
    rel.release_day(lake, SATURDAY, now=datetime(2026, 11, 1, 2, 40, tzinfo=UTC))
    run_day(lake, SUNDAY)
    rel.release_day(lake, SUNDAY, now=NIGHT - timedelta(minutes=25))
    return lake


def test_the_last_26_hours_of_g2_are_found_from_the_attestations(lake):
    paths = cs.g2_attestations(lake, "main", NIGHT)
    hours = [p.split("dt=")[1] for p in paths]
    assert paths and all(p.startswith("_gates/g2/dt=") for p in paths)
    first = (NIGHT - timedelta(hours=cs.G2_HOURS)).strftime("%Y-%m-%d/hour=%H")
    assert min(hours) >= first and max(hours) < NIGHT.strftime("%Y-%m-%d/hour=%H")   # [now − 26 h, now)
    assert len(paths) <= cs.G2_HOURS


def test_one_pass_sends_g2_g3_the_gold_catalog_and_the_release(lake):
    c = FakeClient()
    r = cs.sync(c, lake, NIGHT)
    assert r.errors == []
    assert r.g2_hours and len(c.results("G2-01")) == len(r.g2_hours)        # um resultado por hora e por regra
    assert r.g3_days == [SATURDAY.isoformat(), SUNDAY.isoformat()]           # os dias dos últimos 3 com G3 no main
    assert len(c.results("G3-01")) == 2
    assert r.catalog_day == SUNDAY.isoformat()
    tables = {b["name"] for m, p, b in c.calls if m == "PUT" and p == "/tables"}
    assert {"events", "readings"} | set(gold_om.DESCRIPTIONS) <= tables       # silver e as 9 tabelas do gold
    assert r.release == rel.current(lake)
    extensions = [b for m, p, b in c.calls if m == "PATCH" and p.startswith("/tables/") and b[0]["path"] == "/extension"]
    assert extensions and all(b[0]["value"]["release"] == r.release for b in extensions)


def test_a_second_pass_updates_instead_of_duplicating(lake):
    c = FakeClient()
    cs.sync(c, lake, NIGHT)
    posts = len([1 for m, p, b in c.calls if m == "POST"])
    again = FakeClient(existing=c.existing)                  # o OpenMetadata já tem todos os resultados
    r = cs.sync(again, lake, NIGHT)
    assert r.errors == []
    assert not [1 for m, p, b in again.calls if m == "POST" and "testCaseResults" not in p]
    patches = [p for m, p, b in again.calls if m == "PATCH" and "testCaseResults" in p]
    assert len(patches) == posts                              # cada resultado repetido é atualizado (409 → PATCH)


def test_a_failing_part_is_reported_and_the_others_still_go(lake):
    c = FakeClient(fail_on=".G3-")                            # o OpenMetadata recusa os resultados do G3
    r = cs.sync(c, lake, NIGHT)
    assert [e.split(":")[0] for e in r.errors] == ["G3"]
    assert r.g2_hours and r.release                           # o G2 e a release foram na mesma


def test_waiting_gives_up_after_the_deadline_without_sleeping_for_real():
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    assert cs.wait_ready(FakeClient(down=True), timeout=60, sleep=sleep, clock=lambda: now[0]) is False
    assert sum(slept) >= 60
    assert cs.wait_ready(FakeClient(), timeout=60, sleep=sleep, clock=lambda: now[0]) is True


def test_nothing_to_send_is_not_an_error(gold_lake):
    empty = copy.deepcopy(gold_lake[0])                       # silver sem gold nem release
    r = cs.sync(FakeClient(), empty, datetime(2026, 11, 1, 3, 5, tzinfo=UTC))
    assert r.errors == [] and r.g3_days == [] and r.release == ""


def test_silver_and_gold_publishers_still_never_fail_when_openmetadata_is_down(lake, monkeypatch):
    """Fora da janela os envios de hora a hora e das 02:40 falham depressa e em silêncio (a recuperação trata deles)."""
    monkeypatch.setenv("OPENMETADATA_URL", "http://127.0.0.1:9")    # porta fechada: ligação recusada
    monkeypatch.setenv("OPENMETADATA_TOKEN", "x")
    import time
    t = time.monotonic()
    att = json.loads(lake.read("main", cs.g2_attestations(lake, "main", NIGHT)[0]))
    silver_om.publish(NIGHT, silver_om.report_from_attestation(att))
    gold_om.publish(lake, SUNDAY)
    assert time.monotonic() - t < 2                            # recusa imediata, não espera pelo timeout de 10 s


def test_the_window_is_the_platform_cronjob_window():
    assert cs.in_window(datetime(2026, 12, 2, 2, 50, tzinfo=UTC)) and cs.in_window(datetime(2026, 12, 2, 3, 24, tzinfo=UTC))
    assert not cs.in_window(datetime(2026, 12, 2, 3, 25, tzinfo=UTC))
    assert not cs.in_window(datetime(2026, 12, 1, 17, 55, tzinfo=UTC))      # a noite em falta corrida à tarde


def test_outside_the_window_one_try_and_no_waiting():
    slept = []
    assert cs.wait_ready(FakeClient(down=True), timeout=0, sleep=slept.append) is False
    assert slept == []                                    # decide logo: salta em vez de prender a tarefa 10 min


def test_governance_goes_with_the_catalog_owners_tiers_glossary_and_the_bi_layer(lake):
    """A governança (gold/governance.py) segue na mesma passagem: duas equipas donas, Tier e PII nas tabelas, o glossário
    com os termos ligados às colunas, e a camada de BI (vistas serving → dashboard) na linhagem."""
    from gold import governance as gv
    c = FakeClient()
    r = cs.sync(c, lake, NIGHT)
    assert r.errors == [] and r.governance["terms"] == len(gv.TERMS)
    teams = {b["name"] for m, p, b in c.calls if p == "/teams"}
    assert teams == {gv.TEAM_DATA[0], gv.TEAM_OPS[0]}
    patches = [b for m, p, b in c.calls if m == "PATCH" and p.startswith("/tables/")]
    tags = {t["tagFQN"] for ops in patches for op in ops if op["path"] == "/tags" for t in op["value"]}
    assert {"Tier.Tier1", "Tier.Tier2", "Tier.Tier3", "PII.NonSensitive"} <= tags
    col_terms = {t["tagFQN"] for ops in patches for op in ops if op["path"].startswith("/columns/") for t in op["value"]}
    assert {"Fabrica.Disponibilidade", "Fabrica.Turno"} <= col_terms          # availability e shift ligados aos termos
    terms = {b["name"] for m, p, b in c.calls if p == "/glossaryTerms"}
    assert terms == set(gv.TERMS)
    edges = [b["edge"] for m, p, b in c.calls if p == "/lineage"]
    assert sum(e["toEntity"]["type"] == "dashboard" for e in edges) == len(gv.SERVING_VIEWS) + 1   # vistas e previsões → dashboard
    ml = [b for m, p, b in c.calls if p == "/tables" and b["name"] == gv.ML_TABLE]
    assert len(ml) == 1 and ml[0]["databaseSchema"].endswith(".ml")                         # o ML no catálogo (passo 8)
    from_gold = [e for e in edges if e["toEntity"]["id"] == "id-tables" and "pipeline" in e.get("lineageDetails", {})]
    assert len(from_gold) >= len(gv.ML_SOURCES)                                              # gold → previsões
    assert gv.ML_PIPELINE in {b["name"] for m, p, b in c.calls if p == "/pipelines"}
    assert {b["name"] for m, p, b in c.calls if p == "/charts"} == set(gv.CHARTS)
