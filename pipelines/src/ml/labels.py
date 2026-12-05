"""Etiquetas a partir da verdade dos cenários (ADR-027 §2). Ao contrário das features, as etiquetas OLHAM para o
futuro — é essa a pergunta ("avaria nas próximas 6 h?") —, por isso vivem à parte e nunca entram como feature.

- T1: para a hora fechada `hour_utc` (decisão em `as_of` = fim da hora), 1 se uma avaria por `drift` começar entre
  15 min e 6 h depois de `as_of` (a falha começa no fim da rampa: `ramp_end` da verdade). É a mesma regra da métrica:
  um evento conta como apanhado se houver um alarme entre 6 h e 15 min antes do início. `t1_event` diz qual (para a
  métrica por evento). `t1_eligible`: só as horas em que o ativo funcionou e não esteve em falha (numa hora parado
  não há precursores a ver, e uma hora já em falha não é "antes" de nada). `t1_ignore` (revisão de 04-12): horas com
  etiqueta 0 em que o sinal já é verdadeiro — dentro de uma rampa de drift mas a mais de 6 h da falha (rampas longas),
  ou com a falha a menos de 15 min. Não entram no treino nem contam como alarme falso (ADR-027 §2).
- T2: a média da hora seguinte do sinal (só se essa hora existir e for contígua).
- T4: por dia de produção, se havia `wear` e quanto rendimento já se tinha perdido no fim do dia; `t4_ignore` nos
  dias sem wear em que um `sensor_bias` mexia num sinal do KPI (o KPI mudou mesmo, por outra razão).
- T5: por hora e sinal, se havia `sensor_bias` (e de quanto, nas unidades do sinal, no fim da hora) ou `noise_burst`;
  `bias_visible`: o desvio vê-se na leitura (parado, os sinais que vão exatamente ao repouso — `moves_with_run` — não
  o mostram: o simulador não o aplica ao 0,0 de "parado").
"""
from datetime import datetime, timedelta

import duckdb
import pyarrow as pa

from silver.catalog import load_catalog

T1_HORIZON = timedelta(hours=6)
T1_MIN_LEAD = timedelta(minutes=15)
# o intervalo válido de cada sinal (do catálogo, o contrato da silver; o simulador usa os mesmos, docs/register-map.md)
MOVES_WITH_RUN = {(t.asset, t.tag) for t in load_catalog() if t.moves_with_run}
# os sinais medidos que entram no KPI de rendimento de cada ativo (gold/build.py ASSETS: a energia útil; a potência é
# calculada pelo simulador a partir dos verdadeiros, por isso não se descalibra)
KPI_SIGNALS = {"PUMP-01": ("flow_rate", "outlet_pressure", "inlet_pressure"), "MOTOR-01": ("torque", "speed_rpm"),
               "CHILLER-01": ("chw_flow", "inlet_temp", "outlet_temp")}
SPAN = {(t.asset, t.tag): t.eu_max - t.eu_min for t in load_catalog() if t.eu_min is not None and t.eu_max is not None}


def _ts(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


def _truth_table(truth: list[dict]) -> pa.Table:
    rows = [{"asset_id": t["asset"], "kind": t["kind"], "start_utc": _ts(t["start"]), "end_utc": _ts(t["end"]),
             "ramp_end_utc": _ts(t.get("ramp_end")), "signal": t["params"].get("signal"),
             "loss": float(t["params"].get("loss", 0.0)), "pct_per_day": float(t["params"].get("pct_per_day", 0.0)),
             "span": SPAN.get((t["asset"], t["params"].get("signal")), 0.0)} for t in truth]
    return pa.Table.from_pylist(rows, schema=pa.schema([
        ("asset_id", pa.string()), ("kind", pa.string()), ("start_utc", pa.timestamp("us", "UTC")),
        ("end_utc", pa.timestamp("us", "UTC")), ("ramp_end_utc", pa.timestamp("us", "UTC")), ("signal", pa.string()),
        ("loss", pa.float64()), ("pct_per_day", pa.float64()), ("span", pa.float64())]))


def hourly(features: pa.Table, truth: list[dict], *, t2_signal: str | None = None) -> pa.Table:
    """T1 (e T2, se `t2_signal`) para as linhas de `ml.features.hourly` de um ativo: devolve as chaves e as etiquetas."""
    con = duckdb.connect(config={"TimeZone": "UTC"})
    con.register("f", features)
    con.register("truth", _truth_table(truth))
    t2 = ""
    if t2_signal:
        c = '"' + t2_signal + '"'
        t2 = (f", CASE WHEN lead(f.hour_utc) OVER (ORDER BY f.hour_utc) = f.hour_utc + INTERVAL 1 HOUR "
              f"THEN lead(f.{c}) OVER (ORDER BY f.hour_utc) END AS t2_next")
    sql = f"""
        SELECT f.asset_id, f.hour_utc, f.as_of,
               (f.run_frac > 0 AND f.fault_s = 0) AS t1_eligible,
               e.event IS NOT NULL AS t1_label, e.event AS t1_event,
               e.event IS NULL AND EXISTS (
                   SELECT 1 FROM truth t WHERE t.asset_id = f.asset_id AND t.kind = 'drift'
                   AND ((t.start_utc < f.as_of AND f.as_of < t.ramp_end_utc)            -- dentro da rampa
                        OR (t.ramp_end_utc > f.as_of AND t.ramp_end_utc
                            < f.as_of + INTERVAL {int(T1_MIN_LEAD.total_seconds())} SECONDS))) AS t1_ignore {t2}
        FROM f LEFT JOIN (
            SELECT f2.hour_utc, min(t.ramp_end_utc) AS event
            FROM f f2 JOIN truth t ON t.asset_id = f2.asset_id AND t.kind = 'drift'
             AND t.ramp_end_utc >= f2.as_of + INTERVAL {int(T1_MIN_LEAD.total_seconds())} SECONDS
             AND t.ramp_end_utc <= f2.as_of + INTERVAL {int(T1_HORIZON.total_seconds())} SECONDS
            GROUP BY f2.hour_utc) e ON e.hour_utc = f.hour_utc
        ORDER BY f.hour_utc"""
    return con.sql(sql).to_arrow_table()


def sensors(features: pa.Table, truth: list[dict], signals: tuple[str, ...]) -> pa.Table:
    """T5 em formato longo: uma linha por hora e sinal, com `bias_active`, `bias_offset` (no fim da hora, nas unidades
    do sinal: pct_per_day % do intervalo × dias desde o início) e `noise_active`."""
    con = duckdb.connect(config={"TimeZone": "UTC"})
    con.register("f", features)
    con.register("truth", _truth_table(truth))
    asset = features["asset_id"][0].as_py() if features.num_rows else ""
    con.register("sig", pa.table({"signal": list(signals),
                                  "exact_idle": [(asset, s) in MOVES_WITH_RUN for s in signals]}))
    sql = """
        SELECT f.asset_id, f.hour_utc, f.as_of, s.signal,
               max(t.kind = 'sensor_bias') IS TRUE AS bias_active,
               max(t.kind = 'sensor_bias' AND (NOT s.exact_idle OR f.run_frac > 0)) IS TRUE AS bias_visible,
               coalesce(max(CASE WHEN t.kind = 'sensor_bias' THEN t.pct_per_day / 100.0 * t.span
                    * epoch(least(f.as_of, t.end_utc) - t.start_utc) / 86400.0 END), 0.0) AS bias_offset,
               max(t.kind = 'noise_burst') IS TRUE AS noise_active
        FROM f CROSS JOIN sig s
        LEFT JOIN truth t ON t.asset_id = f.asset_id AND t.signal = s.signal AND t.kind IN ('sensor_bias', 'noise_burst')
             AND t.start_utc < f.as_of AND (t.end_utc IS NULL OR t.end_utc > f.hour_utc)
        GROUP BY ALL ORDER BY f.hour_utc, s.signal"""
    return con.sql(sql).to_arrow_table()


def daily(features: pa.Table, truth: list[dict]) -> pa.Table:
    """T4: por dia de produção, `wear_active` (o dia toca num episódio de wear) e `wear_loss` (a fração do rendimento
    perdida no fim do dia: loss × progresso da rampa; depois da rampa fica a loss inteira até à reparação)."""
    con = duckdb.connect(config={"TimeZone": "UTC"})
    con.register("f", features)
    con.register("truth", _truth_table(truth))
    asset = features["asset_id"][0].as_py() if features.num_rows else ""
    con.register("kpi_sig", pa.table({"signal": list(KPI_SIGNALS.get(asset, ())) or [""]}))
    sql = """
        WITH w AS (
            SELECT f.asset_id, f.production_date, f.start_utc, f.as_of,
                   max(t.kind = 'wear') IS TRUE AS wear_active,
                   coalesce(max(CASE WHEN t.kind = 'wear' AND f.as_of < t.end_utc THEN t.loss * least(1.0,
                        epoch(f.as_of - t.start_utc) / nullif(epoch(t.ramp_end_utc - t.start_utc), 0)) END), 0.0) AS wear_loss
            FROM f LEFT JOIN truth t ON t.asset_id = f.asset_id AND t.kind = 'wear'
                 AND t.start_utc < f.as_of AND t.end_utc > f.start_utc      -- o dia real (23 ou 25 h na mudança da hora)
            GROUP BY ALL)
        SELECT w.asset_id, w.production_date, w.as_of, w.wear_active,
               NOT w.wear_active AND EXISTS (
                   SELECT 1 FROM truth b JOIN kpi_sig k ON k.signal = b.signal
                   WHERE b.asset_id = w.asset_id AND b.kind = 'sensor_bias'
                     AND b.start_utc < w.as_of AND b.end_utc > w.start_utc) AS t4_ignore,
               w.wear_loss
        FROM w ORDER BY w.production_date"""
    return con.sql(sql).to_arrow_table()
