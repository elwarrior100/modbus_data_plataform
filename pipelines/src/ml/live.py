"""A inferência de hora a hora (ADR-027, passo 8, I1 e I4).

Para a hora fechada `hour` (a DAG `ml_hourly` corre ao minuto 40, depois da silver das :25):
1. o gold das horas de que as features precisam (o dia da hora e o anterior): do `main` se já existe (o gold diário),
   senão **provisório** — o mesmo `gold.build.build_day`, em memória, sem commit nem G3. As mesmas contas do treino:
   não há uma segunda versão das agregações (que daria *training/serving skew*). Tudo lido de UM commit do lake;
2. as features (ml/features.py, as do treino) e, para cada ativo, as previsões dos modelos APROVADOS (ml/registry.py):
   T1 — o risco de avaria nas próximas 6 h (score, limiar, alarme); T2 — a temperatura prevista para a hora seguinte;
3. grava em `serving.ml.predictions` (o Superset lê daí). Idempotente: repetir a hora substitui as linhas dela.
O lakeFS recebe as previsões uma vez por dia (`publish_day`, chamado na `gold_daily`): um commit por hora duplicaria
os commits do lake (ADR-020).

Só se prevê nas horas em que o ativo funcionou e não esteve em falha (como no treino: `t1_eligible`); nas outras não
há linha (parado não há precursores a ver).
"""
import io
import logging
import os
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from . import registry
from .features import ASSETS, PRECURSORS, hourly

log = logging.getLogger(__name__)
UTC = timezone.utc
TABLES = ("fact_tag_hour", "fact_asset_hour", "fact_tag_minute")
SCHEMA = "ml"


@dataclass
class HourResult:
    hour: str
    commit: str
    provisional_days: list[str] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    skipped: str | None = None


def _read(lake, commit: str, path: str) -> pa.Table:
    return pq.read_table(io.BytesIO(lake.read(commit, path)))


def gold_for(lake, commit: str, day: date, tmp: Path) -> tuple[dict[str, pa.Table], bool]:
    """As 3 tabelas do gold de `day`: do lake se existem nesse commit; senão calculadas agora (provisórias)."""
    from gold.build import build_day, gold_path, silver_window
    paths = {t: gold_path(t, day) for t in TABLES}
    existing = set(lake.list(commit, f"gold/fact_tag_hour/dt={day.isoformat()}/")) | \
        set(lake.list(commit, f"gold/fact_asset_hour/dt={day.isoformat()}/")) | \
        set(lake.list(commit, f"gold/fact_tag_minute/dt={day.isoformat()}/"))
    if all(p in existing for p in paths.values()):
        return {t: _read(lake, commit, p) for t, p in paths.items()}, False
    # provisório: como gold.run.run_day, sem branch, sem G3, sem commit
    present = set()
    for d in (day - timedelta(days=1), day, day + timedelta(days=1)):
        present.update(p for p in lake.list(commit, f"silver/dt={d.isoformat()}/") if p.endswith("/data.parquet"))
    silver_path = lambda h: f"silver/dt={h:%Y-%m-%d}/hour={h:%H}/data.parquet"  # noqa: E731
    window = [h for h in silver_window(day) if silver_path(h) in present]
    if not window:
        return {}, True

    def fetch(path: str) -> Path:
        local = tmp / "in" / path
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(lake.read(commit, path))
        return local

    yesterday = day - timedelta(days=1)
    previous = {t: fetch(gold_path(t, yesterday)) for t in ("fact_tag_hour", "fact_asset_hour")
                if gold_path(t, yesterday) in set(lake.list(commit, f"gold/{t}/dt={yesterday.isoformat()}/"))}
    result = build_day([fetch(silver_path(h)) for h in window], day, tmp / "out" / day.isoformat(),
                       previous_tag_hour=previous.get("fact_tag_hour"), previous_asset_hour=previous.get("fact_asset_hour"))
    return {t: pq.read_table(result.files[paths[t]]) for t in TABLES}, True


def _matrix(row: dict, cols: list[str]) -> np.ndarray:
    return np.array([[np.nan if row.get(c) is None else float(row[c]) for c in cols]], dtype=float)


def predict_hour(lake, hour: datetime, models: dict[str, tuple[dict, dict]], *, ref: str = "main") -> HourResult:
    """As previsões da hora fechada `hour` com os modelos `models` ({tarefa: (payload, card)})."""
    hour = hour.replace(minute=0, second=0, microsecond=0, tzinfo=hour.tzinfo or UTC)
    commit = lake.resolve(ref)
    out = HourResult(hour.isoformat(), commit)
    gold: dict[str, list[pa.Table]] = {t: [] for t in TABLES}
    with tempfile.TemporaryDirectory() as tmp:
        for day in (hour.date() - timedelta(days=1), hour.date()):
            tables, provisional = gold_for(lake, commit, day, Path(tmp))
            if provisional and tables:
                out.provisional_days.append(day.isoformat())
            for t, table in tables.items():
                gold[t].append(table)
    if not gold["fact_asset_hour"]:
        out.skipped = "sem silver nem gold para esta hora"
        return out
    th, ah = (pa.concat_tables(gold[t], promote_options="default") for t in ("fact_tag_hour", "fact_asset_hour"))
    minutes = pa.concat_tables(gold["fact_tag_minute"], promote_options="default")
    now = datetime.now(UTC)
    for asset in ASSETS:
        rows = {r["hour_utc"]: r for r in hourly(th, ah, asset, minutes if asset in PRECURSORS else None).to_pylist()}
        row = rows.get(hour)
        if row is None or not row["run_frac"] or row["fault_s"]:
            continue                                     # parado ou em falha: como no treino, sem previsão
        for task, (payload, card) in models.items():
            model, info = payload["models"].get(asset), payload["info"].get(asset)
            if model is None:
                continue
            x = _matrix(row, info["features"])
            base = {"asset_id": asset, "hour_utc": hour, "as_of": hour + timedelta(hours=1), "task": task,
                    "model_version": card["version"], "created_at": now, "lake_commit": commit,
                    "provisional": hour.date().isoformat() in out.provisional_days}
            if task == "T1":
                score = float(model.predict_proba(x)[0, 1])
                out.rows.append({**base, "score": score, "threshold": info["threshold"],
                                 "alarm": score > info["threshold"], "signal": None, "current": None, "predicted": None})
            elif task == "T2":
                signal = info["signal"]
                if row.get(signal) is None:
                    continue
                out.rows.append({**base, "score": None, "threshold": None, "alarm": None, "signal": signal,
                                 "current": row[signal], "predicted": row[signal] + float(model.predict(x)[0])})
    return out


class Predictions:
    """A tabela `ml.predictions` no Postgres do BI (a mesma base `serving`)."""

    def __init__(self, dsn: str, *, schema: str = SCHEMA):
        import psycopg
        self.dsn, self.s, self._pg = dsn, schema, psycopg
        with self._db() as db:
            db.execute(f"""
                CREATE SCHEMA IF NOT EXISTS {self.s};
                CREATE TABLE IF NOT EXISTS {self.s}.predictions (
                    asset_id TEXT NOT NULL, hour_utc TIMESTAMPTZ NOT NULL, task TEXT NOT NULL,
                    as_of TIMESTAMPTZ NOT NULL, score DOUBLE PRECISION, threshold DOUBLE PRECISION, alarm BOOLEAN,
                    signal TEXT, current DOUBLE PRECISION, predicted DOUBLE PRECISION,
                    model_version TEXT NOT NULL, provisional BOOLEAN NOT NULL, lake_commit TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (asset_id, hour_utc, task));
                CREATE INDEX IF NOT EXISTS predictions_hour ON {self.s}.predictions (hour_utc);""")

    def _db(self):
        return self._pg.connect(self.dsn, autocommit=True, connect_timeout=10)

    COLUMNS = ("asset_id", "hour_utc", "task", "as_of", "score", "threshold", "alarm", "signal", "current", "predicted",
               "model_version", "provisional", "lake_commit", "created_at")

    def write(self, hour: datetime, rows: list[dict]) -> None:
        """Substitui as previsões da hora (idempotente)."""
        with self._db() as db, db.transaction():
            db.execute(f"DELETE FROM {self.s}.predictions WHERE hour_utc = %s", (hour,))
            with db.cursor() as cur:
                cur.executemany(f"INSERT INTO {self.s}.predictions ({', '.join(self.COLUMNS)}) VALUES "
                                f"({', '.join(['%s'] * len(self.COLUMNS))})",
                                [tuple(r[c] for c in self.COLUMNS) for r in rows])

    def day(self, day: date) -> list[dict]:
        t0 = datetime.combine(day, datetime.min.time(), UTC)
        with self._db() as db:
            cur = db.execute(f"SELECT {', '.join(self.COLUMNS)} FROM {self.s}.predictions WHERE hour_utc >= %s "
                             f"AND hour_utc < %s ORDER BY hour_utc, asset_id, task", (t0, t0 + timedelta(days=1)))
            return [dict(zip(self.COLUMNS, r)) for r in cur.fetchall()]


def publish_day(lake, day: date, rows: list[dict], truth: list[dict] | None = None) -> str | None:
    """As previsões de um dia no lakeFS (I4): `ml/predictions/dt=D/data.parquet`, e a verdade do simulador que tocou
    esse dia (`ml/truth/live/dt=D.json`, passo 10), num commit. Idempotente. Devolve o caminho, ou None sem previsões."""
    if not rows:
        return None
    path = f"ml/predictions/dt={day.isoformat()}/data.parquet"
    table = pa.Table.from_pylist([{k: (v.isoformat() if k == "created_at" else v) for k, v in r.items()} for r in rows])
    buf = io.BytesIO()
    pq.write_table(table, buf)
    branch = f"ml-predictions-{day.isoformat()}"
    lake.ensure_branch(branch, "main")
    lake.upload(branch, path, buf.getvalue())
    if truth is not None:
        import json
        lake.upload(branch, f"ml/truth/live/dt={day.isoformat()}.json",
                    json.dumps(truth, ensure_ascii=False, indent=1, default=str).encode())
    lake.commit(branch, f"ml: previsões de {day.isoformat()}", {"ml_predictions": day.isoformat(), "rows": str(len(rows))})
    lake.merge(branch, "main", f"ml: previsões de {day.isoformat()}")
    lake.delete_branch(branch)
    return path


def run_hour(lake, hour: datetime, dsn: str | None = None) -> HourResult:
    """O que a DAG corre: os modelos aprovados, as previsões da hora, o Postgres."""
    models = {task: found for task in ("T1", "T2") if (found := registry.load(lake, task)) is not None}
    if not models:
        return HourResult(hour.isoformat(), "", skipped="nenhum modelo aprovado (python -m ml.registry approve …)")
    result = predict_hour(lake, hour, models)
    dsn = dsn or os.environ.get("SERVING_DATABASE_URL")
    if dsn and result.rows:
        Predictions(dsn).write(datetime.fromisoformat(result.hour), result.rows)
    return result


if __name__ == "__main__":
    from silver.lake import Lake
    hour = datetime.fromisoformat(sys.argv[1]).replace(tzinfo=UTC)
    r = run_hour(Lake.from_env(), hour)
    print(r.hour, "provisório:", r.provisional_days, "saltado:", r.skipped)
    for row in r.rows:
        print({k: row[k] for k in ("asset_id", "task", "score", "alarm", "current", "predicted", "model_version")})
