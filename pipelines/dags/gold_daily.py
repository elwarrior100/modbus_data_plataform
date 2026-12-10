"""DAG do gold: uma execução por dia UTC (ADR-019, D5: C1).

Corre às 02:40 UTC e trata o dia que FECHOU (logical_date − 1 dia). Porquê 02:40: o gold de D lê a silver até à
partição D+1 01h (as leituras de D que chegam depois da meia-noite), e essa fica no main às 01:25 + a duração; às 02:40
já lá está com folga. Não coincide com nada pesado: a silver às :25, a cópia às 03:00, a limpeza às 03:30.

`max_active_runs=1` e `catchup=True`: os dias correm um de cada vez e **por ordem**, o que importa aqui (o gold de D usa
o gold de D−1 para o estado inicial dos sinais que só se escrevem ao mudar, e para os turnos que atravessam a meia-noite).
A lógica está toda em `gold.run.run_day`, que é idempotente: repetir um dia é seguro.

Depois do gold: o catálogo no OpenMetadata (M1); numa tarefa à parte (`release`), a release (tag + manifest +
`LATEST_STABLE`, ADR-019 D7/D9); e, noutra (`serve`), a cópia das releases para o Postgres do BI (ADR-022, S1). E
(`ml_predictions`) as previsões do ML do dia, do Postgres para o lakeFS (ADR-027 passo 8).

    silver_to_gold  >>  release  >>  [serve, ml_predictions]

A release é uma tarefa própria (I6) para que os retries de uma não repitam a outra: se a tag falhar, repete-se só a
release (que reutiliza o manifest que ficou sem tag), sem refazer o gold.
"""
from datetime import datetime, timedelta, timezone

from airflow.sdk import DAG, task

# Each task runs in this project's own image (Airflow + the `silver` and `gold` packages), published by CI and chosen in
# the platform repository (MODBUS_PIPELINES_IMAGE). The DAG file itself comes from git (DAG bundle), not from an image.
import os

from kubernetes.client import models as k8s

_IMAGE = os.environ.get("MODBUS_PIPELINES_IMAGE")
PROJECT_IMAGE = {"pod_override": k8s.V1Pod(spec=k8s.V1PodSpec(containers=[k8s.V1Container(name="base", image=_IMAGE)]))} if _IMAGE else {}

with DAG(
    "gold_daily",
    # o 1.º dia calculado é 23-11 (a correr a 24-11). Os dias anteriores fazem-se, se se quiser, com um backfill por
    # ordem (`airflow backfill create --dag-id gold_daily ...`); sem o dia anterior, o 1.º dia começa sem estado inicial.
    start_date=datetime(2026, 11, 24, 2, 40, tzinfo=timezone.utc),
    schedule="40 2 * * *",
    catchup=True,
    max_active_runs=1,                   # um dia de cada vez e por ordem (ver acima)
    default_args={"retries": 2, "retry_delay": timedelta(minutes=5)},
    tags=["gold"],
):

    @task(executor_config=PROJECT_IMAGE)
    def silver_to_gold(logical_date=None) -> dict:
        from airflow.sdk.exceptions import AirflowFailException

        from gold.run import run_day
        from silver.lake import Lake
        from silver.run import GateFailed

        day = (logical_date - timedelta(days=1)).date()
        lake = Lake.from_env()
        try:
            result = run_day(lake, day)
        except GateFailed as error:                  # o G3 recusou o dia: repetir não muda nada, por isso não há retries
            raise AirflowFailException(str(error)) from error
        print(result)
        out = {"day": result.day, "skipped": result.skipped, "g3": result.g3_status, "samples": result.samples,
               "rows": result.rows, "silver_commit": result.silver_commit}
        if not result.skipped:
            from gold import openmetadata

            # o catálogo e o G3 do dia no OpenMetadata ANTES da release: assim as tabelas já existem quando o
            # LATEST_STABLE se mexe e a propriedade `release` de cada uma é atualizada (melhor esforço, nunca falha)
            openmetadata.publish(lake, day)
        return out

    @task(executor_config=PROJECT_IMAGE)
    def release(gold: dict) -> dict:
        """A release do dia (ADR-019 D7/D9): tag + manifest; o LATEST_STABLE só avança sozinho com G3 pass e se não
        estiver congelado por um rollback (I5). Idempotente: um retry depois de uma tag falhada reutiliza o manifest
        que ficou sem tag, em vez de criar outra release (I6)."""
        from datetime import date

        from gold.release import release_day
        from silver.lake import Lake

        if gold.get("skipped"):
            print(f"{gold['day']}: sem gold, sem release")
            return {**gold, "release": None}
        r = release_day(Lake.from_env(), date.fromisoformat(gold["day"]))
        print(r)
        if r.pointer_frozen:
            print(f"ATENÇÃO: o LATEST_STABLE está congelado (rollback); {r.tag} não passou a ser a release estável. "
                  "Para retomar: python -m gold.release point --unfreeze")
        return {**gold, "release": r.tag, "release_created": r.created, "latest_stable_moved": r.pointer_moved,
                "latest_stable_frozen": r.pointer_frozen}

    @task(executor_config=PROJECT_IMAGE, trigger_rule="all_done")
    def serve() -> dict:
        """O gold das releases no Postgres do BI (ADR-022, S1): carrega as releases que faltem e copia o LATEST_STABLE.
        E os resultados do G2 e do G3 (ADR-023): reconcilia `quality.*` com as atestações do lakeFS.
        Tarefa à parte, depois da release: se o Postgres falhar, a release já está feita e esta tarefa repete sozinha
        (retries); os dois `sync` são idempotentes e corrigem qualquer divergência com o lakeFS. Corre também quando o
        gold do dia falhou (`all_done`): a qualidade é precisamente o que se quer ver nesse dia."""
        from gold import serving
        from silver import gate_results
        from silver.lake import Lake

        s = serving.from_env()
        if s is None:
            print("SERVING_DATABASE_URL não definido: o gold não vai para o Postgres neste ambiente")
            return {"skipped": True}
        lake = Lake.from_env()
        quality = gate_results.from_env().sync(lake)
        print(f"qualidade: {quality}")
        r = s.sync(lake)
        problems = s.check(lake)
        if problems:
            raise RuntimeError(f"o Postgres do BI ficou diferente do lakeFS: {problems}")
        print(r)
        return {"loaded": r.loaded, "pointer": r.pointer, "rows": r.rows, "quality": quality}

    @task(executor_config=PROJECT_IMAGE, trigger_rule="all_done")
    def ml_predictions(logical_date=None) -> dict:
        """As previsões do ML do dia que fechou, do Postgres (onde a ml_hourly as escreve de hora a hora) para o lakeFS:
        `ml/predictions/dt=D/data.parquet`, num commit por dia (ADR-027 passo 8, I4). Sem previsões, nada a fazer."""
        import os

        from ml import live
        from silver.lake import Lake

        dsn = os.environ.get("SERVING_DATABASE_URL")
        if not dsn:
            return {"skipped": "SERVING_DATABASE_URL não definido"}
        from ml import validation

        day = (logical_date - timedelta(days=1)).date()
        rows = live.Predictions(dsn).day(day)
        lake = Lake.from_env()
        # a validação ao vivo do dia (passo 10) e a verdade do dia no lakeFS, com as previsões
        checked = validation.validate_day(dsn, day)
        t0 = datetime.combine(day, datetime.min.time(), timezone.utc)
        truth = validation.Store(dsn).truth(t0, t0 + timedelta(days=1))
        return {"day": day.isoformat(), "rows": len(rows), "path": live.publish_day(lake, day, rows, truth=truth),
                "validation": [f"{r['task']} {r['asset_id']}: {r.get('caught')}/{r.get('events')}" for r in checked]}

    release(silver_to_gold()) >> [serve(), ml_predictions()]
