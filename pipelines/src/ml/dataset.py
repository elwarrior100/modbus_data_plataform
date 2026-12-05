"""O conjunto de dados do ML a partir de um `ref` do lakeFS: features (ml/features.py) + etiquetas (ml/labels.py), por
ativo e por tarefa, e um resumo para conferir (quantas linhas, quantos eventos têm horas positivas, ...).

Uso:  python -m ml.dataset ml-history-v3      (com LAKEFS_* e LAKEFS_REPOSITORY=ml-history)
"""
import json
import sys
from dataclasses import dataclass, field

import pyarrow as pa

from . import data, features, labels

T2_TARGETS = {"PUMP-01": "bearing_temp", "MOTOR-01": "winding_temp"}     # ADR-027, T2


@dataclass
class Dataset:
    ref: str
    hourly: dict[str, pa.Table] = field(default_factory=dict)       # ativo → features por hora
    t1: dict[str, pa.Table] = field(default_factory=dict)           # ativo → etiquetas T1 (+ T2)
    t5: dict[str, pa.Table] = field(default_factory=dict)           # ativo → etiquetas T5 (formato longo)
    daily: dict[str, pa.Table] = field(default_factory=dict)        # ativo → features por dia
    t4: dict[str, pa.Table] = field(default_factory=dict)           # ativo → etiquetas T4
    truth: list[dict] = field(default_factory=list)


def build(lake, ref: str) -> Dataset:
    gold = data.read_gold(lake, ref)
    truth = data.read_truth(lake, ref)
    ds = Dataset(ref, truth=truth)
    for asset in features.ASSETS:
        h = features.hourly(gold["fact_tag_hour"], gold["fact_asset_hour"], asset, gold.get("fact_tag_minute"))
        d = features.daily(gold["kpi_asset_day"], asset)
        ds.hourly[asset], ds.daily[asset] = h, d
        ds.t1[asset] = labels.hourly(h, truth, t2_signal=T2_TARGETS.get(asset))
        ds.t5[asset] = labels.sensors(h, truth, features.SIGNALS[asset])
        ds.t4[asset] = labels.daily(d, truth)
    return ds


def summary(ds: Dataset) -> dict:
    out = {"ref": ds.ref, "assets": {}}
    for asset in features.ASSETS:
        t1 = ds.t1[asset].to_pylist()
        drift = sorted({t["ramp_end"] for t in ds.truth if t["asset"] == asset and t["kind"] == "drift"})
        caught = {r["t1_event"].isoformat() for r in t1 if r["t1_label"] and r["t1_eligible"]}
        t5 = ds.t5[asset].to_pylist()
        t4 = ds.t4[asset].to_pylist()
        out["assets"][asset] = {
            "hours": len(t1), "features_hourly": len(features.feature_names(ds.hourly[asset])),
            "t1_eligible_hours": sum(r["t1_eligible"] for r in t1),
            "t1_positive_hours": sum(r["t1_label"] and r["t1_eligible"] for r in t1),
            "t1_ignored_hours": sum(r["t1_ignore"] and r["t1_eligible"] for r in t1),
            "t1_drift_events": len(drift),
            "t1_events_with_positive_hours": len(caught & set(drift)),
            "t2_rows": sum(r.get("t2_next") is not None for r in t1) if asset in T2_TARGETS else None,
            "t5_bias_hours": sum(r["bias_active"] for r in t5), "t5_bias_visible_hours": sum(r["bias_visible"] for r in t5), "t5_noise_hours": sum(r["noise_active"] for r in t5),
            "days": len(t4), "features_daily": len(features.feature_names(ds.daily[asset])),
            "t4_wear_days": sum(r["wear_active"] for r in t4), "t4_ignored_days": sum(r["t4_ignore"] for r in t4),
        }
    return out


if __name__ == "__main__":
    from silver.lake import Lake
    print(json.dumps(summary(build(Lake.from_env(), sys.argv[1] if len(sys.argv) > 1 else "ml-history-v3")),
                     indent=1, default=str))
