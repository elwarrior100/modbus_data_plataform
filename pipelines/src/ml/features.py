"""Features point-in-time (ADR-027 §4, passo 4), calculadas a partir do gold.

A regra que tudo isto respeita: **a linha de um instante só usa dados que já existiam nesse instante.**
- Por hora (T1, T2, T3, T5): uma linha por ativo e hora fechada `hour_utc`; os valores da hora só se conhecem quando
  ela fecha, por isso `as_of = hour_utc + 1 h` é o instante da decisão. Tudo vem de horas `<= hour_utc`.
- Por dia de produção (T4): uma linha por ativo e dia de produção de Lisboa (das 06:00 locais às 06:00 locais, como o
  `kpi_asset_day`: 05:00 UTC no verão, e 23 ou 25 h na mudança da hora); `as_of = end_utc`.
- As janelas são **por tempo, só para trás** (`RANGE BETWEEN INTERVAL … PRECEDING AND CURRENT ROW`), nunca por número
  de linhas: se faltar uma hora (um G2 recusado), "as últimas 6 h" continuam a ser 6 h e não puxam dados mais antigos;
  e nenhuma janela olha para a frente (`FOLLOWING`, `lead`) — isso é só das etiquetas (ml/labels.py).
- As features não recebem a verdade dos cenários (nem podem: a função não a tem).
O teste tests/test_ml_features.py verifica-o: troca por lixo, ou apaga, tudo o que vem depois de um instante t e
confirma que nenhuma feature até t muda.
"""
import duckdb
import pyarrow as pa

from silver.catalog import load_catalog

# os sinais analógicos de cada ativo (do catálogo: o mesmo contrato da silver e do gold)
SIGNALS: dict[str, tuple[str, ...]] = {}
for _t in load_catalog():
    if _t.kind == "analog":
        SIGNALS.setdefault(_t.asset, ())
        SIGNALS[_t.asset] += (_t.tag,)
ASSETS = tuple(sorted(SIGNALS))
# os precursores de uma avaria por drift (T1): o que a deriva mexe. Para estes, há também features dos MINUTOS da hora
# (fact_tag_minute): a rampa acelera no fim, e a média da hora esconde-o (ADR-027 passo 7, 05-12)
PRECURSORS = {"PUMP-01": ("vibration_rms", "bearing_temp"), "MOTOR-01": ("vibration_rms", "winding_temp")}
# a temperatura exterior (desde 05-12): um sensor do chiller, mas contexto de toda a fábrica
AMBIENT = ("CHILLER-01", "ambient_temp")
# o indicador de rendimento de cada ativo no kpi_asset_day (o que o T4 vigia)
KPI = {"PUMP-01": ("efficiency", "kwh_per_m3"), "MOTOR-01": ("efficiency",), "CHILLER-01": ("cop",)}


def _con() -> duckdb.DuckDBPyConnection:
    # TimeZone UTC: senão o DuckDB usa o fuso da máquina (no Mac, Lisboa) e `hour()` mudava com o sítio onde corre —
    # o retreino no Airflow (UTC) deixava de reproduzir as features do Mac (apanhado pelo teste de leakage, 04-12)
    return duckdb.connect(config={"threads": 2, "memory_limit": "768MB", "TimeZone": "UTC"})


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _window(hours: int) -> str:
    return f"(ORDER BY hour_utc RANGE BETWEEN INTERVAL {hours - 1} HOURS PRECEDING AND CURRENT ROW)"


def hourly(fact_tag_hour: pa.Table, fact_asset_hour: pa.Table, asset: str,
           fact_tag_minute: pa.Table | None = None) -> pa.Table:
    """As features por hora de um ativo. Por sinal `s` (a média da hora, do gold):
    `s` (média), `s__range` (máx − mín na hora: o ruído), `s__d1` (variação desde a hora anterior, só se for contígua),
    `s__m6`/`s__m24` (médias móveis), `s__sd24` (desvio-padrão de 24 h), `s__z24` (quão longe da média de 24 h),
    `s__slope6` (declive em unidades por hora nas últimas 6 h). Do ativo: fração a funcionar, avarias e alarmes
    recentes e horas desde a última avaria. Da fábrica: `plant_ambient` (a temperatura exterior da hora, medida no
    chiller: é o contexto de que partem as temperaturas de todos os ativos e o COP) e a sua média de 24 h. Com
    `fact_tag_minute`, para os precursores (PRECURSORS): `s__last15` (média dos últimos 15 min da hora), `s__max15` (o
    minuto mais alto nesses 15) e `s__slope30` (declive, por hora, nos últimos 30 min) — só minutos DA PRÓPRIA hora,
    que já fechou em `as_of`."""
    if asset not in SIGNALS:                    # o nome entra no SQL: só os ativos do catálogo
        raise KeyError(asset)
    con = _con()
    con.register("th", fact_tag_hour)
    con.register("ah", fact_asset_hour)
    signals = SIGNALS[asset]
    pivot = ",\n".join(
        f"max(CASE WHEN t.tag_name = '{s}' THEN t.mean_value END) AS {_q(s)}, "
        f"max(CASE WHEN t.tag_name = '{s}' THEN t.max_value - t.min_value END) AS {_q(s + '__range')}"
        for s in signals)
    per_signal = []
    for s in signals:
        c = _q(s)
        per_signal += [
            f"CASE WHEN lag(hour_utc) OVER (ORDER BY hour_utc) = hour_utc - INTERVAL 1 HOUR "
            f"THEN {c} - lag({c}) OVER (ORDER BY hour_utc) END AS {_q(s + '__d1')}",
            f"avg({c}) OVER {_window(6)} AS {_q(s + '__m6')}",
            f"avg({c}) OVER {_window(24)} AS {_q(s + '__m24')}",
            f"stddev_samp({c}) OVER {_window(24)} AS {_q(s + '__sd24')}",
            f"({c} - avg({c}) OVER {_window(24)}) / nullif(stddev_samp({c}) OVER {_window(24)}, 0) AS {_q(s + '__z24')}",
            # declive só com 3 horas ou mais (com uma, o regr_slope dá NaN; com duas, é só a diferença)
            f"CASE WHEN count({c}) OVER {_window(6)} >= 3 "
            f"THEN regr_slope({c}, epoch(hour_utc) / 3600.0) OVER {_window(6)} END AS {_q(s + '__slope6')}",
        ]
    minute_cte = minute_cols = minute_join = ""
    if fact_tag_minute is not None and asset in PRECURSORS:
        con.register("tm", fact_tag_minute)
        tags = ", ".join(f"'{s}'" for s in PRECURSORS[asset])
        agg = ",\n".join(
            f"avg(mean_value) FILTER (WHERE tag_name = '{s}' AND minute(minute_utc) >= 45) AS {_q(s + '__last15')}, "
            f"max(mean_value) FILTER (WHERE tag_name = '{s}' AND minute(minute_utc) >= 45) AS {_q(s + '__max15')}, "
            f"regr_slope(mean_value, epoch(minute_utc) / 3600.0) FILTER (WHERE tag_name = '{s}' AND minute(minute_utc) >= 30) "
            f"AS {_q(s + '__slope30')}" for s in PRECURSORS[asset])
        minute_cte = f""", mm AS (
            SELECT date_trunc('hour', minute_utc) AS hour_utc, {agg}
            FROM tm WHERE asset_id = '{asset}' AND tag_name IN ({tags}) AND mean_value IS NOT NULL GROUP BY 1)"""
        minute_cols = "".join(f", mm.{_q(s + x)}" for s in PRECURSORS[asset] for x in ("__last15", "__max15", "__slope30"))
        minute_join = "LEFT JOIN mm USING (hour_utc)"
    sql = f"""
        WITH base AS (
            SELECT a.hour_utc, a.run_s / 3600.0 AS run_frac, a.fault_s, a.no_data_s,
                   coalesce(a.failures, 0) AS failures, coalesce(a.alarms, 0) AS alarms,
                   {pivot}
            FROM ah a LEFT JOIN th t ON t.asset_id = a.asset_id AND t.hour_utc = a.hour_utc
            WHERE a.asset_id = '{asset}'
            GROUP BY a.hour_utc, a.run_s, a.fault_s, a.no_data_s, a.failures, a.alarms)
        {minute_cte}
        , amb AS (
            SELECT hour_utc, mean_value AS plant_ambient FROM th
            WHERE asset_id = '{AMBIENT[0]}' AND tag_name = '{AMBIENT[1]}')
        SELECT '{asset}' AS asset_id, base.hour_utc, base.hour_utc + INTERVAL 1 HOUR AS as_of,
               hour(hour_utc) AS hour_of_day, isodow(hour_utc) AS weekday,
               hour(timezone('Europe/Lisbon', hour_utc)) AS hour_local,       -- o plano (turnos, paragens) é em Lisboa
               run_frac, fault_s, no_data_s,
               sum(failures) OVER {_window(24)} AS failures_24h,
               sum(alarms) OVER {_window(6)} AS alarms_6h,
               date_diff('hour', max(CASE WHEN failures > 0 THEN hour_utc END)
                         OVER (ORDER BY hour_utc ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW), hour_utc)
                   AS hours_since_failure,
               {", ".join(_q(s) for s in signals)}, {", ".join(_q(s + '__range') for s in signals)},
               {",\n               ".join(per_signal)},
               amb.plant_ambient, avg(amb.plant_ambient) OVER {_window(24)} AS plant_ambient__m24 {minute_cols}
        FROM base LEFT JOIN amb USING (hour_utc) {minute_join} ORDER BY hour_utc"""
    return con.sql(sql).to_arrow_table()


def daily(kpi_asset_day: pa.Table, asset: str) -> pa.Table:
    """As features por dia de produção de um ativo (T4): os indicadores de rendimento do dia e as suas médias e
    declives de 7 e 14 dias para trás (o método do T4, Theil–Sen e CUSUM, usa a série; ADR-027 §2)."""
    if asset not in KPI:
        raise KeyError(asset)
    con = _con()
    con.register("kd", kpi_asset_day)
    cols = []
    for k in KPI[asset]:
        c = _q(k)
        for days in (7, 14):
            w = f"(ORDER BY production_date RANGE BETWEEN INTERVAL {days - 1} DAYS PRECEDING AND CURRENT ROW)"
            cols += [f"avg({c}) OVER {w} AS {_q(f'{k}__m{days}')}",
                     f"CASE WHEN count({c}) OVER {w} >= 3 THEN regr_slope({c}, epoch(production_date) / 86400.0) "
                     f"OVER {w} END AS {_q(f'{k}__slope{days}')}"]
    sql = f"""
        SELECT asset_id, production_date, start_utc, end_utc AS as_of, run_s / 86400.0 AS run_frac, coverage, availability,
               {", ".join(_q(k) for k in KPI[asset])}, {", ".join(cols)}
        FROM kd WHERE asset_id = '{asset}' ORDER BY production_date"""
    return con.sql(sql).to_arrow_table()


def feature_names(table: pa.Table) -> list[str]:
    """As colunas que entram num modelo: tudo menos as chaves e o instante."""
    return [n for n in table.schema.names if n not in ("asset_id", "hour_utc", "as_of", "production_date", "start_utc")]
