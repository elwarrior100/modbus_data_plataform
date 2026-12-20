#!/usr/bin/env bash
# Mede a latência do caminho live (tests/phase7/latency.py) no cluster. Uso: tests/phase7/run.sh [--via sql|ui] [--runs N]
# (--via ui: a interface própria, por port-forward a svc/ui no namespace dashboard, porta 18083)
# Por omissão o cluster local; com KUBECONFIG=~/.kube/oracle.yaml, a Oracle (20 spikes de 3 s na pressão da bomba).
# No fim grava o resultado em quality.latency_runs (base serving), que o dashboard de qualidade mostra (ADR-023, condição
# 7): pelo `kubectl exec … psql -U postgres`, como os scripts de bootstrap. O Grafana só lê essa tabela.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
export KUBECONFIG="${KUBECONFIG:-$HOME/.lima/industrial/copied-from-guest/kubeconfig.yaml}"
export GRAFANA_USER="$(kubectl -n monitoring get secret grafana-admin -o jsonpath='{.data.admin-user}' | base64 -d)"
export GRAFANA_PASSWORD="$(kubectl -n monitoring get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d)"
export LIVE_DSN="$(kubectl -n ingest get secret ingest-db -o jsonpath='{.data.DATABASE_URL}' | base64 -d | sed 's#postgres.data.svc.cluster.local:5432#127.0.0.1:15432#')"
kubectl -n monitoring port-forward svc/monitoring-grafana 13000:80 >/dev/null 2>&1 &
PF1=$!
kubectl -n ot port-forward svc/ot-edge 18080:8080 >/dev/null 2>&1 &
PF2=$!
kubectl -n data port-forward svc/postgres 15432:5432 >/dev/null 2>&1 &
PF3=$!
kubectl -n dashboard port-forward svc/ui 18083:8080 >/dev/null 2>&1 &
PF4=$!
trap 'kill $PF1 $PF2 $PF3 $PF4 2>/dev/null' EXIT
for _ in $(seq 1 15); do nc -z 127.0.0.1 13000 2>/dev/null && nc -z 127.0.0.1 18080 2>/dev/null && nc -z 127.0.0.1 15432 2>/dev/null && break; sleep 1; done
OUT="$(mktemp)"; trap 'kill $PF1 $PF2 $PF3 $PF4 2>/dev/null; rm -f "$OUT"' EXIT
(cd "$ROOT/ingest" && uv run python "$ROOT/tests/phase7/latency.py" "$@") | tee "$OUT"
ENV_NAME="$(kubectl get nodes -o jsonpath='{.items[0].metadata.name}')"
{
  tail -1 "$OUT"                     # 1.ª linha: o JSON do resultado, lido pela shell dentro do pod
  cat <<'SQL'
INSERT INTO quality.latency_runs (env, via, runs, median_s, p95_s, max_s, screen_p95_s)
SELECT :'env', j->>'via', (j->>'runs')::int, (j->>'dados_mediana_s')::float8, (j->>'dados_p95_s')::float8,
       (j->>'dados_max_s')::float8, (j->>'ecra_p95_s')::float8
  FROM (SELECT :'j'::jsonb AS j) x;
SQL
} | kubectl -n data exec -i postgres-0 -- sh -c "read J; psql -v ON_ERROR_STOP=1 -q -U postgres -d serving -v j=\"\$J\" -v env=$ENV_NAME -f -"
echo "gravado em quality.latency_runs ($ENV_NAME)"
