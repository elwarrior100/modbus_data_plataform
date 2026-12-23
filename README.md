# modbus_data_plataform

Uma **fábrica simulada** (uma bomba, um motor e um chiller) fala Modbus por RS-232. As leituras são traduzidas para
OPC UA, guardadas num data lake versionado (lakeFS), limpas e verificadas por *gates* de qualidade, agregadas em KPIs
de negócio e usadas por modelos de ML que preveem avarias. Tudo corre em dois clusters Kubernetes de custo zero —
um portátil (local) e uma VM gratuita da Oracle Cloud (produção) — entregues por GitOps a partir do repositório
[platform](https://github.com/elwarrior100/platform).

A ideia central é **Write-Audit-Publish**: nada chega ao `main` do lake sem passar por um gate, e o que se publica
para o negócio é uma *release* do gold com tag e manifest, com rollback em menos de um segundo. O G2 (silver), o G3
(gold), as releases e os modelos do ML são **impostos pelo lakeFS** (hooks); o G1 (bronze) é imposto só pelo writer.
Os hooks protegem contra enganos e escritas por fora do pipeline, não contra quem tem a chave de administrador do
lakeFS, que hoje todos os componentes usam ([ADR-030](docs/adr/030-identidades-no-lakefs.md), por decidir).

## Estado (2026-12-23)

| Fase | O quê | Estado |
|---|---|---|
| 0–2 | Fundações; simulador Modbus RS-232; gateway OPC UA | ✅ |
| 3 | Ingestão (collector, spool durável, writer) e bronze com o gate G1 | ✅ |
| 4 | Silver de hora a hora no Airflow (idempotente, backfill = incremental) | ✅ |
| 5 | Gate G2, hooks do lakeFS, OpenMetadata (catálogo, linhagem OPC UA → dashboard, glossário) | ✅ |
| 6 | Gold, gate G3, releases com tag + manifest + `LATEST_STABLE` (rollback em 0,33 s) | ✅ |
| 7 | Grafana *live* (p95 2,1 s na Oracle), dashboard de qualidade, Superset executivo (respondido sem SQL) | ✅ concluída a 13-12: semana de memória na Oracle (pico 69,9 % RAM, média 47,9 %) |
| 8 | ML de séries temporais: T1 avaria em 6 h, T2 temperatura, T4 desgaste (batem o baseline); validação ao vivo | 🟡 ~1 mês a correr |
| 9 | Hardening: backups, ensaios de restauro, reconstrução de raiz em 1 h 37 min (≤ 2 h, ensaiada no cluster local), este README | ✅ software e dados; ⬜ VM da Oracle nova não ensaiada (sairia do grátis), sem Loki |
| 10 | Interface própria (em vez do Grafana), no repositório `industrial-ui` (ADR-029) | ✅ concluída a 20-12: DoD medido na Oracle (p95 3,29 s, 57 MiB, 0 diferenças vs Superset) |

O plano completo, com o *Definition of Done* de cada fase, está em [docs/PLAN.md](docs/PLAN.md); cada escolha
técnica com alternativas reais tem um ADR em [docs/adr/](docs/adr/).

## Arquitetura

```mermaid
flowchart LR
  subgraph OT["OT (pod ot-edge)"]
    SIM["Simulador Modbus<br/>bomba · motor · chiller<br/>carga variável, avarias ao acaso"]
    GW["Gateway<br/>Modbus RTU → OPC UA"]
    SIM -- "RS-232 (par série virtual)" --> GW
  end
  subgraph ING["Ingestão"]
    COL["Collector<br/>subscrições OPC UA"]
    SPOOL[("Spool<br/>PostgreSQL")]
    WR["Writer<br/>lotes + gate G1"]
    COL --> SPOOL --> WR
  end
  subgraph LAKE["lakeFS + SeaweedFS (S3)"]
    BR["bronze"] --> SV["silver<br/>gate G2"] --> GD["gold<br/>gate G3 + releases"]
  end
  subgraph OUT["Consumo"]
    PG[("Postgres serving<br/>gold.* · ml.* · quality.*")]
    SUP["Superset<br/>KPIs + previsões"]
    GRA["Grafana<br/>live + qualidade"]
    OM["OpenMetadata<br/>catálogo e linhagem"]
  end
  GW -- "OPC UA" --> COL
  WR -- "commit por lote" --> BR
  SPOOL -. "trigger: caminho live" .-> GRA
  GD --> PG --> SUP
  PG --> GRA
  GD -. "catalog_sync" .-> OM
  ML["ml_hourly<br/>gold provisório → modelos aprovados"] --> PG
  SV --> ML
```

- **Airflow** corre a silver de hora a hora (`silver_hourly`, :25), o gold uma vez por dia (`gold_daily`, 02:40,
  com a release e a cópia para o Postgres), a inferência do ML (`ml_hourly`, :40) e a sincronização do catálogo
  (`catalog_sync`, 03:05).
- **Gates:** G1 no writer (lote a lote), G2 na silver (completude, validade, frescura, sensores parados), G3 no gold
  (reconciliação com a silver, KPIs plausíveis, deriva). Os hooks do lakeFS recusam qualquer merge de silver ou de gold
  sem a atestação do gate correspondente ([docs/gates-contract.md](docs/gates-contract.md)); o bronze não tem hook
  (o G1 corre no writer antes do merge, e nada no lakeFS o impõe).
- **Custo zero:** tudo cabe no *Always Free* da Oracle (2 OCPU, 12 GB); um corta-custos desliga a VM a €1 no mês.

## Estrutura do repositório

| Pasta | O que tem |
|---|---|
| `ot/simulator/` | o simulador Modbus (física por ativo, plano semanal, cenários, `GET /truth`) |
| `ot/gateway/` | o gateway Modbus RTU → OPC UA (endereçamento, unidades, estado de comunicação) |
| `ingest/` | o collector OPC UA, a spool em PostgreSQL, o writer para o bronze e o gate G1 |
| `pipelines/src/silver/`, `gold/` | bronze → silver (G2) e silver → gold (G3), releases, catálogo, Postgres do BI |
| `pipelines/src/ml/` | features point-in-time, etiquetas, baselines, modelos, inferência, validação ao vivo, auditoria de leakage |
| `pipelines/dags/` | as DAGs do Airflow (lidas diretamente do git, fixadas a um commit pela plataforma) |
| `pipelines/tools/` | o gerador do histórico simulado para o ML (`ml_history.py`) |
| `quality/` | os hooks Lua do lakeFS e o instalador |
| `tests/phaseN/` | os ensaios ponta a ponta de cada fase (contra um cluster real) |
| `docs/` | o PLAN, os ADRs, os contratos (bronze, silver, gates), o mapa de registos Modbus e os guias com imagens |

As imagens (`ot-edge`, `ingest`, `pipelines`) são construídas pela CI no `main` e publicadas no GHCR; a
[plataforma](https://github.com/elwarrior100/platform) escolhe que commit corre em cada ambiente.

## Demonstração (cluster local)

Precisa do cluster local da plataforma a correr (README da plataforma, "Bootstrap: local cluster from zero").

1. **Ligar a VM** (e pará-la sempre assim, nunca fechando o Mac):
   ```bash
   cd ../platform && ./scripts/vm-start.sh
   ```
2. **Abrir as interfaces:** Grafana em <http://grafana.localhost> (dashboards "Modbus · Live" e de qualidade),
   Superset em <http://superset.localhost> ("Fábrica — KPIs executivos", com o risco de avaria do ML), Airflow em
   <http://airflow.localhost>, lakeFS em <http://lakefs.localhost>. `../platform/scripts/ui.sh` abre túneis quando
   preciso; as palavras-passe estão no cofre (`../platform/scripts/vault-get.sh`).
3. **Ver o caminho ao vivo:** no Grafana, as leituras chegam ~2 s depois de o simulador as produzir.
4. **Injetar uma avaria com precursores** (uma deriva de 3 h na bomba, que acelera no fim e acaba em falha):
   ```bash
   kubectl -n ot port-forward svc/ot-edge 18080:8080 &
   curl -s -X POST localhost:18080/scenarios -H 'Content-Type: application/json' \
     -d '{"asset": "PUMP-01", "kind": "drift", "duration_s": 10800, "params": {"shape": 3, "hold_s": 1800}}'
   curl -s localhost:18080/truth          # o diário da verdade: o que foi injetado e quando
   ```
5. **Acompanhar:**
   - Grafana *live*: a vibração e a temperatura do rolamento sobem;
   - de hora a hora, a `ml_hourly` escreve o risco de avaria nas próximas 6 h — no Superset, o gráfico
     "Risco de avaria nas próximas 6 h" deve passar o limiar antes da falha (o modelo avisa, em média, ~3,8 h antes);
   - quando a rampa acaba, a bomba entra em `FAULT`: é uma avaria no gold do dia (disponibilidade, MTBF, MTTR);
   - no dia seguinte, a `gold_daily` faz a release, e `ml.validation` conta se a avaria foi apanhada a tempo.
6. **Ver um gate a recusar:** uma falha de comunicação de 15 min faz o G2 recusar a hora (menos de 80 % dos minutos
   com dados) — a silver dessa hora não chega ao `main`:
   ```bash
   curl -s -X POST localhost:18080/scenarios -H 'Content-Type: application/json' \
     -d '{"asset": "*", "kind": "comms_gap", "duration_s": 900}'
   ```
   O resultado aparece no dashboard de qualidade do Grafana e no OpenMetadata (histórico do G2-01).
7. **Rollback de uma release** (o `LATEST_STABLE` volta à release anterior aprovada; o Superset muda no mesmo instante):
   ```bash
   cd pipelines && uv run python -m gold.release rollback     # com as variáveis LAKEFS_* do cluster
   ```

## Desenvolvimento

Cada pacote tem os seus testes e corre com [uv](https://docs.astral.sh/uv/):
```bash
cd ot/simulator && uv run pytest -q
cd ot/gateway && uv run pytest -q
cd ingest && uv run pytest -q
cd pipelines && uv run pytest -q        # os testes que precisam de um lakeFS real saltam sem credenciais
```
A CI corre os quatro em cada push para o `main` e o `test` e em cada pull request (mais o job `integration`, com um
lakeFS, um SeaweedFS e um TimescaleDB de verdade); no `main` constrói e analisa (Trivy) as imagens.

## Onde ler mais

- [docs/PLAN.md](docs/PLAN.md) — o plano e o estado de cada fase.
- [docs/diario.md](docs/diario.md) — o registo cronológico do que se fez (medições, incidentes).
- [docs/adr/README.md](docs/adr/README.md) — o índice das decisões (ADRs) e o estado de cada uma.
- [docs/adr/](docs/adr/) — as decisões: ingestão (006), silver (007), gates (008), gold e releases (019), dashboard
  (026), ML (027), ensaio de reconstrução (028), entre outras.
- [docs/GUIA.md](docs/GUIA.md) e os guias por fase — explicações com imagens (`docs/img-*.svg`).
- [docs/register-map.md](docs/register-map.md), [docs/opcua-address-space.md](docs/opcua-address-space.md),
  [docs/bronze-contract.md](docs/bronze-contract.md), [docs/silver-contract.md](docs/silver-contract.md),
  [docs/gates-contract.md](docs/gates-contract.md) — os contratos entre as peças.
- O repositório [platform](https://github.com/elwarrior100/platform) — os clusters, o GitOps, os segredos, os
  backups e o runbook de operação.
