"""Os modelos do ADR-027 (passo 7), medidos com as MESMAS réguas e as MESMAS rondas walk-forward dos baselines
(ml/backtest.py): os primeiros 30 dias só treinam; depois, janelas de 15 dias, cada uma com um modelo treinado só com
o passado dela. Nunca k-fold aleatório.

Três regras valem para todos:
- **Purga das etiquetas.** Uma etiqueta que olha para o futuro só se conhece depois: a do T1 ("avaria nas próximas 6 h")
  da hora que fecha em `as_of` só se sabe em `as_of + 6 h`; a do T2 (a hora seguinte) em `as_of + 1 h`. Uma linha só
  entra no treino da ronda que começa em `w0` se a sua etiqueta já se conhecia em `w0`.
- **O limiar escolhe-se com scores fora da amostra.** Um modelo dá scores mais "confiantes" aos dados com que treinou;
  um limiar escolhido aí gastava o orçamento de avisos falsos depressa demais no teste. Por isso, dentro do treino de
  cada ronda (só dados antes de `w0`), cada bloco de 5 dias recebe scores de um modelo que não o viu (com purga), e é
  nesses que se escolhe o limiar, pela mesma regra dos baselines (`threshold_for_budget`).
- **Semente fixa** (`SEED`) e nada aleatório fora dela: o retreino a partir da tag tem de dar as mesmas métricas
  (DoD 4, `python -m ml.models --reproduce <run_id>`).

  T1  HistGradientBoosting (classificação) com as features por hora do ativo → "avaria por drift nas próximas 6 h?".
  T2  HistGradientBoosting (regressão, erro absoluto) → a VARIAÇÃO da temperatura até à hora seguinte (prever a
      diferença e somá-la ao valor atual é mais fácil do que prever o valor: o naive já é o ponto de partida).
  T4  "comportamento normal" do próprio ativo: a potência esperada, hora a hora, para o trabalho útil dessa hora (a partir
      dos sinais que o desgaste NÃO mexe: caudal e pressões; binário e velocidade; caudal e temperaturas da água). O
      desvio do dia é 1 − gasta/esperada; avisa-se quando o dia E a mediana dos últimos 3 dias estão abaixo do normal.
      O aviso diz quanto já piorou e a que ritmo (Theil–Sen da última semana). O ADR pedia um CUSUM: experimentado, ficava
      preso no fundo depois de cada desgaste (a reparação não se vê nos dados) e os dias seguintes eram avisos falsos.
  T5  para cada sensor que se pode descalibrar, o valor esperado a partir dos OUTROS sinais do mesmo ativo
      (HistGradientBoosting, sem os que o desgaste e a deriva mexem); vigia-se a média móvel exponencial de 24 h do
      resíduo (medido − esperado), em fração do intervalo do sensor.

A temperatura exterior (`plant_ambient`, o sensor `CHILLER-01.ambient_temp`, desde 05-12) entra como contexto no T4 e no
T5: sem ela, as temperaturas que seguem o tempo que faz e o COP que desce com o calor pareciam desvios.

Uso:  python -m ml.models ml-history-v3            (LAKEFS_* e MLFLOW_*; --no-mlflow para só imprimir)
      python -m ml.models --reproduce <run_id>     (retreina a partir da tag do run e compara as métricas)
"""
import json
import math
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import numpy as np

from . import baselines as b
from .backtest import FOLD_DAYS, RANGES, T1_ASSETS, T1_SCORE, T4_KPI, T4_MIN_RUN, _join, _summary, _ts, folds
from .dataset import T2_TARGETS, Dataset, build
from .features import ASSETS, feature_names
from .labels import KPI_SIGNALS, T1_HORIZON

SEED = 27
H1 = timedelta(hours=1)
OOF_MIN_DAYS = 15              # o 1.º bloco do walk-forward interno só treina
HGB = dict(max_iter=200, learning_rate=0.05, max_leaf_nodes=15, min_samples_leaf=20, l2_regularization=1.0,
           early_stopping=False, random_state=SEED)
# T4: os sinais do lado útil (o desgaste não lhes toca: o mesmo trabalho útil custa mais energia) — labels.KPI_SIGNALS
T4_MIN_TRAIN_DAYS = 10
T4_MIN_HOURS = 6              # um dia com menos horas inteiras a funcionar não tem desvio fiável
T4_REFIT_DAYS = 7
T4_WINDOW = 3                 # dias com dados na mediana do score
T4_SLOPE_DAYS = 7
T4_MIN_SCALE_DAYS = 5
T4_MIN_Z = 3.0                # o score mínimo para avisar, em desvios-padrão
T4_SCALE_FLOOR = 0.002         # 0,2 %: a escala nunca é menor (com poucos dias o MAD pode dar ~0)
# T5: os sensores que se podem descalibrar (os medidos; tools/ml_history.py BIAS_SIGNALS)
T5_SIGNALS = {"PUMP-01": ("outlet_pressure", "flow_rate", "bearing_temp", "inlet_pressure"),
              "MOTOR-01": ("speed_rpm", "torque", "winding_temp"),
              "CHILLER-01": ("inlet_temp", "outlet_temp", "chw_flow")}
T5_EWMA_H = 24
T5_MIN_FRAC = 0.01             # 1 % do intervalo do sensor
T5_MIN_RUN = 0.99              # só horas inteiras a funcionar: a mistura parado/a funcionar não tem valor "esperado"


def _hgb(kind: str, **extra):
    from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
    if kind == "clf":
        return HistGradientBoostingClassifier(**HGB, **extra)
    return HistGradientBoostingRegressor(**HGB, **extra)


def _matrix(rows: list[dict], cols: list[str]) -> np.ndarray:
    return np.array([[np.nan if r[c] is None else float(r[c]) for c in cols] for r in rows], dtype=float)


def _episodes(ds: Dataset, asset: str, kinds: tuple[str, ...], signals: tuple[str, ...] | None = None) -> list[tuple]:
    """(início, fim) dos episódios verdadeiros de um ativo (só os de `signals`, se dado)."""
    return [(_ts(t["start"]), _ts(t["end"])) for t in ds.truth if t["asset"] == asset and t["kind"] in kinds
            and t["end"] and (signals is None or t["params"].get("signal") in signals)]


def _known_bad(t0, t1, episodes: list[tuple], now) -> bool:
    """O intervalo [t0, t1) toca num episódio que JÁ ACABOU em `now`? É só assim que se sabe dele: um desgaste
    conhece-se na reparação, uma descalibração na recalibração. Um episódio ainda a decorrer em `now` é invisível —
    os seus dias contam como normais (é o que aconteceria na fábrica), e o backtest tem de pagar esse preço."""
    return any(s < t1 and e > t0 and e <= now for s, e in episodes)


def _cv_blocks(start, end, days: int = 5) -> list[tuple]:
    """Os blocos (início, fim) de `days` dias entre start e end, para a validação cruzada dentro do treino."""
    out, w = [], start
    while w < end:
        out.append((w, min(w + timedelta(days=days), end)))
        w += timedelta(days=days)
    return out


def _blocks(start, end) -> list[tuple]:
    """Os blocos (início, fim) do walk-forward interno entre `start` + OOF_MIN_DAYS e `end`."""
    out, w = [], start + timedelta(days=OOF_MIN_DAYS)
    while w < end:
        out.append((w, min(w + timedelta(days=FOLD_DAYS), end)))
        w += timedelta(days=FOLD_DAYS)
    return out


# ---------------------------------------------------------------- T1
# fora do T1: o calendário e a história das avarias. No histórico simulado as avarias por drift são agendadas a cada 2–6
# dias a horas ao acaso: "horas desde a última avaria" e a hora do dia ensinavam o GERADOR, não a máquina (a importância
# por permutação pôs `hours_since_failure` em 1.º lugar no motor). Ficam os sinais físicos e o contexto de carga.
T1_DROP = ("hour_of_day", "weekday", "hour_local", "hours_since_failure", "failures_24h", "fault_s", "no_data_s")


def _t1_cols(ds: Dataset, asset: str) -> list[str]:
    return [c for c in feature_names(ds.hourly[asset]) if c not in T1_DROP]


def _t1_fit(train: list[dict], cols: list[str]):
    y = np.array([bool(r["t1_label"]) for r in train])
    if y.sum() < 3 or (~y).sum() < 3:
        return None                                         # sem exemplos dos dois lados não há modelo
    return _hgb("clf").fit(_matrix(train, cols), y)


def _t1_score(model, rows: list[dict], cols: list[str]) -> np.ndarray:
    if model is None or not rows:
        return np.zeros(len(rows))
    return model.predict_proba(_matrix(rows, cols))[:, 1]


def _t1_trainable(rows, w0, failures: list):
    """As linhas cuja etiqueta já se conhecia em w0 (purga), elegíveis. A zona "não conta" (dentro de uma rampa, longe
    da falha) só se conhece quando a falha acontece: se a falha é depois de w0, a hora é, para quem treina em w0, um
    negativo como os outros."""
    out = []
    for r in rows:
        if r["as_of"] + T1_HORIZON > w0 or not r["t1_eligible"]:
            continue
        if r["t1_ignore"] and min((f for f in failures if f > r["as_of"]), default=w0) <= w0:
            continue
        out.append(r)
    return out


def t1_model(ds: Dataset) -> dict:
    out = {"thresholds": {}, "assets": {}, "importance": {}}
    total = b.EventResult()
    for asset in T1_ASSETS:
        rows = _join(ds.hourly[asset], ds.t1[asset], "hour_utc")
        cols = _t1_cols(ds, asset)
        failures = sorted(_ts(t["ramp_end"]) for t in ds.truth if t["asset"] == asset and t["kind"] == "drift")
        start, end = rows[0]["hour_utc"], rows[-1]["hour_utc"] + H1
        alarm, test_rows, thr_list, scores = {}, [], [], {}
        model = None
        for w0, w1 in folds(start, end):
            train = _t1_trainable(rows, w0, failures)
            # scores fora da amostra dos negativos do treino: validação cruzada POR BLOCOS de 5 dias, só dentro do
            # treino (tudo antes de w0), com 6 h de purga de cada lado de cada bloco (a etiqueta olha 6 h para a
            # frente). Cada modelo interno treina com quase tanto como o final, por isso os seus scores têm a mesma
            # escala — com o walk-forward interno, o 1.º bloco tinha modelos de 15 dias, tímidos, e o limiar saía ~0.
            neg_scores = []
            for c0, c1 in _cv_blocks(start, w0):
                # purga: fora as linhas cuja etiqueta (até as_of + 6 h) entra no bloco, e as 6 h logo a seguir a ele
                inner = _t1_fit([r for r in train if r["as_of"] + T1_HORIZON <= c0 or r["hour_utc"] >= c1 + T1_HORIZON], cols)
                block = [r for r in train if c0 <= r["hour_utc"] < c1 and not r["t1_label"]]
                neg_scores += list(_t1_score(inner, block, cols))
            thr = b.threshold_for_budget(neg_scores, int(len(neg_scores) / 168))
            thr_list.append(round(float(thr), 4))
            model = _t1_fit(train, cols)
            fold = [r for r in rows if w0 <= r["hour_utc"] < w1]
            for r, s in zip(fold, _t1_score(model, fold, cols)):
                alarm[r["hour_utc"]] = bool(s > thr)
                scores[r["hour_utc"]] = float(s)
            test_rows += fold
        res = b.t1_evaluate(test_rows, alarm)
        out.setdefault("mesmos_alarmes_falsos", {})[asset] = {
            "modelo": _at_budget(test_rows, scores), "B1": _at_budget(test_rows, {r["hour_utc"]: r[T1_SCORE] for r in test_rows})}
        out["thresholds"][asset] = thr_list
        out["assets"][asset] = _summary(res, "h")
        out["importance"][asset] = _importance(model, rows, cols, "clf")
        total.add(res)
    out["total"] = _summary(total, "h")
    return out


def _at_budget(rows: list[dict], score: dict) -> dict:
    """Só para comparar (não é como se escolhe o limiar): o limiar que, NO TESTE, dá exatamente 1 alarme falso por
    semana, e o recall e a antecedência que daí saem. Mede quem ordena melhor as horas, com o mesmo custo para os dois."""
    neg = [score.get(r["hour_utc"]) for r in rows if r["t1_eligible"] and not r["t1_label"] and not r["t1_ignore"]]
    thr = b.threshold_for_budget(neg, int(len(neg) / 168))
    res = b.t1_evaluate(rows, {h: s is not None and s > thr for h, s in score.items()})
    return {k: v for k, v in _summary(res, "h").items() if k != "por_evento"}


# ---------------------------------------------------------------- T2
def t2_model(ds: Dataset) -> dict:
    out = {}
    for asset, signal in T2_TARGETS.items():
        rows = [r for r in _join(ds.hourly[asset], ds.t1[asset], "hour_utc")]
        cols = feature_names(ds.hourly[asset])
        value = {r["hour_utc"]: r[signal] for r in rows}
        start, end = rows[0]["hour_utc"], rows[-1]["hour_utc"] + H1
        pairs, base = [], {"naive": [], "naive_sazonal": [], "media_24h": []}
        for w0, w1 in folds(start, end):
            train = [r for r in rows if r["as_of"] + H1 <= w0 and r["t2_next"] is not None and r[signal] is not None]
            model = _hgb("reg", loss="absolute_error").fit(
                _matrix(train, cols), np.array([r["t2_next"] - r[signal] for r in train]))
            test = [r for r in rows if w0 <= r["hour_utc"] < w1 and r["t2_next"] is not None and r[signal] is not None]
            if not test:
                continue
            for r, d in zip(test, model.predict(_matrix(test, cols))):
                pairs.append((r[signal] + float(d), r["t2_next"]))
                # os baselines nas MESMAS linhas (o MAE compara-se linha a linha)
                base["naive"].append((r[signal], r["t2_next"]))
                base["naive_sazonal"].append((value.get(r["hour_utc"] - timedelta(hours=23)), r["t2_next"]))
                base["media_24h"].append((r[f"{signal}__m24"], r["t2_next"]))
        maes = {k: b.mae(v) for k, v in base.items()}
        best = min(maes, key=maes.get)
        out[asset] = {"signal": signal, "rows": len(pairs), "mae_modelo": round(b.mae(pairs), 4),
                      **{f"mae_{k}": round(v, 4) for k, v in maes.items()},
                      "melhor_baseline": best, "ganho_vs_melhor": round(1 - b.mae(pairs) / maes[best], 4)}
    return out


# ---------------------------------------------------------------- T4
def _t4_rows(ds: Dataset, asset: str) -> list[dict]:
    """Uma linha por dia de produção com o KPI e as suas horas inteiras a funcionar (`hours`)."""
    kpi = T4_KPI[asset]
    hourly = sorted(ds.hourly[asset].to_pylist(), key=lambda r: r["hour_utc"])
    out = []
    for r in _join(ds.daily[asset], ds.t4[asset], "production_date"):
        if r[kpi] is None or r["run_frac"] < T4_MIN_RUN:
            continue
        hours = [h for h in hourly if r["start_utc"] <= h["hour_utc"] < r["as_of"] and h["run_frac"] >= T5_MIN_RUN
                 and h["power_kw"] is not None and all(h[s] is not None for s in _t4_context(asset))]
        if len(hours) >= T4_MIN_HOURS:
            out.append({**r, "hours": hours, "kpi": r[kpi]})
    return out


def _t4_context(asset: str) -> tuple[str, ...]:
    """O lado útil do ativo e a temperatura exterior (o desgaste não mexe em nenhum; o calor lá fora baixa o COP)."""
    return KPI_SIGNALS[asset] + ("plant_ambient",)


def _t4_x(hours: list[dict], asset: str) -> np.ndarray:
    return _matrix(hours, list(_t4_context(asset)))


def _t4_normal(rows: list[dict], now, known: list[tuple]) -> list[dict]:
    """Os dias até `now` que, em `now`, se sabiam normais (fora de um desgaste ou descalibração já conhecidos)."""
    return [r for r in rows if r["as_of"] <= now and not _known_bad(r["start_utc"], r["as_of"], known, now)]


def _t4_at_budget(rows: list[dict], score: dict, episodes: list, negative) -> dict:
    """Só para comparar: o limiar que, NO TESTE, dá no máximo 1 aviso falso por mês de dias negativos, e o atraso e os
    apanhados que daí saem (a mesma ideia do `_at_budget` do T1)."""
    neg = [score[r["as_of"]] for r in rows if negative(r)]
    thr = b.threshold_for_budget(neg, int(len(neg) / 30))
    days = [(r["as_of"], score[r["as_of"]] > thr, negative(r)) for r in rows]
    return {k: v for k, v in _summary(b.episode_evaluate(days, episodes), "d").items() if k != "por_evento"}


def _theil_sen(xs: list[float], ys: list[float]) -> float | None:
    slopes = [(ys[j] - ys[i]) / (xs[j] - xs[i]) for i in range(len(xs)) for j in range(i + 1, len(xs)) if xs[j] != xs[i]]
    return float(np.median(slopes)) if slopes else None


def t4_model(ds: Dataset) -> dict:
    """O "comportamento normal" do ativo é a POTÊNCIA que ele gasta, hora a hora, para o trabalho útil dessa hora
    (HistGradientBoosting com os sinais do lado útil, que o desgaste não mexe). O desvio do dia é
    1 − (potência gasta) / (potência esperada), somadas nas horas a funcionar: negativo quando o mesmo trabalho custa mais.
    Por hora e não com a média do dia porque o rendimento é uma curva: a média da carga de um dia com turnos diferentes
    não diz o rendimento do dia.

    Um passo à frente: o modelo refaz-se de 7 em 7 dias, só com os dias normais anteriores (acompanha a estação, que não
    vê: não há sensor de temperatura exterior); a escala é a dispersão dos desvios fora da amostra dos dias normais
    anteriores. Nada olha para a frente."""
    out = {"thresholds": {}, "assets": {}}
    total = b.EventResult()
    for asset in ASSETS:
        rows = _t4_rows(ds, asset)
        known = _episodes(ds, asset, ("wear",)) + _episodes(ds, asset, ("sensor_bias",), KPI_SIGNALS[asset])
        start, end = rows[0]["as_of"] - timedelta(days=1), rows[-1]["as_of"]
        test_folds = folds(start, end)
        test0 = test_folds[0][0]
        rel, z, model, refit_at = {}, {}, None, None
        for i, r in enumerate(rows):
            if refit_at is None or r["as_of"] - refit_at >= timedelta(days=T4_REFIT_DAYS):
                normal = _t4_normal(rows[:i], r["start_utc"], known)
                if len(normal) >= T4_MIN_TRAIN_DAYS:
                    hours = [h for n in normal for h in n["hours"]]
                    model = _hgb("reg").fit(_t4_x(hours, asset), np.array([h["power_kw"] for h in hours]))
                    refit_at = r["as_of"]
            if model is None:
                continue
            expected = float(model.predict(_t4_x(r["hours"], asset)).sum())
            rel[r["as_of"]] = 1.0 - sum(h["power_kw"] for h in r["hours"]) / expected
            past = [rel[n["as_of"]] for n in _t4_normal(rows[:i], r["start_utc"], known) if n["as_of"] in rel]
            if len(past) >= T4_MIN_SCALE_DAYS:
                med = float(np.median(past))
                scale = max(T4_SCALE_FLOOR, 1.4826 * float(np.median(np.abs(np.array(past) - med))))
                z[r["as_of"]] = (rel[r["as_of"]] - med) / scale
        # o score do dia (quanto está abaixo do normal, em desvios-padrão): o MENOR entre o desvio de hoje e a mediana
        # dos últimos 3 dias com dados. A mediana não deixa um dia mau sozinho avisar; o "hoje" faz o aviso parar no
        # dia em que o ativo volta ao normal (a reparação não se vê nos dados: um CUSUM ou uma média longa ficavam
        # presos no fundo dias ou meses depois de cada desgaste, e esses dias contavam como avisos falsos).
        score, recent = {}, []
        for r in rows:
            if r["as_of"] in z:
                recent = (recent + [z[r["as_of"]]])[-T4_WINDOW:]
                if len(recent) == T4_WINDOW:
                    score[r["as_of"]] = -max(z[r["as_of"]], float(np.median(recent)))
        days, thr_list = [], []
        for w0, w1 in test_folds:
            neg = [score[r["as_of"]] for r in _t4_normal(rows, w0, known) if r["as_of"] in score]
            # sem dias normais com que medir o orçamento não se avisa (o baseline, declarado antes, avisava sempre)
            # e nunca abaixo de T4_MIN_Z desvios-padrão: com poucos dias normais o orçamento escolhia um limiar ~0
            thr = max(T4_MIN_Z, b.threshold_for_budget(neg, int(len(neg) / 30))) if neg else math.inf
            thr_list.append(round(float(thr), 3) if math.isfinite(thr) else None)
            days += [(r["as_of"], score.get(r["as_of"], -math.inf) > thr, not r["wear_active"] and not r["t4_ignore"])
                     for r in rows if w0 < r["as_of"] <= w1]
        episodes = [(_ts(t["start"]), _ts(t["end"])) for t in ds.truth
                    if t["asset"] == asset and t["kind"] == "wear" and _ts(t["start"]) >= test0]
        res = b.episode_evaluate(days, episodes)
        # a comparação justa (critério do T4 fixado a 05-12, antes do 2.º holdout): o modelo e o baseline (KPI baixo)
        # com o MESMO orçamento de avisos falsos, escolhido no teste (≤ 1 por ativo e por mês)
        test = [r for r in rows if r["as_of"] > test0]
        neg = lambda r: not r["wear_active"] and not r["t4_ignore"]  # noqa: E731
        out.setdefault("mesmo_orcamento", {})[asset] = {
            "modelo": _t4_at_budget(test, {r["as_of"]: score.get(r["as_of"], -math.inf) for r in test}, episodes, neg),
            "baseline": _t4_at_budget(test, {r["as_of"]: -r["kpi"] for r in test}, episodes, neg)}
        # o que o aviso diz: quanto já piorou (o desvio no dia do aviso) e a que ritmo (Theil–Sen da última semana)
        for ev in res.per_event:
            if ev["caught"]:
                t = _ts(ev["start"]) + timedelta(days=ev["delay_d"])
                win = [(k, v) for k, v in rel.items() if t - timedelta(days=T4_SLOPE_DAYS) < k <= t]
                slope = _theil_sen([(k - t).total_seconds() / 86400 for k, _ in win], [v for _, v in win])
                ev["perda_pct"] = round(-100 * win[-1][1], 2)
                ev["piora_pct_semana"] = round(-7 * 100 * slope, 2) if slope is not None else None
        out["thresholds"][asset] = {"kpi": T4_KPI[asset], "score_acima_de": thr_list}
        out["assets"][asset] = _summary(res, "d")
        total.add(res)
    out["total"] = _summary(total, "d")
    return out


# ---------------------------------------------------------------- T5
# entradas do T5 que NÃO entram: as que o desgaste (wear: mais potência e corrente para o mesmo trabalho) e a deriva
# (drift: vibração) mexem. Com elas, o "esperado" do binário vinha da potência, e um motor a desgastar-se parecia um
# sensor de binário descalibrado (o mesmo raciocínio do T4: só o lado útil é limpo).
T5_EXCLUDE = ("power_kw", "current", "motor_current", "vibration_rms")


def _t5_cols(ds: Dataset, asset: str, signal: str, without: str | None = None) -> list[str]:
    """Os outros sinais do ativo (só as médias da hora: as janelas de 24 h do próprio sinal deixavam a descalibração
    entrar no "esperado") e o contexto do instante; `without`: um sensor a deixar de fora (resíduos estruturados)."""
    from .features import SIGNALS
    return [s for s in SIGNALS[asset] if s not in (signal, without) and s not in T5_EXCLUDE] + \
        ["plant_ambient", "hour_local", "weekday"]


def _t5_track(ds: Dataset, asset: str, hourly: list[dict], signal: str, start, end, without: str | None = None):
    """O resíduo de `signal` (fração do intervalo), sempre de um modelo que não viu a hora (blocos walk-forward), a sua
    EWMA de 24 h e o limiar de cada ronda (≤ 1 aviso por mês nas horas limpas do treino, ≥ T5_MIN_FRAC)."""
    cols = _t5_cols(ds, asset, signal, without)
    rows = [r for r in hourly if r["run_frac"] >= T5_MIN_RUN and r[signal] is not None]
    known = _episodes(ds, asset, ("sensor_bias", "noise_burst"), (signal,))
    clean = lambda r, now: not _known_bad(r["hour_utc"], r["as_of"], known, now)  # noqa: E731
    lo, hi = RANGES[(asset, signal)]
    resid = {}
    for c0, c1 in _blocks(start, end):
        train = [r for r in rows if r["as_of"] <= c0 and clean(r, c0)]
        model = _hgb("reg").fit(_matrix(train, cols), np.array([r[signal] for r in train]))
        block = [r for r in rows if c0 <= r["hour_utc"] < c1]
        if block:
            for r, p in zip(block, model.predict(_matrix(block, cols))):
                resid[r["hour_utc"]] = (r[signal] - float(p)) / (hi - lo)
    ew, alpha, ewma = 0.0, 2 / (T5_EWMA_H + 1), {}
    for r in rows:
        if r["hour_utc"] in resid:
            ew = alpha * resid[r["hour_utc"]] + (1 - alpha) * ew
            ewma[r["hour_utc"]] = ew
    thr = []
    for w0, _ in folds(start, end):
        neg = [abs(ewma[r["hour_utc"]]) for r in rows if r["as_of"] <= w0 and r["hour_utc"] in ewma and clean(r, w0)]
        thr.append(max(T5_MIN_FRAC, b.threshold_for_budget(neg, int(len(neg) / 720))))
    return ewma, thr


def t5_model(ds: Dataset, *, structured: bool = True) -> dict:
    """ISOLAMENTO por resíduos estruturados (05-12): o "esperado" de um sensor vem dos outros, por isso um sensor
    descalibrado faz os vizinhos parecerem errados (no v3, a pressão de saída descalibrada pôs o caudal a avisar 6 dias
    seguidos). Para cada sensor X, além do modelo dele, há para cada vizinho Y um modelo de Y SEM X nas entradas. "X está
    descalibrado" numa hora exige: o resíduo de X passa o limiar E nenhum dos modelos sem X passa o seu (se fosse outro
    o culpado, os modelos que deixam X de fora continuavam a ver o desvio). Entre os que passam, avisa o que mais passa.
    `structured=False`: o isolamento simples (só "o que mais passa o limiar"), para comparar."""
    out = {"sensors": {}}
    total = b.EventResult()
    for asset in ASSETS:
        hourly = sorted(ds.hourly[asset].to_pylist(), key=lambda r: r["hour_utc"])
        state = {(r["hour_utc"], r["signal"]): r for r in ds.t5[asset].to_pylist()}
        start, end = hourly[0]["hour_utc"], hourly[-1]["hour_utc"] + H1
        test_folds = folds(start, end)
        test0 = test_folds[0][0]
        sensors = T5_SIGNALS[asset]
        full = {s: _t5_track(ds, asset, hourly, s, start, end) for s in sensors}
        without = {(y, x): _t5_track(ds, asset, hourly, y, start, end, without=x)
                   for x in sensors for y in sensors if y != x} if structured else {}

        def ratio(track, h, i):
            ewma, thr = track
            return abs(ewma[h]) / thr[i] if h in ewma else 0.0

        fired_at: dict = {}
        for i, (w0, w1) in enumerate(test_folds):
            for h in {h for s in sensors for h in full[s][0] if w0 <= h < w1}:
                cands = {}
                for x in sensors:
                    rx = ratio(full[x], h, i)
                    if rx <= 1.0:
                        continue
                    if structured and any(ratio(without[(y, x)], h, i) > 1.0 for y in sensors if y != x):
                        continue                       # sem X os vizinhos continuam a desviar-se: X não é o culpado
                    cands[x] = rx
                if cands:
                    fired_at[h] = max(cands, key=cands.get)
        for signal in sensors:
            hours = []
            for r in hourly:
                if r["hour_utc"] < test0:
                    continue
                st = state[(r["hour_utc"], signal)]
                hours.append((r["as_of"], fired_at.get(r["hour_utc"]) == signal,
                              not st["bias_active"] and not st["noise_active"]))
            episodes = [(_ts(t["start"]), _ts(t["end"])) for t in ds.truth if t["asset"] == asset
                        and t["kind"] == "sensor_bias" and t["params"].get("signal") == signal and _ts(t["start"]) >= test0]
            res = b.episode_evaluate(hours, episodes)
            if episodes or res.false_alarms:
                out["sensors"][f"{asset}.{signal}"] = {**_summary(res, "d"),
                                                       "limiar_frac_intervalo": [round(float(x), 5) for x in full[signal][1]]}
            total.add(res)
    out["total"] = _summary(total, "d")
    return out


# ---------------------------------------------------------------- comum
def _importance(model, rows, cols, kind: str, top: int = 8) -> dict | None:
    """As features que mais pesam (importância por permutação nas últimas 2 semanas): para perceber o modelo."""
    if model is None:
        return None
    from sklearn.inspection import permutation_importance
    last = rows[-24 * 14:]
    last = [r for r in last if r["t1_eligible"] and not r["t1_ignore"]] if kind == "clf" else last
    y = np.array([bool(r["t1_label"]) for r in last])
    if y.sum() == 0:
        return None
    imp = permutation_importance(model, _matrix(last, cols), y, n_repeats=3, random_state=SEED, scoring="average_precision")
    order = np.argsort(-imp.importances_mean)[:top]
    return {cols[i]: round(float(imp.importances_mean[i]), 4) for i in order}


TASKS = {"T1": ("modelo: HistGradientBoosting", t1_model), "T2": ("modelo: HistGradientBoosting (variação)", t2_model),
         "T4": ("modelo: potência esperada + mediana de 3 dias", t4_model), "T5": ("modelo: valor esperado + EWMA + resíduos estruturados", t5_model)}


def run(lake, ref: str, *, log_mlflow: bool = True, ds: Dataset | None = None) -> dict:
    ds = ds or build(lake, ref)
    results = {task: fn(ds) for task, (_, fn) in TASKS.items()}
    if log_mlflow:
        _log(lake, ref, results)
    return results


def _log(lake, ref: str, results: dict) -> None:
    import mlflow

    from .backtest import EXPERIMENTS, WARMUP_DAYS, _flat
    from .tracking import code_commit, experiment
    manifest = json.loads(lake.read(ref, "ml/history.json"))
    tags = {"data_ref": ref, "data_commit": lake.resolve(ref), "code_commit": code_commit(),
            "seed": str(manifest.get("seed")), "model_seed": str(SEED), "kind": "model", "adr": "ADR-027 passo 7"}
    for task, res in results.items():
        name, _ = TASKS[task]
        mlflow.set_experiment(experiment_id=experiment(EXPERIMENTS[task]))
        with mlflow.start_run(run_name=name, tags=tags):
            import numpy
            import sklearn
            mlflow.log_params({"warmup_days": WARMUP_DAYS, "fold_days": FOLD_DAYS, "model": name,
                               "sklearn": sklearn.__version__, "numpy": numpy.__version__,
                               **({"hgb": json.dumps(HGB)} if task in ("T1", "T2", "T5") else {}),
                               **({"window": T4_WINDOW} if task == "T4" else {}),
                               **({"ewma_h": T5_EWMA_H, "min_frac": T5_MIN_FRAC} if task == "T5" else {})})
            for key, value in _flat({k: v for k, v in res.items() if k != "importance"}):
                mlflow.log_metric(key, value)
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "resultado.json"
                path.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str))
                mlflow.log_artifact(str(path))


def reproduce(lake, run_id: str, *, force: bool = False) -> dict:
    """DoD 4: lê do MLflow a tag dos dados de um run, retreina a partir dela e compara o resultado INTEIRO (métricas,
    limiares e a lista de eventos do `resultado.json`). Recusa se o código não é o do run (outro commit ou alterações
    por commitar): então uma diferença, ou a falta dela, não provava nada. `force` só para ensaios."""
    import mlflow

    from .tracking import code_commit
    run_ = mlflow.MlflowClient().get_run(run_id)
    tags = run_.data.tags
    ref, now = tags["data_ref"], code_commit()
    if not force and (now != tags["code_commit"] or now.endswith("por commitar")):
        raise RuntimeError(f"o código agora é {now}, o do run é {tags['code_commit']}: faz checkout desse commit")
    if lake.resolve(ref) != tags["data_commit"]:
        raise RuntimeError(f"a tag {ref} já não aponta para o commit do run ({tags['data_commit']})")
    task = next(t for t, (name, _) in TASKS.items() if name == run_.info.run_name)
    res = json.loads(json.dumps(TASKS[task][1](build(lake, ref)), ensure_ascii=False, default=str))
    logged = json.loads(Path(mlflow.artifacts.download_artifacts(run_id=run_id, artifact_path="resultado.json")).read_text())
    diff = _diff(logged, res)
    return {"run_id": run_id, "task": task, "ref": ref, "code": now, "iguais": not diff, "diferentes": diff[:20]}


def _diff(a, b, path: str = "") -> list[str]:
    """Os caminhos onde dois resultados (JSON) diferem; floats com tolerância 1e-9."""
    if isinstance(a, dict) and isinstance(b, dict):
        return [d for k in sorted(set(a) | set(b)) for d in _diff(a.get(k), b.get(k), f"{path}/{k}")]
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return [f"{path}: {len(a)} ≠ {len(b)} elementos"]
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in _diff(x, y, f"{path}[{i}]")]
    if isinstance(a, float) and isinstance(b, float):
        return [] if abs(a - b) <= 1e-9 or (math.isnan(a) and math.isnan(b)) else [f"{path}: {a} ≠ {b}"]
    return [] if a == b else [f"{path}: {a!r} ≠ {b!r}"]


if __name__ == "__main__":
    from silver.lake import Lake
    lake = Lake.from_env()
    if "--reproduce" in sys.argv:
        out = reproduce(lake, sys.argv[sys.argv.index("--reproduce") + 1], force="--force" in sys.argv)
        print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
        sys.exit(0 if out["iguais"] else 1)
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    res = run(lake, args[0] if args else "ml-history-v3", log_mlflow="--no-mlflow" not in sys.argv)

    def strip(x):
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if k != "por_evento"}
        return x
    print(json.dumps(strip(res), ensure_ascii=False, indent=1, default=str))
