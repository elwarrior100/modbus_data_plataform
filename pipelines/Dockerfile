# Image for this project's Airflow TASKS: the official Airflow image plus the `silver` package (DuckDB, lakeFS,
# pyarrow). The DAG files are not baked in: Airflow reads them from this repository (DAG bundle, ADR-010), and each
# task pod runs this image (pod_override with MODBUS_PIPELINES_IMAGE, set in the platform repository).
FROM docker.io/apache/airflow:3.3.2

# Security: the official image still ships packages with CRITICAL vulnerabilities that already have fixes
# (found by the Trivy step in CI). Upgrade only those, and drop a developer tool (prek) that tasks never use.
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade perl perl-base perl-modules-5.36 libperl5.36 libbrotli1 \
    && rm -rf /var/lib/apt/lists/* \
    && /usr/python/bin/python3 -m pip install --no-cache-dir --upgrade pip   # the system pip vendors an old certifi
USER airflow
# Security upgrades (Trivy CRITICAL findings):
# - authlib/certifi/uv: vulnerable versions in the base image
# - apache-airflow-providers-ssh/sftp >= 7.0.0: CVE-2026-94134 (host-key verification disabled by default)
RUN pip install --no-cache-dir --upgrade pip "authlib>=1.9.0" "certifi>=2026.10.18" "uv>=0.13.4" \
    "apache-airflow-providers-ssh>=7.0.0" "apache-airflow-providers-sftp>=7.0.0" \
    && rm -rf /home/airflow/.local/share/uv/tools/prek

COPY pyproject.toml /tmp/silver/pyproject.toml
COPY src /tmp/silver/src
RUN pip install --no-cache-dir /tmp/silver

# NOTE (2026-12-23): este Dockerfile ainda não usa o uv.lock como o ingest/ e o ot/.
# A imagem base do Airflow tem as próprias dependências e um lock stripped pode conflitar.
# Fica como trabalho futuro: fixar as versões de segurança acima ao uv.lock e validar
# com o smoke test da CI (adicionado em .github/workflows/ci.yml).
