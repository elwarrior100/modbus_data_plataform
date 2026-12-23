"""OpenMetadata: o envio do G2 nunca falha a hora e traduz cada regra no estado certo."""
from datetime import datetime, timezone

from silver import openmetadata as om
from silver.g2 import Finding, Report

HOUR = datetime(2026, 11, 21, 19, tzinfo=timezone.utc)


class FakeClient:
    def __init__(self, existing=()):
        self.calls, self.existing = [], set(existing)     # regras que já têm resultado nesta hora (409 no POST)

    def call(self, method, path, body=None, content_type="application/json"):
        self.calls.append((method, path, body))
        rule = path.split("/")[4].rsplit(".", 1)[-1] if "testCaseResults" in path else None
        if method == "POST" and rule in self.existing:
            import io, urllib.error
            raise urllib.error.HTTPError(path, 409, "Conflict", {}, io.BytesIO(b'{"code":409}'))
        return {"id": "x"}

    def put(self, path, body):
        return self.call("PUT", path, body)


def test_without_configuration_it_does_nothing(monkeypatch):
    monkeypatch.delenv("OPENMETADATA_URL", raising=False)
    monkeypatch.delenv("OPENMETADATA_TOKEN", raising=False)
    om.publish(HOUR, Report("2026-11-21T19", 10))          # não levanta, não chama nada


def test_openmetadata_down_does_not_fail_the_hour(monkeypatch):
    monkeypatch.setenv("OPENMETADATA_URL", "http://127.0.0.1:9")   # porta fechada
    monkeypatch.setenv("OPENMETADATA_TOKEN", "x")
    om.publish(HOUR, Report("2026-11-21T19", 10))          # só regista um aviso


def test_each_rule_gets_its_status():
    c = FakeClient()
    report = Report("2026-11-21T19", 100, [
        Finding("G2-01", "blocker", 0.75, 0.8, "45 de 60 minutos com dados (75%)", "PUMP-01"),
        Finding("G2-03", "warn", 0.001, 0.0, "0.1% das linhas fora do intervalo válido"),
        Finding("G2-08", "info", 1, 2, "vibration_rms: 60 leituras GOOD todas com o mesmo valor", "MOTOR-01")])
    om.push_g2(c, HOUR, report)
    results = {path.rsplit(".", 1)[-1]: body for _, path, body in c.calls}
    assert set(results) == set(om.G2_RULES)
    assert results["G2-01"]["testCaseStatus"] == "Failed" and "BLOQUEIO" in results["G2-01"]["result"]
    assert results["G2-03"]["testCaseStatus"] == "Failed" and "AVISO" in results["G2-03"]["result"]
    assert results["G2-08"]["testCaseStatus"] == "Success" and "INFO" in results["G2-08"]["result"]
    assert "AVISO" not in results["G2-08"]["result"] and "BLOQUEIO" not in results["G2-08"]["result"]
    assert results["G2-02"]["testCaseStatus"] == "Success"
    assert all(b["timestamp"] == int(HOUR.timestamp() * 1000) for b in results.values())


def test_a_repeated_hour_updates_its_results_and_sends_every_rule():
    """Repetir uma hora: o POST de cada regra dá 409, o resultado é atualizado (PATCH) e nenhuma regra fica por enviar."""
    c = FakeClient(existing=set(om.G2_RULES))
    report = Report("2026-11-21T19", 100, [Finding("G2-01", "warn", 0.9, 0.98, "54 de 60 minutos com dados (90%)", "PUMP-01")])
    om.push_g2(c, HOUR, report)
    patches = {path.split("/")[4].rsplit(".", 1)[-1]: body for method, path, body in c.calls if method == "PATCH"}
    assert set(patches) == set(om.G2_RULES)
    ts = int(HOUR.timestamp() * 1000)
    assert all(path.endswith(f"/{ts}") for method, path, _ in c.calls if method == "PATCH")
    g201 = {op["path"]: op["value"] for op in patches["G2-01"]}
    assert g201["/testCaseStatus"] == "Failed" and "AVISO" in g201["/result"]


def test_the_lineage_starts_at_opc_ua_one_topic_per_asset_into_bronze():
    """DoD da Fase 5: OPC UA → bronze → silver (→ gold). Cada ativo do catálogo de tags é um tópico do gateway OPC UA,
    com os seus nós no esquema, ligado ao bronze pelo pipeline collector-writer."""
    from silver.catalog import load_catalog

    class Ids(FakeClient):
        def call(self, method, path, body=None, content_type="application/json"):
            super().call(method, path, body, content_type)
            return {"id": f"id:{path}:{(body or {}).get('name', '')}"}

    c = Ids()
    om.ensure_catalog(c)
    topics = {b["name"]: b for m, p, b in c.calls if p == "/topics"}
    assets = {t.asset for t in load_catalog()}
    assert set(topics) == assets and all(b["service"] == om.OPCUA_SERVICE for b in topics.values())
    nodes = {f["description"].split(" ")[0] for b in topics.values() for f in b["messageSchema"]["schemaFields"]}
    assert nodes == {t.node_id for t in load_catalog()}                     # todos os nós, cada um no seu ativo
    edges = [b["edge"] for m, p, b in c.calls if p == "/lineage"]
    from_topics = [e for e in edges if e["fromEntity"]["type"] == "topic"]
    assert len(from_topics) == len(assets)
    assert {e["toEntity"]["id"] for e in from_topics} == {"id:/tables:events"}          # todos para o bronze
    assert {e["lineageDetails"]["pipeline"]["id"] for e in from_topics} == {"id:/pipelines:collector-writer"}
    assert any(e["fromEntity"]["id"] == "id:/tables:events" and e["toEntity"]["id"] == "id:/tables:readings" for e in edges)
    cases = {b["name"] for m, p, b in c.calls if p == "/dataQuality/testCases"}
    assert cases == set(om.G2_RULES) and "G2-08" in cases
