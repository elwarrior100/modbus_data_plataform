# ADR-034: Riscos de segurança aceites — identidade por VM, lakeFS admin único, credenciais partilhadas

**Estado:** aceite (Stéphane, 2026-12-23). Documenta riscos conhecidos e as mitigações aplicadas.
**Liga a:** ADR-008 (gates e impoição), ADR-030 (identidades no lakeFS), ADR-011 (segredos OCI Vault),
ADR-014 (acesso e isolamento de rede), repo `platform` (NetworkPolicies, admission policies).

## 1. Contexto

A análise de segurança de 2026-12-23 (quatro revisões independentes do código e da infraestrutura)
identificou três riscos estruturais. Este ADR documenta porque são aceites, o que foi mitigado,
e o que ficaria por fazer se o orçamento algum dia permitir.

## 2. S1 — O instance principal da VM lê todos os segredos do vault

**O risco:** O OCI instance principal é atribuído **à VM inteira**, não a pods individuais. Todos os
pods nos namespaces `ops`, `backup` e `external-secrets` partilham a mesma identidade OCI. Um pod
comprometido em qualquer desses namespaces pode ler **todos** os secret-bundles do compartment
`platform-secrets`, não apenas os seus.

**Porque é aceite:**
- OCI instance principals são por-VM por design. Distinguir pods exigiria workload identity
  federation, que k3s não suporta nativamente.
- A alternativa (VMs separadas por função: uma para ESO, outra para backups, outra para ops)
  sai do Oracle Always Free (2 OCPU / 12 GB é toda a allowance gratuita).
- Os namespaces que **não** precisam de OCI (`ingest`, `ot`, `dashboard`, `data`, `superset`,
  `mlflow`, `openmetadata`, `despesas`) **não têm** acesso ao metadata endpoint — verificado a
  2026-12-23 por auditoria das NetworkPolicies.

**Mitigações aplicadas (2026-12-23):**
- NetworkPolicy `egress-allowlist` adicionada ao namespace `external-secrets` (antes não tinha
  nenhuma — o ESO tinha acesso de rede irrestrito ao cluster). Agora só alcança DNS, metadata
  endpoint, OCI APIs (OSN ranges) e a API do Kubernetes. **Nota:** esta mitigação atualiza o
  ADR-014, que previamente documentava a ausência propositada de policy neste namespace.
- As NetworkPolicies de `ops` e `backup` já restringiam egress ao metadata endpoint e às
  OCI APIs (OSN ranges de eu-madrid-1, verificadas semanalmente pelo CI).
- Admission policy `externalsecret-own-prefix`: cada namespace só pode ler segredos com o
  seu próprio prefixo no vault.

**Risco residual:** Um pod comprometido em `ops`, `backup` ou `external-secrets` lê todos os
segredos do vault. A deteção (auditoria de acessos OCI) é o mecanismo compensativo.

## 3. S2 — Credenciais admin do lakeFS partilhadas por vários namespaces

**O risco:** O lakeFS Community tem um **único utilizador admin** (limitação da edição gratuita,
documentada no ADR-008). As mesmas credenciais admin estão nos namespaces `ingest` (writer),
`airflow` (tasks silver/gold/ML) e `ops` (freshness checks). Um pod comprometido num desses
namespace pode administrar todos os repositórios lakeFS.

**Porque é aceite:**
- lakeFS Community não suporta identities por aplicação. lakeFS Enterprise (com ACLs granulares)
  é pago.
- Os hooks de pré-merge (G2/G3/ML/release) protegem contra escritas por fora do pipeline e
  contra enganos, mas **não** contra quem tem a chave admin (documentado no ADR-008 e ADR-030).

**Mitigações aplicadas:**
- Hooks fail-closed (2026-12-23): whitelist de estados `{"pass", "warn"}` — atestações com
  estado inválido, ausente ou adulterado são rejeitadas.
- ADR-030: auditoria diária dos commits do `main` do lakeFS (`audit_main`) deteta escritas sem
  a marca de metadados do dono.
- NetworkPolicies: apenas `ingest`, `airflow` e `ops` alcançam a API do lakeFS (porta 8000).

**Risco residual:** Um pod comprometido com as credenciais admin contorna os hooks. A auditoria
diária (ADR-030) é o mecanismo de deteção.

## 4. S3 — Credenciais partilhadas por todas as tasks do Airflow

**O risco:** O `workers.env` do Airflow injeta as credenciais lakeFS, OpenMetadata e serving
em **todas** as tasks, incluindo as do projeto `despesas` (que não devia ter acesso às do modbus).

**Porque é aceite:**
- Isolamento por DAG exigiria pod templates separados com ServiceAccounts e Secrets próprios
  por projeto — complexo de manter num cluster de um só nó.
- As credenciais OCI e lakeFS são da VM/repositório, não por projeto — mesmo com pod templates
  separados, continuariam partilhadas (ver S1 e S2).

**Mitigações aplicadas:**
- NetworkPolicies por namespace limitam os destinos de rede de cada namespace.
- O projeto `despesas` é do próprio Stéphane (não é código de terceiros não confiável).

**Risco residual:** Uma task comprometida do `despesas` lê as credenciais do modbus (e vice-versa).
As NetworkPolicies limitam os destinos de rede mas não isolam as credenciais em si — o
`workers.env` continua global.

## 5. O que ficaria por fazer (fora do orçamento gratuito)

| Mudança | Custo | Resolve |
|---|---|---|
| VMs separadas por função (ESO, backups, ops) | ~€30-50/mês | S1 |
| lakeFS Enterprise com ACLs por aplicação | licença paga | S2 |
| OCI Vault com compartments por workload + workload identity | complexo, talvez pago | S1 |
| Airflow com pod templates e Secrets por projeto | tempo de manutenção | S3 (parcial) |

## 6. Decisão

Estes riscos são **aceites** para um projeto pessoal a custo zero. As mitigações aplicadas
(rede restritiva, hooks fail-closed, auditoria, admission policies) reduzem a probabilidade e
deteta compromisso. A revisão de 2026-12-23 declarou-os "bloqueantes para produção empresarial" —
para um projeto pessoal com dados simulados, são riscos documentados e monitorizados.
