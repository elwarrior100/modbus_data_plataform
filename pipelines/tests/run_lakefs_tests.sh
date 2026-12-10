#!/usr/bin/env bash
# Corre os testes que usam um lakeFS real. Duas origens para as chaves, sem nunca as imprimir nem gravar:
#  - já no ambiente (LAKEFS_ACCESS_KEY_ID/LAKEFS_SECRET_ACCESS_KEY), p.ex. da pilha descartável da CI:
#      ../.github/ci/lake-up.sh /tmp/ci.env && set -a && . /tmp/ci.env && set +a && tests/run_lakefs_tests.sh
#  - senão, a chave admin do cluster LOCAL (Secret lakefs-auth), com o túnel aberto: ../platform/scripts/ui.sh (porto 8082).
set -euo pipefail
cd "$(dirname "$0")/.."
export LAKEFS_ENDPOINT="${LAKEFS_ENDPOINT:-http://localhost:8082}"
if [ -z "${LAKEFS_ACCESS_KEY_ID:-}" ] || [ -z "${LAKEFS_SECRET_ACCESS_KEY:-}" ]; then
  export KUBECONFIG="${KUBECONFIG:-$HOME/.lima/industrial/copied-from-guest/kubeconfig.yaml}"
  LAKEFS_ACCESS_KEY_ID="$(kubectl -n data get secret lakefs-auth -o jsonpath='{.data.ADMIN_ACCESS_KEY_ID}' | base64 -d)"
  LAKEFS_SECRET_ACCESS_KEY="$(kubectl -n data get secret lakefs-auth -o jsonpath='{.data.ADMIN_SECRET_ACCESS_KEY}' | base64 -d)"
fi
export LAKEFS_ACCESS_KEY_ID LAKEFS_SECRET_ACCESS_KEY
exec uv run pytest -m lakefs -v "$@"
