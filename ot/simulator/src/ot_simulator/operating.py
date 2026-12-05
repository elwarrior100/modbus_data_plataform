"""Ponto de funcionamento variável (ADR-027, passo 2b): o "ruído normal" de uma fábrica.

Sem isto, fora dos cenários, a fábrica simulada estava sempre no mesmo ponto: o rendimento da bomba era 0,650 todos os
dias e a vibração 2,50 ± 0,01 de média horária. Os baselines do ML ficavam degenerados: um limiar fixo apanhava tudo à
primeira (o T1 e o T4 quase perfeitos), e "o modelo bate o baseline" deixava de dizer alguma coisa.

O que muda, com o modo variável ligado (`Plant(..., variable=True)`):
- CARGA por ativo, entre 0,55 e 1,0 do nominal: um nível por dia (mais baixo ao fim de semana), um alvo por turno à
  volta desse nível, uma passagem suave entre turnos (constante de tempo de 15 min) e uma pequena vagueação contínua;
- AMBIENTE partilhado: estação do ano (mais frio em janeiro), dia e noite, e "tempo" que muda devagar. As temperaturas
  dos ativos partem dele; o COP do chiller piora com o calor;
- a FÍSICA segue a carga: o rendimento da bomba tem uma curva com o melhor ponto a 85 % do caudal; o do motor desce
  com pouca carga; o COP do chiller depende da carga parcial e do ambiente; a vibração depende da carga ou da
  velocidade;
- SOBRESSALTOS benignos: um arranque dá vibração a mais durante uns minutos, e de vez em quando (≈ 1 a cada 2 dias a
  funcionar) há um episódio de 15–90 min com +1 a +3 mm/s (cavitação, um tubo a vibrar) que não acaba em avaria.

Os valores nominais do `spec.py` continuam a ser os da carga 1,0 a 25 °C: com carga 1 e ambiente 25 as funções daqui
dão exatamente os nominais. Os números são plausíveis, não de um fabricante.
"""
import math
import random
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .spec import MOTOR_EFFICIENCY, PUMP_EFFICIENCY

# --- carga ---------------------------------------------------------------------------------------------------------
LOAD_MIN, LOAD_MAX = 0.55, 1.0
WEEKDAY_LEVEL = (0.70, 1.00)        # nível do dia (seg–sex), sorteado uniforme
WEEKEND_LEVEL = (0.55, 0.80)        # sábado e domingo trabalha-se menos
SHIFT_SPREAD = 0.12                 # cada turno: o nível do dia ± isto
LOAD_TAU_S = 900.0                  # a carga aproxima-se do alvo do turno com esta constante de tempo
WANDER_SD, WANDER_TAU_S = 0.03, 1800.0   # vagueação (Ornstein–Uhlenbeck) à volta do alvo
DEFAULT_SHIFTS = (time(6), time(14), time(22))

# --- ambiente (Lisboa, °C) -----------------------------------------------------------------------------------------
AMBIENT_MEAN, AMBIENT_SEASON, AMBIENT_DAILY = 17.0, 5.0, 3.0
COLDEST_DAY = 19                    # dias depois de 1 de janeiro
WEATHER_SD, WEATHER_TAU_S = 1.5, 2 * 86400.0
NOMINAL_AMBIENT = 25.0              # o ambiente a que os nominais do spec.py correspondem (= AMBIENT do spec)

# --- sobressaltos --------------------------------------------------------------------------------------------------
BUMP_RATE_PER_DAY = 0.5             # episódios por ativo e por dia a funcionar
BUMP_MINUTES = (15.0, 90.0)
BUMP_MM_S = {"PUMP-01": (1.0, 3.0), "MOTOR-01": (0.8, 2.5)}
START_VIBRATION, START_TAU_S = 0.6, 120.0   # ao arrancar: vibração × (1 + 0,6 · e^(−t/120 s))


def _ou(x: float, mean: float, sd: float, tau: float, dt: float, rng: random.Random) -> float:
    """Um passo exato de um processo de Ornstein–Uhlenbeck (serve para qualquer dt: 0,1 s ao vivo, 30 s no histórico)."""
    a = math.exp(-dt / tau)
    return mean + (x - mean) * a + sd * math.sqrt(1.0 - a * a) * rng.gauss(0.0, 1.0)


class Weather:
    """O ambiente da fábrica, partilhado pelos ativos."""

    def __init__(self, rng: random.Random):
        self.rng = rng
        self._wall: float | None = None
        self._offset = 0.0
        self.value = NOMINAL_AMBIENT

    def update(self, wall: float) -> float:
        if self._wall is not None and wall <= self._wall:
            return self.value                      # já atualizado neste instante (os três ativos chamam)
        if self._wall is not None:
            self._offset = _ou(self._offset, 0.0, WEATHER_SD, WEATHER_TAU_S, wall - self._wall, self.rng)
        self._wall = wall
        days = wall / 86400.0                      # o dia do ano sai do resto: 1970 a 2026 acumula < 1 dia de erro
        season = -AMBIENT_SEASON * math.cos(2 * math.pi * ((days % 365.2425) - COLDEST_DAY) / 365.2425)
        daily = AMBIENT_DAILY * math.sin(2 * math.pi * ((days % 1.0) * 24.0 - 9.0) / 24.0)   # máximo às 15 h UTC
        self.value = AMBIENT_MEAN + season + daily + self._offset
        return self.value


class Load:
    """A carga de um ativo (fração do nominal)."""

    def __init__(self, rng: random.Random, tz: ZoneInfo | None, shifts: tuple[time, ...] | None):
        self.rng, self.tz = rng, tz or ZoneInfo("UTC")
        self.shifts = tuple(sorted(shifts or DEFAULT_SHIFTS))
        self._next_shift = -math.inf
        self._day = None
        self._level = 1.0
        self.target = None
        self._wander = 0.0
        self._wall: float | None = None
        self.value = 1.0

    def _new_shift(self, wall: float) -> None:
        local = datetime.fromtimestamp(wall, self.tz)
        starts = [datetime.combine(local.date() + timedelta(days=d), s, self.tz) for d in (-1, 0, 1) for s in self.shifts]
        current = max(s for s in starts if s <= local)
        self._next_shift = min(s for s in starts if s > local).timestamp()
        if current.date() != self._day:            # o turno da noite pertence ao dia em que começa (como no plano)
            self._day = current.date()
            self._level = self.rng.uniform(*(WEEKEND_LEVEL if current.weekday() >= 5 else WEEKDAY_LEVEL))
        self.target = min(LOAD_MAX, max(LOAD_MIN, self._level + self.rng.uniform(-SHIFT_SPREAD, SHIFT_SPREAD)))

    def update(self, wall: float) -> float:
        if wall >= self._next_shift:
            self._new_shift(wall)
        if self._wall is None:
            self.value = self.target               # no arranque do simulador, já no alvo
        else:
            dt = max(0.0, wall - self._wall)
            self.value = self.target + (self.value - self.target) * math.exp(-dt / LOAD_TAU_S)
            self._wander = _ou(self._wander, 0.0, WANDER_SD, WANDER_TAU_S, dt, self.rng)
        self._wall = wall
        return min(LOAD_MAX, max(LOAD_MIN, self.value + self._wander))


# --- a física em função da carga (L) e do ambiente (amb) ------------------------------------------------------------
PUMP_BEP, PUMP_CURVE = 0.85, 1.5    # rendimento: melhor ponto a 85 % do caudal; cai (L − 0,85)² × 1,5


def pump_efficiency(load: float) -> float:
    shape = lambda x: 1.0 - PUMP_CURVE * (x - PUMP_BEP) ** 2     # noqa: E731
    return PUMP_EFFICIENCY * shape(load) / shape(1.0)


def pump_head_bar(load: float) -> float:
    """Pressão diferencial: a curva da bomba sobe um pouco quando o caudal desce (válvula mais fechada)."""
    return 2.7 * (1.15 - 0.15 * load * load)


def _pump_power(load: float) -> float:
    return 220.0 * load * pump_head_bar(load) / 36.0 / pump_efficiency(load)


MOTOR_CURVE = 0.6                   # rendimento: 0,93 × (1 − 0,6 × (1 − fração da potência)²)


def motor_speed_frac(load: float) -> float:
    return 0.6 + 0.4 * load         # variador de velocidade


def motor_torque_frac(load: float) -> float:
    return 0.4 + 0.6 * load


def motor_efficiency(power_frac: float) -> float:
    return MOTOR_EFFICIENCY * (1.0 - MOTOR_CURVE * (1.0 - power_frac) ** 2)


def _motor_electric_frac(load: float) -> float:
    pf = motor_speed_frac(load) * motor_torque_frac(load)
    return pf * MOTOR_EFFICIENCY / motor_efficiency(pf)


CHILLER_DT = 5.0                    # ΔT nominal da água gelada (°C)
CHILLER_COP, CHILLER_PLR_BEST = 5.0, 0.85
CHILLER_AMBIENT_COP = 0.006         # o COP perde 0,6 % por °C de ambiente acima de 25


def chiller_dt(load: float, amb: float) -> float:
    """A carga de frio segue a produção e o calor lá fora."""
    return CHILLER_DT * (0.6 + 0.4 * load + 0.012 * (amb - NOMINAL_AMBIENT))


def chiller_cop(dt: float, amb: float) -> float:
    plr = dt / CHILLER_DT
    shape = lambda x: 1.0 - 0.5 * (x - CHILLER_PLR_BEST) ** 2     # noqa: E731
    return CHILLER_COP * shape(plr) / shape(1.0) * (1.0 - CHILLER_AMBIENT_COP * (amb - NOMINAL_AMBIENT))


def targets(asset: str, load: float, amb: float) -> dict[str, float]:
    """O valor de cada sinal (não derivado) a funcionar, sem ruído, neste ponto de funcionamento."""
    if asset == "PUMP-01":
        return {"flow_rate": 220.0 * load,
                "outlet_pressure": 2.3 + pump_head_bar(load),
                "motor_current": 42.0 * _pump_power(load) / _pump_power(1.0),
                "bearing_temp": amb + 30.0 * (0.6 + 0.4 * load),
                "vibration_rms": 2.5 * (0.75 + 0.25 * load + 2.0 * (load - PUMP_BEP) ** 2 - 2.0 * (1 - PUMP_BEP) ** 2)}
    if asset == "MOTOR-01":
        el = _motor_electric_frac(load)
        return {"speed_rpm": 1480.0 * motor_speed_frac(load),
                "torque": 180.0 * motor_torque_frac(load),
                "current": 40.0 * (0.3 + 0.7 * el),
                "winding_temp": amb + 50.0 * (0.4 + 0.6 * el * el),
                "vibration_rms": 2.0 * (0.5 + 0.5 * motor_speed_frac(load) ** 2)}
    if asset == "CHILLER-01":
        return {"inlet_temp": 7.0 + chiller_dt(load, amb), "outlet_temp": 7.0, "chw_flow": 103.0, "ambient_temp": amb}
    return {}


# Potências calculadas a partir dos valores VERDADEIROS (v) e do ponto de funcionamento (o rendimento depende dele).
def _pump_kw(v, load, ambient):
    return v["flow_rate"] * (v["outlet_pressure"] - v["inlet_pressure"]) / 36.0 / pump_efficiency(load)


def _motor_kw(v, load, ambient):
    mech = v["torque"] * v["speed_rpm"] * 2 * math.pi / 60.0 / 1000.0
    return mech / motor_efficiency(max(0.05, v["torque"] / 180.0 * v["speed_rpm"] / 1480.0))


def _chiller_kw(v, load, ambient):
    dt = max(0.0, v["inlet_temp"] - v["outlet_temp"])
    return v["chw_flow"] * 4.19 * dt / 3.6 / chiller_cop(dt, ambient)


DERIVED = {("PUMP-01", "power_kw"): _pump_kw, ("MOTOR-01", "power_kw"): _motor_kw,
           ("CHILLER-01", "power_kw"): _chiller_kw}


class Bumps:
    """Os episódios de vibração benignos de um ativo (processo de Poisson enquanto funciona)."""

    def __init__(self, rng: random.Random, asset: str):
        self.rng, self.range = rng, BUMP_MM_S.get(asset)
        self._episode: tuple[float, float, float] | None = None      # (início, duração, amplitude)

    def extra(self, wall: float, dt: float, running: bool) -> float:
        if self.range is None:
            return 0.0
        if self._episode and wall >= self._episode[0] + self._episode[1]:
            self._episode = None
        if self._episode is None and running and self.rng.random() < BUMP_RATE_PER_DAY * dt / 86400.0:
            self._episode = (wall, self.rng.uniform(*BUMP_MINUTES) * 60.0, self.rng.uniform(*self.range))
        if self._episode is None or not running:
            return 0.0
        start, duration, amplitude = self._episode
        return amplitude * math.sin(math.pi * (wall - start) / duration)   # sobe e desce (meia onda)
