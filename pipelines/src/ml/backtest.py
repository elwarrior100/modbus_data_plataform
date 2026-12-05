"""Backtest walk-forward dos baselines (ADR-027 §4, passo 6), registado no MLflow.

Rondas: os primeiros `WARMUP_DAYS` dias só servem de treino; depois, janelas de teste de `FOLD_DAYS` dias, uma atrás
da outra. Em cada janela, o que se aprende (os limiares) usa SÓ os dias anteriores ao início da janela (treino em
janela crescente), e os avisos da janela juntam-se aos das outras: as métricas são calculadas sobre todo o período de
teste (do dia 30 ao fim), por evento. Nunca k-fold aleatório.

  T1  B1: "vibração (média da hora) acima de um limiar", limiar com ≤ 1 alarme falso por ativo e por semana no treino.
  T2  três baselines sem treino: naive (a hora anterior), naive sazonal (a mesma hora de ontem), média móvel de 24 h.
  T4  limiar fixo no KPI (rendimento; COP no chiller), com ≤ 1 aviso falso por ativo e por mês no treino.
  T5  as regras de validade do G2: aviso quando a média da hora sai do intervalo válido do catálogo.

Uso:  python -m ml.backtest ml-history-v3      (LAKEFS_* do ml-history e MLFLOW_* das lojas do MLflow; --no-mlflow
para só imprimir)
"""
import json
import math
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

from silver.catalog import load_catalog

from . import baselines as b
from .dataset import T2_TARGETS, Dataset, build
from .features import ASSETS, KPI

WARMUP_DAYS = 30
FOLD_DAYS = 15
T1_ASSETS = ("PUMP-01", "MOTOR-01")         # o chiller não tem avarias com precursores (sem drift no simulador)
T1_SCORE = "vibration_rms"
T4_KPI = {a: KPI[a][0] for a in ASSETS}      # efficiency (bomba, motor), cop (chiller)
T4_MIN_RUN = 0.5                             # um dia com menos de metade a funcionar não tem um KPI fiável
RANGES = {(t.asset, t.tag): (t.eu_min, t.eu_max) for t in load_catalog() if t.kind == "analog"}


def _join(features, labels, key: str) -> list[dict]:
    lab = {r[key]: r for r in labels.to_pylist()}
    return [{**r, **lab[r[key]]} for r in features.to_pylist() if r[key] in lab]


def folds(start, end) -> list[tuple]:
    """As janelas de teste (início, fim) entre start + WARMUP_DAYS e end."""
    out, w = [], start + timedelta(days=WARMUP_DAYS)
    while w < end:
        out.append((w, min(w + timedelta(days=FOLD_DAYS), end)))
        w += timedelta(days=FOLD_DAYS)
    return out


def t1_b1(ds: Dataset) -> dict:
    out = {"thresholds": {}, "assets": {}}
    total = b.EventResult()
    for asset in T1_ASSETS:
        rows = _join(ds.hourly[asset], ds.t1[asset], "hour_utc")
        start, end = rows[0]["hour_utc"], rows[-1]["hour_utc"] + timedelta(hours=1)
        alarm, test_rows, thr_list = {}, [], []
        from .models import _t1_trainable        # as mesmas regras do modelo (revisão de 05-12): purga e "o que se sabia"
        failures = sorted(_ts(t["ramp_end"]) for t in ds.truth if t["asset"] == asset and t["kind"] == "drift")
        for w0, w1 in folds(start, end):
            train = _t1_trainable(rows, w0, failures)
            neg = [r[T1_SCORE] for r in train if not r["t1_label"]]
            thr = b.threshold_for_budget(neg, int(len(neg) / 168))          # ≤ 1 por semana
            thr_list.append(round(thr, 3))
            for r in rows:
                if w0 <= r["hour_utc"] < w1:
                    test_rows.append(r)
                    alarm[r["hour_utc"]] = r[T1_SCORE] is not None and r[T1_SCORE] > thr
        res = b.t1_evaluate(test_rows, alarm)
        out["thresholds"][asset] = thr_list
        out["assets"][asset] = _summary(res, "h")
        total.add(res)
    out["total"] = _summary(total, "h")
    return out


def t2_naive(ds: Dataset) -> dict:
    out = {}
    for asset, signal in T2_TARGETS.items():
        rows = _join(ds.hourly[asset], ds.t1[asset], "hour_utc")
        value = {r["hour_utc"]: r[signal] for r in rows}
        start, end = rows[0]["hour_utc"], rows[-1]["hour_utc"] + timedelta(hours=1)
        test0 = folds(start, end)[0][0]
        test = [r for r in rows if r["hour_utc"] >= test0 and r["t2_next"] is not None]
        res = {
            "naive": b.mae([(r[signal], r["t2_next"]) for r in test]),
            "naive_sazonal": b.mae([(value.get(r["hour_utc"] - timedelta(hours=23)), r["t2_next"]) for r in test]),
            "media_24h": b.mae([(r[f"{signal}__m24"], r["t2_next"]) for r in test]),
        }
        best = min(res, key=res.get)
        out[asset] = {"signal": signal, "rows": len(test), **{k: round(v, 4) for k, v in res.items()},
                      "best": best, "best_mae": round(res[best], 4)}
    return out


def t4_threshold(ds: Dataset) -> dict:
    out = {"thresholds": {}, "assets": {}}
    total = b.EventResult()
    for asset in ASSETS:
        kpi = T4_KPI[asset]
        rows = [r for r in _join(ds.daily[asset], ds.t4[asset], "production_date")
                if r[kpi] is not None and r["run_frac"] >= T4_MIN_RUN]
        start, end = rows[0]["as_of"] - timedelta(days=1), rows[-1]["as_of"]
        days, thr_list = [], []
        from .labels import KPI_SIGNALS
        from .models import _episodes, _known_bad     # um desgaste só se conhece quando acaba (como no modelo)
        known = _episodes(ds, asset, ("wear",)) + _episodes(ds, asset, ("sensor_bias",), KPI_SIGNALS[asset])
        for w0, w1 in folds(start, end):
            neg = [-r[kpi] for r in rows if r["as_of"] <= w0 and not _known_bad(r["start_utc"], r["as_of"], known, w0)]
            thr = b.threshold_for_budget(neg, int(len(neg) / 30))          # ≤ 1 por mês
            thr_list.append(round(-thr, 4) if thr != -math.inf else None)
            days += [(r["as_of"], -r[kpi] > thr, not r["wear_active"] and not r["t4_ignore"])
                     for r in rows if w0 < r["as_of"] <= w1]
        test0 = folds(start, end)[0][0]
        episodes = [(_ts(t["start"]), _ts(t["end"])) for t in ds.truth
                    if t["asset"] == asset and t["kind"] == "wear" and _ts(t["start"]) >= test0]
        res = b.episode_evaluate(days, episodes)
        out["thresholds"][asset] = {"kpi": kpi, "alarm_below": thr_list}
        out["assets"][asset] = _summary(res, "d")
        total.add(res)
    out["total"] = _summary(total, "d")
    return out


def t5_g2(ds: Dataset) -> dict:
    out = {"sensors": {}}
    total = b.EventResult()
    for asset in ASSETS:
        hourly = {r["hour_utc"]: r for r in ds.hourly[asset].to_pylist()}
        start = min(hourly)
        test0 = start + timedelta(days=WARMUP_DAYS)
        by_signal: dict[str, list] = {}
        for r in ds.t5[asset].to_pylist():
            if r["hour_utc"] < test0:
                continue
            lo, hi = RANGES[(asset, r["signal"])]
            v = hourly[r["hour_utc"]][r["signal"]]
            fired = v is not None and not lo <= v <= hi
            by_signal.setdefault(r["signal"], []).append((r["as_of"], fired, not r["bias_active"] and not r["noise_active"]))
        for signal, hours in by_signal.items():
            episodes = [(_ts(t["start"]), _ts(t["end"])) for t in ds.truth if t["asset"] == asset
                        and t["kind"] == "sensor_bias" and t["params"].get("signal") == signal and _ts(t["start"]) >= test0]
            res = b.episode_evaluate(hours, episodes)
            if episodes or res.false_alarms:
                out["sensors"][f"{asset}.{signal}"] = _summary(res, "d")
            total.add(res)
    out["total"] = _summary(total, "d")
    return out


def _ts(text):
    from datetime import datetime
    return datetime.fromisoformat(text)


def _summary(r: b.EventResult, unit: str) -> dict:
    lead = "antecedencia_media_h" if unit == "h" else "atraso_medio_dias"
    rate = "alarmes_falsos_por_semana" if unit == "h" else "avisos_falsos_por_mes"
    f = lambda x: None if x is None or (isinstance(x, float) and math.isnan(x)) else round(x, 3)  # noqa: E731
    return {"eventos": r.events, "apanhados": r.caught, "recall": f(r.recall), lead: f(r.mean_lead),
            "falsos": r.false_alarms, rate: f(r.false_rate), "por_evento": r.per_event}


def run(lake, ref: str, *, log_mlflow: bool = True) -> dict:
    ds = build(lake, ref)
    results = {"T1/B1 limiar de vibração": t1_b1(ds), "T2/baselines naive": t2_naive(ds),
               "T4/limiar fixo no KPI": t4_threshold(ds), "T5/regras do G2": t5_g2(ds)}
    if log_mlflow:
        _log(lake, ref, results)
    return results


EXPERIMENTS = {"T1": "modbus-T1-avaria-6h", "T2": "modbus-T2-temperatura-1h", "T4": "modbus-T4-desgaste",
               "T5": "modbus-T5-sensores"}


def _log(lake, ref: str, results: dict) -> None:
    import mlflow

    from .tracking import code_commit, experiment
    manifest = json.loads(lake.read(ref, "ml/history.json"))
    tags = {"data_ref": ref, "data_commit": lake.resolve(ref), "code_commit": code_commit(),
            "seed": str(manifest.get("seed")), "kind": "baseline", "adr": "ADR-027 passo 6"}
    for name, res in results.items():
        task, baseline = name.split("/", 1)
        mlflow.set_experiment(experiment_id=experiment(EXPERIMENTS[task]))
        with mlflow.start_run(run_name=f"baseline: {baseline}", tags=tags):
            mlflow.log_params({"warmup_days": WARMUP_DAYS, "fold_days": FOLD_DAYS, "baseline": baseline})
            for key, value in _flat(res):
                mlflow.log_metric(key, value)
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "resultado.json"
                path.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str))
                mlflow.log_artifact(str(path))


def _flat(res: dict, prefix: str = ""):
    """As métricas numéricas (sem as listas por evento), com nomes aceites pelo MLflow."""
    for k, v in res.items():
        if k in ("por_evento", "thresholds"):
            continue
        name = f"{prefix}{k}".replace(".", "_").replace("/", "_")
        if isinstance(v, dict):
            yield from _flat(v, name + "__")
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and not (isinstance(v, float) and math.isnan(v)):
            yield name, float(v)


if __name__ == "__main__":
    from silver.lake import Lake
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    out = run(Lake.from_env(), args[0] if args else "ml-history-v3", log_mlflow="--no-mlflow" not in sys.argv)

    def strip(x):
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if k != "por_evento"}
        return x
    print(json.dumps(strip(out), ensure_ascii=False, indent=1, default=str))
