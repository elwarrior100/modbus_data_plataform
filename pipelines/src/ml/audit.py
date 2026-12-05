"""Auditoria de leakage ao MODELO INTEIRO (ADR-027 §4; recomendada pela revisão de 04/05-12). Os testes de
tests/test_ml_features.py e tests/test_ml_models.py provam as peças; esta prova o conjunto: para um corte `t`, estraga-se
tudo o que vem depois de `t` — features por hora e por dia, etiquetas e a verdade dos cenários — e voltam a correr-se
o T1, o T4 e o T5 completos (walk-forward, validação cruzada, limiares, escalas, mediana/EWMA). Nenhuma decisão com
instante anterior a `t` pode mudar (um alarme do T1, um aviso do T4 ou do T5). (O T2 é uma regressão por ronda com a
purga de 1 h; fica coberto pelos testes das peças.)

Precisa do histórico verdadeiro (minutos por tarefa), por isso não está na CI: corre-se à mão.
Uso:  python -m ml.audit ml-history-v3 2026-04-15      (ou com um Dataset em pickle: --pickle ficheiro)
"""
import copy
import random
import sys
from datetime import datetime, timezone

import pyarrow as pa

from . import baselines as b
from . import models as m


def _spoil_table(table: pa.Table, time_col: str, cut: datetime, rng: random.Random) -> pa.Table:
    """Troca por lixo os números das linhas com `time_col` >= cut (as chaves ficam)."""
    times = table[time_col].to_pylist()
    future = [t is not None and t >= cut for t in times]
    cols = {}
    for name in table.schema.names:
        typ = table.schema.field(name).type
        values = table[name].to_pylist()
        if name not in (time_col, "asset_id", "hour_utc", "as_of", "production_date", "start_utc", "signal"):
            if pa.types.is_floating(typ):
                values = [rng.uniform(-1e3, 1e3) if f and v is not None else v for v, f in zip(values, future)]
            elif pa.types.is_boolean(typ):
                values = [(not v) if f and v is not None else v for v, f in zip(values, future)]
        cols[name] = pa.array(values, typ)
    return pa.table(cols, schema=table.schema)


def spoil(ds, cut: datetime, seed: int = 99):
    """Uma cópia do Dataset com tudo o que é posterior a `cut` estragado: as features por hora e por dia trocadas por
    lixo, e a verdade mudada (os cenários futuros deixam de existir; os que estavam a decorrer nunca acabam). As
    etiquetas recalculam-se dessa verdade (ml/labels.py), como mudariam no mundo real."""
    from . import labels
    from .dataset import T2_TARGETS
    from .features import SIGNALS
    rng = random.Random(seed)
    bad = copy.deepcopy(ds)
    iso = cut.isoformat()
    bad.truth = [t for t in bad.truth if t["start"] < iso]
    for t in bad.truth:
        for key in ("end", "ramp_end"):
            if t.get(key) and t[key] >= iso:
                t[key] = "2099-01-01T00:00:00+00:00"
    for asset in bad.hourly:
        bad.hourly[asset] = _spoil_table(bad.hourly[asset], "as_of", cut, rng)
        bad.daily[asset] = _spoil_table(bad.daily[asset], "as_of", cut, rng)
        bad.t1[asset] = labels.hourly(bad.hourly[asset], bad.truth, t2_signal=T2_TARGETS.get(asset))
        bad.t5[asset] = labels.sensors(bad.hourly[asset], bad.truth, SIGNALS[asset])
        bad.t4[asset] = labels.daily(bad.daily[asset], bad.truth)
    return bad


def decisions(ds) -> dict:
    """Todas as decisões dos 4 modelos, com o seu instante: {(tarefa, ativo/sensor, instante): valor}."""
    out = {}
    orig_t1, orig_ep = b.t1_evaluate, b.episode_evaluate
    ctx = {}

    def t1_spy(rows, alarm):
        for r in rows:
            out[("T1", r["asset_id"], r["as_of"])] = alarm.get(r["hour_utc"], False)
        return orig_t1(rows, alarm)

    def ep_spy(days, episodes, **kw):
        for t, fired, _ in days:
            out[(ctx.get("task"), ctx.get("n", 0), t)] = fired
        ctx["n"] = ctx.get("n", 0) + 1
        return orig_ep(days, episodes, **kw)

    # as comparações "com o mesmo orçamento" (_at_budget, _t4_at_budget) escolhem o limiar com TODO o teste, de
    # propósito: são diagnósticos para comparar modelos, não decisões. Desligam-se aqui (senão o espião via-as).
    at0, at4 = m._at_budget, m._t4_at_budget
    m._at_budget = m._t4_at_budget = lambda *a, **k: {}
    m.b.t1_evaluate, m.b.episode_evaluate = t1_spy, ep_spy
    try:
        m.t1_model(ds)
        for task, fn in (("T4", m.t4_model), ("T5", m.t5_model)):
            ctx.update(task=task, n=0)
            fn(ds)
    finally:
        m.b.t1_evaluate, m.b.episode_evaluate = orig_t1, orig_ep
        m._at_budget, m._t4_at_budget = at0, at4
    return out


def audit(ds, cut: datetime) -> dict:
    before = {k: v for k, v in decisions(ds).items() if k[2] < cut}
    after_spoil = decisions(spoil(ds, cut))
    changed = [k for k, v in before.items() if after_spoil.get(k) != v]
    return {"cut": cut.isoformat(), "decisions_before_cut": len(before), "changed": len(changed),
            "examples": [str(k) for k in changed[:5]]}


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    cut = datetime.fromisoformat(args[1]).replace(tzinfo=timezone.utc)
    if "--pickle" in sys.argv:
        import pickle
        ds = pickle.load(open(sys.argv[sys.argv.index("--pickle") + 1], "rb"))
    else:
        from silver.lake import Lake

        from .dataset import build
        ds = build(Lake.from_env(), args[0])
    res = audit(ds, cut)
    print(res)
    sys.exit(1 if res["changed"] else 0)
