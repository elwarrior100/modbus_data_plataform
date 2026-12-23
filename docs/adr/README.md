# Índice dos ADRs

Uma linha por decisão: o estado completo (e as atualizações) está no topo de cada ADR. Gerado a 09-12 a partir
dos ficheiros; ao criar ou mudar o estado de um ADR, atualizar esta tabela.

| ADR | Decisão | Estado |
|---|---|---|
| [000](000-spike-lakefs-duckdb.md) | leitura de Parquet num branch lakeFS com DuckDB | concluído |
| [001](001-runtime-kubernetes.md) | k3s numa VM Lima | aceite |
| [002](002-armazenamento-s3.md) | SeaweedFS | aceite |
| [003](003-simulador-ot.md) | escravo Modbus próprio em Python | aceite |
| [004](004-gateway-opcua.md) | asyncua + pymodbus, no mesmo contentor que a linha série | aceite |
| [005](005-gitops-argocd.md) | ADR-005 — GitOps com Argo CD (app-of-apps) | aceite |
| [006](006-ingestao-e-bronze.md) | spool no PostgreSQL, lotes congelados e escrita idempotente | aceite |
| [007](007-airflow-e-silver.md) | ADR-007 — Airflow 3 e o pipeline bronze → silver | aceite |
| [008](008-gates-e-imposicao.md) | Gates G2/G3 e imposição por hook do lakeFS | aceite |
| [009](009-openmetadata.md) | OpenMetadata no cluster (catálogo, linhagem, histórico dos gates) | aceite e implementado |
| [010](010-repos-gitops.md) | separar em repositório de plataforma (GitOps) + um repositório por projeto | aceite e implementado |
| [011](011-segredos-oci-vault.md) | segredos num cofre (OCI Vault) lidos pelo External Secrets Operator | aceite e implementado |
| [012](012-promocao-entre-ambientes.md) | promoção entre ambientes (o Mac segue o `main`, a Oracle segue o `oracle`) | aceite e implementado |
| [013](013-backups-e-fiabilidade.md) | backups e fiabilidade da Oracle | aceite e implementado |
| [014](014-acesso-e-isolamento-de-rede.md) | acesso pelo browser, saída restrita e isolamento por omissão | aceite e implementado |
| [015](015-retencao-e-crescimento-do-lake.md) | retenção e crescimento do lake | implementado |
| [016](016-copia-do-lake-em-pacotes.md) | cópia do lake em pacotes, para caber nos pedidos grátis | aceite e implementado |
| [017](017-corta-custos-automatico.md) | corta-custos automático (quotas a zero e VM desligada a €1) | aceite e implementado |
| [018](018-precisao-do-relogio-e-g2-02.md) | precisão do relógio do equipamento e a regra G2-02 | proposto, código por rever → implementado |
| [019](019-gold-e-releases.md) | gold, gate G3 e releases (Fase 6) | escolhas feitas → implementado e em produção |
| [020](020-crescimento-do-lake-e-metadados.md) | crescimento do lake, metadados do lakeFS e retenção da silver | aceite |
| [021](021-rotacao-do-repositorio-lakefs.md) | um repositório lakeFS por período (teto para os metadados e para a GC) | aceite → script e ensaio em curso |
| [022](022-bi-e-dashboard-live.md) | BI e dashboard live (Fase 7) | aceite |
| [023](023-dashboard-de-qualidade.md) | Dashboard de qualidade (Fase 7) | aceite |
| [024](024-estado-inicial-do-gold.md) | estado inicial do gold e ordem dentro do segundo | proposto → implementado |
| [025](025-limite-da-deriva-g3-06.md) | o limite da deriva (G3-06) tem de depender do número de pontos | aceite → implementado |
| [026](026-dashboard-executivo.md) | Dashboard executivo, Superset e o OpenMetadata por horário (Fase 7) | aceite com condições |
| [027](027-ml-series-temporais.md) | ML de séries temporais (Fase 8) | proposto → aceite e em produção |
| [028](028-ensaio-de-reconstrucao.md) | O ensaio de reconstrução (DoD da Fase 9) | aceite a opção C |
| [029](029-interface-propria.md) | A interface própria (Fase 10) | aceite (10-12, §8): FastAPI + React, repositório industrial-ui |
| [030](030-identidades-no-lakefs.md) | Identidades no lakeFS e o que os hooks podem garantir | aceite (A: deteção diária, `audit_main`) |
| [031](031-bronze-atrasado.md) | bronze atrasado: a silver refaz sozinha as horas das últimas 48 h; o gold publicado não muda | aceite (G1: o gold publicado não muda) |
| [032](032-estado-em-cada-hora.md) | O estado de cada ativo em cada hora: snapshot das flags no collector de 5 em 5 min | aceite (17-12) |
| [034](034-riscos-seguranca-aceites.md) | Riscos de segurança aceiteitos: identidade por VM, lakeFS admin único, credenciais partilhadas | aceite (23-12) |
