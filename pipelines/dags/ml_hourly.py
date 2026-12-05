"""DAG da inferência do ML: uma execução por hora (ADR-027, passo 8, I1).

Corre ao minuto 40 e trata a hora que FECHOU (logical_date − 1 h): a silver dessa hora fica no `main` às :25 (a DAG
silver_hourly), e ficam 15 min de margem. Calcula o gold provisório do dia (o mesmo código do gold diário, em memória),
as features do treino e as previsões dos modelos APROVADOS (ml/registry.py) — T1, o risco de avaria nas próximas 6 h,
e T2, a temperatura da hora seguinte — e grava-as em `serving.ml.predictions` (o Superset lê daí).

`catchup=False`: uma previsão para "as próximas 6 h" de há três dias já não serve a ninguém; se o Airflow esteve
parado, retoma na hora atual. Sem modelo aprovado, a tarefa termina sem fazer nada (não é uma falha).
A lógica está toda em `ml.live.run_hour`, que é idempotente: repetir uma hora substitui as linhas dela.
"""
from datetime import datetime, timedelta, timezone

from airflow.sdk import DAG, task

# Each task runs in this project's own image (Airflow + the `silver`, `gold` and `ml` packages), published by CI and
# chosen in the platform repository (MODBUS_PIPELINES_IMAGE). The DAG file itself comes from git (DAG bundle).
import os

from kubernetes.client import models as k8s

_IMAGE = os.environ.get("MODBUS_PIPELINES_IMAGE")
PROJECT_IMAGE = {"pod_override": k8s.V1Pod(spec=k8s.V1PodSpec(containers=[k8s.V1Container(name="base", image=_IMAGE)]))} if _IMAGE else {}

with DAG(
    "ml_hourly",
    start_date=datetime(2026, 12, 5, tzinfo=timezone.utc),
    schedule="40 * * * *",
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 1, "retry_delay": timedelta(minutes=5)},
    tags=["ml"],
):

    @task(executor_config=PROJECT_IMAGE)
    def predict(logical_date=None) -> dict:
        from ml.live import run_hour
        from silver.lake import Lake

        from ml.validation import collect

        closed_hour = logical_date.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        r = run_hour(Lake.from_env(), closed_hour)
        truth = collect()            # o diário da verdade do simulador → ml.truth (passo 10; melhor esforço)
        print(r.hour, "provisório:", r.provisional_days, "saltado:", r.skipped)
        return {"hour": r.hour, "skipped": r.skipped, "provisional": r.provisional_days, "rows": len(r.rows),
                "alarms": sum(1 for x in r.rows if x.get("alarm")), "truth": truth}

    predict()
