"""Avarias e degradações raras, a horas ao acaso, no simulador AO VIVO (ADR-027 passo 9): o mesmo mundo do histórico
com que os modelos treinaram (pipelines/tools/ml_history.py, `plan_scenarios`), para a validação ao vivo (passo 10).

O MESMO processo do gerador do histórico (os intervalos repetem-se aqui de propósito: mudar o gerador mudaria a verdade
do `ml-history-v3`, cuja proveniência é semente + código):
- drift (bomba e motor): a 1.ª deriva 1–4 dias depois do arranque; cada uma com rampa 2–10 h até à falha, falha
  20–90 min e `shape` 2–4; a seguinte 2–6 dias depois do fim da rampa (uma renovação, não Poisson: nunca duas seguidas);
- wear (cada ativo): o 1.º 3–20 dias depois do arranque; rampa 14–35 dias, perda 6–15 %, "reparado" 2–10 dias depois
  do fim da rampa; o seguinte 20–45 dias depois disso;
- sensor_bias: ~1 a cada 12 dias na fábrica (Poisson), num sinal ao acaso, 0,3–1,5 % do intervalo por dia, 7–25 dias,
  com o teto de cada sinal; nunca sobreposto a um wear do mesmo ativo, e a CLEAR_DAYS dias de distância.
Cada taxa é um MULTIPLICADOR do histórico: `--random-faults "drift=1,wear=1,sensor_bias=1"` é o mundo do `ml-history`;
2 = o dobro da frequência (intervalos a metade). O que é injetado fica no diário da verdade (GET /truth), em hora real.
"""
import random

from .spec import DEVICES

DAY, H = 86400.0, 3600.0
CLEAR_DAYS = 7
BIAS_PER_DAY = 1 / 12                        # na fábrica toda (o gerador: days // 12 episódios)
DRIFT_ASSETS = ("PUMP-01", "MOTOR-01")
BIAS_SIGNALS = {"PUMP-01": ("outlet_pressure", "flow_rate", "bearing_temp", "inlet_pressure"),
                "MOTOR-01": ("speed_rpm", "torque", "winding_temp"),
                "CHILLER-01": ("inlet_temp", "outlet_temp", "chw_flow")}
MAX_BIAS = {("MOTOR-01", "torque"): 0.05, ("MOTOR-01", "speed_rpm"): 0.05}
MAX_BIAS_DEFAULT = 0.25
SPECS = {s.name: s for s in DEVICES}


def parse_rates(text: str | None) -> dict[str, float]:
    """"drift=1,wear=1" → {"drift": 1.0, "wear": 1.0}. Só drift, wear e sensor_bias; multiplicadores > 0."""
    rates = {}
    for part in (text or "").replace(" ", "").split(","):
        if not part:
            continue
        kind, _, value = part.partition("=")
        if kind not in ("drift", "wear", "sensor_bias"):
            raise ValueError(f"--random-faults: tipo desconhecido {kind!r} (drift, wear, sensor_bias)")
        rates[kind] = float(value)
        if rates[kind] < 0:
            raise ValueError("--random-faults: os multiplicadores não podem ser negativos")
    return {k: v for k, v in rates.items() if v > 0}


class RandomFaults:
    def __init__(self, engine, clock, rates: dict[str, float], seed: int | None = None):
        self.engine, self.clock, self.rates = engine, clock, rates
        self.rng = random.Random(None if seed is None else seed + 1)   # à parte do ruído dos sinais
        self._last = None
        self._busy: dict[str, list[tuple[float, float]]] = {a: [] for a in SPECS}   # wear/bias: (início, fim) monotónico
        self._next: dict[tuple[str, str], float] = {}                               # (tipo, ativo) → próximo início

    def _gap(self, kind: str, lo: float, hi: float) -> float:
        return self.rng.uniform(lo, hi) * DAY / self.rates[kind]

    def step(self) -> None:
        now = self.clock.monotonic()
        if self._last is None:                          # o arranque: agenda os primeiros, como o gerador
            self._last = now
            if "drift" in self.rates:
                for asset in DRIFT_ASSETS:
                    self._next[("drift", asset)] = now + self._gap("drift", 1, 4)
            if "wear" in self.rates:
                for asset in SPECS:
                    self._next[("wear", asset)] = now + self._gap("wear", 3, 20)
            return
        dt, self._last = now - self._last, now
        for (kind, asset), when in list(self._next.items()):
            if now >= when:
                getattr(self, f"_{kind}")(asset, now)
        if "sensor_bias" in self.rates and dt > 0 and self.rng.random() < BIAS_PER_DAY * self.rates["sensor_bias"] * dt / DAY:
            self._sensor_bias(self.rng.choice(sorted(BIAS_SIGNALS)), now)

    def _free(self, asset: str, start: float, end: float) -> bool:
        clear = CLEAR_DAYS * DAY
        return not any(start - clear < e and s < end + clear for s, e in self._busy[asset])

    def _drift(self, asset: str, now: float) -> None:
        ramp, hold = self.rng.uniform(2, 10) * H, round(self.rng.uniform(20, 90) * 60)
        self.engine.activate(asset, "drift", ramp, {"hold_s": hold, "shape": round(self.rng.uniform(2, 4), 2), "random": True})
        self._next[("drift", asset)] = now + ramp + self._gap("drift", 2, 6)

    def _wear(self, asset: str, now: float) -> None:
        ramp, hold = self.rng.uniform(14, 35) * DAY, self.rng.uniform(2, 10) * DAY
        if not self._free(asset, now, now + ramp + hold):
            self._next[("wear", asset)] = now + DAY          # há uma descalibração por perto: tenta amanhã
            return
        self.engine.activate(asset, "wear", ramp, {"loss": round(self.rng.uniform(0.06, 0.15), 3), "hold_s": round(hold),
                                                   "random": True})
        self._busy[asset].append((now, now + ramp + hold))
        self._next[("wear", asset)] = now + ramp + hold + self._gap("wear", 20, 45)

    def _sensor_bias(self, asset: str, now: float) -> None:
        signal = self.rng.choice(BIAS_SIGNALS[asset])
        sig = SPECS[asset].signal(signal)
        span = sig.eu_max - sig.eu_min
        rate = round(self.rng.uniform(0.3, 1.5) * self.rng.choice((-1, 1)), 3)
        room = min((sig.eu_max - sig.nominal if rate > 0 else sig.nominal - sig.eu_min) - 0.05 * span,
                   MAX_BIAS.get((asset, signal), MAX_BIAS_DEFAULT) * abs(sig.nominal))
        duration = min(self.rng.uniform(7, 25), room / (abs(rate) / 100 * span)) * DAY
        if duration < 3 * DAY or not self._free(asset, now, now + duration):
            return
        self.engine.activate(asset, "sensor_bias", duration, {"signal": signal, "pct_per_day": rate, "random": True})
        self._busy[asset].append((now, now + duration))
