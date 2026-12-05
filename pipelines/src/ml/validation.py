"""A validação ao vivo (ADR-027 passo 10): as previsões de cada hora contra o que o simulador injetou de facto.

A verdade vem do diário do simulador (`GET /truth` no ot-edge: cada cenário com o início e, no drift, o fim da rampa —
a hora da falha — em hora real). O diário vive na memória do pod (35 dias; perde-se num reinício), por isso a
`ml_hourly` recolhe-o de hora a hora para `ml.truth` (Postgres); uma vez por dia vai para o lakeFS com as previsões.

As métricas são as do backtest (ml/baselines.py), por dia, na tabela `ml.validation`:
- T1: cada avaria por drift (só as injetadas ao acaso, `random`) é apanhada se houver um alarme numa hora fechada cuja
  decisão (`as_of`) fica entre 6 h e 15 min antes da falha; alarme falso = alarme numa hora sem falha nas 6 h seguintes
  e fora de uma rampa de drift; a taxa é por ativo e semana de horas com previsão.
- T2: o MAE do previsto contra o medido na hora seguinte, e o do naive (a temperatura atual) nas mesmas linhas.
Um mês destes (~10 avarias por ativo) é o teste limpo dos modelos: nada disto foi visto no treino nem na afinação.
"""
import json
import logging
import os
import urllib.request
from datetime import date, datetime, timedelta, timezone

log = logging.getLogger(__name__)
UTC = timezone.utc
SCHEMA = "ml"
CONTROL_URL = os.environ.get("SIMULATOR_CONTROL_URL", "http://ot-edge.ot.svc.cluster.local:8080")
HORIZON, MIN_LEAD = timedelta(hours=6), timedelta(minutes=15)


def fetch_truth(url: str = CONTROL_URL, timeout: float = 10.0) -> tuple[float, list[dict]]:
    """(arranque do simulador, cenários do diário que interessam ao ML)."""
    with urllib.request.urlopen(f"{url}/truth", timeout=timeout) as r:
        doc = json.loads(r.read())
    return doc["boot"], [t for t in doc["items"] if t["kind"] in ("drift", "wear", "sensor_bias", "noise_burst", "trip")]


def _ts(epoch):
    return None if epoch is None else datetime.fromtimestamp(epoch, UTC)


class Store:
    """`ml.truth` e `ml.validation` no Postgres do BI."""

    def __init__(self, dsn: str, *, schema: str = SCHEMA):
        import psycopg
        self.dsn, self.s, self._pg = dsn, schema, psycopg
        with self._db() as db:
            db.execute(f"""
                CREATE SCHEMA IF NOT EXISTS {self.s};
                CREATE TABLE IF NOT EXISTS {self.s}.truth (
                    asset_id TEXT NOT NULL, kind TEXT NOT NULL, start_utc TIMESTAMPTZ NOT NULL,
                    ramp_end_utc TIMESTAMPTZ, end_utc TIMESTAMPTZ, params JSONB NOT NULL, random BOOLEAN NOT NULL,
                    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (asset_id, kind, start_utc));
                CREATE TABLE IF NOT EXISTS {self.s}.validation (
                    day DATE NOT NULL, task TEXT NOT NULL, asset_id TEXT NOT NULL,
                    events INTEGER, caught INTEGER, lead_h DOUBLE PRECISION, false_alarms INTEGER,
                    negative_hours INTEGER, mae_model DOUBLE PRECISION, mae_naive DOUBLE PRECISION, rows INTEGER,
                    computed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (day, task, asset_id));""")

    def _db(self):
        return self._pg.connect(self.dsn, autocommit=True, connect_timeout=10)

    def record_truth(self, rows: list[dict], boot: float | None = None) -> int:
        """Guarda (ou atualiza: o fim de um cenário pode só se saber depois) cada cenário do diário. Com `boot`: os
        episódios guardados que estavam a decorrer quando o simulador arrancou de novo — e que já não estão no diário
        — acabaram nesse instante (um reinício corta os wear e sensor_bias a meio; a verdade tem de o dizer)."""
        if boot is not None:
            restart = _ts(boot)
            current = {(t["asset"], t["kind"], round(t["start"], 1)) for t in rows}
            with self._db() as db:
                cur = db.execute(f"""SELECT asset_id, kind, start_utc FROM {self.s}.truth WHERE start_utc < %s
                                     AND coalesce(end_utc, 'infinity') > %s""", (restart, restart))
                cut = [(a, k, s) for a, k, s in cur.fetchall() if (a, k, round(s.timestamp(), 1)) not in current]
                for a, k, s in cut:
                    db.execute(f"""UPDATE {self.s}.truth SET end_utc = %s, params = params || '{{"cut_by_restart": true}}',
                                   recorded_at = now() WHERE asset_id = %s AND kind = %s AND start_utc = %s""", (restart, a, k, s))
        with self._db() as db, db.cursor() as cur:
            cur.executemany(f"""
                INSERT INTO {self.s}.truth (asset_id, kind, start_utc, ramp_end_utc, end_utc, params, random)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (asset_id, kind, start_utc) DO UPDATE SET ramp_end_utc = EXCLUDED.ramp_end_utc,
                    end_utc = EXCLUDED.end_utc, params = EXCLUDED.params, recorded_at = now()""",
                [(t["asset"], t["kind"], _ts(t["start"]), _ts(t.get("ramp_end")), _ts(t.get("end")),
                  json.dumps(t.get("params") or {}), bool((t.get("params") or {}).get("random"))) for t in rows])
        return len(rows)

    def truth(self, since: datetime, until: datetime) -> list[dict]:
        with self._db() as db:
            cur = db.execute(f"""SELECT asset_id, kind, start_utc, ramp_end_utc, end_utc, params, random FROM {self.s}.truth
                                 WHERE start_utc < %s AND coalesce(end_utc, 'infinity') > %s""", (until, since))
            cols = ("asset_id", "kind", "start_utc", "ramp_end_utc", "end_utc", "params", "random")
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def predictions(self, since: datetime, until: datetime) -> list[dict]:
        with self._db() as db:
            cur = db.execute(f"""SELECT asset_id, hour_utc, as_of, task, alarm, current, predicted FROM {self.s}.predictions
                                 WHERE hour_utc >= %s AND hour_utc < %s ORDER BY hour_utc""", (since, until))
            cols = ("asset_id", "hour_utc", "as_of", "task", "alarm", "current", "predicted")
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def write_validation(self, day: date, rows: list[dict]) -> None:
        cols = ("day", "task", "asset_id", "events", "caught", "lead_h", "false_alarms", "negative_hours",
                "mae_model", "mae_naive", "rows")
        with self._db() as db, db.transaction():
            db.execute(f"DELETE FROM {self.s}.validation WHERE day = %s", (day,))
            with db.cursor() as cur:
                cur.executemany(f"INSERT INTO {self.s}.validation ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                                [tuple(r.get(c) for c in cols) for r in rows])


def evaluate_day(day: date, predictions: list[dict], truth: list[dict]) -> list[dict]:
    """As métricas de um dia (as falhas que acontecem nesse dia; os alarmes das horas desse dia). Funções puras."""
    t0 = datetime.combine(day, datetime.min.time(), UTC)
    t1 = t0 + timedelta(days=1)
    out = []
    drifts = [t for t in truth if t["kind"] == "drift" and t["ramp_end_utc"] is not None]
    for asset in sorted({p["asset_id"] for p in predictions if p["task"] == "T1"} | {t["asset_id"] for t in drifts}):
        alarms = [p for p in predictions if p["task"] == "T1" and p["asset_id"] == asset]
        mine = [t for t in drifts if t["asset_id"] == asset]
        events = [t for t in mine if t0 <= t["ramp_end_utc"] < t1 and t["random"]]
        caught, leads = 0, []
        for t in events:
            hits = [p["as_of"] for p in alarms if p["alarm"] and t["ramp_end_utc"] - HORIZON <= p["as_of"]
                    <= t["ramp_end_utc"] - MIN_LEAD]
            if hits:
                caught += 1
                leads.append((t["ramp_end_utc"] - min(hits)).total_seconds() / 3600)
        negatives = [p for p in alarms if t0 <= p["hour_utc"] < t1 and not any(
            p["as_of"] < t["ramp_end_utc"] <= p["as_of"] + HORIZON or t["start_utc"] < p["as_of"] < t["ramp_end_utc"]
            for t in mine)]
        out.append({"day": day, "task": "T1", "asset_id": asset, "events": len(events), "caught": caught,
                    "lead_h": sum(leads) / len(leads) if leads else None,
                    "false_alarms": sum(1 for p in negatives if p["alarm"]), "negative_hours": len(negatives)})
    t2 = {(p["asset_id"], p["hour_utc"]): p for p in predictions if p["task"] == "T2"}
    for asset in sorted({a for a, _ in t2}):
        pairs = [(p["predicted"], p["current"], nxt["current"]) for (a, h), p in t2.items()
                 if a == asset and t0 <= h < t1 and (nxt := t2.get((a, h + timedelta(hours=1)))) is not None
                 and None not in (p["predicted"], p["current"], nxt["current"])]
        out.append({"day": day, "task": "T2", "asset_id": asset, "rows": len(pairs),
                    "mae_model": sum(abs(p - y) for p, _, y in pairs) / len(pairs) if pairs else None,
                    "mae_naive": sum(abs(c - y) for _, c, y in pairs) / len(pairs) if pairs else None})
    return out


def validate_day(dsn: str, day: date) -> list[dict]:
    """Calcula e grava a validação de um dia (lê as previsões até 6 h depois do dia: as falhas do dia D podem ter sido
    previstas na véspera, e o T2 da última hora precisa da hora seguinte)."""
    store = Store(dsn)
    t0 = datetime.combine(day, datetime.min.time(), UTC)
    preds = store.predictions(t0 - timedelta(hours=7), t0 + timedelta(days=1, hours=2))
    rows = evaluate_day(day, preds, store.truth(t0 - timedelta(days=40), t0 + timedelta(days=1)))
    store.write_validation(day, rows)
    return rows


def collect(dsn: str | None = None, url: str = CONTROL_URL) -> int | None:
    """De hora a hora (na ml_hourly): o diário do simulador para `ml.truth`. Melhor esforço: sem simulador (Oracle sem
    ot-edge, uma falha de rede) não falha a inferência."""
    dsn = dsn or os.environ.get("SERVING_DATABASE_URL")
    if not dsn:
        return None
    try:
        boot, rows = fetch_truth(url)
    except OSError as error:
        log.warning("diário da verdade indisponível (%s): fica para a próxima hora", error)
        return None
    return Store(dsn).record_truth(rows, boot=boot)
