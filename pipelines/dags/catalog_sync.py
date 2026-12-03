"""DAG da recuperação do catálogo (ADR-026, P2a, passo 5): uma vez por noite, dentro da janela do OpenMetadata.

A janela (CronJob `openmetadata-window` da plataforma) liga o OpenSearch e o OpenMetadata às 02:50 e desliga-os às 03:25
UTC. Às 03:05 o gold do dia e o `serve` já acabaram (~02:41) e a cópia do lake das 03:00 também (~1 min); esta tarefa
espera pelo OpenMetadata até 10 min e reenvia o G2 das últimas 26 h, o catálogo e o G3 dos últimos 3 dias e a release
do `LATEST_STABLE` (a lógica está em `gold.catalog_sync`, toda idempotente).

Ao contrário dos envios do silver e do gold (melhor esforço, nunca falham), esta tarefa FALHA se, dentro da janela, o
OpenMetadata não responder, ou se uma parte não for enviada: é a única forma de se ver que o catálogo ficou para trás.
Fora da janela (uma noite em falta que o Airflow corre quando volta) só envia se o OpenMetadata estiver ligado; senão
salta (skipped), sem alarme falso. Não tem retries
(depois das 03:25 o OpenMetadata já está desligado); a noite seguinte reenvia o que faltou. Sem `catchup`: uma noite
perdida não se repete, porque a seguinte cobre as mesmas 26 horas e 3 dias.
"""
import os
from datetime import datetime, timedelta, timezone

from airflow.sdk import DAG, task
from kubernetes.client import models as k8s

_IMAGE = os.environ.get("MODBUS_PIPELINES_IMAGE")
PROJECT_IMAGE = {"pod_override": k8s.V1Pod(spec=k8s.V1PodSpec(containers=[k8s.V1Container(name="base", image=_IMAGE)]))} if _IMAGE else {}

with DAG(
    "catalog_sync",
    start_date=datetime(2026, 12, 1, 3, 5, tzinfo=timezone.utc),
    schedule="5 3 * * *",
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 0},
    tags=["catalog"],
):

    @task(executor_config=PROJECT_IMAGE, execution_timeout=timedelta(minutes=18))   # acaba antes das 03:25
    def resend_to_openmetadata() -> dict:
        from airflow.sdk.exceptions import AirflowFailException, AirflowSkipException

        from gold import catalog_sync
        from silver.lake import Lake
        from silver.openmetadata import from_env

        c = from_env()
        if c is None:
            print("OPENMETADATA_URL/OPENMETADATA_TOKEN não definidos: nada a enviar neste ambiente")
            return {"skipped": True}
        now = datetime.now(timezone.utc)
        if not catalog_sync.in_window(now):
            # uma noite em falta corrida mais tarde (VM ligada à tarde, scheduler reiniciado): só envia se o OpenMetadata
            # estiver ligado (om.sh up); senão salta, sem alarme, e a próxima noite cobre as mesmas 26 h e 3 dias
            if not catalog_sync.wait_ready(c, timeout=0):
                raise AirflowSkipException(f"{now:%H:%M} UTC, fora da janela {catalog_sync.WINDOW[0]}–"
                                           f"{catalog_sync.WINDOW[1]} e o OpenMetadata desligado: a próxima noite reenvia")
        elif not catalog_sync.wait_ready(c):
            raise AirflowFailException("o OpenMetadata não respondeu em 10 min: a janela abriu? (om.sh status)")
        r = catalog_sync.sync(c, Lake.from_env(), now)
        print(f"G2: {len(r.g2_hours)} horas ({r.g2_hours[:1]}…{r.g2_hours[-1:]}); G3: {r.g3_days}; "
              f"catálogo do gold: {r.catalog_day or '-'}; release: {r.release or '-'}; governança: {r.governance or '-'}")
        if r.errors:
            raise AirflowFailException(f"partes por enviar: {r.errors}")
        return {"g2_hours": len(r.g2_hours), "g3_days": r.g3_days, "catalog_day": r.catalog_day, "release": r.release}

    resend_to_openmetadata()
