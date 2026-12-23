# ADR-030: Identidades no lakeFS e o que os hooks podem garantir

**Estado:** aceite a **A** (Stéphane, 10-12): deteção diária, sem identidades. Implementado no disco (secção 7).
**Liga a:** ADR-008 (gates e imposição; "Limites do lakeFS open source"), ADR-027 (registo dos modelos), ADR-019
(releases), `quality/hooks/`.

## 1. O problema
Todos os componentes (Airflow, writer, collector, ops) usam a **chave de administrador** do lakeFS. Com essa chave,
qualquer um deles pode escrever em `_lakefs_actions/` (o bypass `gates_installer=true`, que qualquer cliente pode pôr),
mover o `LATEST_STABLE`, ou trocar um modelo do ML. O ADR-008 já o dizia: os gates impedem **acidentes e escritas
por fora do pipeline**, não quem tem a chave.

## 2. O que já se fechou sem identidades (09-12, no disco)
- **Remoções:** o G3 recusa qualquer remoção de `gold/`; o G2 só deixa sair silver com a prova de retenção
  `_gates/retention/silver/dt=D.json` (escrita por `gold/retention.py`). Antes, apagar passava sem gate.
- **Modelos do ML:** novo hook `ml_pre_merge.lua` (na ação `g2`, por causa do bug de concorrência do lakeFS 1.86): um
  `model.joblib` só entra com o `card.json` que traz o seu checksum do lakeFS e um `model_sha256` com 64 caracteres
  `0-9a-f`; um `APPROVED` só aponta para uma versão que existe e bate com o card; nada em `ml/models/` se apaga.
  O hook valida a presença e o formato do SHA-256, mas não recalcula o conteúdo; é o `registry.load` que confere o
  **sha256** dos bytes contra o card antes do `joblib.load` (um pickle executa código ao carregar).
- **Limite honesto:** tudo isto protege contra enganos. Quem tem a chave de administrador consegue escrever um card
  novo com o checksum de um modelo malicioso. Só uma identidade por componente fecha isso.

## 3. Correção dos factos (10-12)
A versão de 09-12 deste ADR dizia que o servidor ACL dava políticas **por prefixo** (`_lakefs_actions/*`, `ml/models/*`).
**Não dá.** Segundo a documentação do lakeFS, o servidor ACL (em `contrib/auth/acl`, fora do núcleo desde a 1.0) tem só
quatro níveis fixos: Read, Write, Super, Admin. Os três primeiros podem limitar-se a um **repositório**, o Admin é
global. A própria documentação chama-lhe **implementação de referência, não adequada para produção**.

**Quem tem hoje a chave de administrador** (verificado nos manifests a 10-12):
- o writer (ingest), que escreve o bronze; o collector **não** a tem;
- as tarefas do Airflow (silver, gold, release, ML);
- na Oracle, no namespace ops: o silver-freshness, o pipeline-freshness e o ensaio de restauro (só leem);
- a GC do lakeFS (lê e marca para apagar).

## 4. Opções

| | O que é | O que fecha | Custo e risco |
|---|---|---|---|
| **A** | Aceitar o limite (ADR-008) e reforçar a **deteção** | nada se impede; um job diário compara os commits do `main` com o que os pipelines deviam ter feito e alarma se encontrar um commit com `gates_installer`, um `_lakefs_actions/` mudado ou um modelo/`LATEST_STABLE` mexido fora das tarefas | €0, ~1 dia; nada novo a manter |
| **B** | Servidor ACL de referência, chaves por componente | os leitores (ops, ensaio, freshness) passam a **Read**; o writer e o Airflow ficam **Write** no repositório; só o instalador dos hooks e a GC ficam Admin/Super | ~50–100 MiB; uma peça "não para produção" no caminho de **todos** os pedidos ao lakeFS (se cair, para tudo); o restauro tem de a incluir. **Não impede o writer nem o Airflow de escreverem `_lakefs_actions/`**: com Write podem escrever qualquer caminho do repositório |
| **C** | lakeFS Cloud/Enterprise (RBAC por prefixo) | tudo | pago: excluído |

## 5. Recomendação
**A.** O B troca uma fragilidade conhecida (a chave partilhada) por outra pior (uma peça de referência no caminho de
todos os pedidos), e mesmo assim não fecha o bypass para quem escreve, que é onde está o risco. Com A, uma escrita
fora do sítio não se impede, mas **vê-se no dia seguinte** com prova (o commit, o caminho, a hora) e o rollback do
gold está medido em 0,33 s. Juntar a A: os leitores do namespace ops deixam de usar o lakeFS quando o mesmo dado
existe no Postgres do BI (o `LATEST_STABLE` já está em `gold.release_status`).

## 6. Decisão
**A** (Stéphane, 10-12). O B volta a ser considerado só se o servidor ACL do lakeFS deixar de ser "de referência" ou
ganhar permissões por caminho.

## 7. Implementação (10-12)
- `pipelines/src/silver/audit.py`: para cada commit normal do `main` (os merges não trazem mudanças suas) das
  últimas 26 h, cada caminho mudado tem de vir num commit com a marca de quem escreve ali:
  `_lakefs_actions/` → `gates_installer`; `_releases/` (incluindo o `LATEST_STABLE`) → `release`;
  `ml/models/` → `ml_task`; `ml/` → `ml_predictions`; `gold/` → `gold_version`; `silver/` → `bronze_files` (ou um
  commit de retenção a apagar). O bronze e os `_gates/` não têm regra (o writer escreve o bronze; as atestações vêm
  sempre no commit do pipeline). As reinstalações de hooks (o bypass) mostram-se sempre, mesmo legítimas.
- `lake_housekeeping`, tarefa `audit_main` (03:30 UTC): escreve cada achado no log e **falha** se houver algum.
- Limite honesto: quem tem a chave também consegue pôr a marca certa num commit. A auditoria apanha enganos e
  escritas por fora do pipeline, não um atacante que conheça este ficheiro.
- **Alarme OCI (plataforma):** a tarefa escreve commits, achados e reinstalações na tabela `lake_audit` do Postgres do BI;
  o `pipeline-freshness` publica `lake_audit_findings` e `lake_audit_age_hours`, e `terraform/oracle/alarms.tf` alarma
  achados > 0 ou auditoria com mais de 28 h. As reinstalações ficam no log/tabela, mas **não têm alarme próprio**.
- Testes: 4 com um histórico falso e 1 contra o lakeFS real (`test_lakefs_integration`, por correr com o cluster).

Fontes: [Access Control Lists](https://docs.lakefs.io/reference/security/access-control-lists.html),
[ACL server implementation](https://docs.lakefs.io/security/ACL-server-implementation/),
[Why moving ACLs out of core lakeFS](https://lakefs.io/blog/why-moving-acls-out-of-core-lakefs/).
