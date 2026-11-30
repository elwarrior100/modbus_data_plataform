# ADR-023: Dashboard de qualidade (Fase 7)

**Estado:** aceite (2026-11-25): Q1, o instante do G1 sem ler a spool e os 6 painéis, com as condições de uma revisão
independente (secção 7). Na Oracle desde 29-11.
**Liga a:** PLAN Fase 7 ("dashboard de qualidade"), ADR-022 §6 passo 3 (dashboards como código, no Grafana), ADR-008
(gates e imposição), ADR-019 (G3 e releases).

## 1. O que o dashboard tem de responder
Numa só página, sem abrir o lakeFS nem o OpenMetadata:
1. **Os gates estão a passar?** G1 por lote (bronze), G2 por hora (silver) e G3 por dia (gold), com `pass` / `warn` /
   `fail` e **a regra e o detalhe** quando não passa ("G2-01 PUMP-01: 41 de 60 minutos com dados").
2. **Os dados estão completos?** Por ativo e sinal: amostras boas (`good_ratio`), minutos com dados, horas sem silver.
3. **Os dados estão frescos?** Atraso do live, a última hora de silver no `main`, a idade da última release e o
   `LATEST_STABLE`.
4. **O caminho live está são?** Falhas do trigger (`live.health`), amostras com `clock_skew`, a latência medida (DoD 1).

## 2. Onde estão hoje os dados (medido a 24-11 na Oracle)
| O quê | Onde está | O Grafana chega lá? |
|---|---|---|
| G1 por lote | tabela `batches` da spool (`batch_id`, `state`, `rows`, `detail`), **sem instante**; o relatório completo de um lote rejeitado fica no lakeFS (`bronze/_rejected/…`) | não: o `grafana_live` só lê o esquema `live` (de propósito, ADR-022) |
| G2 por hora | `_gates/g2/dt=…/hour=….json` no lakeFS + OpenMetadata | não |
| G3 por dia | `_gates/g3/dt=….json` no lakeFS + OpenMetadata; o resumo (`g3`) em `serving.releases` | não (não há datasource para a base `serving`) |
| Completude por sinal | gold no Postgres: `gold.fact_tag_hour` (`samples`, `good_ratio`, `minutes_with_data`), `gold.kpi_asset_day` (`coverage`, `complete`, `no_data_s`) | não (mesma razão) |
| Live | `live.readings`, `live.health` | sim |

## 3. Decisões e opções

### Q — De onde o Grafana lê os resultados dos gates
| Opção | Como | Memória | Prós / contras |
|---|---|---|---|
| **Q1 — uma tabela de resultados no Postgres `serving` (R)** | as tarefas que já enviam o G2 e o G3 ao OpenMetadata escrevem também uma linha por regra em `quality.gate_results` (gate, partição, ativo, regra, severidade, valor, limite, detalhe, commit do lakeFS); o G1 entra por uma vista no esquema `live` sobre a `batches` da spool | 0 | o Grafana faz SQL simples; o histórico fica no Postgres (~1 MB/ano). Contra: mais uma escrita (em melhor esforço, como o OpenMetadata) e um papel novo só de leitura na base `serving` |
| Q2 — o Grafana lê a API do OpenMetadata | o plugin Infinity (JSON por HTTP) consulta os casos de teste do OpenMetadata | ~0 | sem cópia. Contra: um plugin novo, consultas frágeis a uma API grande, e o dashboard morre se o OpenMetadata estiver parado (a saída P2 do ADR-022 para o OpenMetadata) |
| Q3 — métricas no Prometheus | as tarefas mandam números para um Pushgateway | ~30 MB | bom para contagens e alertas. Contra: sem texto (o detalhe da regra), mais um serviço, e o Prometheus guarda poucos dias |
| Q4 — esperar pelo Superset | o dashboard de qualidade no Superset, quando o B1 estiver ligado | — | só um BI para tudo. Contra: atrasa, e o Superset é para negócio, não para operação |

**Recuperar o passado:** com Q1, um comando lê os `_gates/` do lakeFS e carrega o que já existe (desde 9-11 o G2, desde
23-11 o G3), para o dashboard não começar vazio. Idempotente, como o `sync` do S1.

### G1 — O instante de cada lote
A `batches` não guarda quando o lote foi validado. A proposta inicial (uma vista que o calculava com `min/max(ingest_ts)`
na `events`) foi **recusada pela revisão** (secção 7): ver a secção 7, condição 1.

### P — Os painéis (todos num só dashboard, "Modbus · Qualidade", em código no git)
1. **Semáforo:** o último estado de G1, G2 e G3, a release em `LATEST_STABLE` e a idade dela.
2. **G2 por hora (7 dias):** uma grelha dia × hora com a cor do resultado: os buracos do Mac a dormir e os reinícios
   veem-se logo.
3. **Regras que avisaram ou bloquearam:** uma tabela com o gate, a partição, a regra, o ativo e o detalhe.
4. **Completude:** `good_ratio` e minutos com dados por ativo e por dia, a partir do gold da release estável.
5. **Live:** falhas do trigger, atraso agora, percentagem com `clock_skew`.
6. **Latência (DoD 1):** os resultados do `tests/phase7/latency.py`, guardados numa tabela pequena quando o teste corre
   (para o número medido ficar à vista, não só no PLAN).

## 4. Custo e memória
€0 em todas. Q1 não acrescenta processos: uma tabela pequena e um papel de leitura. O Grafana já está ligado.

## 5. Escolhas do Stéphane
1. Fonte dos resultados dos gates: **Q1** (tabela no Postgres, recomendado), Q2, Q3 ou Q4?
2. O instante do G1 calculado das amostras (recomendado) ou uma coluna nova na spool?
3. Os 6 painéis acima, ou tirar/acrescentar algum?

## 6. Ordem proposta (depois das escolhas)
1. `quality.gate_results` + a escrita no `silver_hourly` e no `gold_daily` + o comando que recupera o passado (testes).
2. A vista do G1 no esquema `live`; o papel `grafana_serving` e a datasource no Grafana (plataforma).
3. O dashboard em código; ensaio no cluster local; promoção; ver os painéis na Oracle.

## 7. Escolhas (2026-11-25) e condições da revisão independente
O Stéphane aceitou as recomendações, se um revisor independente as aceitasse. O revisor (um agente, só leitura na Oracle
e no código) deu **aceite com condições**. Mediu na Oracle a 25-11:
- a spool `events` tem 5,1 milhões de linhas (1,7 GB, de 21-11 a 25-11) e índice em `batch_id`;
- a `batches` tem 1 873 lotes, todos `exported`, nenhum `rejected`;
- a vista proposta para o G1 obrigava a ler a `events` inteira (*Parallel Seq Scan*) a cada refresh, num nó com o CPU a 93 %;
- as bases `serving`, `airflow` e `postgres` deixavam qualquer papel ligar-se (CONNECT para PUBLIC);
- a NetworkPolicy já deixa o Grafana chegar à porta 5432.

A spool não guarda 7 dias sozinha: quem impõe os 7 dias é o CronJob `spool-retention`, que apaga os lotes exportados
ao fim de 7 dias e os recusados ao fim de 30.

| # | Condição | Como ficou cumprida |
|---|---|---|
| 1 | O Grafana não lê `events` nem `batches` (G1) | Um trigger `live_g1` (AFTER UPDATE OF state em `batches`) copia cada lote terminado (`exported` → pass, `rejected` → fail) para a hypertable `live.g1_batches`, com `validated_at = now()`. Retenção de 30 dias. Em melhor esforço, como o `live_copy`: um erro nunca falha o writer. O vigia do collector recria-o depois de um restauro. Teste: `test_each_finished_batch_lands_in_g1_batches_and_the_writer_never_fails`. `EXPLAIN` na Oracle (29-11): só o índice de `g1_batches`. |
| 2 | Chave e escrita idempotente; `merged` e commit depois do merge; o fail com o branch | `quality.gate_runs`, com chave (gate, partição), e `quality.gate_findings`, com chave (gate, partição, regra, ativo, n). Cada partição se grava numa só transação: upsert mais DELETE e INSERT das regras. A gravação faz-se **depois** do merge (`merged = true`, `ref` = o commit do `main`) ou antes de levantar o fail (`merged = false`, `ref` = o branch). Testes: `test_running_the_same_hour_twice_keeps_the_same_rows` e `test_a_failed_hour_is_recorded_with_its_branch_and_the_rules`. |
| 3 | Reconciliação diária e ensaio de restauro | `GateResults.sync` corre todos os dias na tarefa `serve`, com `all_done`, por isso também nos dias de fail. Compara o checksum do lakeFS (uma só listagem, sem ler os ficheiros iguais) e lê os branches `silver-*`/`gold-*` por juntar. Teste: `test_sync_rebuilds_everything_from_the_lake_after_a_restore` (TRUNCATE e depois `sync` dá as mesmas linhas). Também no lakeFS real: `test_gate_results_sync_on_the_real_lakefs`. |
| 4 | Falhas antigas | O `sync` lê os branches por juntar que ainda existem. Uma falha cujo branch já foi apagado pela limpeza não se recupera (escrito no módulo). |
| 5 | O papel `grafana_serving` com as regras do `grafana_live`; REVOKE CONNECT FROM PUBLIC | Plataforma: `bootstrap-postgres-serving.sh` (ver o PLAN) |
| 6 | O comentário da NetworkPolicy | Plataforma |
| 7 | Origem da tabela da latência | O `tests/phase7/run.sh` grava cada medição em `quality.latency_runs` através de `kubectl exec … psql -U postgres` (a mesma via dos scripts de bootstrap). O Grafana só lê. |
| 8 | Quem impõe os 7 dias da spool | O CronJob `spool-retention` (ver acima) |
