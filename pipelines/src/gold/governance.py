"""Governança no OpenMetadata (PLAN Fase 5: owners por dataset, glossário de negócio, classificação; e a camada de BI da
Fase 7 no catálogo). Chamado pela `catalog_sync` todas as noites, depois do catálogo, do G2/G3 e da release; tudo
idempotente (PUT cria ou mantém; os PATCH substituem pelo valor declarado aqui, por isso o catálogo volta sempre a isto).

- **Owners:** "Dados industriais (modbus)" é dona dos dados técnicos (tópicos OPC UA, bronze, silver, gold, pipelines);
  "Operação da fábrica" é dona do que é de negócio (o glossário e o dashboard).
- **Classificação:** Tier1 nas tabelas de KPIs do gold (o que a gestão lê), Tier2 no resto do gold e na silver, Tier3 no
  bronze; PII.NonSensitive em todas (dados de máquinas, nenhum dado pessoal).
- **Glossário "Fabrica":** os indicadores e conceitos com as fórmulas do ADR-026 §1.1, cada termo ligado às colunas do
  gold que o medem.
- **Camada de BI:** a base `serving` (as vistas gold.* do Postgres que o Superset lê) e o dashboard do Superset com os
  seus gráficos; linhagem gold (lake) → serving (pipeline gold_daily, tarefa serve) → dashboard. Assim o caminho vai do
  OPC UA até ao dashboard.
"""
import urllib.parse

from silver.openmetadata import (BRONZE, INGEST_PIPELINE, INGEST_SERVICE, OPCUA_SERVICE, PIPELINE, PIPELINE_SERVICE,
                                 SILVER, Client)

from .build import TABLES
from .openmetadata import PIPELINE as GOLD_PIPELINE
from .openmetadata import SCHEMA as GOLD

TEAM_DATA = ("dados-industriais", "Dados industriais (modbus)",
             "engenharia de dados do projeto modbus: ingestão, lake (bronze, silver, gold), gates e pipelines")
TEAM_OPS = ("operacao-fabrica", "Operação da fábrica",
            "quem gere a fábrica: define os indicadores (glossário) e usa o dashboard executivo")
KPI_TABLES = ("kpi_asset_day", "kpi_asset_shift")

GLOSSARY = ("Fabrica", "Fábrica — indicadores", "Os indicadores e conceitos da fábrica como o gold os calcula (ADR-019, "
            "ADR-026 §1.1). Um rácio de vários dias ou turnos é sempre o rácio das SOMAS, nunca a média dos rácios.")
# termo: (nome visível, definição, colunas do gold que o medem)
TERMS = {
    "Disponibilidade": ("Disponibilidade", "Tempo a funcionar ÷ tempo planeado com dados: Σ run_planned_s ÷ Σ "
                        "planned_with_data_s. Exclui as paragens planeadas e os segundos sem dados (por isso a cobertura "
                        "aparece sempre ao lado).", ["availability"]),
    "Cobertura": ("Cobertura", "Parte do tempo com dados: 1 − Σ no_data_s ÷ Σ (hours × 3600). Abaixo de 100 % os outros "
                  "números do período valem menos.", ["coverage"]),
    "MTBF": ("MTBF (h)", "Tempo médio entre avarias: Σ run_s ÷ 3600 ÷ Σ failures. Vazio (nunca 0) sem avarias.", ["mtbf_h"]),
    "MTTR": ("MTTR (h)", "Tempo médio de reparação: Σ fault_s ÷ 3600 ÷ Σ failures. Vazio sem avarias.", ["mttr_h"]),
    "AlarmesPor24h": ("Alarmes por 24 h", "Σ alarms × 86 400 ÷ Σ run_s, só em ativos com alarme.", ["alarms_per_24h_run"]),
    "ConsumoEspecifico": ("Consumo específico (kWh/m³)", "Energia da bomba por m³ bombeado: Σ energy_kwh ÷ Σ volume_m3, "
                          "só nas linhas com energia e volume.", ["kwh_per_m3"]),
    "COP": ("COP", "Coeficiente de desempenho do chiller: frio produzido ÷ energia elétrica (Σ useful_kwh ÷ Σ "
            "useful_basis_kwh, só no chiller).", ["cop"]),
    "Rendimento": ("Rendimento", "Energia útil ÷ energia elétrica (Σ useful_kwh ÷ Σ useful_basis_kwh), na bomba e no motor.",
                   ["efficiency"]),
    "Turno": ("Turno", "Turnos A, B e C do plano de produção (hora de Lisboa), em gold.dim_time; um turno que atravessa a "
              "meia-noite pertence ao dia de produção em que começa.", ["shift"]),
    "DiaDeProducao": ("Dia de produção", "O dia do plano de produção (Lisboa), a que pertencem os turnos.",
                      ["production_date"]),
    "Release": ("Release do gold", "Uma versão imutável do gold de um dia: tag lakeFS gold-vMAJOR.MINOR.PATCH_AAAAMMDDHHmm "
                "com manifest (ADR-019 D7). Um reprocessamento cria uma release nova.", ["release"]),
    "LatestStable": ("LATEST_STABLE", "A release que os consumidores veem; só avança sozinha com o G3 em pass, e o "
                     "rollback mexe-lhe em menos de 1 min (ADR-019 D9).", []),
}

SERVING_SERVICE, SERVING_DB = "serving", "serving"
SERVING_VIEWS = ("kpi_asset_day", "kpi_asset_shift", "dim_asset")
DASHBOARD_SERVICE, DASHBOARD = "superset", "kpis"
CHARTS = {  # nome no Superset: tipo no OpenMetadata
    "Disponibilidade": "Text", "Consumo específico da bomba": "Text", "COP do chiller": "Text",
    "Cobertura dos dados": "Text", "Por ativo e turno": "Table", "Disponibilidade por dia": "Bar",
    "Energia por dia e ativo": "Bar",
    # as previsões do ML (modbus ADR-027 passo 8)
    "Risco de avaria nas próximas 6 h": "Line", "Alarmes do ML": "Text",
    "Temperatura da hora seguinte: prevista e medida": "Line",
}
# o ML (ADR-027 passo 8): a DAG ml_hourly lê o gold (provisório, o mesmo código) e escreve serving.ml.predictions
ML_PIPELINE, ML_TABLE = "ml_hourly", "predictions"
ML_SOURCES = ("fact_tag_hour", "fact_asset_hour", "fact_tag_minute")
ML_COLUMNS = [("asset_id", "STRING"), ("hour_utc", "TIMESTAMP"), ("task", "STRING"), ("as_of", "TIMESTAMP"),
              ("score", "DOUBLE"), ("threshold", "DOUBLE"), ("alarm", "BOOLEAN"), ("signal", "STRING"),
              ("current", "DOUBLE"), ("predicted", "DOUBLE"), ("model_version", "STRING"), ("provisional", "BOOLEAN"),
              ("lake_commit", "STRING"), ("created_at", "TIMESTAMP")]


def _q(fqn: str) -> str:
    return urllib.parse.quote(fqn, safe="")


def _patch(c: Client, kind: str, entity_id: str, ops: list) -> None:
    c.call("PATCH", f"/{kind}/{entity_id}", ops, content_type="application/json-patch+json")


def _team(c: Client, name: str, display: str, desc: str) -> dict:
    return c.put("/teams", {"name": name, "displayName": display, "teamType": "Group", "description": desc})


def _own_and_tag(c: Client, kind: str, fqn: str, owner: dict, tags: list[str]) -> dict:
    e = c.get(f"/{kind}/name/{_q(fqn)}")
    ops = [{"op": "add", "path": "/owners", "value": [{"id": owner["id"], "type": "team"}]}]
    if tags:
        ops.append({"op": "add", "path": "/tags", "value": [{"tagFQN": t, "source": "Classification", "labelType": "Manual",
                                                             "state": "Confirmed"} for t in tags]})
    _patch(c, kind, e["id"], ops)
    return e


def _tier(table: str) -> str:
    return "Tier.Tier1" if table in KPI_TABLES else "Tier.Tier2"


def ensure_governance(c: Client) -> dict:
    data, ops = _team(c, *TEAM_DATA), _team(c, *TEAM_OPS)
    sensitivity = "PII.NonSensitive"
    # owners e classificação dos dados técnicos
    for asset in _topics(c):
        _own_and_tag(c, "topics", asset, data, ["Tier.Tier3"])
    _own_and_tag(c, "tables", BRONZE, data, ["Tier.Tier3", sensitivity])
    _own_and_tag(c, "tables", SILVER, data, ["Tier.Tier2", sensitivity])
    for table in TABLES:
        _own_and_tag(c, "tables", f"{GOLD}.{table}", data, [_tier(table), sensitivity])
    for pipeline in (f"{INGEST_SERVICE}.{INGEST_PIPELINE}", f"{PIPELINE_SERVICE}.{PIPELINE}", f"{PIPELINE_SERVICE}.{GOLD_PIPELINE}"):
        _own_and_tag(c, "pipelines", pipeline, data, [])
    # glossário, dono a operação, e cada termo nas colunas que o medem
    glossary = c.put("/glossaries", {"name": GLOSSARY[0], "displayName": GLOSSARY[1], "description": GLOSSARY[2],
                                     "owners": [{"id": ops["id"], "type": "team"}]})
    for term, (display, desc, _cols) in TERMS.items():
        c.put("/glossaryTerms", {"glossary": GLOSSARY[0], "name": term, "displayName": display, "description": desc})
    for table in (f"{GOLD}.{t}" for t in TABLES):
        _link_terms(c, table)
    # a camada de BI: a base serving e o dashboard do Superset, com a linhagem até lá
    bi = _bi_layer(c, data, ops)
    return {"teams": [data["name"], ops["name"]], "glossary": glossary["name"], "terms": len(TERMS), **bi}


def _topics(c: Client) -> list[str]:
    res = c.get(f"/topics?service={OPCUA_SERVICE}&limit=100")
    return [t["fullyQualifiedName"] for t in res.get("data", [])]


def _link_terms(c: Client, table_fqn: str) -> None:
    """Cada coluna medida por um termo do glossário fica com esse termo (substitui as etiquetas da coluna)."""
    by_col = {col: term for term, (_d, _desc, cols) in TERMS.items() for col in cols}
    t = c.get(f"/tables/name/{_q(table_fqn)}?fields=columns")
    ops = []
    for i, col in enumerate(t.get("columns", [])):
        term = by_col.get(col["name"])
        if term:
            ops.append({"op": "add", "path": f"/columns/{i}/tags", "value": [
                {"tagFQN": f"{GLOSSARY[0]}.{term}", "source": "Glossary", "labelType": "Manual", "state": "Confirmed"}]})
    if ops:
        _patch(c, "tables", t["id"], ops)


def _bi_layer(c: Client, data: dict, ops: dict) -> dict:
    c.put("/services/databaseServices", {
        "name": SERVING_SERVICE, "serviceType": "CustomDatabase",
        "description": "PostgreSQL da plataforma, base serving: a cópia das releases do gold e as vistas gold.* que seguem "
                       "o LATEST_STABLE (ADR-022 S1); é o que o Superset e o Grafana leem",
        "connection": {"config": {"type": "CustomDatabase", "sourcePythonClass": "not.used"}}})
    c.put("/databases", {"name": SERVING_DB, "service": SERVING_SERVICE, "description": "base serving (Postgres)"})
    c.put("/databaseSchemas", {"name": "gold", "database": f"{SERVING_SERVICE}.{SERVING_DB}",
                               "description": "vistas da release apontada pelo LATEST_STABLE (só leitura: superset_reader)"})
    gold_pipeline = c.get(f"/pipelines/name/{_q(f'{PIPELINE_SERVICE}.{GOLD_PIPELINE}')}")
    views = {}
    for view in SERVING_VIEWS:
        src = c.get(f"/tables/name/{_q(f'{GOLD}.{view}')}?fields=columns")
        cols = [{k: col[k] for k in ("name", "dataType") if k in col} | ({"arrayDataType": col["arrayDataType"]}
                if col.get("arrayDataType") else {}) for col in src["columns"]]
        v = c.put("/tables", {"name": view, "databaseSchema": f"{SERVING_SERVICE}.{SERVING_DB}.gold", "tableType": "View",
                              "description": f"gold.{view} no Postgres: a release do LATEST_STABLE (tarefa serve)",
                              "columns": cols})
        _own_and_tag(c, "tables", v["fullyQualifiedName"], data, [_tier(view), "PII.NonSensitive"])
        _link_terms(c, v["fullyQualifiedName"])
        c.put("/lineage", {"edge": {"fromEntity": {"id": src["id"], "type": "table"}, "toEntity": {"id": v["id"], "type": "table"},
                                    "lineageDetails": {"pipeline": {"id": gold_pipeline["id"], "type": "pipeline"},
                                                       "description": "gold_daily, tarefa serve (gold/serving.py)"}}})
        views[view] = v
    ml = _ml_layer(c, data)
    c.put("/services/dashboardServices", {
        "name": DASHBOARD_SERVICE, "serviceType": "CustomDashboard",
        "description": "Superset da plataforma (ADR-026 S3); dashboards como código em platform/k8s/superset/assets",
        "connection": {"config": {"type": "CustomDashboard", "sourcePythonClass": "not.used"}}})
    charts = []
    for name, kind in CHARTS.items():
        ch = c.put("/charts", {"name": name, "displayName": name, "service": DASHBOARD_SERVICE, "chartType": kind})
        charts.append(ch["fullyQualifiedName"])
    dash = c.put("/dashboards", {"name": DASHBOARD, "displayName": "Fábrica — KPIs executivos", "service": DASHBOARD_SERVICE,
                                 "description": "disponibilidade, energia, consumo específico, COP e alarmes por ativo, dia "
                                                "e turno; métricas do ADR-026 §1.1 (rácio das somas)",
                                 "charts": charts})
    _own_and_tag(c, "dashboards", dash["fullyQualifiedName"], ops, ["Tier.Tier1"])
    for v in views.values():
        c.put("/lineage", {"edge": {"fromEntity": {"id": v["id"], "type": "table"},
                                    "toEntity": {"id": dash["id"], "type": "dashboard"},
                                    "lineageDetails": {"description": "dataset do Superset (vista gold.* com dim_asset)"}}})
    c.put("/lineage", {"edge": {"fromEntity": {"id": ml["id"], "type": "table"}, "toEntity": {"id": dash["id"], "type": "dashboard"},
                                "lineageDetails": {"description": "dataset do Superset \"Previsões do ML (por hora)\""}}})
    return {"serving_views": len(views), "dashboard": dash["fullyQualifiedName"], "charts": len(charts),
            "ml_table": ml["fullyQualifiedName"]}


def _ml_layer(c: Client, data: dict) -> dict:
    """serving.ml.predictions e a DAG ml_hourly, com a linhagem gold (lake) → previsões (ADR-027 passo 8)."""
    c.put("/databaseSchemas", {"name": "ml", "database": f"{SERVING_SERVICE}.{SERVING_DB}",
                               "description": "previsões do ML, de hora a hora (só leitura: superset_reader)"})
    pipeline = c.put("/pipelines", {"name": ML_PIPELINE, "service": PIPELINE_SERVICE,
                                    "description": "inferência de hora a hora (:40): gold provisório do dia (o mesmo "
                                                   "gold.build), features do treino, modelos aprovados no lakeFS "
                                                   "(ml/models/*/APPROVED) → serving.ml.predictions (ml/live.py)"})
    _own_and_tag(c, "pipelines", pipeline["fullyQualifiedName"], data, [])
    table = c.put("/tables", {"name": ML_TABLE, "databaseSchema": f"{SERVING_SERVICE}.{SERVING_DB}.ml",
                              "description": "T1 risco de avaria nas próximas 6 h (score, limiar, alarme) e T2 temperatura "
                                             "da hora seguinte, por ativo e hora fechada; modelo e versão aprovados",
                              "columns": [{"name": n, "dataType": t} for n, t in ML_COLUMNS]})
    _own_and_tag(c, "tables", table["fullyQualifiedName"], data, ["Tier.Tier3", "PII.NonSensitive"])
    for src in ML_SOURCES:
        g = c.get(f"/tables/name/{_q(f'{GOLD}.{src}')}")
        c.put("/lineage", {"edge": {"fromEntity": {"id": g["id"], "type": "table"}, "toEntity": {"id": table["id"], "type": "table"},
                                    "lineageDetails": {"pipeline": {"id": pipeline["id"], "type": "pipeline"},
                                                       "description": "ml_hourly (ml/live.py): features e previsões"}}})
    return table
