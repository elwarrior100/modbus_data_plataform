"""Bronze atrasado (ADR-031): refazer sozinho as horas cuja silver já foi escrita quando chegou mais bronze.

O bronze é particionado pela hora de receção (`ingest_ts`) e a silver da hora H corre às H+1:25. Se o writer ou o lakeFS
pararam à volta da hora certa, chegam ao `main` ficheiros de bronze da hora H DEPOIS de a silver de H ter sido escrita.
Antes disto, nada os levava para a silver (o CronJob `silver-freshness` só os detetava).

Critério (ADR-019 D8): a atestação G2 que está no `main` regista o `bronze_commit`, o commit de onde a silver leu o
bronze. Uma hora está **atrasada** quando a lista de ficheiros de bronze (caminho → checksum) no `main` de agora tem
ficheiros que não estavam nesse commit. É exato (não depende de relógios nem de `mtime`) e não precisa de nada novo na
atestação. Só se repara quando o bronze **cresceu** (só ficheiros a mais, os antigos iguais): o writer só acrescenta
ficheiros; um ficheiro que mudou ou desapareceu não é um atraso, é outra coisa, e refazer a silver aí podia perder
linhas. Esses casos ficam num aviso, para uma pessoa ver.

O que NÃO se faz aqui:
- uma hora com bronze e sem silver (um buraco) não é um atraso: é uma hora que falhou, e o Airflow (catchup, clear) e o
  alarme `silver_gap_hours` tratam dela;
- uma hora cuja reparação o G2 já recusou com este mesmo bronze não se tenta outra vez (cada tentativa criava mais um
  branch `autopsy-…`); volta a tentar-se se chegar ainda mais bronze;
- o gold não se refaz (as releases são imutáveis): diz-se que dias de gold foram feitos com a silver antiga (ADR-031).
"""
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .lake import MISSING
from .run import GateFailed, partition, run_hour

log = logging.getLogger(__name__)

WINDOW_HOURS = 48          # as mesmas 48 h fechadas que o silver-freshness vê
MAX_REPAIRS = 3            # teto por corrida: a hora corrente não pode esperar por um dia inteiro de reparações


@dataclass
class RepairReport:
    late: list[str] = field(default_factory=list)              # horas atrasadas encontradas (AAAA-MM-DDTHH)
    repaired: list[str] = field(default_factory=list)          # refeitas e juntadas ao main
    pending: list[str] = field(default_factory=list)           # acima do teto: ficam para a corrida seguinte
    refused: list[str] = field(default_factory=list)           # o G2 recusou a reparação NESTA corrida
    already_refused: list[str] = field(default_factory=list)   # recusada numa corrida anterior com o mesmo bronze: saltada
    not_growth: list[str] = field(default_factory=list)        # o bronze mudou sem só crescer: não se repara sozinho
    gold_stale: dict[str, list[str]] = field(default_factory=dict)   # hora reparada → dias de gold feitos com a silver antiga

    def as_dict(self) -> dict:
        return {"late": self.late, "repaired": self.repaired, "pending": self.pending, "refused": self.refused,
                "already_refused": self.already_refused, "not_growth": self.not_growth, "gold_stale": self.gold_stale}


def _label(hour: datetime) -> str:
    dt, hh = partition(hour)
    return f"{dt}T{hh}"


def _bronze(lake, ref: str, hour: datetime) -> dict[str, str]:
    dt, hh = partition(hour)
    return {p: c for p, c in lake.checksums(ref, f"bronze/dt={dt}/hour={hh}/").items() if p.endswith(".parquet")}


def _g2_path(hour: datetime) -> str:
    dt, hh = partition(hour)
    return f"_gates/g2/dt={dt}/hour={hh}.json"


def _silver_path(hour: datetime) -> str:
    dt, hh = partition(hour)
    return f"silver/dt={dt}/hour={hh}/data.parquet"


def _grew(before: dict[str, str], now: dict[str, str]) -> bool:
    """Só cresceu: tudo o que estava continua igual, e há ficheiros novos."""
    return len(now) > len(before) and all(now.get(p) == c for p, c in before.items())


def find_late_hours(lake, before: datetime, *, target: str = "main", window: int = WINDOW_HOURS) -> tuple[list[datetime], list[datetime]]:
    """As horas fechadas de [before − window, before − 1 h] com silver no `target` e bronze que mudou depois dela.
    Devolve (atrasadas = o bronze só cresceu, por ordem da mais antiga; outras mudanças, que não se reparam sozinhas).
    Tudo se lê de um commit fixo do `target`. Pedidos: 2 listagens por dia da janela, e, por hora com silver, 1 leitura
    da atestação + 1 listagem do bronze no commit antigo."""
    before = before.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    commit = lake.resolve(target)
    hours = [before - timedelta(hours=h) for h in range(window, 0, -1)]
    bronze_now, gates = {}, set()
    for day in sorted({partition(h)[0] for h in hours}):
        bronze_now.update({p: c for p, c in lake.checksums(commit, f"bronze/dt={day}/").items() if p.endswith(".parquet")})
        gates.update(lake.list(commit, f"_gates/g2/dt={day}/"))
    late, other = [], []
    for hour in hours:
        dt, hh = partition(hour)
        prefix = f"bronze/dt={dt}/hour={hh}/"
        now = {p: c for p, c in bronze_now.items() if p.startswith(prefix)}
        if not now or _g2_path(hour) not in gates:     # sem bronze, ou sem silver (um buraco, não um atraso)
            continue
        bronze_commit = json.loads(lake.read(commit, _g2_path(hour))).get("bronze_commit")
        if not bronze_commit:                           # silver anterior ao T1 (ADR-019): não há com que comparar
            log.info("silver de %s sem bronze_commit na atestação: não se sabe se está atrasada", _label(hour))
            continue
        then = _bronze(lake, bronze_commit, hour)
        if now == then:
            continue
        (late if _grew(then, now) else other).append(hour)
    return late, other


def _already_refused(lake, hour: datetime, branches: list[str], bronze_now: dict[str, str]) -> bool:
    """O G2 já recusou esta hora com exatamente este bronze? (o branch silver-D-H, ou a autópsia dele, com um "fail" cujo
    bronze_commit tem a mesma lista de ficheiros que o main agora). Se sim, tentar outra vez dava o mesmo "não"."""
    dt, hh = partition(hour)
    name = f"silver-{dt}-{hh}"
    for branch in (b for b in branches if b == name or b.startswith(f"autopsy-{name}-")):
        try:
            att = json.loads(lake.read(branch, _g2_path(hour)))
        except MISSING:
            continue
        if att.get("status") == "fail" and att.get("bronze_commit") and _bronze(lake, att["bronze_commit"], hour) == bronze_now:
            return True
    return False


def _gold_days(lake, hour: datetime, target: str) -> dict[str, str]:
    """Os dias de gold já feitos que leram a silver desta hora: dia → checksum da silver que o G3 atestou. A janela de um
    dia vai de D−1 23h a D+1 01h (gold.build.silver_window), por isso uma hora entra no gold de D−1, D ou D+1; em vez de
    repetir a regra, pergunta-se à atestação G3 de cada um se leu esta partição."""
    path, out = _silver_path(hour), {}
    for d in (hour.date() - timedelta(days=1), hour.date(), hour.date() + timedelta(days=1)):
        try:
            att = json.loads(lake.read(target, f"_gates/g3/dt={d.isoformat()}.json"))
        except MISSING:                                  # o gold desse dia ainda não foi feito: vai ler a silver nova
            continue
        part = att.get("inputs", {}).get("silver_partitions", {}).get(path)
        if part:
            out[d.isoformat()] = part.get("checksum", "")
    return out


def repair_late_hours(lake, before: datetime, *, target: str = "main", limit: int = MAX_REPAIRS,
                      window: int = WINDOW_HOURS, run=run_hour) -> RepairReport:
    """Refaz até `limit` horas atrasadas (as mais antigas primeiro: são as que saem primeiro da janela), cada uma com o
    `run_hour` de sempre (branch → transform → G2 → merge; idempotente). Uma recusa do G2 numa hora não impede as outras."""
    late, other = find_late_hours(lake, before, target=target, window=window)
    report = RepairReport(late=[_label(h) for h in late], not_growth=[_label(h) for h in other])
    for hour in other:
        log.warning("o bronze de %s mudou depois da silver sem ser só ficheiros novos: não se repara sozinho", _label(hour))
    branches = lake.branch_names()
    todo = []
    for hour in late:
        if _already_refused(lake, hour, branches, _bronze(lake, target, hour)):
            report.already_refused.append(_label(hour))
        else:
            todo.append(hour)
    report.pending = [_label(h) for h in todo[limit:]]
    for hour in todo[:limit]:
        gold = _gold_days(lake, hour, target)
        metadata = {"late_repair": "true"}
        if gold:
            metadata["gold_days_from_old_silver"] = ",".join(sorted(gold))
        try:
            run(lake, hour, target=target, metadata=metadata)
        except GateFailed as error:
            log.warning("reparação de %s recusada pelo G2: %s", _label(hour), error)
            report.refused.append(_label(hour))
            continue
        report.repaired.append(_label(hour))
        new = lake.checksum(target, _silver_path(hour))
        stale = sorted(d for d, old in gold.items() if old != new)
        if stale:
            report.gold_stale[_label(hour)] = stale
            log.warning("GOLD DESATUALIZADO: a silver de %s foi corrigida, mas o gold de %s (e a release, imutável) foi "
                        "feito com a silver antiga (ADR-031)", _label(hour), ", ".join(stale))
    if report.pending:
        log.warning("horas atrasadas acima do teto (%d por corrida), ficam para a seguinte: %s", limit, report.pending)
    return report
