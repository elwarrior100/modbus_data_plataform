"""Ler do lakeFS o que o ML usa: as tabelas do gold de todos os dias de um `ref` (uma tag, de preferência: assim o
treino lê sempre a mesma versão dos dados, ADR-027 §4) e a verdade dos cenários do histórico simulado."""
import io
import json

import pyarrow as pa
import pyarrow.parquet as pq

TABLES = ("fact_tag_hour", "fact_asset_hour", "kpi_asset_day")


def read_table(lake, ref: str, table: str, filters=None) -> pa.Table:
    """Todas as partições `gold/<table>/dt=…/data.parquet` do `ref`, juntas, por ordem de dia (com `filters` do pyarrow,
    para não trazer o que não se usa: o fact_tag_minute de 180 dias tem ~8 milhões de linhas)."""
    paths = [p for p in lake.list(ref, f"gold/{table}/") if p.endswith("/data.parquet")]
    if not paths:
        raise LookupError(f"{ref}: não há gold/{table}/")
    parts = [pq.read_table(io.BytesIO(lake.read(ref, p)), filters=filters) for p in paths]
    return pa.concat_tables(parts, promote_options="default")


def read_gold(lake, ref: str, tables=TABLES) -> dict[str, pa.Table]:
    out = {t: read_table(lake, ref, t) for t in tables}
    from .features import PRECURSORS
    tags = sorted({s for v in PRECURSORS.values() for s in v})
    out["fact_tag_minute"] = read_table(lake, ref, "fact_tag_minute", filters=[("tag_name", "in", tags)])
    return out


def read_truth(lake, ref: str) -> list[dict]:
    """A verdade dos cenários (`ml/truth/scenarios.json`, escrita por tools/ml_history.py). Só existe no `ml-history`:
    na produção não há verdade, e as etiquetas vêm do que acontecer (ADR-027 §4, validação ao vivo)."""
    return json.loads(lake.read(ref, "ml/truth/scenarios.json"))
