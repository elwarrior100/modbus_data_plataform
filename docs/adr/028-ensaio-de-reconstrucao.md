# ADR-028: O ensaio de reconstrução (DoD da Fase 9)

**Estado:** aceite a opção C (Stéphane, 08-12); **ensaio feito a 08-12** (secção 8); DoD revisto (secção 9).
**Liga a:** PLAN Fase 9 (DoD), runbook da plataforma ("The VM is lost entirely"), ADR-013 (backups), ADR-016 (cópia
do lake), ADR-017 (corta-custos), memória do projeto (custo zero; nunca aumentar a VM).

## 1. O que o DoD pede
"Destruir a VM e reconstruir tudo a partir do repo em < 30 min, sem passos manuais não documentados."
Hoje o caminho está escrito (runbook: Terraform → Tailscale → `bootstrap-vm.sh` → Argo CD → segredos → bases →
lake), mas **nunca foi cronometrado de ponta a ponta**. Partes já provadas à parte: restauro do lake
(`lake-restore-test.sh`), restauro de uma base, `bootstrap-*` idempotentes, o cluster local refeito várias vezes.

## 2. O problema
A Oracle é a produção e corre no limite grátis (2 OCPU / 12 GB numa só VM, 200 GB de disco). Destruí-la de verdade:
- para tudo durante a reconstrução (a ingestão perde dados enquanto o simulador não volta);
- o disco antigo fica por omissão: velho + novo = os 200 GB grátis inteiros (armadilha de custo do runbook);
- se correr mal a meio (cofre, Tailscale, IP fixo 10.0.0.43), a produção fica em baixo até se resolver.

## 3. Opções
| | O que se faz | Prova | Risco / custo |
|---|---|---|---|
| **A** | destruir a VM da Oracle e reconstruir | o DoD à letra | produção parada; risco de custo (disco órfão); o pior caso é longo |
| **B** | destruir a VM **local** (Lima) e reconstruí-la do zero com os mesmos scripts, cofre e Argo CD | todo o caminho do software (k3s, Argo CD, segredos do cofre, bases, apps, DAGs), cronometrado | nenhum na produção; não prova o Terraform nem o Tailscale da Oracle |
| **C** | B **mais** o restauro, na VM local nova, dos **backups da Oracle** (dump do Postgres e cópia do lake no Object Storage), com credenciais só de leitura | B + que os backups da produção chegam para voltar a ter os dados | precisa de uma chave de leitura do Object Storage (pelo cofre, nunca à mão); a VM local tem de aguentar os dados (hoje ~GB) |
| **D** | A, mas numa janela marcada, depois de C ter passado | o DoD à letra, com o caminho já ensaiado | produção parada ~30 min nessa janela |

## 4. Recomendação
**C agora, D só se quiseres o DoD à letra.** C prova tudo o que pode falhar no software e nos backups sem tocar na
produção; o que fica de fora (Terraform cria uma VM; Tailscale junta-a) são passos curtos e já documentados, que se
verificam com um `terraform plan` (deve criar exatamente uma instância) sem aplicar.

## 5. Como se mede (para qualquer opção)
- cronómetro do primeiro comando até: todas as apps `Synced/Healthy`, uma hora de silver com G2 `pass`, o gold de um
  dia com G3 e release, o dashboard a abrir, a `ml_hourly` a prever;
- cada passo manual que não esteja no runbook conta como falha do DoD e corrige-se no runbook (o objetivo é o runbook
  ficar certo, não bater o tempo);
- o resultado fica no PLAN (Fase 9) com o tempo de cada passo.

## 6. Revisão independente (agente, 05-12): o que tem de vir ANTES de qualquer opção
**Bloqueantes (o runbook de hoje falharia, mesmo na opção A):**
1. **A ordem do restauro das bases está errada.** Os `bootstrap-postgres-*` correm antes do `pg_restore --create` e já
   criam as bases (`ingest`, `serving`; a `lakefs` vem do initdb) → "database already exists"; o `globals.sql` tenta
   criar o role `postgres`; o dump não tem a extensão timescaledb nem o esquema `live`. Ordem certa: parar as apps →
   globals (ignorando o `postgres`) → `pg_restore --clean --if-exists --create` → `bootstrap-*` (repõe as passwords do
   ambiente e o `live`) → objetos do lake → arrancar.
2. **"Parar" não funciona com o Argo CD.** Todas as apps têm `selfHeal` e as DAGs nascem despausadas: numa VM nova o
   Airflow e o writer escrevem num lake vazio ANTES do restauro, e o Argo repõe qualquer `scale 0`. Falta um script que
   suspenda o auto-sync (do `root` e das apps) durante o restauro e o reponha no fim.
3. **(Opção C)** o restauro só sabe autenticar-se com o *instance principal* da Oracle (`lake-restore-drill`,
   `pg-restore-test.sh`, `lake-restore-test.sh`); no local não há namespace `backup` nem forma de ler o Object Storage.
   Falta um `scripts/restore-from-oracle.sh` com uma credencial só de leitura criada pelo Terraform (como o
   `eso_reader`), de vida curta, nunca no git.
**Importantes:** (4) na C, as bases `superset` e `openmetadata` não se restauram com proveito (chaves por ambiente:
o `SUPERSET_SECRET_KEY` da Oracle cifra as ligações guardadas) — restaurar `lakefs`, `ingest`, `airflow`, `serving` e
recriar as outras; trazer segredos `-oracle` para o portátil, não; (5) destruir a VM local perde o MLflow (só existe lá,
sem backup) — fazer dump antes ou aceitar a perda; e falta o `mlflow-bootstrap.sh` nos passos; (6) a VM local nova
instalaria o k3s mais recente: fixar `v1.36.5+k3s1` no Lima, como na Oracle; (7) a C não exercita o `bootstrap-vm.sh`
(kubelet reservado, eviction, swap, Tailscale Services); (8) pré-condição: um dump `_COMPLETE` e um catálogo do lake
com menos de 24 h (os ciclos de vida apagam-nos aos 7 e 9 dias).
**Tempo:** estimado 25–55 min à primeira (as imagens: a de pipelines, ~685 MiB, levou 13 min a descarregar na Oracle).
O cronómetro deve parar em "apps Synced/Healthy + restauro verificado (MD5 do `main` do lake e contagens das bases)";
a silver com G2, o gold e a `ml_hourly` dependem de horários e verificam-se depois, sem cronómetro. Alvo honesto:
< 30 min com imagens em cache, medido, não estimado.
**Plano revisto:** primeiro corrigir o runbook e pôr em scripts os pontos 1–3 (servem a qualquer opção), fixar o k3s e
salvar o MLflow; depois a opção escolhida.

## 6b. Bloqueantes 1 e 2 resolvidos e provados (08-12, plataforma, por commitar)
- `scripts/restore-mode.sh on|off|status`: pausa o auto-sync do Argo CD (o `root`, o MODELO dos ApplicationSets — o
  1.º ensaio mostrou que o `projects` repunha o auto-sync das apps `ingest` e `ot` e o writer voltava a 1 réplica — e
  cada app) e põe a 0 o writer, o coletor, o scheduler e o DAG processor do Airflow, o lakeFS, o Superset e o
  OpenMetadata; `off` liga o `root` e o git repõe tudo.
- `scripts/restore-databases.sh <pasta> [bases]`: papéis do `globals.sql` sem o `postgres` e sem recriar os que existem
  (com `DO … IF NOT EXISTS`: os `pg_dumpall` recentes começam com `\restrict`, que proíbe `\gexec`), cada base com
  `DROP DATABASE … WITH (FORCE)` e `pg_restore --create`, e os `bootstrap-postgres-*` no fim; recusa se o writer ou o
  lakeFS estiverem ligados; `SKIP="superset openmetadata"` para a opção C.
- Runbook (secções "VM is lost", "Restore the lake", "Restore a database") com a ordem nova; k3s fixado em
  `v1.36.5+k3s1` no Lima (`env: INSTALL_K3S_VERSION`; só se prova ao criar uma VM nova).
- **Ensaio de ida e volta no cluster local:** `restore-mode on` em 3 s (18 apps pausadas, 7 deployments a 0, e assim
  ficaram); dump das 8 bases como o backup noturno; `restore-databases.sh` em 17 s; **665 tabelas, 2,27 M linhas, 0
  diferenças** tabela a tabela; `restore-mode off` em 15 s e todas as apps `Synced Healthy`; o writer exportou um lote
  logo a seguir e o lakeFS sem erros. Falta o bloqueante 3 (a credencial de leitura, só para a opção C).

## 7. O que falta decidir (Stéphane)
1. A opção (B, C ou D).
2. Para C: autorizar uma chave só de leitura ao bucket da cópia do lake e dos dumps, guardada no cofre.
3. Para D: uma janela (por exemplo um domingo de manhã, fora da janela do OpenMetadata e do gold das 02:40).

## 8. O ensaio (08-12, opção C)
Preparação (sem tocar na produção): bloqueante 3 resolvido — `terraform/oracle/restore-drill.tf` dá ao grupo
`eso-readers` leitura SÓ dos buckets `platform-backups` e `platform-lake-backup` enquanto `restore_drill_enabled=true`
(aplicado com `-target`, os `tesouro*.tf` intocados; retirado no fim e confirmado que a chave deixou de ler);
`scripts/restore-from-oracle.sh` (o dump `_COMPLETE` mais recente, ≤ 24 h, e o 1.º catálogo do lake posterior, com os
pacotes desembrulhados: 349 MiB + 56 603 objetos, exatamente os do catálogo), `scripts/local-backup.sh` e
`scripts/restore-buckets.sh` (+ `s3-folder.py`). Antes de destruir: backup completo do cluster local (8 bases, 4
buckets; o `lake` local tinha **3 objetos ilegíveis** de uma paragem antiga sem `vm-stop.sh`, que ficaram de fora).

| Passo (hora UTC) | Tempo |
|---|---|
| `vm-stop.sh` + `limactl delete` (13:56) | — |
| VM nova + k3s (`v1.36.5+k3s1`: a versão fixada funcionou) | 2,5 min |
| Argo CD + `root` (14:03) | 5 min |
| **imagens a frio** (rede móvel lenta: 0,3–0,6 MB/s, *timeouts* ao `auth.docker.io`) + segredos | **≈ 80 min** |
| papéis (`bootstrap-*`, `install-*`) | 3 min |
| `restore-mode on` + bases da Oracle (airflow, ingest, lakefs, serving) | 51 s |
| lake da Oracle (56 603 objetos) | 2 min 20 s |
| verificação (15:33): `main` com 3 801 objetos, 17 releases, `LATEST_STABLE`, gold e silver legíveis, `trace` até ao bronze | ✅ |
| reposição do backup local (8 bases + 4 buckets) | 4 min |
| históricos do ML de volta com os MESMOS commits dos 44 runs do MLflow (v3 `bc80db0d`, holdouts `0686a3cd` / `3dd942b1`) | ✅ |

**Total: 1 h 37 min até aos dados da produção verificados, dos quais ~80 min à espera de imagens.** Sem a rede lenta,
o resto soma ~15 min: os 30 min são plausíveis com imagens em cache ou rede fixa, por medir.
**Achados (por corrigir):**
1. **O Argo CD desiste.** As apps `secret-store`, `secrets` e `ingest` falharam enquanto o webhook do External Secrets
   esperava pela imagem, esgotaram as tentativas e não voltaram a tentar: foi preciso forçar o sync à mão (passo não
   documentado). Correção: `syncPolicy.retry` com mais tentativas e recuo maior nessas apps.
2. **As imagens dominam.** ~10 GB de imagens de 4 registos; um `ImagePullBackOff` espera até 5 min mesmo com a rede de
   volta (apaguei os pods presos). Correção a decidir: pré-carregar as imagens (arquivo local ou um registo próprio).
3. **Um pod preso a terminar** (`postgres-0`, depois de apagado em `ImagePullBackOff`) só saiu com `--force`.
4. O bucket `lake` local guarda os 56 mil objetos da cópia da Oracle, órfãos (não referenciados pelo lakeFS local).

## 9. Decisão do Stéphane depois do ensaio (08-12)
- **Sem cache de imagens** (arquivo local ou registo próprio): o custo não compensa para uma reconstrução rara.
- **Sem segundo ensaio** para medir os 30 min numa rede fixa.
- **O DoD da Fase 9 passa a "reconstruir tudo a partir do repo em ≤ 2 h, a frio"** (as imagens vêm da internet), sem
  passos manuais não documentados. O ensaio de 08-12 fez 1 h 37 min numa rede lenta.
- O passo manual que o ensaio encontrou fica resolvido: todas as Applications (e o modelo do ApplicationSet e as
  duas `root`) têm `syncPolicy.retry` com 15 tentativas e recuo de 30 s a 10 min (~2 h no total) — numa VM nova o
  Argo CD já não desiste enquanto as imagens e o webhook do External Secrets não chegam (validado no servidor local).
