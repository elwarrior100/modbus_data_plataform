"""Modelo dos dispositivos: gera valores, aplica cenários e escreve nos registos."""
import math
import random
import threading

from . import operating
from .operating import Bumps, Load, Weather
from .plan import Plan
from .registers import encode, to_raw, from_raw
from .scenarios import BIAS_PCT_PER_DAY, STOPS, WEAR_LOSS, ScenarioEngine
from .spec import AMBIENT, MOTOR_EFFICIENCY, PUMP_EFFICIENCY, DeviceSpec

SPECIAL = ("state", "device_clock")   # tratados à parte; run_hours segue o ciclo normal
STARTUP_S = 5.0
TRIP_MEAN_MIN, TRIP_MIN_MIN, TRIP_MAX_MIN = 20.0, 2.0, 120.0   # duração das avarias aleatórias (minutos)

# Modo estável (o de sempre; os testes e a fixture do bronze usam-no): sinais calculados a partir dos outros (os últimos valores VERDADEIROS, sem a descalibração de um `sensor_bias`), para
# uma paragem ou uma deriva mexerem na potência de forma coerente. Caudal em m³/h e pressões em bar: m³/h × bar ÷ 36 = kW.
DERIVED = {
    ("PUMP-01", "power_kw"): lambda v: v["flow_rate"] * (v["outlet_pressure"] - v["inlet_pressure"]) / 36.0 / PUMP_EFFICIENCY,
    ("MOTOR-01", "power_kw"): lambda v: v["torque"] * v["speed_rpm"] * 2 * math.pi / 60.0 / 1000.0 / MOTOR_EFFICIENCY,
}


class Device:
    def __init__(self, spec: DeviceSpec, clock, rng: random.Random, engine: ScenarioEngine,
                 plan: Plan | None = None, trip_rate_per_day: float = 0.0, weather: Weather | None = None):
        self.spec, self.clock, self.rng, self.engine = spec, clock, rng, engine
        self.plan, self.trip_rate_per_day = plan, trip_rate_per_day
        # modo variável (operating.py, ADR-027 passo 2b): com `weather`, a carga, o ambiente e os sobressaltos mexem
        self.weather = weather
        self.load = Load(rng, plan.tz if plan else None, tuple(s.start for s in plan.shifts) if plan else None) \
            if weather else None
        self.bumps = Bumps(rng, spec.name) if weather else None
        self.operating_point = {"load": 1.0, "ambient": AMBIENT}
        self._targets: dict[str, float] = {}
        self._vibration_extra = (1.0, 0.0)              # (fator do arranque, sobressalto em mm/s)
        self._moving_since = -math.inf
        self._was_moving = True
        self.holding: dict[int, int] = {}
        self.coils: dict[int, bool] = {}
        self.online = True
        self.values: dict[str, float] = {}       # último valor de engenharia escrito
        self._true: dict[str, float] = {}        # o mesmo, sem o desvio de um sensor_bias (a física usa este)
        self._next_scan = {s.name: 0.0 for s in spec.signals}
        self._base = {s.name: s.nominal for s in spec.signals}   # valor sem ruído dos sinais com inércia (tau_s)
        # os derivados por último: calculam-se com os valores deste mesmo passo
        derived = operating.DERIVED if weather else DERIVED
        self._scan_order = sorted(spec.signals, key=lambda s: (spec.name, s.name) in derived)
        self._run_hours = spec.initial_run_hours
        self._last_step = clock.monotonic()
        self._starting_until = 0.0
        self._was_stopped = False
        self._alarm = False
        self.state = spec.run_state
        self.step()

    @property
    def stopped_states(self) -> tuple[int, ...]:
        s = self.spec
        return (s.fault_state, s.stopped_state, s.maintenance_state)

    @property
    def moving(self) -> bool:
        """A máquina está a rodar (a funcionar ou a arrancar)? Parada, o processo vai para os valores `idle`."""
        return self.state not in self.stopped_states

    # --- escrita nos registos -------------------------------------------------
    def _write(self, name: str, value: float, true: float | None = None) -> None:
        """Escreve `value` (o que o sensor lê). `true` é o valor físico, se for outro (sensor descalibrado)."""
        sig = self.spec.signal(name)
        raw = to_raw(sig.dtype, value, sig.scale)
        for offset, word in enumerate(encode(sig.dtype, raw, self.spec.word_order)):
            self.holding[sig.addr + offset] = word
        self.values[name] = from_raw(sig.dtype, raw, sig.scale)
        self._true[name] = self.values[name] if true is None else true

    # --- passo de simulação ---------------------------------------------------
    def step(self) -> None:
        now, wall = self.clock.monotonic(), self.clock.time()
        dt, self._last_step = now - self._last_step, now
        active = self.engine.active(self.spec.name, now)
        for scn in active:
            if not scn.started:
                scn.started = True
                self._on_start(scn, now)
        by_kind = lambda kind: [s for s in active if s.kind == kind]  # noqa: E731

        self.online = not (by_kind("comms_gap") or by_kind("power_cycle"))
        drift = by_kind("drift")
        # `shape` > 1: a deriva acelera no fim (a curva P-F de um rolamento); 1 = linear, o de sempre
        progress = max((s.progress(now) ** float(s.params.get("shape", 1.0)) for s in drift), default=0.0)
        # wear: o rendimento multiplica-se por (1 − loss × progresso da rampa); vários wear multiplicam-se
        efficiency = 1.0
        for s in by_kind("wear"):
            efficiency *= 1.0 - float(s.params.get("loss", WEAR_LOSS)) * s.progress(now)

        self._maybe_random_trip(dt)
        self._update_state(now, drift, progress, self._stop_reason(active, wall))
        if self.state == self.spec.run_state:            # o contador só conta horas a funcionar
            self._run_hours += dt / 3600.0
        if self.weather is not None:
            self._update_operating_point(wall, dt)

        for sig in self._scan_order:
            if sig.name in SPECIAL or now < self._next_scan[sig.name]:
                continue
            self._next_scan[sig.name] = now + sig.scan_s
            self._scan_signal(sig, active, now, wall, progress, efficiency)

        if self._due("device_clock", now):
            skew = sum(s.params.get("seconds", 300) + s.params.get("drift_s_per_s", 0.0) * (now - s.start)
                       for s in by_kind("clock_skew"))
            self._write("device_clock", int(wall + skew))
        if self.spec.has_alarm_coil:
            self._update_alarm()

    def _update_operating_point(self, wall: float, dt: float) -> None:
        amb, load = self.weather.update(wall), self.load.update(wall)
        self.operating_point = {"load": load, "ambient": amb}
        self._targets = operating.targets(self.spec.name, load, amb)
        moving = self.moving
        if moving and not self._was_moving:
            self._moving_since = wall
        self._was_moving = moving
        start = 1.0 + operating.START_VIBRATION * math.exp(-(wall - self._moving_since) / operating.START_TAU_S)
        self._vibration_extra = (start, self.bumps.extra(wall, dt, self.state == self.spec.run_state))

    def _idle(self, sig) -> float | None:
        """Para onde vai o sinal com o ativo parado. No modo variável as temperaturas arrefecem até ao ambiente do
        momento, e a saída do chiller parado aproxima-se da entrada."""
        if self.weather is None or sig.idle is None:
            return sig.idle
        if sig.idle == AMBIENT and sig.tau_s:
            return self.operating_point["ambient"]
        if (self.spec.name, sig.name) == ("CHILLER-01", "outlet_temp"):
            return self._targets.get("inlet_temp", sig.idle)
        return sig.idle

    def _due(self, name: str, now: float) -> bool:
        if now < self._next_scan[name]:
            return False
        self._next_scan[name] = now + self.spec.signal(name).scan_s
        return True

    def _on_start(self, scn, now: float) -> None:
        if scn.kind == "power_cycle":
            self._starting_until = now + (scn.duration or 0.0) + STARTUP_S
            if any(sig.name == "run_hours" for sig in self.spec.signals):
                self._run_hours = 0.0
                self._write("run_hours", 0)

    def _maybe_random_trip(self, dt: float) -> None:
        """Avarias aleatórias (processo de Poisson): em média `trip_rate_per_day` por dia a funcionar."""
        if self.trip_rate_per_day <= 0 or self.state != self.spec.run_state or not self.online:
            return
        if self.rng.random() < self.trip_rate_per_day * dt / 86400.0:
            minutes = min(TRIP_MAX_MIN, max(TRIP_MIN_MIN, self.rng.expovariate(1.0 / TRIP_MEAN_MIN)))
            self.engine.activate(self.spec.name, "trip", duration=minutes * 60.0, params={"random": True})

    def _stop_reason(self, active, wall: float) -> str | None:
        """Porque é que o ativo deve estar parado agora: um cenário (por prioridade) ou o plano semanal."""
        for kind in STOPS:
            if any(s.kind == kind for s in active):
                return kind
        return self.plan.active(self.spec.name, wall) if self.plan else None

    def _update_state(self, now, drift, progress, stop: str | None) -> None:
        s = self.spec
        if (drift and progress >= 1.0) or stop == "trip":
            new = s.fault_state
        elif stop == "maintenance":
            new = s.maintenance_state
        elif stop == "planned_stop":
            new = s.stopped_state
        elif now < self._starting_until:
            new = s.starting_state
        else:
            new = s.run_state
        stopped = new in self.stopped_states
        if self._was_stopped and not stopped:            # ao sair de uma paragem passa sempre por STARTING
            self._starting_until = now + STARTUP_S
            new = s.starting_state
        self._was_stopped = stopped
        if new != self.state or "state" not in self.values:
            self.state = new
            self._write("state", new)

    def _scan_signal(self, sig, active, now, wall, progress, efficiency=1.0) -> None:
        if sig.name == "run_hours":
            self._write("run_hours", int(self._run_hours))
            return
        if any(s.kind == "sensor_stuck" and s.params["signal"] == sig.name for s in active) \
                and sig.name in self.values:
            return
        factor = 1.0
        for s in active:
            if s.kind == "noise_burst" and s.params["signal"] == sig.name:
                factor *= float(s.params.get("factor", 10))
        moving = self.moving
        variable = self.weather is not None
        derive = (operating.DERIVED if variable else DERIVED).get((self.spec.name, sig.name))
        if derive:
            physics = derive(self._true, **self.operating_point) if variable else derive(self._true)
            value = max(0.0, physics + self.rng.gauss(0.0, sig.noise * factor)) if moving else 0.0
        elif sig.idle is not None and not moving and not sig.tau_s:
            value = sig.idle                             # parada: exatamente o valor de repouso, sem ruído
        else:
            if variable:                                 # o alvo vem do ponto de funcionamento (operating.py)
                target = self._targets.get(sig.name, sig.nominal) if (moving or sig.idle is None) else self._idle(sig)
                if moving and sig.name == "vibration_rms":
                    start, bump = self._vibration_extra
                    target = target * start + bump
            else:
                daily = 1.0 + sig.daily_pct * math.sin(2 * math.pi * wall / 86400.0)
                target = sig.nominal * daily if (moving or sig.idle is None) else sig.idle
            if sig.tau_s:                                # inércia: aproxima-se do alvo com a constante de tempo
                self._base[sig.name] += (target - self._base[sig.name]) * (1.0 - math.exp(-sig.scan_s / sig.tau_s))
                target = self._base[sig.name]
            value = target + self.rng.gauss(0.0, sig.noise * factor)
            if moving:                                   # a deriva é desgaste: só se vê com a máquina a rodar
                value += progress * self.spec.drift_deltas.get(sig.name, 0.0)
        if moving and sig.name in self.spec.wear_signals:
            # wear: o mesmo trabalho útil custa mais energia (e mais corrente, para a corrente continuar coerente com a
            # potência: senão o desgaste parecia um sensor de potência descalibrado, e o T5 confundia os dois)
            value /= efficiency
        for s in active:                                 # (o spike continua a mexer também na física, como antes)
            if s.kind == "spike" and s.params["signal"] == sig.name:
                value = float(s.params.get("value", sig.nominal * 3))
        true = value
        # Parado, um sinal que vai exatamente a `idle` (caudal 0,0, potência 0) é o sinal de "parado" para o gateway e o
        # gold: a descalibração não lhe toca (simplificação; um caudalímetro real descalibrado também leria ≠ 0).
        exact_idle = not moving and (derive is not None or (sig.idle is not None and not sig.tau_s))
        for s in active:
            if s.kind == "sensor_bias" and s.params["signal"] == sig.name and not exact_idle:
                # o sensor lê a mais (ou a menos) um desvio que cresce com o tempo; a física (`true`) não muda
                days = (now - s.start) / 86400.0
                value += float(s.params.get("pct_per_day", BIAS_PCT_PER_DAY)) / 100.0 * (sig.eu_max - sig.eu_min) * days
        self._write(sig.name, value, None if value == true else true)

    def _update_alarm(self) -> None:
        values = self.values
        triggered = any(values.get(r.signal, 0.0) >= r.on for r in self.spec.alarm_rules)
        cleared = all(values.get(r.signal, 0.0) < r.off for r in self.spec.alarm_rules)
        if triggered or self.state == self.spec.fault_state:
            self._alarm = True
        elif cleared:
            self._alarm = False
        self.coils[0] = self._alarm


class Plant:
    """Conjunto dos dispositivos, acedido pelos servidores e pelo ciclo de simulação."""

    def __init__(self, specs, clock, seed: int | None = None, plan: Plan | None = None, trip_rate_per_day: float = 0.0,
                 variable: bool = False, random_faults: dict[str, float] | None = None):
        """`variable`: o ponto de funcionamento muda (carga por turno, ambiente, sobressaltos; operating.py). Sem ele,
        os ativos ficam sempre no nominal (o modo dos testes)."""
        self.clock = clock
        self.engine = ScenarioEngine([s.name for s in specs], clock)
        self.lock = threading.RLock()
        rng = random.Random(seed)
        weather = Weather(rng) if variable else None
        self.devices = {s.unit_id: Device(s, clock, rng, self.engine, plan, trip_rate_per_day, weather) for s in specs}
        # avarias e degradações raras a horas ao acaso (faults.py, ADR-027 passo 9): só se pedidas
        from .faults import RandomFaults
        self.faults = RandomFaults(self.engine, clock, random_faults, seed) if random_faults else None

    def step(self) -> None:
        with self.lock:
            if self.faults:
                self.faults.step()
            for device in self.devices.values():
                device.step()

    def snapshot(self) -> dict:
        with self.lock:
            return {d.spec.name: {"online": d.online, "values": dict(d.values), "state": d.state,
                                  "alarm": d.coils.get(0)} for d in self.devices.values()}
