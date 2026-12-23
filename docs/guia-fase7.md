# Guia da Fase 7: BI e dashboard live

Para perceberes a fase como se a tivesses feito tu: o que se pedia, as perguntas que farias, as escolhas e porquê,
como se mediu e o que correu mal. Decisões: `docs/adr/022-bi-e-dashboard-live.md` (caminho live, gold no Postgres,
ferramenta de BI), `023-dashboard-de-qualidade.md` e `026-dashboard-executivo.md` (Superset e o OpenMetadata por
horário).

👉 **Imagem 29** (`docs/img-29-tres-caminhos-de-leitura.svg`): os três caminhos por onde se lê, e quem lê cada um.

---

## 1. A ideia, numa frase

Os dados passam a ser **vistos** por pessoas por dois caminhos: um **rápido** (o que está a acontecer agora, em menos
de 5 segundos, no Grafana) e um **certo** (os KPIs da release estável do gold, no Superset, sem escrever SQL).

## 2. O que se pedia (DoD do PLAN)

1. Uma alteração no simulador aparece no Grafana em **< 5 s**, e a latência é **medida**, não estimada.
2. O BI responde a "consumo específico da bomba por turno" **sem SQL ad-hoc**.
3. Um dashboard executivo de KPIs e um de qualidade.
4. O BI lê o gold a partir do **`LATEST_STABLE`**, nunca "o mais recente".

E uma restrição que pesou em tudo: a VM da Oracle (2 OCPU / 12 GB, grátis) já estava a ~70 % de memória.

## 3. As perguntas que farias, e o que se respondeu

### 3.1 "De onde lê o Grafana o 'agora'?" (D1: L1, um trigger na spool)

O lake não serve para "agora": o bronze entra em lotes (5 a 15 min) e a silver uma vez por hora. Mas a **spool** do
Postgres (`ingest.events`) recebe cada amostra ~1 s depois da leitura. Tinhas quatro formas de aproveitar isso:

| Opção | Como | Porque não / porque sim |
|---|---|---|
| **L1 (escolhida)** | um **trigger** na spool copia cada amostra, já descodificada (ativo, tag, valor), para a hypertable `live.readings` do TimescaleDB | ~1 s, memória ~0, não mexe no collector |
| L2 | o collector escreve em dois sítios | mexia na idempotência do collector (ADR-006) |
| L3 | um pod que copia de segundo a segundo | mais um serviço e ~100 MB |
| L4 | o Grafana lê a spool | prende os dashboards ao esquema interno e faz consultas pesadas numa tabela sempre a receber escritas |

A regra que tornou L1 seguro: **o trigger nunca pode fazer falhar o collector**. Se o `live` tiver um problema, a
amostra continua a entrar na spool (que é o que importa para o lake). A hypertable comprime ao fim de 1 dia e guarda
7 dias.

### 3.2 "Como chega o gold ao BI?" (D2: S1, por release, com vista)

O Superset não lê Parquet no S3 sem um motor à frente. Então, depois de cada release, a tarefa `serve` da `gold_daily`
copia as tabelas do dia para a base `serving` do Postgres, **com uma coluna `release`**. Uma vista `gold.<tabela>`
mostra só as linhas das releases do caminho do `LATEST_STABLE`. Um rollback é mudar o ponteiro, e a vista segue-o sem
copiar nada. São ~0,4 MB de gold por dia (~150 MB por ano).

### 3.3 "Que ferramenta de BI?" (D3: Superset, mínimo)

| Opção | Memória | Porquê |
|---|---|---|
| **B1 Superset (escolhida)** | ~220 MiB medidos | camada semântica: a métrica "kWh/m³ = Σ energia ÷ Σ volume" define-se **uma vez** e toda a gente a usa |
| B2 só Grafana | 0 | cada pergunta nova seria um painel com SQL: falha o "sem SQL ad-hoc" |
| B3 Metabase | ~1 GB (Java) | mais pesado |

Depois, no ADR-026, decidiste **não usar o chart Helm do Superset** (traz Redis, Celery, vários workers): manifests
nossos, um worker, sem cache, e uma **imagem nossa** construída na CI. A imagem oficial tinha 16 vulnerabilidades
críticas; corrigiram-se todas, nenhuma aceite.

### 3.4 "Como se escreve um dashboard sem o desenhar à mão?" (C1: dashboard como código)

Tudo o que se clica numa interface perde-se no dia em que o cluster é refeito. Por isso o dashboard executivo é
**código**: um gerador (`scripts/modbus-superset-dashboard.py`, no repositório `platform`) constrói-o no Superset
local e exporta-o em YAML (uuids estáveis, password mascarada); um Job do Argo CD (PostSync) importa-o em cada
cluster com a password do cofre; a CI falha se alguém commitar uma password por mascarar. E um verificador
independente (`modbus-superset-check.py`) compara os números do Superset com o gold: **8 casos, 0 diferenças**.

**Armadilha que apanhaste:** a vista `dim_asset` tem uma linha por ativo **e por release**. Juntar só por `asset_id`
multiplicava todas as somas pelo número de releases. A junção é sempre por `(release, asset_id)`.

### 3.5 "Como se mede a latência?" (D4: medir, não estimar)

`tests/phase7/latency.py` provoca um `spike` com um valor marcado pelo HTTP do simulador, pergunta ao Grafana (a mesma
consulta do painel) de 200 em 200 ms até o valor aparecer, e repete 20 vezes. O resultado fica gravado em
`quality.latency_runs`.

### 3.6 "E a qualidade, quem a vê?" (ADR-023, Q1)

O dashboard "Modbus · Qualidade" lê tabelas próprias, nunca a spool:
- os resultados do G2 e do G3 em `quality.gate_runs` e `gate_findings`, gravados depois do merge ou no `fail`;
- o G1 de cada lote por um trigger em `live.g1_batches`;
- a latência medida em `quality.latency_runs`.

Pelo caminho fechaste um buraco de segurança antigo: **qualquer papel do Postgres podia ligar-se a qualquer base**
(incluindo a `ingest`). Todas as bases ficaram fechadas a PUBLIC, e cada leitor tem o seu papel (`grafana_live`,
`grafana_serving`, `superset_reader`), só com `SELECT` no que precisa.

### 3.7 "Isto cabe na memória?" (P1, depois P2a)

Começaste por **P1**: tudo ligado, medido uma semana. O revisor mediu ~88 % ao domingo, e com o Superset seria ~95 %.
Então veio primeiro a **P2a**: o OpenMetadata e o OpenSearch (~1,9 GiB) só ligam numa janela diária de 02:50 a 03:25
UTC (um CronJob sobe-os e desce-os; `scripts/om.sh up 1` liga-os à mão com validade). A DAG `catalog_sync` às 03:05
reenvia ao catálogo o que se passou nas últimas horas. Juntou-se uma poupança (Prometheus sem a cópia das métricas do
API server, OpenSearch com 384 MB de heap, lakeFS com cache em disco de 100 MiB). Resultado fora da janela: **de 74 %
para 49 %** do nó (−2,6 GiB).

Para medir uma semana, o Prometheus só guarda 2 dias; o `node-health` passou a enviar `node_mem_ws_pct` e a swap para a
OCI, com alarmes a 90 % e 1 GiB.

## 4. Como se provou

| DoD | Resultado |
|---|---|
| < 5 s no Grafana (Oracle, 08-12) | dados: mediana 1,98 s, **p95 2,13 s**; ecrã: **p95 3,13 s** |
| BI sem SQL ad-hoc (08-12) | consumo específico da bomba por turno no Superset da Oracle (turno B: 0,116 kWh/m³), igual ao gold |
| dois dashboards | "Modbus · Live" e "Modbus · Qualidade" no Grafana; dashboard executivo no Superset (7 gráficos) |
| lê o `LATEST_STABLE` | as vistas `gold.*` seguem o ponteiro; `gold.release_status` diz qual |
| semana de memória (até 13-12) | pico **69,9 %** da RAM, média 47,9 %, swap máxima 168 MiB (abaixo de 90 % e 1 GiB) |

## 5. O que correu mal (e o que ensina)

- **~520 amostras perdidas** na promoção: o collector reiniciou duas vezes e a subscrição OPC UA não guarda nada
  enquanto está desligada. Correção: um vigia no collector (`live.keep_installed`) reinstala o trigger e a hypertable
  de 5 em 5 min, sem reiniciar. **Lição:** cada reinício de quem lê a fonte custa dados; desenha para não precisar.
- **Painéis "No data" com dados a chegar:** uma transformação do Grafana (`rowsToFields`) já tinha renomeado o campo
  `value` que o painel filtrava.
- **O ponteiro parado dias:** as releases com G3 `warn` (o PSI ruidoso, ver Fase 6) não moviam o `LATEST_STABLE`, e o BI
  ficava atrás. Funcionou como desenhado; o problema era a regra.
- **O `catchup=False` do Airflow corre logo a última noite em falta**, fora da janela do OpenMetadata, e falhava aos 10
  min. Corrigido: fora da janela só envia se o OpenMetadata responder logo; senão salta.
- **O export do Superset escreve `type: Dashboard`**, mas o importador exige `assets`; e os gráficos feitos pela API
  não traziam `query_context`.

## 6. Explica-o tu

1. Porque é que o trigger do `live` nunca pode fazer falhar o collector?
2. Porque é que o BI lê uma cópia no Postgres e não o lake diretamente?
3. Como é que um rollback chega ao Superset sem copiar dados?
4. Porque é que "kWh/m³ de uma semana" é Σ energia ÷ Σ volume e não a média dos dias?
5. O que acontecia se juntasses `dim_asset` só por `asset_id`?
6. Porque é que o OpenMetadata só liga 35 minutos por noite, e o que garante que nada se perde no catálogo?
7. Qual a diferença entre a latência "dos dados" e a "do ecrã"?
