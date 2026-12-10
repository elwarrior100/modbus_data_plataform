# Plano — Plataforma de Dados Industrial (Modbus → OPC UA → Lakehouse → BI/ML)

> Regras de colaboração: ver [`../CLAUDE.md`](../CLAUDE.md) (desde 2026-10-24 o Claude escreve o código e
> explica-o; o Stéphane revê). Este documento é a fonte de verdade do âmbito e da sequência.

**Data:** 2026-08-25 · **Rev:** 5 (10-12: estado e §13 atualizados) · **Estado:** Fases 0–6 e 9 concluídas; 7 e 8 à espera
de medições (12-12 e ~05-01-2027); 10 (interface própria) em curso no repositório `industrial-ui` (ADR-029).
Detalhe por fase na secção 8; o dia a dia em [`diario.md`](diario.md).
**Host:** MacBook (12 cores, 36 GB RAM, ~690 GB livres)

---

## 1. Objetivo

Construir, **inteiramente on-premise**, uma plataforma de dados que:

1. Simula equipamento industrial a falar **Modbus RTU sobre RS-232** (e Modbus TCP).
2. Converte a camada OT para **OPC UA** — a fronteira normalizada entre chão de fábrica e IT.
3. Ingere para um **lakehouse medallion** (bronze → silver → gold) em object storage
   versionado com **lakeFS**.
4. Aplica **gates de qualidade** que bloqueiam a promoção de dados maus — literalmente,
   via *hooks* de pré-merge do lakeFS.
5. Publica gold com **tag de release imutável** (tag lakeFS + manifest).
6. Governa tudo no **OpenMetadata**: catálogo, linhagem, glossário e resultados de qualidade.
7. Serve **BI** e um **dashboard live**, mais um produto final apresentável.
8. Fecha com **machine learning de séries temporais** (anomalia + previsão de falha),
   treinado a partir de uma tag lakeFS — logo, reproduzível ao byte.

Os três objetivos pessoais — portfólio, aprendizagem profunda, sem prazo apertado —
implicam uma consequência de método: **cada fase termina com uma coisa a funcionar
ponta-a-ponta**, e nenhuma fase é dada como fechada sem os critérios de aceitação cumpridos.

---

## 2. A ideia central: Write-Audit-Publish

O lakeFS dá ao *data lake* a semântica do git: branches, commits, tags imutáveis, merge e
*hooks*. Isso transforma "gates de qualidade" e "tag de release" de convenções frágeis num
mecanismo **imposto pela infraestrutura**:

```
main ────●────────────────────────────────●──────────► (tag: gold-v1.3.0+202608251400)
          \                              /
           ●──►●──►●──► [quality gates] ─┘ merge só se os gates passarem
        branch: etl-2026-08-25T14
```

1. **Write** — o Airflow abre um branch (`etl-<batch_id>`) e escreve lá bronze, silver e gold.
   O `main` **nunca** vê dados por validar.
2. **Audit** — os gates correm contra o branch: são dados reais, num sítio real, sem risco.
3. **Publish** — o merge para `main` é tentado; um *pre-merge hook* do lakeFS lê o resultado
   dos gates e **rejeita o merge** se falharem. O branch mau fica em quarentena, disponível
   para autópsia, sem ter contaminado nada.
4. **Tag** — um merge bem-sucedido em gold produz uma tag imutável = a release.

Consequências diretas: rollback é repontar para a tag anterior (segundos); reprodutibilidade
de um treino de ML é o hash do commit; e "quem estragou o quê, quando" é um `lakectl log`.

---

## 3. Arquitetura alvo

```
┌─ OT (simulado, dentro da VM Linux) ─────────────────────────────┐
│  Simulador de ativos          par série virtual (socat)         │
│  bomba · motor · chiller  ──►  /dev/ttyV0 ⇄ /dev/ttyV1          │
│  registos 16-bit, uint32/float32 em pares de registos           │
│                                    │ Modbus RTU (RS-232)        │
│                                    │ + Modbus TCP (:502)        │
└────────────────────────────────────┼────────────────────────────┘
                                     ▼
                        ┌────────────────────────┐
                        │  Gateway Modbus→OPC UA │  address space modelado:
                        │  (servidor OPC UA)     │  objetos por ativo, EU, EURange
                        └───────────┬────────────┘
                                    │ OPC UA subscriptions (deadband)
                                    ▼
┌─ IT · k3s numa VM Linux (Lima) ────────────────────────────────────────────┐
│                                                                            │
│  Collector OPC UA ──┬──► spool local ──► writer bronze (branch lakeFS)     │
│                     └──► Postgres/Timescale (caminho live, baixa latência) │
│                                                                            │
│   ┌────────────────────────────────────────────────────────────────────┐   │
│   │  lakeFS  (versionamento: branches · commits · tags · hooks)        │   │
│   │      └── SeaweedFS (S3 on-prem, storage físico)                        │   │
│   │            bronze/  raw imutável, particionado por dia/hora        │   │
│   │            silver/  parquet canónico, tipado, deduplicado          │   │
│   │            gold/    agregados de negócio + features ML             │   │
│   └────────────────────────────────────────────────────────────────────┘   │
│                                                                            │
│  Airflow (KubernetesExecutor) orquestra: branch → ETL → gates → merge → tag│
│  OpenMetadata: catálogo · linhagem · glossário · testes de qualidade       │
│  Postgres: metadata Airflow + lakeFS KV + OpenMetadata + serving layer     │
│  MLflow: tracking + registry (artefactos no SeaweedFS, dados por tag lakeFS)   │
│                                                                            │
│  Grafana (live, <5 s)   ·   Superset (BI sobre gold)                       │
│  Prometheus + Loki (observabilidade)   ·   Argo CD (GitOps)                │
└────────────────────────────────────────────────────────────────────────────┘
```

**Porquê OPC UA no meio:** Modbus não tem tipos, nem unidades, nem qualidade, nem
timestamps — é um mapa de inteiros de 16 bits. OPC UA tem tudo isso. É exatamente aí que
nasce metade dos problemas de qualidade de dados industriais, e é isso que torna o projeto
interessante em vez de "mais um pipeline".

---

## 4. Decisões técnicas (registo)

Cada decisão tem um código (D1…D15) e é registada num ADR em `docs/adr/`. Os números dos ficheiros ADR são outra
sequência (por ordem de escrita): a última coluna diz em que ADR está cada decisão.

| # | Decisão | Escolha | Alternativas | Porquê | ADR |
|---|---|---|---|---|---|
| D1 | Runtime k8s | **k3s numa VM Linux (Lima)** | k3d em Docker, Pi cluster | k3s a sério, storage e rede realistas, reprodutível | [001](adr/001-runtime-kubernetes.md) |
| D2 | Object storage | **SeaweedFS** (MinIO deixou de publicar imagens; ver ADR-002) | MinIO, Ceph | API S3, Apache-2.0, leve | [002](adr/002-armazenamento-s3.md) |
| D3 | Versionamento de dados | **lakeFS** *(requisito)* | Iceberg, Delta, nada | Branches, tags imutáveis e hooks pré-merge — é o motor dos gates e das releases | [000](adr/000-spike-lakefs-duckdb.md), [006](adr/006-ingestao-e-bronze.md) |
| D4 | Formato de tabela | **Parquet + partições Hive** | Iceberg, Delta | O lakeFS já dá atomicidade, time travel e histórico. Somar Iceberg duplicaria conceitos e triplicaria a fricção de integração | [000](adr/000-spike-lakefs-duckdb.md) |
| D5 | Catálogo e governança | **OpenMetadata** *(requisito)* | DataHub, Amundsen | Catálogo, linhagem, glossário, testes de qualidade e profiler num só sítio | [009](adr/009-openmetadata.md) |
| D6 | Motor de qualidade | **OpenMetadata Data Quality** + hook lakeFS a impor | Soda, Great Expectations | Uma ferramenta só; resultados já aterram no catálogo, com histórico | [008](adr/008-gates-e-imposicao.md) |
| D7 | Fronteira OT/IT | **Servidor OPC UA** | Modbus TCP direto | Tipos, unidades, quality codes, subscriptions | [004](adr/004-gateway-opcua.md) |
| D8 | Base de dados | **PostgreSQL** *(requisito)* + TimescaleDB | ClickHouse, DuckDB servido | Backend de Airflow, lakeFS, OpenMetadata **e** serving layer. Timescale para o caminho live | [006](adr/006-ingestao-e-bronze.md) |
| D9 | Transporte | **Sem broker na v1** (spool local no collector) | Redpanda/Kafka, NATS | Ver §4.1 | [006](adr/006-ingestao-e-bronze.md) |
| D10 | Engine de transformação | **DuckDB** (lê via gateway S3 do lakeFS) | Spark, Polars, Trino | O volume não justifica Spark; DuckDB lê Parquet no S3 depressa e cabe em qualquer pod | [000](adr/000-spike-lakefs-duckdb.md), [007](adr/007-airflow-e-silver.md) |
| D11 | Orquestração | **Airflow 3, KubernetesExecutor** *(requisito)* | Dagster, Prefect | Confirmado na stack de referência; integra com lakeFS (hooks/operadores) e alimenta a linhagem do OpenMetadata | [007](adr/007-airflow-e-silver.md) |
| D12 | Dashboard live | **Grafana** (fonte: Timescale) | app própria | Refresh curto, alerting incluído | (Fase 7) |
| D13 | BI | **Superset** | Metabase, só Grafana | Camada semântica, exploração ad-hoc sobre gold | (Fase 7) |
| D14 | ML tracking | **MLflow** | W&B (cloud → viola on-prem) | On-prem, registry, artefactos no SeaweedFS | (Fase 8) |
| D15 | GitOps | **Argo CD** | Flux, kubectl à mão | Estado declarativo, drift detection | [005](adr/005-gitops-argocd.md), [010](adr/010-repos-gitops.md), [012](adr/012-promocao-entre-ambientes.md) |

> **Regra:** antes de escrever o ADR, o Stéphane defende a escolha em duas frases. Se não
> conseguir defender, não está pronto para decidir — investiga primeiro.

### 4.1 Nota sobre o broker (decisão D9, ADR-006)

A lista de serviços do projeto de referência não inclui broker, e o OpenMetadata traz
consigo um custo de memória considerável (servidor + índice de pesquisa). Somar Kafka na v1
é gastar ~3 GB e uma semana de integração num problema que ainda não existe.

**Decisão:** v1 sem broker. O collector escreve num *spool* local em disco (durável, com
confirmação após persistência) e alimenta dois caminhos: micro-batch para bronze e escrita
direta para Timescale (live). O broker fica documentado como extensão da Fase 9, com o
gatilho explícito para o adotar: **um terceiro consumidor**, ou necessidade de replay
independente do lake. Adotar por esse motivo é arquitetura; adotar antes é currículo.

---

## 5. Modelo de dados

### 5.1 Cenário simulado

Três ativos, ~15 sinais, taxa base 1 Hz (configurável até 10 Hz):

| Ativo | Sinais |
|---|---|
| `PUMP-01` | pressão de saída (bar), caudal (m³/h), corrente (A), temperatura da chumaceira (°C), vibração RMS (mm/s), horas de funcionamento (contador uint32), estado (enum), alarme (coil) |
| `MOTOR-01` | rpm (uint32), binário (Nm), corrente (A), temperatura do enrolamento (°C), vibração RMS (mm/s) |
| `CHILLER-01` | temperatura de entrada/saída (°C), potência (kW), estado (enum); desde 2026-12-05 também a temperatura exterior (°C) |

**Detalhes deliberados de realismo** (fonte dos problemas de qualidade):
- Valores 32-bit (`uint32`, `float32`) ocupam **dois registos de 16 bits** com ordem de
  palavras configurável (big/little endian + word swap). Ler mal = valores absurdos.
- Escalas inteiras: temperatura em décimas de grau (`235` = 23.5 °C).
- *Scan rate* diferente por sinal.
- O clássico off-by-one Modbus: `40001` vs offset `0`.

**Cenários injetáveis** (cada um tem de ser detetável a jusante): `normal`, `drift`
(degradação lenta de rolamento ao longo de dias), `sensor_stuck`, `spike`, `noise_burst`,
`comms_gap`, `clock_skew`, `power_cycle` (reset do contador de horas).

### 5.2 Bronze — cru e imutável

Envelope, sem interpretação semântica. Uma linha por amostra recebida.

| Campo | Descrição |
|---|---|
| `event_id` | UUID determinístico (hash do payload + source) para dedup idempotente |
| `source` | identificador do collector/gateway |
| `opcua_node_id` | node id de origem |
| `raw_value` | valor tal como veio |
| `opcua_status_code` | quality code OPC UA, sem tradução |
| `source_ts` | timestamp do dispositivo/servidor |
| `ingest_ts` | timestamp de receção (UTC) |
| `schema_version`, `batch_id` | proveniência |

Particionado por `dt=YYYY-MM-DD/hour=HH`. **Nunca reescrito, nunca corrigido** — e com
lakeFS isto deixa de ser disciplina para passar a ser verificável no histórico de commits.

### 5.3 Silver — canónico, tipado, longo

Uma linha por (ativo, tag, instante). Formato longo porque tags aparecem e desaparecem —
formato largo obrigaria a alterar o schema a cada sensor novo.

| Campo | Descrição |
|---|---|
| `asset_id`, `tag_name` | chave de negócio |
| `ts_utc` | timestamp normalizado UTC |
| `value_double` / `value_bool` / `value_str` | valor tipado, desescalado e convertido |
| `unit` | unidade de engenharia (vinda do OPC UA) |
| `quality` | enum normalizado: `GOOD` / `UNCERTAIN` / `BAD` (+ razão) |
| `ingest_ts`, `bronze_event_id`, `bronze_commit` | linhagem para trás, até ao commit lakeFS |
| `dq_flags` | flags detetadas (stuck, out_of_range, late, duplicate) |

Regras: dedup por `event_id`; late-arriving aceite até 24 h com reprocessamento da partição
afetada; unidades convertidas para SI; **nunca apagar valores maus — marcá-los**.

### 5.4 Gold — negócio e features

**BI** — `fact_asset_minute`, `fact_asset_hour`, `dim_asset`, `dim_tag`, `fact_downtime`.
KPIs: disponibilidade, MTBF, MTTR, consumo específico (kWh por m³ bombeado), taxa de alarmes.

**ML** — `feature_asset_5min`: lags (1/5/15/60 min), rolling mean/std, deltas, taxa de
variação, tempo desde último alarme, energia de vibração. **Point-in-time correcto**:
nenhuma feature pode usar informação futura relativa a `ts_utc`.

---

## 6. Gates de qualidade

Três checkpoints. Um gate que falha **não corrige** — impede o merge.

| Gate | Onde | Verifica |
|---|---|---|
| **G1 — Contrato** | collector → bronze (branch) | node ids conhecidos, tipos esperados, payload parseável, `source_ts` plausível |
| **G2 — Integridade silver** | branch, antes do merge | completude (amostras recebidas vs esperadas pelo scan rate), unicidade (asset+tag+ts), validade (dentro de `EURange`), frescura, % `quality != GOOD` sob limiar, deteção de *stuck sensor* |
| **G3 — Coerência gold** | branch, antes do merge e da tag | reconciliação de totais com silver, sem buracos temporais, KPIs dentro de fronteiras físicas, drift estatístico (PSI/KS), contagem de linhas dentro de ±X% |

**Execução:** test suites do OpenMetadata (mais regras próprias onde o OpenMetadata não
chega, ex. reconciliação entre camadas). Os resultados ficam no catálogo, com histórico e
visíveis na página de cada tabela.

**Imposição:** *pre-merge hook* do lakeFS. O merge é uma operação atómica que **falha** se o
gate falhar. É a diferença entre um pipeline que "verifica a qualidade" e um que a garante.

**Severidades:** `blocker` (bloqueia o merge), `warn` (merge passa, alerta dispara),
`info` (só regista). Regra para escolher: se o dado errado chegar ao utilizador final e o
levar a decidir mal, é `blocker`.

---

## 7. Release tag do gold

Um merge bem-sucedido em `main` que altere gold gera uma **release imutável**:

- Tag lakeFS: `gold-vMAJOR.MINOR.PATCH+YYYYMMDDHHmm` sobre o commit exato.
- Manifest (versionado no próprio repo lakeFS): contagens por tabela, intervalo temporal
  coberto, commit git do código produtor, versão dos DAGs, resultados de G2/G3, e o commit
  lakeFS de bronze que a originou.
- Semântica: `MAJOR` = quebra de schema · `MINOR` = tabela/coluna nova compatível ·
  `PATCH` = reprocessamento sem alteração de schema.
- Consumidores (Superset, Grafana, treino de ML) apontam para **uma tag**, nunca para
  "o mais recente". O ponteiro `LATEST_STABLE` só avança depois de G3 passar.
- **Rollback**: repontar `LATEST_STABLE` para a tag anterior. Critério de aceitação: menos
  de um minuto, sem copiar dados.
- No OpenMetadata, a release aparece como *tag* nas entidades gold — o catálogo mostra em
  que versão está cada tabela e qual a sua linhagem até bronze.

---

## 8. Fases

Cada fase tem **Definition of Done** verificável. Não avança sem DoD cumprido.
Nunca duas fases abertas ao mesmo tempo.

### Fase 0 — Fundações  ✅ concluída (2026-10-24)
Repo git, estrutura de pastas, ADRs 001-004, VM Linux (Lima) dimensionada
(8 vCPU / 24 GB RAM / 150 GB disco), k3s, `kubectl` a falar a partir do macOS, namespaces,
ingress, storage class, SeaweedFS, PostgreSQL, **lakeFS** (KV backend em Postgres, storage em
SeaweedFS), repositório lakeFS `industrial-lake` inicializado com `main`, registry local.
**DoD:** `kubectl get nodes` do macOS mostra Ready; SeaweedFS e a UI do lakeFS abrem no browser;
um ficheiro escrito num branch lakeFS **não** aparece em `main` antes do merge, e aparece
depois; tudo sobrevive a reboot da VM.

### Fase 1 — OT: Modbus + RS-232  ✅ concluída (2026-10-25)
Simulador dos três ativos, **mapa de registos documentado em markdown** (entregável por
direito próprio: endereço, tipo, escala, unidade, word order), par série virtual, Modbus RTU
sobre série + TCP, cenários injetáveis por configuração.
**DoD:** cliente Modbus externo lê por RS-232 e por TCP; `uint32` lido com a ordem de
palavras correta; ativar `sensor_stuck` produz efeito observável; o mapa de registos está
completo e correto.

### Fase 2 — Gateway OPC UA  ✅ concluída (2026-10-25)
Cliente Modbus → servidor OPC UA com address space modelado por ativo, `EngineeringUnits`,
`EURange`, e mapeamento de falhas Modbus para *status codes* (timeout → `BAD_...`, **não**
`GOOD` com o valor antigo — é o erro clássico e é uma fonte silenciosa de dados falsos).
**DoD:** UaExpert navega a árvore de ativos; subscription com deadband entrega alterações;
desligar o simulador faz as variáveis passarem a `BAD` em segundos.

### Fase 3 — Ingestão e bronze (Write)  ✅ concluída (DoD: 24 h sem perda na Oracle desde 14-11, G1 provado a 21-11, caminho *live* medido a 23-11: mediana 1,97 s)
Collector OPC UA (subscriptions, reconnect com backoff, spool local durável), writer que
abre branch lakeFS, escreve bronze particionado e faz commit. Gate G1. Caminho live para
Timescale em paralelo.
**DoD:** 24 h contínuas sem perda; matar o writer a meio e reiniciar não duplica nem perde
(verificado por contagem de `event_id` distintos); G1 rejeita um payload malformado injetado
de propósito e o branch correspondente **não** chega a `main`.

> **G1 provado no cluster (2026-11-21, cluster local):** uma amostra inválida injetada na spool (nó desconhecido,
> `event_id` que não se recalcula) fez o writer REJEITAR o lote `be1809225aa6b955` (G1-02 e G1-03). O relatório
> ficou em `bronze/_rejected/<lote>/g1_report.json` no branch dele; nenhum commit do `main` refere o lote. A
> reconciliação a seguir deu 0 em falta, 0 a mais e 0 duplicados (1,48 M de amostras). Falta, para fechar o DoD: o
> caminho *live* para o Timescale (as 24 h contínuas já se cumprem na Oracle desde 14-11).
>
> **Estado real (2026-11-08).** Feito e verificado: collector OPC UA, spool, writer idempotente,
> gate G1 (8 regras) e reconciliação spool↔lakeFS sem faltas nem duplicados no cluster
> (27 116 amostras), incluindo mortes do writer e um reinício do Postgres. **Desvios:** o spool é
> PostgreSQL e não um ficheiro (ADR-006); o lote tem 3 estados. **Em falta para fechar o DoD:**
> as 24 h contínuas, o G1 provado no cluster com uma amostra inválida (só o está contra o lakeFS
> real, num destino descartável), e o caminho *live* para o Timescale. **Adiado:** comandos
> para listar e reprocessar lotes rejeitados, e G1 por linha em vez de por lote.

### Fase 4 — Silver + Airflow  ✅ concluída (2026-11-09)
Airflow no k3s (KubernetesExecutor, Postgres), DAG que abre branch → bronze→silver →
commit → merge. Desescalamento, conversão de unidades, dedup, normalização de quality,
backfill e late-arriving.
**DoD:** backfill de 7 dias produz resultado idêntico ao incremental (idempotência);
reprocessar a mesma partição duas vezes não altera contagens; uma falha a meio do DAG deixa
`main` intacto (o trabalho por acabar fica no branch) — este é o teste que prova o WAP.

> **Desvios decididos (ADR-007, 2026-11-08).** A silver é particionada pela hora de **receção**
> (1 para 1 com o bronze), não pela hora do evento: dispensa reprocessar partições antigas com
> dados atrasados. As unidades **não** se convertem para SI: mantêm-se as do gateway, com código
> UNECE e um catálogo de conversão (hoje identidade). Contrato: `docs/silver-contract.md`.
>
> **Estado (2026-11-09):** DoD verificado: backfill de 7 dias == incremental, byte a byte (169 ficheiros,
> `test_week.py`); reprocessar uma hora não altera nada (testes locais e contra o lakeFS real, 8 casos);
> falha em cada um dos 5 passos antes do merge deixa o `main` intacto (WAP). DAG `silver_hourly` no cluster,
> horas 16-18 de 07-11 reconciliadas, catchup de 41 execuções sem erros. Retenção de branches: DAG
> `lake_housekeeping` (diário, em simulação até rever o primeiro relatório; ver ADR-007).
> Por fazer, fora do DoD: GC de objetos órfãos do lakeFS (precisa de Spark; só se o armazenamento o justificar).

### Fase 5 — Governança e gates  ✅ concluída (DoD no local a 21-11; catálogo, linhagem OPC UA → dashboard e governança na Oracle, `catalog_sync` noturno)

> **DoD provado (21-11, cluster local):**
> - **`spike`:** PUMP-01.bearing_temp a 500 °C durante 30 s, às 19:10. A hora das 19 teve AVISO do G2-03, o merge passou
>   e a silver está no `main`.
> - **`comms_gap`:** os 3 ativos sem comunicação durante 15 min, às 22:09. A hora das 22 teve 43/60 min (72%): BLOQUEIO
>   do G2-01, o merge foi recusado e a silver não está no `main` (404).
> - **No OpenMetadata:** os dois casos ficaram com histórico, no G2-03 e no G2-01. A linhagem bronze → silver_hourly →
>   silver está no catálogo.
> - **Falta:** o catálogo na Oracle (PLAN item 33, depois da revisão do código e do token no cofre) e o G3 (Fase 6).
> - **Nota:** a 1.ª tentativa do `comms_gap` não valeu: o Mac adormeceu, a VM local ficou em pausa e a hora falhou por
>   falta de dados. Testes locais longos precisam do Mac acordado e com a tampa aberta.
> **Estado:** contrato (`docs/gates-contract.md`) e ADR-008 feitos; G2 (7 regras) implementado e calibrado; hook Lua
> `pre-merge` + proteção `pre-commit` instalados no `industrial-lake`; 4 testes contra o lakeFS real e 34 locais a passar;
> primeira corrida real: o G2 recusou as horas com buracos de recolha. **Falta:** `comms_gap` injetado de propósito no
> simulador, OpenMetadata (catálogo, linhagem, owners, histórico dos gates), G3 (depende do gold, Fase 6).

OpenMetadata no cluster, conectores (PostgreSQL, datalake sobre SeaweedFS/lakeFS, linhagem do
Airflow), glossário de negócio, *owners* por dataset, test suites de G2/G3, e os *pre-merge
hooks* do lakeFS a impor o resultado.
**DoD:** injetar `comms_gap` faz G2 falhar por completude e **o merge é rejeitado**;
injetar `spike` gera `warn` e o merge passa; ambos ficam com histórico visível no
OpenMetadata; a linhagem no catálogo mostra o caminho OPC UA → bronze → silver → gold.

### Fase 6 — Gold + release tagging (Publish)  ✅ concluída (2026-12-05: DoD na Oracle — 15 releases, trace até ao bronze, rollback em 0,33 s)

> **ADR-019 (escolhas do Stéphane, 22-11):** gold K3 (tudo do §5.4 com a tabela ao minuto), gold diário às 02:40 UTC com
> uma release por dia, `LATEST_STABLE` como ficheiro no `main` imposto por hook, G3 com 6 regras e 3 hooks, manifest
> com o commit de bronze de cada hora (a silver passa a registá-lo), OpenMetadata com propriedades por tabela.
> **Fase 6a, antes do gold:** fontes mais completas (potência da bomba e do motor, aspiração da bomba, caudal de água
> gelada, avarias e paragens, plano de produção) para os KPIs serem medidos e não estimados.
Agregados de negócio, dimensões, KPIs, mecanismo de release (tag lakeFS + manifest +
`LATEST_STABLE` + rollback), tags de release refletidas no OpenMetadata.
**DoD:** existem ≥3 releases; um rollback é executado e demonstrado em <1 min; a partir do
manifest consegue-se reconstruir que commit de bronze originou uma release.

### Fase 7 — BI + dashboard live  🟡 tudo implantado (Grafana live, dashboard de qualidade, Superset na Oracle com HTTPS); DoD de negócio cumprido (08-12: consumo específico da bomba por turno, sem SQL — ADR-026 passo 10); latência medida na Oracle (08-12: dados p95 2,13 s, ecrã p95 3,13 s, < 5 s); falta só a semana de memória (ADR-026 passo 11)
Sync gold→Postgres/Timescale a partir de `LATEST_STABLE`, Grafana operacional (latência
ponta-a-ponta <5 s), Superset com camada semântica sobre gold, dashboard executivo de KPIs,
dashboard de qualidade.
**DoD:** uma alteração no simulador aparece no Grafana em <5 s; o BI responde a perguntas
de negócio ("consumo específico da bomba por turno") sem SQL ad-hoc; a latência é **medida**,
não estimada.

### Fase 8 — ML de séries temporais  🟡 DoD 1–4 cumpridos (ADR-027; T1, T2 e T4 batem o baseline no holdout, auditoria de leakage 0/20 355, previsões no dashboard, retreino reproduz); a correr: validação ao vivo (~1 mês, passo 10)
1. **Baselines primeiro** (naive, seasonal naive, média móvel) — sem baseline não há como
   afirmar que um modelo é bom.
2. **Deteção de anomalias** não supervisionada sobre vibração/temperatura.
3. **Previsão de falha / RUL** com o cenário `drift` como ground truth — a vantagem de
   simular é saber a verdade.
4. MLflow para tracking e registry; **cada run regista a tag lakeFS dos dados**; inferência
   batch via Airflow a escrever previsões para gold; backtest com validação temporal
   (nunca k-fold aleatório).
**DoD:** o modelo bate o baseline numa métrica declarada à partida; auditoria confirma
ausência de leakage nas features point-in-time; as previsões aparecem no dashboard; um
retrain a partir da tag registada reproduz as métricas.

### Fase 9 — Hardening e produto final  ✅ software e dados (2026-12-08: reconstrução de raiz em 1 h 37 min a frio, ≤ 2 h, no cluster local com os backups da Oracle — ADR-028 opção C; `retry` no Argo CD; versionamento do SeaweedFS substituído pela cópia imutável — ADR-013; README); ⬜ **não ensaiado:** o caminho de infraestrutura da Oracle (Terraform + `bootstrap-vm.sh` + Tailscale numa VM nova) — precisaria de uma 2.ª VM Ampere, fora do grátis (a quota de 2 OCPU / 12 GB está toda na agente-01), fica coberto só por `terraform plan`; ⬜ **logs centralizados (Loki) não feitos** (honestidade pedida pela avaliação de 08-12)
Prometheus (feito)/Loki (não feito), alerting (feito: alarmes OCI; 09-12 mais gold, G1 e ML), ~~CI~~ (feito: testes, Trivy, SBOM, imagens no GHCR), ~~Argo CD~~ (feito), ~~secrets~~ (feito:
OCI Vault + External Secrets Operator, ADR-011), backups (feito em parte: dump diário do Postgres para Object Storage e
backup semanal do disco, ADR-013; a garbage collection do lakeFS está ligada; o versionamento do SeaweedFS foi
substituído pela cópia imutável fora da VM, ADR-013, decisão de 08-12),
README com arquitetura e demo, bootstrap de raiz. Broker (decisão D9) se o gatilho se verificar.
**DoD:** destruir a VM e reconstruir tudo a partir do repo em ≤ 2 h a frio (era < 30 min; revisto a 08-12 depois do
ensaio, ADR-028 §9), sem passos manuais não documentados.

---

### Fase 10 — Interface própria (pedido do Stéphane, 2026-12-05)  🟡 em curso (10-12: esqueleto no repositório `industrial-ui`, ADR-029 §8)
Uma UI própria e bonita para o produto, em vez de o utilizador final ver o Grafana (e o Superset): o estado ao vivo
dos ativos, os KPIs do gold, as previsões do ML (risco de avaria, temperatura) e a qualidade dos dados. A decidir num
ADR antes de começar: stack, onde corre (memória da Oracle apertada), acesso pelo Tailscale, de onde lê (o `serving` e
o `live` do Postgres, sem tocar no lake).
**DoD:** a definir no ADR — proposta no ADR-029 (08-12, por decidir: stack, página inicial, estilo).

---

## 9. Orçamento de recursos (alvo: Oracle Always Free, 2 OCPU / 12 GB)

Desde 2026 o Ampere A1 gratuito da Oracle baixou de 4 OCPU / 24 GB para **2 OCPU / 12 GB / 200 GB de disco no total
da conta**. O desenvolvimento continua local (VM Lima, 8 CPU / 16 GB) e migra-se para a Oracle quando estabilizar
(Terraform em `terraform/oracle/` do repositório [platform](https://github.com/elwarrior100/platform)). Por isso o orçamento passa a ser o da Oracle.

**Medido em 2026-11-11** (VM local, núcleo + OpenMetadata a correr): ~6 GB de RAM usados, dos quais o OpenMetadata
~2,6 GB (OpenSearch 1,6 + servidor 1,0); dados em disco pequenos (SeaweedFS 83 MB, Postgres 357 MB; as imagens dos
contentores são o maior consumo, 16 GB). Uma hora de silver custa ~0,07 s de CPU e 183 MB de pico. Teste de carga
(`tests/stress/silver_backfill.py`, 1 160 horas, 11,9 M linhas, pod limitado a 2 CPU): 70 s com 2 workers, 137 s com 1;
pico do nó 1,9 de 8 CPU e 326 MB de RAM no processo.

Por isso a plataforma corre por **perfis**, não toda de uma vez, e **o trabalho corre em série**:

| Perfil | Componentes | RAM aprox. (medida/estimada) |
|---|---|---|
| `core` (F0-F4) | k3s, SeaweedFS, Postgres, lakeFS, Airflow, OT sim | ~4-5 GB (medido) |
| `core+gov` (F5-F6) | + OpenMetadata + OpenSearch | ~8-9 GB (medido ~6 GB + folga) |
| `core+bi` (F7) | + Grafana, Prometheus, Loki, Superset | a medir; ~+2-3 GB |
| `full` (F8-F9) | + MLflow (OpenMetadata pode ficar parado) | a medir |

**Execução em série (decisão de 2026-11-11):** com 2 CPUs, nada de paralelismo por omissão. `max_active_runs=1` nos DAGs
(a hora seguinte só começa quando a anterior acaba), um worker em backfills e ingestões, e as ingestões do
OpenMetadata fora da hora ao minuto 10, quando corre a silver. O custo é pequeno: 137 s para 1 180 horas com um só
worker, contra 70 s com dois, e uma hora normal demora ~1 s. A vantagem é um pico de CPU previsível e nenhum pod a
competir com o Postgres ou o lakeFS.

Folga recomendada na Oracle: swap de 4 GB e *heap* do OpenSearch reduzido (512 MB se for preciso).

**Regra:** um perfil é um conjunto de recursos do Argo CD, não um `kubectl apply` manual. Um componente ligado por
horário (o OpenMetadata, ADR-026 §4) também cumpre: o horário é um CronJob no git e o Argo CD ignora só as `replicas`
desse componente. A única exceção manual é o `om.sh up [horas]`, que expira sozinho.

---

## 10. Riscos

| Risco | Mitigação |
|---|---|
| Âmbito enorme → desistência a meio | Cada fase entrega algo demonstrável; nunca duas fases abertas |
| OpenMetadata come a VM | Perfis (§9); heap do índice reduzido; parar governança durante trabalho de ML. Medido: ~2,6 GB, cabe em 12 GB |
| Oracle Always Free baixou para 2 OCPU / 12 GB (2026) e a Oracle pode recuperar VMs inativas ou excedidas | Orçamento do §9 já nesse limite; execução em série; **alerta de custos na consola OCI e confirmar o limite antes do `apply` (tarefa do Stéphane, §12.1)**; manter a hipótese Pay As You Go como plano B |
| VM Lima morta (Mac a dormir/app fechada) corrompe o fim dos ficheiros do SeaweedFS | `limactl stop industrial` antes de fechar; a rever `fsync`; já aconteceu (2026-11-09, ver ADR-008) |
| lakeFS: o padrão branch-por-batch acumula branches e lixo | Política de retenção e *garbage collection* definida logo na Fase 4, não na Fase 9 |
| Ler Parquet **através** do lakeFS tem fricção (DuckDB, Superset, MLflow) | Validar a leitura ponta-a-ponta com um teste mínimo **na Fase 0**, antes de comprometer a Fase 4 |
| Airflow em k8s consome tempo desproporcional | Se a Fase 4 passar de 2 semanas, correr Airflow fora do k8s temporariamente e voltar na Fase 9 |
| RS-232 virtual no macOS | O simulador vive na VM Linux — evita o problema de portas série no Darwin |
| ML sem sinal (dados demasiado limpos) | Cenários de degradação desenhados na Fase 1, antes de haver pipeline |
| Dashboard "live" que afinal é de 30 s | Latência ponta-a-ponta é métrica de primeira classe desde a Fase 3 |

---

## 11. Perguntas em aberto

1. **"E afins"** — que mais usou o Gabriel? Confirmados até agora: PostgreSQL, lakeFS,
   OpenMetadata, Airflow. Por confirmar: houve broker? dbt? Trino? Ferramenta de qualidade
   à parte do OpenMetadata? A resposta pode mexer nos ADRs 006, 009 e 010.
2. Ele usou **hooks de pré-merge** do lakeFS ou o lakeFS só como storage versionado? Se foi
   só storage, o desenho da §2 é uma melhoria em relação à referência — vale a pena dizê-lo
   no README.
3. Que conectores de OpenMetadata estavam configurados (linhagem de Airflow? profiler ativo?).
4. Existe equipamento Modbus físico a que ligar mais tarde, ou fica tudo simulado?
5. O "produto fixe no final" é o dashboard, ou uma aplicação própria sobre uma API do gold?

---

## 12. Estrutura de repositório proposta

```
modbus_data_plataform/
├── CLAUDE.md                 regras de colaboração
├── README.md                 arquitetura + como arrancar (Fase 9)
├── docs/
│   ├── PLAN.md               este ficheiro
│   ├── adr/                  decisões (001-…)
│   ├── register-map.md       mapa Modbus (Fase 1)
│   ├── data-contracts.md     contratos bronze/silver/gold
│   └── runbook.md            operação e troubleshooting
├── ot/                       simulador + gateway OPC UA
├── platform/                 k3s bootstrap, SeaweedFS, lakeFS, Postgres, OpenMetadata, Argo CD
├── ingest/                   collector, spool e writer do bronze (Fase 3)
├── pipelines/                DAGs Airflow + transformações (Fase 4)
├── quality/                  test suites + hooks lakeFS
├── governance/               config de conectores e glossário OpenMetadata
├── ml/                       features, treino, backtest
├── serving/                  dashboards, camada semântica
└── tests/
```

### 12.1 Separação em plataforma + projetos (ADR-010, proposto em 2026-11-12)

A estrutura acima é a de **hoje** (um repositório). O alvo é dividir em dois tipos (👉 `docs/img-26-plataforma-e-projetos.svg`):

- **`gitops` (plataforma, genérico):** `terraform/oracle/`, `platform/` (Airflow, Postgres, lakeFS, OpenMetadata,
  Argo CD, partilhados por todos), `projects/<nome>/` (um projeto = uma pasta, lida por um ApplicationSet do Argo CD)
  e `envs/local` · `envs/oracle` (ajustes por ambiente).
- **Um repositório por projeto** (este é o primeiro): código, DAGs, Dockerfiles, testes, docs, e CI que publica
  imagens arm64 num registo (GHCR) com tag = SHA do commit.

Fluxo: push no projeto → CI → imagem no registo → commit da tag no `gitops` → o Argo CD de cada cluster aplica.
Os DAGs saem da imagem do Airflow (git-sync por projeto) e cada tarefa corre com a imagem do seu projeto. Na Oracle,
cada projeto tem namespace com ResourceQuota e um pool do Airflow partilhado mantém tudo em série.

**Decisões de 2026-11-14:** repositório `elwarrior100/platform` **público** (para o CV; o do projeto fica como está);
segredos num **cofre (OCI Vault) lidos pelo External Secrets Operator** desde já (ADR-011), não em scripts nem no git.

**Ordem de trabalho:**
1. ✅ Alerta de custos na consola OCI (feito pelo Stéphane, 2026-11-13).
2. ✅ Trabalho das Fases 4-5 commitado.
3. ✅ (2026-11-14) `platform/` separado para [elwarrior100/platform](https://github.com/elwarrior100/platform)
   (público), com a história, reorganizado em `platform/`, `projects/modbus/`, `envs/`, `terraform/`; `gitleaks` limpo.
   O Argo CD passou a ler esse repositório (antes lia um `main` antigo deste, e o `ingest` não era gerido por ele);
   `ot` e `ingest` vêm de um ApplicationSet. `platform/` foi apagado deste repositório; os scripts estão em
   `../platform/scripts/` (o repositório `platform` clonado ao lado deste).
4. ✅ (2026-11-14) Cofre: Terraform criou compartment, OCI Vault, chave e `eso-reader` (e importou a VM `agente-01`
   sem a recriar); `vault-seed.sh` copiou 11 segredos; o ESO lê-os e os 13 Secrets do cluster passaram a vir do
   cofre com os mesmos valores (hash igual, nenhum pod reiniciado). Os scripts já não geram palavras-passe.
5. ✅ (2026-11-14) CI (`.github/workflows/ci.yml`): testes em arm64 a cada push; no `main` publica `modbus-ingest`,
   `modbus-ot-edge` e `modbus-pipelines` no GHCR (públicos), tag = SHA do commit. Os dois clusters correm essas imagens.
6. ✅ (2026-11-14) Airflow com a imagem oficial; os DAGs vêm deste repositório por DAG bundle (fixos no commit) e cada
   tarefa corre com `modbus-pipelines:<sha>` (`pod_override`); `parallelism = 2`, `max_active_runs = 1`. Provado no local.
8. 🔵 (2026-11-14) Plataforma na Oracle, de raiz (sem migração): k3s, Argo CD, cofre por instance principal, Postgres,
   SeaweedFS, lakeFS com `industrial-lake` e os hooks do G2, OpenMetadata, Airflow, recolha a correr desde 14:13 UTC.
   **Falta a prova:** 24 h seguidas de recolha sem buracos (G2 `pass`) e uma hora com o hook a funcionar lá.
9. ✅ (2026-11-14) Revisão crítica independente (44 → 56 → 66,75/100) e correções: backups com restauro testado,
   encerramento gracioso, admissão, NetworkPolicies, monitorização (Grafana) e alarmes da OCI, Airflow 3.3.2 (ADR-013).
7. ✅ (2026-11-14) Rede privada (Tailscale) entre o Mac e a VM da Oracle (`platform-oracle`); a porta 22 pública foi
   fechada por Terraform (`network.tf`): a VM não tem nenhuma porta aberta à internet, entra-se com `ssh ubuntu@platform-oracle`.
10. ✅ (2026-11-14) 4.ª e 5.ª revisões (74 → 77,75): Ingress pelo Traefik (`http://<svc>.localhost` e
   `http://<svc>.100.108.9.15.sslip.io`, só pela tailnet); depois chave do SeaweedFS só de leitura para a cópia do lake,
   projeto `bootstrap` para a `root` e `default` vazio, saída do backup/ops só para as faixas OSN da Oracle, ensaio de
   restauro do lake (`lake-restore-test.sh`: 374/374 objetos).
11. ✅ (2026-11-14) 6.ª revisão crítica: 79,6/100. Corrigido logo o arranque de um cluster novo (o projeto `bootstrap`
   tem de existir antes da `root`); ensaio de restauro com imagem fixa e prazo.
13. ✅ (2026-11-14) Pós-6.ª revisão (ADR-014): ensaio de restauro do lake **diário** (`ops/lake-restore-drill`, MD5 de
   cada objeto, alarme `lake_drill_success` em falta há 2 dias), pods recusados em namespaces sem
   `platform/network-reviewed`, `trivy config` no CI, lakeFS fixo por digest, cópias locais do estado do Terraform apagadas.
14. ⬜ Silver local a falhar desde a hora 18 (G2: 65% dos minutos e 158 leituras em conflito); a Oracle está bem. Causa
   provável (7.ª revisão): a VM do Lima em pausa quando o Mac dorme (buracos de 15–29 min no writer). Confirmar.
16. ⬜ **Crescimento do lake** (medido 2026-11-14: 33 MB em 9,5 h na Oracle, ~80 MB/dia, 30% metadados do lakeFS por
   haver um commit por minuto). A este ritmo: alarme dos 12 GB em ~5 meses, 20 GB grátis em ~7–8. Plano (ADR-015):
   commits da bronze menos frequentes, compactação horária, retenção da bronze crua, GC do lakeFS (Spark, semanal) e
   poda da cópia imutável com uma identidade que não a da VM.
   - ✅ (2026-11-14) **Retenção da bronze crua: 15 dias** (decisão do Stéphane), aplicada pelo `lake_housekeeping`
     (03:30) nos dois clusters; provada (0 dias a sair, como devia). Primeira remoção real na Oracle a 2026-11-30.
   - ✅ (2026-11-15) GC do lakeFS (semanal, Oracle, só a marcar) e poda mensal da cópia (`lake-backup-prune.sh`).
   - ✅ (2026-11-22) Relatório da GC lido e primeira remoção revista (mark `ft61nsgdnd200091uomg`, 2 objetos); desde
     então a GC marca e remove todas as semanas (`GC_SWEEP: "true"` em `envs/oracle/lakefs-gc/gc.yaml`).
17. ✅ (2026-11-15) 8.ª revisão (83,9/100), tratado (resta o disco só de leitura no backup/ops): reservar CPU/memória ao sistema no kubelet e limites de CPU nos pesados
   (causa do incidente do k3s); a validade das exceções do Trivy só dispara com um scan agendado; folga de memória
   da GC (PriorityClass baixa, driver menor); sinal de vida da GC; o teste de arranque também para a Oracle e mais
   fundo; imagem da GC por digest e sem token de service account; invariante GC (15 d) ≥ vida dos dumps (14 d);
   disco só de leitura no backup/ops. ✅ Corrigido logo: a poda só apaga o que está em falta há 30 dias.
   - ✅ DAGs novos começam ativos (`dags_are_paused_at_creation: False`): o git decide o que corre.
15. ✅ (2026-11-15) 7.ª revisão (81,6/100) corrigida: o ensaio de restauro não escala
   (um `stat` por objeto, duas cópias do lake no disco), multipart sem verificação, pods de backup/ops sem
   `securityContext`, disco real (47 GB) diferente do Terraform (100 GB), o ensaio não deixa rasto.
   Feito: ensaio que escala (1668 objetos em segundos, alarme imediato se falhar), pods endurecidos (CI falha em
   HIGH), disco a 100 GB (o limite grátis é 200), imagens dos charts por digest, teste de arranque do zero no CI.
   Incidente: aplicar os digests de uma vez levou a carga a 14 e o k3s reiniciou (sem perda); runbook: aos poucos.
12. ⬜ **A seguir à 6.ª revisão (não esquecer):** operador Kubernetes do Tailscale, para nomes com HTTPS grátis
   (`https://airflow.<tailnet>.ts.net`, grafana, argocd, lakefs, openmetadata). Precisa de um OAuth client do Tailscale
   criado pelo Stéphane (segredo no cofre); ~30–50 MB de RAM por serviço. O Ingress por `sslip.io` fica como alternativa.

---

## 13. Onde estamos e o que vem a seguir

O registo do dia a dia (o que se fez, medições, incidentes) está em [`docs/diario.md`](diario.md); este plano guarda só os
objetivos, as fases e os seus DoD. O estado de cada fase está no seu cabeçalho (secção 8) e o de cada decisão no
[índice dos ADRs](adr/README.md).

A seguir (atualizado a 10-12, avaliação independente "10-12b"):
1. As avaliações de 08-12 e 10-12: corrigidas no `b52f4df` (exceto o que precisa de decisão ou de infraestrutura). A de
   10-12b (relatório nas notas da sessão): correções no disco, por rever — compare-and-set do `LATEST_STABLE` (M4),
   `python -m ml.registry seal` para os modelos sem sha256, verificação do índice dos ADRs nos testes, README honesto
   sobre o G1 (o bronze não tem hook), e a `industrial-ui` a ler o modbus real (ver o README dela).
2. **Por implantar:** o `b52f4df` (ADR-031, a reparação do bronze atrasado; o registo do ML só trata "não existe" como
   "sem modelo") não está em produção. A plataforma ainda fixa as DAGs e a imagem no `84a1d6d`
   (`platform/airflow/values.yaml`: `tracking_ref` e `MODBUS_PIPELINES_IMAGE`). Promover depois de o Stéphane rever.
3. Rotação do repositório lakeFS (ADR-021) antes de 1-1-2027: o script, o `lake.env` e as variáveis por ConfigMap já
   estão na plataforma (`84adb0c`) e na Oracle (`a71f292`). Falta: o ensaio completo cronometrado com o runbook exato,
   a chave de leitura do `lake-2027` em dezembro e a rotação a 1-1-2027 (runbook da plataforma).
4. Esperas: semana de memória do Superset (até 12-12, fecha a Fase 7); validação do ML ao vivo (até ~05-01-2027, fecha
   a Fase 8).
5. Decisões pendentes do Stéphane: ADR-030 (identidades no lakeFS: A ou B). O ADR-031 foi aceite a 10-12 e a
   interface própria (ADR-029) está decidida e em curso.
6. No fim: revisão de código e atualização do livro.
