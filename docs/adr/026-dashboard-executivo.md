# ADR-026: Dashboard executivo, Superset e o OpenMetadata por horário (Fase 7)

**Estado:** aceite com condições (2026-12-01). O Stéphane aceitou E1, P2a e C1 se um revisor independente aceitasse.
O revisor (um agente, só leitura no código e na Oracle) deu **aceite com condições** nas três (secção 6). O Stéphane
aceitou o plano do revisor (secção 7) e juntou-lhe um passo de poupança de memória (o passo 3). Em curso: passo 1.
**Liga a:** PLAN Fase 7 (DoD 2: "o BI responde a perguntas de negócio — consumo específico da bomba por turno — sem SQL
ad-hoc") e §9 (perfis), ADR-022 (B1, P1, condições 7.3 e 7.4), ADR-019 (gold, `LATEST_STABLE`), ADR-023, ADR-024.

## 1. O que o dashboard tem de responder
Para quem gere a fábrica, numa página, por ativo, por dia e por turno (A, B, C), sobre o gold servido na base `serving`
(`gold.kpi_asset_day`, `gold.kpi_asset_shift`; 72 turnos a 01-12):
1. **Disponibilidade** e as paragens: disponibilidade, avarias, MTBF e MTTR.
2. **Energia:** kWh por ativo; **consumo específico** da bomba (kWh/m³); COP do chiller; rendimento da bomba e do motor.
3. **Alarmes** por 24 h a funcionar.
4. **Confiança nos números:** a cobertura e os dias incompletos assinalados, o `LATEST_STABLE` e quantas releases
   alimentam o intervalo escolhido. Sem isto, o MOTOR-01 de 23-11 teria aparecido "0 % disponível" (ADR-024).

Medido a 30-11 na Oracle: CHILLER-01 98,5 % disponível e COP 4,97; MOTOR-01 99,7 %; PUMP-01 98,4 % e 0,115 kWh/m³.

### 1.1 As métricas: sempre rácio das somas
Um rácio de vários dias ou turnos calcula-se **somando o numerador e o denominador e dividindo no fim**, nunca com a
média dos rácios (um turno quase parado pesaria tanto como um turno cheio). As fórmulas repetem as do gold
(`pipelines/src/gold/build.py`, `kpi_asset_day`/`kpi_asset_shift`), agregadas:

| Métrica | Fórmula no Superset | Notas |
|---|---|---|
| Disponibilidade | Σ `run_planned_s` ÷ Σ `planned_with_data_s` | exclui as paragens planeadas **e os segundos sem dados**: por isso a cobertura aparece sempre ao lado |
| Cobertura | 1 − Σ `no_data_s` ÷ Σ (`hours` × 3 600) | |
| MTBF (h) | Σ `run_s` ÷ 3 600 ÷ Σ `failures` | vazio (nunca 0) sem avarias |
| MTTR (h) | Σ `fault_s` ÷ 3 600 ÷ Σ `failures` | vazio sem avarias |
| Alarmes / 24 h | Σ `alarms` × 86 400 ÷ Σ `run_s` | só ativos com alarme (no CHILLER-01 `alarms` é NULL e fica fora do denominador) |
| kWh/m³ (bomba) | Σ `energy_kwh` ÷ Σ `volume_m3` | só linhas com `energy_s > 0` e `volume_m3 > 0`, como no gold |
| COP (chiller) | Σ `useful_kwh` ÷ Σ `useful_basis_kwh` | só `asset_type = 'chiller'` |
| Rendimento (bomba, motor) | Σ `useful_kwh` ÷ Σ `useful_basis_kwh` | só `asset_type IN ('pump','motor')` |

**Junção com `gold.dim_asset`:** sempre por `(release, asset_id)`. A vista tem uma linha por ativo **e por release**
(24 linhas = 8 releases × 3 ativos a 01-12); juntar só por `asset_id` multiplicava todas as somas por 8.

## 2. Memória na Oracle (revisor, 01-12)
- Nó: 10 857 Mi alocáveis (MemTotal 11 925 Mi); em uso 7 856–8 212 Mi (72–75 %); swap 4 GiB com ~163 Mi usados.
- O Prometheus só guarda **2 dias** (`retention: 2d`): a semana de medição do ADR-022 §7.4 não se pode fazer com ele.
  O revisor usou a métrica `MemoryUtilization` do OCI (90 dias), calibrada contra o `kubectl top` (+~580 Mi).
- **Pior momento da semana:** domingo 29-11 às 05:15 (`lakefs-gc`), ≈ 9,5 GiB ≈ **88 % do alocável**. Com o
  Superset (+700–800 Mi): **≈ 95–96 %**. Por isso a P2c (tudo ligado) fica excluída.
- **Com a P2a** (OpenMetadata e OpenSearch, ~2,1 GiB, só na janela): fora da janela ≈ **75 %** com o Superset; dentro
  da janela, se ela coincidir com o gold das 02:40, ≈ **86–87 %** (só ~3 pontos abaixo do limite de 90 %).
- Arranque a frio medido: OpenSearch 61 s; OpenMetadata 43 s de migrações + 136 s: **≈ 4 min** em série.

## 3. Decisões
| | Escolha | Condições (secção 6) |
|---|---|---|
| **E** | **E1** — dashboard executivo no Superset | só depois da P2a a funcionar e medida; se o pico na janela passar 90 %, o Superset passa a ser ligado a pedido (P3) |
| **P2** | **P2a** — OpenMetadata e OpenSearch ligados só numa janela por noite e à mão | Argo CD a ignorar as réplicas, recuperação do catálogo, `om.sh up` com validade |
| **C** | **C1** — Superset como código: YAML exportado no git, importado por um Job | importação que **substitui**, passwords fora do git |

Recusadas: E2 (dashboard no Grafana e Superset depois: as métricas ficariam definidas duas vezes), E3 (sem Superset:
o DoD 2 não se cumpre), P2b (só à mão: a publicação noturna falharia), P2c (tudo ligado: ≈ 95 % ao domingo), C2
(dashboards só na UI: contra os dashboards como código do ADR-022 §6).

**Porque não outro catálogo mais leve:** o OpenMetadata exige sempre um motor de pesquisa (Elasticsearch ou
OpenSearch), também na 2.x; e já corre muito abaixo do tamanho recomendado (8 GiB para a pesquisa, 16 GiB para o
servidor; aqui ~1 GiB cada). Trocar (por exemplo pelo Marquez, só linhagem, sem motor de pesquisa) obrigava a refazer
o catálogo do gold e os casos de teste do G2/G3. A P2a recupera quase a mesma memória sem isso.

## 4. A janela do OpenMetadata
A P2a tem efeitos para além da publicação das 02:40, que o plano tem de cobrir:
- o `silver_hourly` publica o G2 no OpenMetadata **a cada hora**: fora da janela essas publicações falham (em melhor
  esforço, sem erro);
- reprocessamentos, rollbacks (`publish_release`) e o catchup depois de uma paragem acontecem fora da janela;
- o `ui.sh` e o serviço Tailscale do OpenMetadata não respondem fora da janela (é preciso `om.sh up`).

Por isso o catálogo deixa de depender de estar ligado no momento certo: **uma tarefa de recuperação** (passo 5) reenvia
o que ficou para trás (G2 das últimas ~26 h, G3 e catálogo dos dias por enviar, e a release do `LATEST_STABLE`; o
`push_g2` já é idempotente).

**Horário.** O revisor propôs 02:05–03:20, para o OpenMetadata estar pronto quando o `gold_daily` publica às 02:40.
Mas assim a janela coincide com o momento mais apertado da noite (o gold e a cópia para o BI, 86–87 % com o Superset).
Com a tarefa de recuperação, o catálogo pode ser publicado **depois** do gold: a proposta é ligar às **02:50** (pronto
~02:55, depois do gold e do `serve`, que acabam ~02:41), publicar às **03:05** (depois do `lake-sync` das 03:00, ~48 s)
e desligar às **03:25**, antes do `lake_housekeeping` das 03:30 e longe do `lakefs-gc` de domingo às 05:00. A hora
exata fecha-se no passo 6, com as duas noites observadas.

**PLAN §9.** A regra "um perfil é um conjunto de recursos do Argo CD, não um `kubectl apply` manual" continua: o
horário é um CronJob declarado no git e o Argo CD ignora só o campo `replicas` destes dois. O `om.sh up [horas]` é a
única exceção manual, e expira sozinho.

## 5. Poupança de memória (pedido do Stéphane, 01-12)
| Medida | Ganho estimado |
|---|---|
| A janela do OpenMetadata fora do pico do gold (secção 4) | ~5–8 pontos no pico da noite |
| Heap do OpenSearch de 512 MB para 256 MB (catálogo de poucas dezenas de tabelas); testado no cluster local primeiro | ~250 Mi com ele ligado |
| Prometheus: deixar de recolher as métricas do API server que o k3s repete pelo endpoint do kubelet (28 683 das 68 562 séries vêm do kubelet), mantendo as que os alarmes e dashboards usam | ~100 Mi |

Ficaram de fora: um limite de memória ao k3s (`GOMEMLIMIT`; o processo usa 1 352 Mi), porque troca memória por CPU num
nó já a 60–74 % e mexe no nó fora do GitOps; e o Argo CD a ignorar Events/Leases (~100 Mi), para mais tarde.

## 6. Condições do revisor
**E1 / Superset (ADR-022 §7.3 e mais):** chart e imagem arm64 fixados por digest, com o driver Postgres (nada de
`pip install` no arranque); 1 worker gunicorn gthread; sem Redis, Celery nem Postgres do chart; cache nulo; pool de
ligações limitado; `SECRET_KEY` e password do admin pelo External Secrets (chaves com o prefixo do namespace, e o
`ClusterSecretStore` a permiti-lo); namespace com a etiqueta `platform/network-reviewed`, NetworkPolicy própria e egress
sem internet; `AppProject` com o repositório Helm e o destino novos; base `superset` no `REVOKE … FROM PUBLIC` do
`bootstrap-postgres-serving.sh`; papel `superset_reader` só em `gold` (`statement_timeout`, limite de ligações, como o
`grafana_serving`); utilizadores de leitura sem SQL Lab; Tailscale Services; pico medido no cluster local incluindo o
`db upgrade`/`init`; requests iguais ao uso real e limite de 768 Mi.

**P2a:** `ignoreDifferences` em `/spec/replicas` **com** `RespectIgnoreDifferences` nas apps `openmetadata` (hoje não o
tem) e `openmetadata-dependencies`; CronJob com conta de serviço limitada por `resourceNames` ao `scale` dos dois e
imagem `kubectl` fixada por digest; sobe o OpenSearch, espera Ready, depois o OpenMetadata; desce fora da janela, exceto
se o `om.sh up` tiver deixado uma anotação de validade; o PVC do OpenSearch fica (`Retain`); confirmar que o token do bot
continua válido depois de um reinício.

**C1:** a importação usa o comando de importação de *assets* do Superset com **substituição** de todos os objetos
(base de dados, datasets com as métricas, gráficos, dashboard) e com as passwords passadas à parte — o
`import-dashboards` simples não substitui datasets e gráficos existentes (a confirmar na versão fixada); no git o URI da
base fica mascarado e o CI falha se aparecer uma password; a versão do Superset é a mesma na exportação e na imagem; o
Job é um hook `PostSync` com `BeforeHookCreation`; objetos apagados do git não desaparecem do Superset (documentado).

**Alarmes (ADR-022 §7.4, ainda não existem):** working set acima de 90 % do alocável e swap acima de 1 GiB.

## 7. Plano (cada passo fecha só com output real)
1. **Este ADR e o PLAN corrigidos** (fórmulas, junção, janela, efeitos da P2a, §9, medições). Fecha quando o Stéphane
   rever.
2. **Medir antes de mudar:** o `node-health` publica no OCI `node_mem_ws_pct` (máximo de 30 min do working set sobre o
   alocável), com alarmes > 90 % e swap > 1 GiB. Fecha com 48 h de pontos no OCI e os alarmes em `OK`.
3. **Poupança de memória** (secção 5): Prometheus e heap do OpenSearch no cluster local, depois na Oracle. Fecha com o
   antes/depois medido no `kubectl top` e no OCI.
4. **P2a no cluster local:** `ignoreDifferences`, o CronJob, o `om.sh`. Fecha quando, com as réplicas a 0 e uma
   sincronização forçada, as apps ficam `Synced`/`Healthy` e as réplicas a 0; o PVC fica; um `om.sh up` esquecido
   desce sozinho.
5. **Recuperação do catálogo** (projeto): tarefa que espera pelo OpenMetadata (até 10 min, melhor esforço) e reenvia G2,
   G3, catálogo e `LATEST_STABLE`. Fecha com os testes, e com o OpenMetadata parado a hora da silver não demora mais.
6. **P2a na Oracle, 2 noites observadas:** OpenMetadata pronto na janela, catálogo em dia (G2 das 24 h presente), token
   do bot válido, 0 alarmes, e o pico fora da janela ~2 GiB mais baixo no OCI.
7. **Superset no cluster local** com as condições da secção 6. Fecha com o pico medido e o leitor sem acesso a
   `serving.*` e `quality.*`.
8. **Datasets, métricas e dashboard (C1) no cluster local.** Cada métrica coincide com o SQL de referência numa semana e
   num turno, incluindo um dia incompleto; reimportar 2 vezes não duplica; uma métrica mudada no YAML chega ao Superset;
   o CI não deixa passar passwords.
9. **Superset na Oracle:** apps `Synced`/`Healthy`, `node_mem_ws_pct` < 90 % na janela, acesso pelo Tailscale.
   *Em curso (05-12, plataforma `600da24`):* a app passou para a lista partilhada (uma promoção leva-a à Oracle), as 4
   chaves `superset-superset-*-oracle` criadas no cofre com `vault-new-password.sh` (nenhuma mostrada), ingress
   `superset.100.108.9.15.sslip.io` e `superset.taila669aa.ts.net`, `svc:superset` no `tailscale-services.sh`. Com o
   dashboard vão as previsões do ML (ADR-027 passo 8). Memória antes: 53 % (`kubectl top`, 17:40 de sábado). **Falta ao
   Stéphane:** definir o serviço `svc:superset` na consola do Tailscale (porta tcp:443, tag:platform), como os outros.
   ✅ *Feito (08-12):* `svc:superset` definido, `https://superset.taila669aa.ts.net` com certificado válido. Encontrado e
   corrigido: o layout exportado apontava para os gráficos pelo id local (51–60), inexistente noutro Superset (caixas
   vazias e os gráficos numa linha extra); agora cada caixa leva o uuid do gráfico (plataforma `792adfe`, Oracle).
10. **DoD 2:** o Stéphane responde ao "consumo específico da bomba por turno" com cliques, sem SQL.
   ✅ *Cumprido (08-12, Superset da Oracle):* tabela sobre "KPIs por ativo e turno", dimensão `shift`, métrica
   "Consumo específico (kWh/m³)", sem SQL. PUMP-01, 22-11 a 05-12: A 0,115, **B 0,116**, C 0,115 kWh/m³ (iguais,
   como esperado: o simulador não distingue turnos).
11. **Semana P1** com um domingo: fecha se `node_mem_ws_pct` < 90 % e swap < 1 GiB; senão, Superset a pedido (P3).
    ✅ (13-12) Semana de 05-12 a 12-12 na Oracle: memória máxima 69,9 % (média 47,9 %), swap máxima 168 MiB. Fica o P1 (Superset sempre ligado).
    Fecha a Fase 7.

## 8. Adenda (01-12): o Superset sem o chart Helm — aceite (S3)
Achado ao preparar o passo 7: o **chart Helm oficial do Superset está descontinuado** (`deprecated: true` no
`Chart.yaml`; última versão 0.22.8, de 09-09, com o Superset 6.1.0). O projeto manda usar o novo *Superset Kubernetes
Operator*. E a imagem oficial `apache/superset:6.1.0` (arm64 existe, digest `sha256:16b50bbe…`) **não traz o driver do
Postgres** (`psycopg2` ausente, verificado num pod a 01-12): o chart resolvia isso com um `pip install` no arranque,
que a condição do revisor (secção 6) proíbe.

| Opção | A favor | Contra |
|---|---|---|
| S1 — chart descontinuado 0.22.8, fixado | funciona hoje; já pensado na secção 6 | sem correções; por omissão corre como root e traz Postgres e Redis próprios (desligar tudo); continua a precisar de imagem própria |
| S2 — o operador | é o caminho do projeto Superset | API `v1alpha1`; mais um controlador sempre ligado (memória); um CRD e um `AppProject` mais largos |
| **S3 — manifests nossos** | o mínimo que precisamos: um Deployment (1 worker gunicorn), um Job de `db upgrade`/`init`/importação, Service, NetworkPolicy, ExternalSecret; nada a desligar; tudo visível no git | ~150 linhas de YAML a manter; atualizar o Superset é mudar a imagem e reler as notas de versão |

**Decisão (01-12, o Stéphane aceitou): S3.** A imagem é nossa, construída na CI de imagens da plataforma como a
`lakefs-gc` (`images/superset`: `FROM apache/superset:6.1.0@sha256:…` mais o `psycopg2-binary` fixado por hash, arm64,
fixada por digest no manifest), o que cumpre "nada de `pip install`
no arranque". A importação (C1) usa `superset import-directory --overwrite` (existe na 6.1.0, verificado), que substitui
o que já existe; falta confirmar no passo 7 como fica a password da base (a exportação mascara-a): a ideia é o Job
definir a ligação com a password vinda do ExternalSecret antes de importar, e provar que reimportar não a apaga.
O resto das condições da secção 6 mantém-se; o passo 7 passa a "manifests e imagem própria" em vez de "chart fixado
por digest". Até ao passo 9 a aplicação e o segredo do Superset só existem no cluster local (`envs/local`), para uma
promoção à Oracle (passos 3 e 6) não o levar antes do tempo.
