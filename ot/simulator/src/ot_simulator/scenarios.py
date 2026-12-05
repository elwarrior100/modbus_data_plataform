"""Cenários injetáveis: agendamento, ativação em execução e leitura do ficheiro YAML."""
import itertools
import threading
from dataclasses import dataclass, field
from pathlib import Path

import yaml

KINDS = ("drift", "sensor_stuck", "spike", "noise_burst", "comms_gap", "clock_skew", "power_cycle",
         "trip", "planned_stop", "maintenance", "wear", "sensor_bias")
# trip: avaria súbita (FAULT) · planned_stop: paragem planeada (STOPPED) · maintenance: manutenção (MAINTENANCE).
# Nos três o ativo fica parado; ao acabar passa por STARTING e volta a funcionar (ADR-019, D11 F5).
# wear: desgaste lento, o rendimento (ou o COP) desce sem avaria · sensor_bias: um sensor descalibra devagar.
# São a verdade conhecida das tarefas T4 e T5 do ML (ADR-027).
STOPS = ("trip", "maintenance", "planned_stop")          # por ordem de prioridade, se houver mais do que um ativo
DEFAULT_DURATION = {"spike": 3.0, "power_cycle": 10.0, "trip": 900.0}
NEEDS_DURATION = ("drift", "comms_gap", "planned_stop", "maintenance", "wear")
NEEDS_SIGNAL = ("sensor_stuck", "spike", "noise_burst", "sensor_bias")
RAMPS = ("drift", "wear")                                # `duration` é a rampa; o efeito fica até ser cancelado
WEAR_LOSS = 0.10              # wear: perda relativa do rendimento no fim da rampa (0,65 → 0,585 na bomba)
BIAS_PCT_PER_DAY = 1.0        # sensor_bias: desvio que cresce, em % do intervalo do sinal (eu_max − eu_min) por dia
FORGET_AFTER_S = 3600.0                                  # cenários acabados há mais do que isto saem da lista
JOURNAL_DAYS = 35             # o diário da verdade (GET /truth) guarda os cenários que começaram nos últimos 35 dias


class ScenarioError(ValueError):
    pass


def _number(params: dict, key: str, default: float) -> float:
    try:
        return float(params.get(key, default))
    except (TypeError, ValueError):
        raise ScenarioError(f"params.{key} tem de ser um número") from None


@dataclass
class Scenario:
    id: int
    asset: str                 # nome do ativo ou "*" para todos
    kind: str
    start: float               # relógio monotónico
    duration: float | None     # None = até ser cancelado
    params: dict = field(default_factory=dict)
    started: bool = False
    wall_start: float = 0.0    # o mesmo início em hora real (epoch), para o diário da verdade

    def truth(self) -> dict:
        """O que a validação ao vivo do ML precisa (ADR-027 passo 10): em hora real (UTC, epoch). No drift a falha
        começa no fim da rampa (`ramp_end`); `end` só se sabe quando o cenário tem duração ou `hold_s`."""
        end = self._end()
        ramp_end = self.wall_start + self.duration if self.kind in RAMPS and self.duration else None
        return {"id": self.id, "asset": self.asset, "kind": self.kind, "start": round(self.wall_start, 1),
                "ramp_end": None if ramp_end is None else round(ramp_end, 1),
                "end": None if end is None else round(self.wall_start + (end - self.start), 1),
                "params": self.params}

    def _end(self) -> float | None:
        """Fim da janela ativa. No drift e no wear, `duration` é só a rampa: a falha (ou o desgaste) mantém-se até
        ser cancelada (ou até `hold_s` depois do fim da rampa, se indicado), como uma máquina que só melhora com uma
        reparação."""
        if self.kind in RAMPS:
            hold = self.params.get("hold_s")
            return None if hold is None else self.start + self.duration + float(hold)
        return None if self.duration is None else self.start + self.duration

    def is_active(self, now: float) -> bool:
        end = self._end()
        return self.start <= now and (end is None or now < end)

    def progress(self, now: float) -> float:
        if not self.duration:
            return 0.0
        return max(0.0, min(1.0, (now - self.start) / self.duration))

    def applies_to(self, asset: str) -> bool:
        return self.asset in ("*", asset)

    def as_dict(self, now: float) -> dict:
        return {"id": self.id, "asset": self.asset, "kind": self.kind,
                "starts_in_s": round(max(0.0, self.start - now), 1),
                "duration_s": self.duration, "params": self.params,
                "active": self.is_active(now)}


class ScenarioEngine:
    def __init__(self, assets, clock):
        self._assets = set(assets) | {"*"}
        self._clock = clock
        self._items: list[Scenario] = []
        self._journal: list[Scenario] = []
        self.boot = clock.time()       # quando o processo arrancou: um reinício apaga o diário (o coletor precisa de o saber)
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def activate(self, asset, kind, duration=None, params=None, start_in=0.0) -> Scenario:
        params = dict(params or {})
        if kind not in KINDS:
            raise ScenarioError(f"cenário desconhecido: {kind}")
        if asset not in self._assets:
            raise ScenarioError(f"ativo desconhecido: {asset}")
        if kind in NEEDS_SIGNAL and "signal" not in params:
            raise ScenarioError(f"{kind} requer params.signal")
        if kind == "wear" and not 0.0 < _number(params, "loss", WEAR_LOSS) < 1.0:
            raise ScenarioError("wear: params.loss tem de estar em ]0, 1[")
        if kind == "drift" and not _number(params, "shape", 1.0) > 0.0:
            raise ScenarioError("drift: params.shape tem de ser > 0")
        if kind == "sensor_bias":
            _number(params, "pct_per_day", BIAS_PCT_PER_DAY)       # pode ser negativo: o sensor lê a menos
        if duration is None:
            duration = DEFAULT_DURATION.get(kind)
        if kind in NEEDS_DURATION and duration is None:
            raise ScenarioError(f"{kind} requer duration_s")
        with self._lock:
            item = Scenario(next(self._ids), asset, kind, self._clock.monotonic() + start_in,
                            duration, params, wall_start=self._clock.time() + start_in)
            self._items.append(item)
            horizon = self._clock.time() - JOURNAL_DAYS * 86400
            self._journal = [s for s in self._journal if s.wall_start >= horizon] + [item]
            return item

    def cancel(self, scenario_id: int) -> bool:
        with self._lock:
            before = len(self._items)
            self._items = [s for s in self._items if s.id != scenario_id]
            return len(self._items) < before

    def active(self, asset: str, now: float) -> list[Scenario]:
        with self._lock:
            # esquece os que acabaram há mais de 1 h: as avarias aleatórias (~3 por dia) ficavam na lista até o pod
            # reiniciar. A última hora fica, para o GET /scenarios mostrar o que acabou de acontecer.
            self._items = [s for s in self._items if (end := s._end()) is None or now < end + FORGET_AFTER_S]
            return [s for s in self._items if s.applies_to(asset) and s.is_active(now)]

    def journal(self) -> list[dict]:
        """Todos os cenários dos últimos JOURNAL_DAYS dias, mesmo os que já acabaram (a verdade, para o ML)."""
        with self._lock:
            return [s.truth() for s in self._journal]

    def truth(self) -> dict:
        """O diário com a hora do arranque: o que estava a decorrer antes de um reinício acabou nesse instante."""
        return {"boot": round(self.boot, 1), "now": round(self._clock.time(), 1), "items": self.journal()}

    def listing(self) -> list[dict]:
        now = self._clock.monotonic()
        with self._lock:
            return [s.as_dict(now) for s in self._items]

    def load_file(self, path: str | Path) -> int:
        data = yaml.safe_load(Path(path).read_text()) or {}
        entries = data.get("scenarios", [])
        for entry in entries:
            self.activate(entry["asset"], entry["kind"], entry.get("duration_s"),
                          entry.get("params"), start_in=float(entry.get("start_s", 0)))
        return len(entries)
