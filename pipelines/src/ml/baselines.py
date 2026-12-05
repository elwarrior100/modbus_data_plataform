"""Os baselines do ADR-027 §2 e as métricas com que tudo (baselines e, no passo 7, modelos) é medido.

Limiares escolhidos "da mesma forma" para todos (§2): o mais baixo que, nos dados de TREINO (só o passado da ronda),
dá no máximo o orçamento de avisos falsos — 1 por ativo e por semana (T1), 1 por ativo e por mês (T4), 1 por sensor e
por mês (T5). Uma hora (T1) ou um dia (T4) com aviso conta como um aviso: contar por hora é mais severo do que por
episódio, e é igual para o baseline e para o modelo.
"""
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta


def threshold_for_budget(negatives: list[float], allowed: int) -> float:
    """O limiar `thr` mais baixo tal que, com a regra "aviso se score > thr", no máximo `allowed` dos `negatives`
    (os scores dos casos sem evento) dão aviso. Sem negativos suficientes para gastar o orçamento: −∞ (avisa sempre)."""
    ordered = sorted((s for s in negatives if s is not None and not math.isnan(s)), reverse=True)
    if allowed >= len(ordered):
        return -math.inf
    return ordered[allowed]


@dataclass
class EventResult:
    events: int = 0
    caught: int = 0
    lead: list[float] = field(default_factory=list)        # antecedência (T1, horas) ou atraso (T4/T5, dias)
    false_alarms: int = 0
    negative_units: float = 0.0                             # semanas (T1) ou meses (T4/T5) sem evento, no teste
    per_event: list[dict] = field(default_factory=list)

    @property
    def recall(self) -> float:
        return self.caught / self.events if self.events else float("nan")

    @property
    def false_rate(self) -> float:
        return self.false_alarms / self.negative_units if self.negative_units else float("nan")

    @property
    def mean_lead(self) -> float:
        return sum(self.lead) / len(self.lead) if self.lead else float("nan")

    def add(self, other: "EventResult") -> None:
        self.events += other.events
        self.caught += other.caught
        self.lead += other.lead
        self.false_alarms += other.false_alarms
        self.negative_units += other.negative_units
        self.per_event += other.per_event


def t1_evaluate(rows: list[dict], alarm: dict[datetime, bool]) -> EventResult:
    """T1 por evento (§2): um evento (uma avaria por drift, `t1_event`) é apanhado se alguma hora elegível com a sua
    etiqueta positiva tiver aviso; a antecedência é do aviso mais cedo até à falha (horas). Alarme falso: aviso numa
    hora elegível, negativa e que não está em `t1_ignore`. `rows`: as linhas de teste (features + etiquetas)."""
    r = EventResult()
    first: dict[datetime, datetime] = {}
    events = set()
    negative_hours = 0
    for row in rows:
        if not row["t1_eligible"]:
            continue
        fired = alarm.get(row["hour_utc"], False)
        if row["t1_label"]:
            events.add(row["t1_event"])
            if fired and (row["t1_event"] not in first or row["as_of"] < first[row["t1_event"]]):
                first[row["t1_event"]] = row["as_of"]
        elif not row["t1_ignore"]:
            negative_hours += 1
            r.false_alarms += fired
    r.events, r.caught = len(events), len(first)
    r.lead = [(e - first[e]).total_seconds() / 3600 for e in sorted(first)]
    r.negative_units = negative_hours / 168
    r.per_event = [{"event": e.isoformat(), "caught": e in first,
                    "lead_h": round((e - first[e]).total_seconds() / 3600, 2) if e in first else None} for e in sorted(events)]
    return r


def episode_evaluate(days: list[tuple[datetime, bool, bool]], episodes: list[tuple[datetime, datetime]],
                     unit_days: float = 30.0) -> EventResult:
    """T4/T5 por episódio: `days` = (instante da decisão, aviso?, conta como negativo?) por dia ou hora de teste;
    `episodes` = (início, fim) dos episódios verdadeiros. Atraso = dias do início ao primeiro aviso dentro do episódio;
    um episódio sem aviso é falhado. Aviso falso: aviso num instante negativo. Taxa por `unit_days` (30 = por mês)."""
    r = EventResult()
    span = 0.0
    if days:
        ordered = sorted(t for t, _, _ in days)
        step = min((b - a for a, b in zip(ordered, ordered[1:]) if b > a), default=timedelta(days=1))
        span = sum(1 for _, _, neg in days if neg) * step.total_seconds() / 86400
    r.false_alarms = sum(1 for _, fired, neg in days if fired and neg)
    r.negative_units = span / unit_days
    for start, end in episodes:
        hits = sorted(t for t, fired, _ in days if fired and start < t <= end)
        r.events += 1
        if hits:
            r.caught += 1
            r.lead.append((hits[0] - start).total_seconds() / 86400)
        r.per_event.append({"start": start.isoformat(), "end": end.isoformat(), "caught": bool(hits),
                            "delay_d": round((hits[0] - start).total_seconds() / 86400, 2) if hits else None})
    return r


def mae(pairs: list[tuple[float, float]]) -> float:
    pairs = [(p, y) for p, y in pairs if p is not None and y is not None]
    return sum(abs(p - y) for p, y in pairs) / len(pairs) if pairs else float("nan")
