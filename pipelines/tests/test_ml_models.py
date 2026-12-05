"""As regras dos modelos do passo 7 (ml/models.py) que protegem o backtest de batota: purga das etiquetas, o que se
sabia em cada instante, blocos sem sobreposição, e a mesma semente → os mesmos números."""
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

pytest.importorskip("sklearn")

from ml import models as m  # noqa: E402

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
H = lambda h: T0 + timedelta(hours=h)  # noqa: E731
D = lambda d: T0 + timedelta(days=d)  # noqa: E731


def _row(h, label=False, ignore=False, eligible=True):
    return {"hour_utc": H(h), "as_of": H(h + 1), "t1_eligible": eligible, "t1_label": label, "t1_ignore": ignore}


def test_t1_training_only_uses_labels_already_known():
    w0 = H(100)
    rows = [_row(h) for h in range(0, 100)]
    train = m._t1_trainable(rows, w0, failures=[])
    # a etiqueta da hora que fecha em as_of só se conhece em as_of + 6 h
    assert max(r["as_of"] for r in train) + m.T1_HORIZON <= w0
    assert len(train) == 94


def test_t1_ignore_zone_only_exists_once_the_failure_happened():
    w0 = H(100)
    before, after = H(60), H(120)                   # uma falha antes de w0, outra depois
    rows = [_row(50, ignore=True), _row(80, ignore=True), _row(40, eligible=False)]
    train = m._t1_trainable(rows, w0, failures=[before, after])
    # a hora 50 está na rampa da falha das 60 h (já se sabia em w0): fica de fora;
    # a hora 80 está na rampa de uma falha que ainda não aconteceu em w0: para quem treina, é um negativo
    assert [r["hour_utc"] for r in train] == [H(80)]


def test_an_episode_is_only_known_after_it_ends():
    ep = [(D(10), D(20))]
    assert m._known_bad(D(12), D(13), ep, now=D(25))           # já reparado: sabe-se
    assert not m._known_bad(D(12), D(13), ep, now=D(15))       # ainda a decorrer: invisível
    assert not m._known_bad(D(21), D(22), ep, now=D(25))       # depois do episódio
    assert not m._known_bad(D(5), D(6), ep, now=D(25))         # antes


def test_cv_blocks_cover_the_training_window_without_overlap():
    blocks = m._cv_blocks(D(0), D(32))
    assert blocks[0][0] == D(0) and blocks[-1][1] == D(32)
    assert all(a[1] == b[0] for a, b in zip(blocks, blocks[1:]))
    assert all(b[1] - b[0] <= timedelta(days=5) for b in blocks)


def test_same_seed_same_model():
    rng = np.random.default_rng(0)
    x, y = rng.normal(size=(300, 4)), rng.normal(size=300)
    a = m._hgb("reg").fit(x, y).predict(x)
    b = m._hgb("reg").fit(x, y).predict(x)
    assert np.array_equal(a, b)


def test_theil_sen_ignores_one_bad_day():
    xs = list(range(10))
    ys = [0.5 * x for x in xs]
    ys[4] = 100.0                                    # um dia estranho não muda o ritmo
    assert m._theil_sen(xs, ys) == pytest.approx(0.5)


def test_reproduce_compares_everything_not_only_the_metrics():
    logged = {"total": {"recall": 1.0}, "thresholds": {"PUMP-01": [0.2, 0.1]}, "por_evento": [{"caught": True}]}
    assert m._diff(logged, {"total": {"recall": 1.0}, "thresholds": {"PUMP-01": [0.2, 0.1]}, "por_evento": [{"caught": True}]}) == []
    assert m._diff(logged, {**logged, "thresholds": {"PUMP-01": [0.2, 0.15]}}) == ["/thresholds/PUMP-01[1]: 0.1 ≠ 0.15"]
    assert m._diff(logged, {**logged, "por_evento": []}) == ["/por_evento: 1 ≠ 0 elementos"]
