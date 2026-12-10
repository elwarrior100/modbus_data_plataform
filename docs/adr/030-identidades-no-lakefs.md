# ADR-030: Identidades no lakeFS e o que os hooks podem garantir

**Estado:** proposto (09-12), por decidir com o Stéphane (secção 5). Nasce da avaliação de 08-12 (achado C2).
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
  `model.joblib` só entra com o `card.json` que traz o seu checksum do lakeFS; um `APPROVED` só aponta para uma versão
  que existe e bate com o card; nada em `ml/models/` se apaga. E o `registry.load` confere o **sha256** dos bytes contra
  o card antes do `joblib.load` (um pickle executa código ao carregar). Provado no lakeFS real local (12 testes).
- **Limite honesto:** tudo isto protege contra enganos. Quem tem a chave de administrador consegue escrever um card
  novo com o checksum de um modelo malicioso. Só uma identidade por componente fecha isso.

## 3. Opções para as identidades

| | O que é | Fecha o bypass? | Custo |
|---|---|---|---|
| **A** | Ficar como está (ADR-008) e documentar | não | 0 |
| **B** | Servidor ACL do lakeFS (open source, um serviço à parte que o lakeFS consulta): utilizadores e grupos com políticas por repositório e por prefixo (`_lakefs_actions/*`, `ml/models/*`, `_releases/LATEST_STABLE`) | sim: o writer não pode escrever fora de `bronze/`; só o instalador escreve hooks; só um humano aprova modelos | ~50–100 MiB de RAM, mais uma base no Postgres; €0; mais uma peça a manter e a ensaiar no restauro |
| **C** | lakeFS Cloud / Enterprise | sim | pago: **excluído** (custo zero) |

Com B, os hooks passam também a poder confiar no **committer** (cada componente com o seu utilizador) em vez do
metadado `gates_installer`, que deixaria de existir.

## 4. Recomendação
**B, mas só depois da rotação de 1-1-2027 e com um ensaio no cluster local primeiro:** é a única forma grátis de
dar uma chave a cada componente. Antes de decidir, confirmar no local (1) que o servidor ACL da versão do lakeFS que
usamos (1.86) existe como imagem ou se tem de ser construída na nossa CI, (2) a memória real, e (3) que o restauro
(ADR-028) o inclui.

## 5. Pergunta ao Stéphane
A (aceitar o limite) ou B (servidor ACL, depois da rotação)?
