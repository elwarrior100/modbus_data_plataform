"""O treino FINAL dos modelos que passaram no holdout (ADR-027, passo 8, I2: T1 e T2), com TODO o histórico de
desenvolvimento, e a publicação no lakeFS da produção (ml/registry.py). As regras são as do backtest (ml/models.py):
- T1: o limiar escolhe-se com scores fora da amostra (validação cruzada por blocos de 5 dias, com purga de 6 h), para
  ≤ 1 alarme falso por ativo e por semana; as linhas na zona "não conta" saem do treino.
- T2: o modelo prevê a variação até à hora seguinte.
Mesma semente, mesmas features (`_t1_cols`; T2: todas). O cartão guarda o que é preciso para auditar e repetir.

Uso:  python -m ml.train ml-history-v3      (LAKEFS_* do ml-history para ler; PROD_LAKEFS_REPOSITORY=industrial-lake
      para publicar; MLFLOW_* para registar; --no-publish / --no-mlflow para ensaios)
Depois: python -m ml.registry approve T1 v1   (é um humano que aprova)
"""
import json
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import numpy as np

from . import baselines as b
from . import models as m
from .backtest import T1_ASSETS, _join, _ts
from .dataset import T2_TARGETS, Dataset, build
from .features import feature_names

# o resultado no holdout (ADR-027 §7, 05-12): vai no cartão, para quem aprova saber o que está a aprovar
HOLDOUT = {"T1": "ml-holdout-v1: mesmo orçamento — bomba 3,8 h vs 3,2 h (B1), motor 3,9 h vs 3,4 h; 71/71",
           "T2": "ml-holdout-v1: MAE 0,61 / 0,78 °C vs naive 1,51 / 1,86 °C"}


def train_t1(ds: Dataset) -> tuple[dict, dict]:
    models, info = {}, {}
    for asset in T1_ASSETS:
        rows = _join(ds.hourly[asset], ds.t1[asset], "hour_utc")
        cols = m._t1_cols(ds, asset)
        failures = sorted(_ts(t["ramp_end"]) for t in ds.truth if t["asset"] == asset and t["kind"] == "drift")
        start, end = rows[0]["hour_utc"], rows[-1]["hour_utc"] + m.H1
        train = m._t1_trainable(rows, end, failures)
        neg_scores = []
        for c0, c1 in m._cv_blocks(start, end):
            inner = m._t1_fit([r for r in train if r["as_of"] + m.T1_HORIZON <= c0 or r["hour_utc"] >= c1 + m.T1_HORIZON], cols)
            neg_scores += list(m._t1_score(inner, [r for r in train if c0 <= r["hour_utc"] < c1 and not r["t1_label"]], cols))
        thr = float(b.threshold_for_budget(neg_scores, int(len(neg_scores) / 168)))
        models[asset] = m._t1_fit(train, cols)
        info[asset] = {"threshold": thr, "features": cols, "rows": len(train),
                       "positives": int(sum(r["t1_label"] for r in train)), "events": len(failures)}
    return {"kind": "T1", "models": models, "info": info}, info


def train_t2(ds: Dataset) -> tuple[dict, dict]:
    models, info = {}, {}
    for asset, signal in T2_TARGETS.items():
        rows = [r for r in _join(ds.hourly[asset], ds.t1[asset], "hour_utc")
                if r["t2_next"] is not None and r[signal] is not None]
        cols = feature_names(ds.hourly[asset])
        models[asset] = m._hgb("reg", loss="absolute_error").fit(
            m._matrix(rows, cols), np.array([r["t2_next"] - r[signal] for r in rows]))
        info[asset] = {"signal": signal, "features": cols, "rows": len(rows)}
    return {"kind": "T2", "models": models, "info": info}, info


def main(argv: list[str]) -> None:
    from silver.lake import Lake

    from .tracking import code_commit
    ref = next((a for a in argv if not a.startswith("--")), "ml-history-v3")
    history = Lake.from_env()
    ds = build(history, ref)
    manifest = json.loads(history.read(ref, "ml/history.json"))
    base = {"data_repository": os.environ.get("LAKEFS_REPOSITORY"), "data_ref": ref,
            "data_commit": history.resolve(ref), "data_seed": manifest.get("seed"), "code_commit": code_commit(),
            "model_seed": m.SEED, "hgb": m.HGB, "adr": "ADR-027 passo 8"}
    import numpy
    import sklearn
    base.update(sklearn=sklearn.__version__, numpy=numpy.__version__)
    for task, fn in (("T1", train_t1), ("T2", train_t2)):
        payload, info = fn(ds)
        card = {**base, "holdout": HOLDOUT[task], "assets": info}
        if "--no-mlflow" not in argv:
            card["mlflow_run"] = _log(task, payload, card)
        if "--no-publish" not in argv:
            prod = Lake(os.environ["LAKEFS_ENDPOINT"], os.environ["LAKEFS_ACCESS_KEY_ID"],
                        os.environ["LAKEFS_SECRET_ACCESS_KEY"], os.environ.get("PROD_LAKEFS_REPOSITORY", "industrial-lake"))
            from . import registry
            card["version"] = registry.publish(prod, task, payload, card)
        print(json.dumps({k: v for k, v in card.items() if k != "hgb"}, ensure_ascii=False, indent=1, default=str))


def _log(task: str, payload: dict, card: dict) -> str:
    """O treino final no MLflow (experiência da tarefa, `kind=final`), com o mesmo ficheiro que vai para o lakeFS."""
    import joblib
    import mlflow

    from .backtest import EXPERIMENTS
    from .tracking import experiment
    mlflow.set_experiment(experiment_id=experiment(EXPERIMENTS[task]))
    tags = {k: str(card[k]) for k in ("data_ref", "data_commit", "code_commit")} | {"kind": "final", "adr": card["adr"]}
    with mlflow.start_run(run_name=f"final: {task}", tags=tags) as run:
        mlflow.log_params({"model_seed": card["model_seed"], "sklearn": card["sklearn"], "numpy": card["numpy"],
                           "hgb": json.dumps(card["hgb"])})
        for asset, i in card["assets"].items():
            if "threshold" in i:
                mlflow.log_metric(f"threshold__{asset.replace('-', '_')}", i["threshold"])
        with tempfile.TemporaryDirectory() as tmp:
            joblib.dump(payload, Path(tmp) / "model.joblib", compress=3)
            (Path(tmp) / "card.json").write_text(json.dumps(card, ensure_ascii=False, indent=1, default=str))
            mlflow.log_artifacts(tmp)
        return run.info.run_id


if __name__ == "__main__":
    main(sys.argv[1:])
