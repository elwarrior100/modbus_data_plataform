#!/usr/bin/env bash
# Levanta, para os testes de integração, a mesma pilha de dados da produção, descartável e só em localhost:
#   postgres   timescale/timescaledb (spool/live do ingest, serving/gates do pipelines, e a base do lakeFS)
#   seaweedfs  o S3 por trás do lakeFS, com o bucket "lake" (os testes criam repositórios em s3://lake/<nome>)
#   lakefs     1.86.0, blockstore s3 -> seaweedfs, base de dados no postgres acima
# As três imagens estão fixadas pelo MESMO digest que platform/k8s/{postgres,seaweedfs,lakefs} usa em produção.
#
# Credenciais: nenhuma vem do git. A chave de cifra do lakeFS é gerada aqui; o utilizador admin e as suas chaves
# nascem do POST /api/v1/setup_lakefs desta execução. Vão para o ficheiro de ambiente ($GITHUB_ENV na CI, ou o
# ficheiro dado como argumento, com permissões 600) e são mascaradas nos logs da CI; nunca são impressas.
# Depois cria o repositório industrial-lake (o que os testes usam por omissão) e instala os hooks de produção com
# quality/install_hooks.py, como no cluster.
#
#   .github/ci/lake-up.sh                      # na CI (escreve em $GITHUB_ENV)
#   .github/ci/lake-up.sh /caminho/ci.env      # local (Docker); depois: set -a; . /caminho/ci.env; set +a
#   .github/ci/lake-up.sh down                 # apaga contentores e rede
set -euo pipefail

PG_IMAGE="timescale/timescaledb:latest-pg17@sha256:6a6b7d7a346d7c6be03a310c240706f3bbc6d7adbdf3fbc07823570b34337f5e"
SW_IMAGE="chrislusf/seaweedfs:latest@sha256:ccad23e18639c8b98cee17e7100b95830a06077b56d8e5b006d6dcf8ec5e94a0"
LAKEFS_IMAGE="treeverse/lakefs:1.86.0@sha256:fb7a0d90f77e3f893e8b8c6f3be131c090f6f0160c2d6c7784c4378cf7e66ea1"

NET=ci-lake
PG_PORT="${CI_PG_PORT:-5432}"            # portos publicados só em 127.0.0.1; mudáveis para não chocar com o Mac
LAKEFS_PORT="${CI_LAKEFS_PORT:-8000}"
REPO="${LAKEFS_REPOSITORY:-industrial-lake}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

if [ "${1:-}" = down ]; then
  docker rm -f ci-lake-lakefs ci-lake-seaweedfs ci-lake-postgres >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  exit 0
fi

ENV_FILE="${GITHUB_ENV:-${1:-}}"
[ -n "$ENV_FILE" ] || { echo "uso: $0 <ficheiro-de-ambiente>   (na CI usa \$GITHUB_ENV)" >&2; exit 2; }

wait_for() {   # wait_for <descrição> <segundos> <comando...>
  local what=$1 limit=$2; shift 2
  for _ in $(seq "$limit"); do "$@" >/dev/null 2>&1 && return 0; sleep 1; done
  echo "timeout à espera de $what" >&2
  docker logs --tail 50 "ci-lake-${what}" >&2 2>&1 || true
  exit 1
}

docker network create "$NET" >/dev/null

# 1. Postgres (trust: só em 127.0.0.1, descartável). A base "lakefs" é separada da "postgres" dos testes.
docker run -d --name ci-lake-postgres --network "$NET" -p "127.0.0.1:${PG_PORT}:5432" \
  -e POSTGRES_HOST_AUTH_METHOD=trust "$PG_IMAGE" >/dev/null
# 2. SeaweedFS como no ensaio de restauro (envs/oracle/ops/lake-restore-drill.yaml): sem s3.config = sem autenticação;
#    só a rede interna o alcança (nenhum porto publicado).
docker run -d --name ci-lake-seaweedfs --network "$NET" "$SW_IMAGE" \
  server -dir=/data -ip=127.0.0.1 -ip.bind=0.0.0.0 -master.volumeSizeLimitMB=64 -volume.max=0 -s3 -s3.port=8333 >/dev/null

wait_for postgres 90 docker exec ci-lake-postgres pg_isready -h 127.0.0.1 -U postgres
# o entrypoint da imagem reinicia o servidor depois do initdb: esperar que aceite mesmo uma consulta
wait_for postgres 90 docker exec ci-lake-postgres psql -h 127.0.0.1 -U postgres -tAc "select 1"
docker exec ci-lake-postgres createdb -h 127.0.0.1 -U postgres lakefs
# TimescaleDB: o caminho live do ingest e os testes que o usam precisam da extensão na base de testes
docker exec ci-lake-postgres psql -h 127.0.0.1 -U postgres -d postgres -c "CREATE EXTENSION IF NOT EXISTS timescaledb;"

# o bucket "lake", com o `weed shell` dentro do próprio contentor (o master anuncia-se em 127.0.0.1)
wait_for seaweedfs 120 docker exec ci-lake-seaweedfs wget -q -O /dev/null http://127.0.0.1:8333/
wait_for seaweedfs 60 docker exec ci-lake-seaweedfs sh -c 'echo "s3.bucket.create -name lake" | weed shell -master=127.0.0.1:9333'

# 3. lakeFS, configurado como platform/k8s/lakefs/lakefs.yaml (blockstore s3 path-style, sem pre-signed)
ENCRYPT_KEY="$(openssl rand -hex 32)"
docker run -d --name ci-lake-lakefs --network "$NET" -p "127.0.0.1:${LAKEFS_PORT}:8000" \
  -e LAKEFS_DATABASE_TYPE=postgres \
  -e "LAKEFS_DATABASE_POSTGRES_CONNECTION_STRING=postgres://postgres@ci-lake-postgres:5432/lakefs?sslmode=disable" \
  -e "LAKEFS_AUTH_ENCRYPT_SECRET_KEY=${ENCRYPT_KEY}" \
  -e LAKEFS_BLOCKSTORE_TYPE=s3 \
  -e LAKEFS_BLOCKSTORE_S3_ENDPOINT=http://ci-lake-seaweedfs:8333 \
  -e LAKEFS_BLOCKSTORE_S3_FORCE_PATH_STYLE=true \
  -e LAKEFS_BLOCKSTORE_S3_DISCOVER_BUCKET_REGION=false \
  -e LAKEFS_BLOCKSTORE_S3_REGION=us-east-1 \
  -e LAKEFS_BLOCKSTORE_S3_CREDENTIALS_ACCESS_KEY_ID=ci \
  -e LAKEFS_BLOCKSTORE_S3_CREDENTIALS_SECRET_ACCESS_KEY=ci \
  -e LAKEFS_BLOCKSTORE_S3_DISABLE_PRE_SIGNED=true \
  -e LAKEFS_BLOCKSTORE_S3_DISABLE_PRE_SIGNED_UI=true \
  -e LAKEFS_COMMITTED_PERMANENT_RANGE_RAGGEDNESS_ENTRIES=1000 \
  -e LAKEFS_EMAIL_SUBSCRIPTION_ENABLED=false \
  -e LAKEFS_STATS_ENABLED=false \
  "$LAKEFS_IMAGE" run >/dev/null
unset ENCRYPT_KEY
ENDPOINT="http://127.0.0.1:${LAKEFS_PORT}"
wait_for lakefs 120 curl -fsS "${ENDPOINT}/_health"

# 4. setup_lakefs: cria o admin e devolve as chaves UMA vez. A resposta vai direto para o python (nunca para o log).
SETUP_OUT="$(mktemp)"; chmod 600 "$SETUP_OUT"; trap 'rm -f "$SETUP_OUT"' EXIT
code=$(curl -sS -o "$SETUP_OUT" -w '%{http_code}' -X POST "${ENDPOINT}/api/v1/setup_lakefs" \
  -H 'Content-Type: application/json' -d '{"username": "ci-admin"}')
[ "$code" = 200 ] || { echo "setup_lakefs devolveu HTTP $code" >&2; exit 1; }
read -r KEY_ID KEY_SECRET < <(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["access_key_id"], d["secret_access_key"])' "$SETUP_OUT")
if [ -n "${GITHUB_ACTIONS:-}" ]; then echo "::add-mask::${KEY_SECRET}"; echo "::add-mask::${KEY_ID}"; fi

[ -n "${GITHUB_ENV:-}" ] || { : > "$ENV_FILE"; chmod 600 "$ENV_FILE"; }
{
  echo "LAKEFS_ENDPOINT=${ENDPOINT}"
  echo "LAKEFS_ACCESS_KEY_ID=${KEY_ID}"
  echo "LAKEFS_SECRET_ACCESS_KEY=${KEY_SECRET}"
  echo "LAKEFS_REPOSITORY=${REPO}"
  echo "INGEST_TEST_DSN=postgresql://postgres@127.0.0.1:${PG_PORT}/postgres"
  echo "SERVING_TEST_DSN=postgresql://postgres@127.0.0.1:${PG_PORT}/postgres"
} >> "$ENV_FILE"

# 5. o repositório que os testes usam por omissão, com os hooks de produção (ACTIONS + GOLD_ACTIONS), via o SDK
#    que o projeto já usa (o venv do pipelines tem o pacote lakefs).
export LAKEFS_ENDPOINT="$ENDPOINT" LAKEFS_ACCESS_KEY_ID="$KEY_ID" LAKEFS_SECRET_ACCESS_KEY="$KEY_SECRET" LAKEFS_REPOSITORY="$REPO"
cd "$ROOT/pipelines"
uv run python - <<PY
import os, lakefs
c = lakefs.Client(host=os.environ["LAKEFS_ENDPOINT"], username=os.environ["LAKEFS_ACCESS_KEY_ID"],
                  password=os.environ["LAKEFS_SECRET_ACCESS_KEY"])
name = os.environ["LAKEFS_REPOSITORY"]
lakefs.Repository(name, client=c).create(storage_namespace=f"s3://lake/{name}", default_branch="main", exist_ok=True)
print(f"repositório {name} pronto")
PY
uv run python ../quality/install_hooks.py
echo "pilha de integração pronta: lakeFS em ${ENDPOINT}, Postgres em 127.0.0.1:${PG_PORT}"
