"""Recuperação do catálogo (ADR-026, P2a, passo 5): o OpenMetadata deixa de ter de estar ligado no momento certo.

Com a P2a, o OpenMetadata e o OpenSearch só estão ligados numa janela por noite (02:50–03:25 UTC). Os envios do
`silver_hourly` (G2, de hora a hora) e do `gold_daily` (catálogo, G3 e release, às 02:40) continuam a ser tentados,
mas fora da janela falham em melhor esforço. Esta tarefa corre dentro da janela (DAG `catalog_sync`, 03:05) e reenvia
a partir do lakeFS, que é a fonte da verdade:
- o catálogo da silver e o resultado do G2 de cada hora das últimas `G2_HOURS` horas (as atestações `_gates/g2/…`);
- o catálogo do gold (do dia mais recente) e o resultado do G3 dos últimos `G3_DAYS` dias (`_gates/g3/…`);
- a release para onde o `LATEST_STABLE` aponta, nas propriedades das tabelas do gold (cobre rollbacks fora da janela);
- a governança (gold/governance.py): owners, glossário com os termos ligados às colunas, classificação, e a camada de
  BI (a base serving e o dashboard do Superset) com a linhagem até ao dashboard.
Tudo idempotente: um resultado que já lá está é atualizado (409 → PATCH, em `push_g2`/`push_g3`), por isso reenviar
um dia já enviado não duplica nada. 26 horas e 3 dias dão folga a uma noite em que a janela falhe (a seguinte apanha).
"""
import json
import logging
import time
import urllib.error
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from silver import openmetadata as silver_om

from . import openmetadata as gold_om
from . import release
from .build import gold_path

log = logging.getLogger(__name__)
UTC = timezone.utc

G2_HOURS = 26                # as 24 horas do dia anterior, mais folga
G3_DAYS = 3                  # dias de gold reenviados (um reprocessamento recente também fica certo)
WAIT_SECONDS = 600           # o OpenMetadata arranca a frio em ~2–4 min (ADR-026 §2); espera-se até 10
# A janela do OpenMetadata (UTC), a mesma do CronJob `openmetadata-window` da plataforma. Só serve para decidir se vale a
# pena esperar: com `catchup=False` o Airflow corre na mesma a última noite em falta quando volta (a VM local ligada à
# tarde, um scheduler reiniciado); fora da janela, com o OpenMetadata desligado, isso salta em vez de falhar.
WINDOW = ("02:50", "03:25")
_ERRORS = (urllib.error.URLError, OSError, ValueError, KeyError)


def in_window(now: datetime) -> bool:
    return WINDOW[0] <= now.astimezone(UTC).strftime("%H:%M") < WINDOW[1]


@dataclass
class SyncResult:
    g2_hours: list[str] = field(default_factory=list)
    g3_days: list[str] = field(default_factory=list)
    catalog_day: str = ""
    release: str = ""
    governance: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def wait_ready(c, timeout: float = WAIT_SECONDS, *, sleep=time.sleep, clock=time.monotonic) -> bool:
    """Espera que o OpenMetadata responda (com o token do bot). False se não responder dentro do prazo."""
    deadline = clock() + timeout
    while True:
        try:
            c.get("/system/version")
            return True
        except _ERRORS as error:
            if clock() >= deadline:
                log.warning("OpenMetadata não respondeu em %.0f s (%s)", timeout, error)
                return False
            sleep(15)


def g2_attestations(lake, ref: str, now: datetime, hours: int = G2_HOURS) -> list[str]:
    """As atestações do G2 no `ref` das horas em [now − hours, now), da mais antiga à mais recente."""
    start = (now - timedelta(hours=hours)).replace(minute=0, second=0, microsecond=0)
    wanted = {f"_gates/g2/dt={h:%Y-%m-%d}/hour={h:%H}.json"
              for h in (start + timedelta(hours=i) for i in range(hours + 1)) if h < now}
    days = sorted({p.split("/")[2] for p in wanted})
    present = {p for d in days for p in lake.list(ref, f"_gates/g2/{d}/")}
    return sorted(wanted & present)


def g3_days(lake, ref: str, today: date, days: int = G3_DAYS) -> list[date]:
    """Os dias, entre os `days` anteriores a `today`, com atestação do G3 no `ref` (só os que entraram no main)."""
    present = set(lake.list(ref, "_gates/g3/"))
    out = [today - timedelta(days=i) for i in range(days, 0, -1)]
    return [d for d in out if f"_gates/g3/dt={d.isoformat()}.json" in present]


def sync(c, lake, now: datetime, *, ref: str = "main", hours: int = G2_HOURS, days: int = G3_DAYS) -> SyncResult:
    """Reenvia ao OpenMetadata o que o lakeFS tem. Cada parte é independente: um erro numa fica em `errors` e as
    outras seguem (quem chama decide se isso falha a tarefa)."""
    r = SyncResult()
    try:
        silver_om.ensure_catalog(c)
        for path in g2_attestations(lake, ref, now, hours):
            doc = json.loads(lake.read(ref, path))
            hour = datetime.strptime(doc["partition"], "%Y-%m-%dT%H").replace(tzinfo=UTC)
            silver_om.push_g2(c, hour, silver_om.report_from_attestation(doc))
            r.g2_hours.append(doc["partition"])
    except _ERRORS as error:
        r.errors.append(f"G2: {error}")
    try:
        gold_days = g3_days(lake, ref, now.date(), days)
        if gold_days:
            latest = gold_days[-1]
            if gold_path("fact_tag_hour", latest) in set(lake.list(ref, "gold/fact_tag_hour/")):
                gold_om.ensure_catalog(c, lake, ref, latest)          # colunas lidas do parquet do dia mais recente
                r.catalog_day = latest.isoformat()
            for d in gold_days:
                gold_om.push_g3(c, d, json.loads(lake.read(ref, f"_gates/g3/dt={d.isoformat()}.json")))
                r.g3_days.append(d.isoformat())
    except _ERRORS as error:
        r.errors.append(f"G3: {error}")
    try:
        tag = release.current(lake, ref)
        if tag:
            gold_om.set_release(c, tag, dict(lake.tags(release.PREFIX))[tag])
            r.release = tag
    except _ERRORS as error:
        r.errors.append(f"release: {error}")
    try:                                        # owners, glossário, classificação e a camada de BI (gold/governance.py)
        from .governance import ensure_governance
        r.governance = ensure_governance(c)
    except _ERRORS as error:
        r.errors.append(f"governança: {error}")
    return r
