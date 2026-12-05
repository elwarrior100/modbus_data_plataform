"""As métricas e os limiares do backtest (ADR-027 §2 e passo 6): são as réguas com que o modelo vai ser comparado."""
import math
from datetime import datetime, timedelta, timezone

from ml import baselines as b
from ml.backtest import FOLD_DAYS, WARMUP_DAYS, folds

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
H = lambda h: T0 + timedelta(hours=h)  # noqa: E731


def test_threshold_spends_exactly_the_false_alarm_budget():
    neg = [1, 5, 3, 9, 7, 2]
    for allowed in range(0, 6):
        thr = b.threshold_for_budget(neg, allowed)
        assert sum(s > thr for s in neg) == allowed
    assert b.threshold_for_budget(neg, 6) == -math.inf
    assert b.threshold_for_budget([None, float("nan"), 4.0], 0) == 4.0     # buracos não contam


def _row(h, label=False, event=None, ignore=False, eligible=True):
    return {"hour_utc": H(h), "as_of": H(h + 1), "t1_eligible": eligible, "t1_label": label, "t1_event": event,
            "t1_ignore": ignore}


def test_t1_counts_events_lead_time_and_false_alarms():
    f1, f2 = H(30), H(80)
    rows = ([_row(h) for h in range(0, 20)] + [_row(h, ignore=True) for h in range(20, 24)]
            + [_row(h, True, f1) for h in range(24, 30)] + [_row(h) for h in range(31, 74)]
            + [_row(h, True, f2) for h in range(74, 80)] + [_row(5, eligible=False)])
    alarm = {H(3): True, H(21): True, H(26): True, H(28): True, H(50): True}
    r = b.t1_evaluate(rows, alarm)
    assert (r.events, r.caught) == (2, 1)
    assert r.lead == [30 - 27]                       # o aviso mais cedo (hora 26, decisão às 27 h) até à falha
    assert r.false_alarms == 2                       # as horas 3 e 50; a 21 está na zona "não conta"
    assert r.negative_units == (20 + 43) / 168


def test_episodes_delay_and_false_warnings_per_month():
    days = [(T0 + timedelta(days=d), d in (3, 12, 15), d < 10) for d in range(1, 31)]
    r = b.episode_evaluate(days, [(T0 + timedelta(days=10), T0 + timedelta(days=20)),
                                  (T0 + timedelta(days=25), T0 + timedelta(days=30))])
    assert (r.events, r.caught) == (2, 1) and r.lead == [2.0]
    assert r.false_alarms == 1 and r.negative_units == 9 / 30


def test_folds_start_after_the_warmup_and_cover_to_the_end():
    f = folds(T0, T0 + timedelta(days=120))
    assert f[0][0] == T0 + timedelta(days=WARMUP_DAYS) and f[-1][1] == T0 + timedelta(days=120)
    assert all(b0 == a1 for (_, a1), (b0, _) in zip(f, f[1:])) and len(f) == (120 - WARMUP_DAYS) // FOLD_DAYS


def test_mae_ignores_missing_predictions():
    assert b.mae([(1.0, 2.0), (None, 5.0), (3.0, 1.0)]) == 1.5
