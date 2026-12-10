"""O registo no MLflow (ADR-027, D3 e passo 5): os treinos e os backtests escrevem DIRETAMENTE nas lojas do MLflow (a
base `mlflow` do Postgres e o bucket `mlflow` do SeaweedFS), sem o servidor ligado.

Duas regras que vêm da instalação (ADR-027, passo 5):
- sem servidor, o cliente não conhece o `--default-artifact-root` do servidor: cada experiência é criada aqui com o
  destino explícito `s3://mlflow/artifacts/<nome>` (senão os artefactos ficavam numa pasta local de quem corre);
- cada run leva as tags da reprodutibilidade (§4): a tag lakeFS dos dados e o seu commit, o commit do código, a semente.

Ambiente: MLFLOW_TRACKING_URI (postgresql+psycopg://mlflow:…@…/mlflow), MLFLOW_S3_ENDPOINT_URL e as chaves
AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY da identidade S3 `mlflow` (só o bucket mlflow).
"""
import os
import subprocess
from pathlib import Path

ARTIFACTS = "s3://mlflow/artifacts"


def experiment(name: str) -> str:
    """O id da experiência `name`, criada com os artefactos no bucket se ainda não existir."""
    import mlflow
    client = mlflow.MlflowClient()
    found = client.get_experiment_by_name(name)
    if found is None:
        return client.create_experiment(name, artifact_location=f"{ARTIFACTS}/{name}")
    if not found.artifact_location.startswith(ARTIFACTS):
        raise RuntimeError(f"a experiência {name} guarda os artefactos fora do bucket ({found.artifact_location})")
    return found.experiment_id


def code_commit() -> str:
    """O commit do código: na imagem do Airflow vem de MODBUS_PIPELINES_IMAGE; fora dela, do git (com a marca de
    alterações por commitar, porque então o commit sozinho não reproduz)."""
    image = os.environ.get("MODBUS_PIPELINES_IMAGE", "")
    if ":" in image:
        return image.split("@")[0].rsplit(":", 1)[-1]
    here = Path(__file__).resolve().parent
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=here, capture_output=True, text=True, check=True).stdout.strip()
        # só o código que treina (pipelines/): um documento por commitar noutro sítio do repositório não muda o treino
        # (antes olhava para o repositório inteiro, e os runs do holdout de 05-12 ficaram marcados por causa do PLAN)
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "."], cwd=here.parents[1], capture_output=True,
                               text=True, check=True).stdout.strip()
        return head + ("+alterações por commitar" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "desconhecido"
