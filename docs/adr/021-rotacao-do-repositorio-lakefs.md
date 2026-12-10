# ADR-021: um repositório lakeFS por período (teto para os metadados e para a GC)

**Estado:** aceite (2026-11-23, escolhas na secção 5). Script, variável única e ensaio no local feitos a 2026-12-09/10
(secções 7 e 8, por rever); a primeira rotação real é a 1-1-2027 (runbook da plataforma).
**Liga a:** ADR-015 (retenção e GC), ADR-016 (cópia em pacotes), ADR-019 (gold e releases), ADR-020 (crescimento do lake).

**Atualização (10-12):** script e ensaio feitos (avaliação de 08-12, achado C1); ver secções 7 e 8.

## 1. O problema, em simples

O lakeFS funciona como o git: cada lote do writer e cada hora de silver são um **commit** (~240 por dia), e cada
commit guarda para sempre o seu índice dos ficheiros (os metadados, em `_lakefs/` no SeaweedFS). Pode-se deitar fora
ficheiros antigos (a GC faz isso ao bronze com mais de 15 dias), mas **num repositório não há forma de apagar commits
antigos nem os seus índices**. Daí dois efeitos que nenhuma retenção resolve:

| O quê | Hoje | Ritmo | Quando dói |
|---|---|---|---|
| Metadados (`_lakefs/`) | 1,02 GB (Oracle, 22-11) | ~1,8 GB/ano com lotes de 15 min (ADR-020) | a cópia no Object Storage guarda-os ~2×: o pico chega aos 20 GB grátis ao fim de ~1 ano |
| Tempo da GC de domingo (lê **todos** os commits) | 11,5 min, 874 MiB (22-11) | ~88 mil commits/ano | estimativa linear: 1 h em ~7 meses, o prazo de 3 h em ~2 anos; se a GC deixar de acabar, o bronze apagado nunca é libertado |

A retenção da silver (3 meses, ADR-020) põe teto aos **dados**, mas não aos **metadados** nem à GC.

## 2. A proposta: começar um repositório novo a cada período

Como um caderno de contabilidade que se fecha no fim do ano e se abre outro só com os saldos:

1. **Pausa curta** (minutos): param o writer e as DAGs. O collector continua a guardar na spool, por isso não se perde
   nenhuma amostra; o writer recupera o atraso ao retomar (lotes até 20 000 linhas).
2. **Repositório novo** (ex.: `industrial-lake-2027`) com o seu próprio espaço no SeaweedFS (um bucket novo, `lake-2027`,
   para a remoção do antigo ser apagar um bucket, sem tocar no novo).
3. **Copia-se só o estado atual do `main`:** silver dos últimos 3 meses, gold todo, bronze dos últimos 15 dias, as
   atestações dos gates (`_gates/`, poucos KB) e os manifests das releases (`_releases/`). Num só commit: o caderno novo
   começa com uma linha. A cópia é dentro do SeaweedFS (~5 GB, minutos; €0).
4. **Instalam-se os hooks** (G2, G3, proteção das ações e das tags) e cria-se uma release de arranque (`gold-v…`) para o
   `LATEST_STABLE` apontar a algo que existe no repositório novo.
5. **Troca-se o nome** num só sítio da plataforma (uma variável `LAKEFS_REPOSITORY`, hoje escrita à mão em 4 sítios:
   writer, tarefas do Airflow, `silver-freshness`, `lakefs-gc`) e no bucket da cópia e do ensaio de restauro.
6. **Retoma-se** e confirma-se: reconciliação spool ↔ bronze sem faltas, uma hora de silver com G2, o ensaio de restauro.
7. **O repositório antigo:** exporta-se para o novo, como ficheiros, o que é preciso para a rastreabilidade (o registo
   dos commits do `main`, ~10 MB por ano, em `_archive/<ano>/commits.jsonl`) e depois **apaga-se** (ou fica só de
   leitura um período; escolha 2).

**Resultado:** os metadados e a GC nunca passam de um período de commits; o lake e a cópia estabilizam (~8–10 GB de lake,
~16–18 GB no pico da cópia) em vez de crescerem todos os anos. A GC de domingo fica sempre abaixo de ~1 h (estimativa).

**O que se perde:** voltar atrás no tempo, pelo lakeFS, para dentro de um período anterior, e fazer rollback do gold para
uma release anterior à rotação. Hoje isso já só funciona 15 dias para o bronze (a GC apaga os ficheiros), e as releases
antigas ficam descritas nos seus manifests (que dizem que commit de bronze originou cada uma, ADR-019 D8).

## 3. Alternativas

| Opção | Teto? | Custo | Nota |
|---|---|---|---|
| **R1 — rotação periódica (proposta)** | sim | um procedimento por período, com script e ensaio no cluster local | o único teto real com o lakeFS open source |
| R2 — não fazer nada e vigiar | não | — | a GC chega ao prazo em ~2 anos; o Object Storage passa os 20 GB |
| R3 — lotes de 30 min (ADR-020) | não | a silver só às :40 | metade do ritmo, adia ~1 ano |
| R4 — lakeFS Enterprise ou outro formato (Iceberg com expiração de snapshots) | sim | pago, ou reescrever o lake (decisão D3/D4) | fora do custo zero / do âmbito |

## 4. Riscos e como se reduzem
- **Procedimento raro (1–2 vezes por ano) = fácil de esquecer:** um script (`scripts/lakefs-rotate.sh`) com modo de
  ensaio, provado primeiro no cluster local, e uma secção no runbook. Um alarme no mês anterior a lembrar.
- **Apagar o repositório errado:** o antigo só se apaga depois de o novo passar a reconciliação e o ensaio de restauro,
  e com o nome escrito à mão (como o `lakefs-gc-sweep.sh`).
- **Algo que ainda use o nome antigo:** uma só variável na plataforma e um teste no CI que procura o nome escrito à mão.

## 5. Escolhas do Stéphane (2026-11-23)
1. **Período: anual**, a 1 de janeiro (`industrial-lake-<ano>`). Teto: ~1,8 GB de metadados e um ano de commits na GC.
2. **O repositório antigo: fica 30 dias só de leitura e depois apaga-se** (avaliado a pedido do Stéphane):
   - apagar logo seria irreversível no mesmo dia da operação mais delicada do ano; guardar um ano manteria dois
     repositórios no disco o ano inteiro, sem ganho, porque o essencial (manifests e registo dos commits) fica exportado;
   - durante os 30 dias: sem escritas, sem GC (nada se apaga lá dentro) e **fora da cópia para o Object Storage** (não
     pesa nos 20 GB); ocupa ~5 GB no disco da VM (64 GB livres), €0. Se a VM se perdesse nesse mês, perdia-se só o
     antigo, e o essencial já está no novo;
   - apaga-se ao fim de 30 dias só se o novo tiver passado a reconciliação, o ensaio de restauro e um mês de releases, e
     com o nome escrito à mão.
3. **Primeira rotação: 1 de janeiro de 2027.** O gold e as releases nascem antes, em `industrial-lake`, e passam na
   primeira rotação (por isso a cópia inclui `_releases/` e o gold todo, e cria-se uma release de arranque no novo).

**Por fazer antes de 1-1-2027:** `scripts/lakefs-rotate.sh` (com modo de ensaio), o nome do repositório numa só
variável da plataforma, um ensaio completo no cluster local, a secção do runbook e um lembrete no início de dezembro.

## 5.1 Custo (verificado a 2026-11-23)
- **A cópia para o repositório novo** é dentro do SeaweedFS, no disco da VM: €0 e nenhum pedido ao Object Storage.
- **O Object Storage na transição:** durante 9 dias (a regra de ciclo de vida da cópia) convivem os pacotes do antigo e o
  primeiro completo do novo. Com as contas do ADR-020 para janeiro de 2027: ~10 GB (antigo) + ~5 GB (novo) + ~2,3 GB
  (dumps) ≈ **17 GB** num dia normal; mas nos 2 dias a seguir a um completo semanal o antigo tem dois completos
  (≈ 24 GB, até ~€0,01). **Regra do procedimento:** nunca rodar nos 2 dias a seguir a um pacote completo do antigo (o
  script verifica-o no catálogo mais recente e recusa). Assim a transição fica sempre abaixo dos 20 GB.
- **Pedidos:** o primeiro completo do novo são poucos pedidos (um por parte de 3 GiB); os 30 dias só de leitura do antigo
  não fazem nenhum (fora da cópia e da GC).
- **Estado da conta no dia da decisão:** €0,0200 em novembro (tudo de 15-11), previsão €0; 137 pedidos em 30 h.

## 5.2 Revisão de custos e testes (2026-11-23, agente de verificação)
- **As contas da 5.1 são conservadoras:** os "~10 GB do antigo" vêm das contas "a 1 ano" do ADR-020. A 1-1-2027 ainda
  haverá pouca silver: o mais provável é a cópia do antigo ter 3–6 GB e a transição ficar abaixo dos 15 GB. O script
  mede o tamanho real antes de rodar e mostra-o.
- **Faltava no procedimento** (entra no `scripts/lakefs-rotate.sh` e no runbook):
  1. **Forçar um pacote completo no bucket novo.** O `lake-sync` só faz um completo quando o mais recente tem 7 dias ou
     mais; com um bucket novo faria um incremental gigante, com um catálogo que mistura chaves antigas e novas. O script
     arranca a primeira cópia do novo em modo completo, com um catálogo próprio do bucket novo.
  2. **O `lake-sync` e o ensaio de restauro (`lake-restore-drill`) passam para o bucket novo** no mesmo commit que o nome
     do repositório.
  3. **Os alarmes de 12 GB (cópia do lake) e de 15 GB (total)** podem disparar nos 9 dias da transição: o runbook diz que
     é esperado, e o script avisa antes.
  4. **A regra "não rodar nos 2 dias a seguir a um completo" contra a data fixa de 1 de janeiro:** se o completo semanal
     do antigo cair a 30 ou 31-12, roda-se na mesma a 1-1 e apagam-se à mão, depois de o novo ter o seu completo
     verificado, os pacotes do antigo que já não são precisos (poucos pedidos, com o nome escrito à mão, como o
     `lake-backup-prune.sh`). A alternativa é adiar a rotação 1–2 dias; escolhe-se no dia, com o script a mostrar os números.
- **Um efeito bom que não estava contado:** os dumps do PostgreSQL (`lakefs.dump`) também guardam os commits; encolhem
  quando o antigo for apagado.
- **Verificado:** nenhuma das mudanças de 22–23-11 trouxe custos (novembro €0,020030, tudo de 15-11); testes do commit
  6828291 todos verdes; o PATCH do OpenMetadata provado no local (mesma versão da Oracle).

## 6. Consequências (se aceite)
- Mais um procedimento de operação, com script, ensaio e runbook.
- O nome do repositório passa a ser uma variável única na plataforma.
- A rastreabilidade de uma release antiga passa a ser pelo manifest e pelo registo exportado, não pelo lakeFS.

## 7. Desenho escolhido (2026-12-09, por rever)

### 7.1 Um bucket por ano, não um prefixo
O repositório novo vive num **bucket SeaweedFS próprio** (`lake-2027`, storage namespace `s3://lake-2027`), não num
prefixo do bucket `lake`. As razões, por ordem de peso:

| | Bucket novo (`s3://lake-2027`) — escolhido | Prefixo (`s3://lake/industrial-lake-2027`) |
|---|---|---|
| A GC do antigo pode apagar o novo? | **não**: a GC só lista e apaga dentro do namespace do seu repositório, e o do antigo é `s3://lake` | **sim, é o risco**: o namespace do antigo é a RAIZ do bucket `lake`, por isso o prefixo do novo fica DENTRO dele; a GC do antigo veria os ficheiros do novo como "não referenciados" |
| A cópia para o Object Storage passa para o novo e exclui o antigo | basta o `lake-sync` ler `LAKE_BUCKET` | precisava de filtros de inclusão/exclusão no rclone, frágeis |
| Apagar o antigo ao fim de 30 dias | apagar o repositório e o bucket `lake` (2 comandos) | apagar milhares de objetos um a um, sem tocar no prefixo do novo |
| Chave só de leitura da cópia (`lake-reader`) | tem de passar a ler o bucket novo (um passo em dezembro) | não mudava |

O único custo do bucket novo é esse passo da chave de leitura (`scripts/seaweedfs-lake-reader.sh lake lake-2027`,
mexe no cofre e reinicia o SeaweedFS: faz-se em dezembro, não no dia).

### 7.2 O nome numa só variável por ambiente
- `envs/<env>/lake/lake.env` (plataforma) tem `LAKEFS_REPOSITORY` e `LAKE_BUCKET`. Um Kustomize gera a partir dele um
  ConfigMap `lake-repository` em cada namespace que o usa (local: ingest, airflow, data; Oracle: + ops, backup); a
  aplicação Argo CD `lake-config` (onda 1) aplica-o.
- Leem-no: o writer (`ingest`), as tarefas do Airflow (`workers.env`), a GC (`data/lakefs-gc`), o `silver-freshness`, o
  `pipeline-freshness` e o ensaio de restauro (`ops`), a cópia `lake-sync` (`backup`, o bucket) e os scripts
  (`lakefs-gc-sweep.sh`, `seaweedfs-lake-reader.sh`). O código da aplicação mantém o default `industrial-lake`.
- **Teste no CI**: `scripts/check-lake-name.sh` (passo do workflow `validate` da plataforma) falha se `industrial-lake…`,
  `s3://<bucket>`, `lake:<bucket>` ou `Bucket="<bucket>"` aparecerem fora do `lake.env` (documentação fora). Provado
  nos dois sentidos (passa no estado atual; um ficheiro com o nome à mão faz falhar).
- A GC, a cópia e o ensaio só olham para o repositório/bucket **atual**: ao mudar o `lake.env`, o antigo sai da GC, da
  cópia e do ensaio **sozinho** (o ensaio lista-o como "não verificado").
- A cópia em pacotes tem uma pasta por bucket: o `lake` fica como está (`bundles/…`, `catalog/…`); qualquer outro em
  `bundles/<bucket>/` e `catalog/<bucket>/`. Assim o bucket novo **começa sem catálogo, logo num pacote completo**, com
  um catálogo só seu (§5.2, ponto 1), e a regra de ciclo de vida dos 9 dias (prefixos `bundles/` e `catalog/`) apanha-o.

### 7.3 O script (`scripts/lakefs-rotate.sh` + `scripts/lakefs_rotate.py`, na plataforma)
Tudo é ensaio por omissão; `--apply` faz. Subcomandos: `rotate <antigo> <novo> <bucket>`, `resume <antigo> <novo>`,
`delete-old <antigo>`, `status`, `undo-read-only`.
- **Verificações:** o novo e o bucket não existem; tamanho real do antigo (main por pasta, bucket inteiro e quanto é
  metadados `_lakefs/`); disco livre do SeaweedFS ≥ 2× a cópia + 2 GB; o `lake.env` do cluster nomeia o antigo; na
  Oracle, a regra dos 2 dias (lê o catálogo mais recente da cópia do bucket antigo: poucos pedidos de leitura) e o
  tamanho da cópia; **no local diz que não há Object Storage e que a regra não se aplica**.
- **A cópia (seed) custa €0:** para cada objeto do main do antigo (menos `_lakefs_actions/`, que o `install_hooks.py`
  instala), o lakeFS dá um endereço no namespace do novo, o SeaweedFS copia os bytes lá dentro (S3 CopyObject, do
  lado do servidor: nada passa pelo Mac nem pelo Object Storage) e o lakeFS regista-o com o **mesmo checksum e
  tamanho** (`linkPhysicalAddress`). O novo tem cópias reais no seu bucket (apagar o antigo não o parte; a GC do novo
  pode apagá-las mais tarde). Um commit (`rotation: state of <antigo> main`, metadados com o commit de origem) e um
  merge, **antes** dos hooks (pediam prova G2/G3 de todas as horas copiadas). Vai junto `_archive/<antigo>/commits.jsonl`
  (o registo do main) e `tags.json` (passo 7 da secção 2). No fim confere objeto a objeto (caminho, checksum, tamanho).
- **Release de arranque:** a release para onde o `LATEST_STABLE` do antigo apontava (ou, sem ponteiro, a mais recente)
  volta a ter tag no novo **com o mesmo nome** (o manifest veio na cópia; o hook `release_pre_create_tag` confere
  manifest, G3 e checksums contra o novo). Se o ponteiro copiado já a nomeia, fica; senão escreve-se por merge (o hook
  `release_pointer_pre_merge` confere). Os consumidores (BI) não veem mudança de nome.
- **O antigo só de leitura:** proteção de branch `*` (nenhuma escrita nem commit em nenhum branch) e metadados do
  repositório `rotated_to`, `rotated_at`, `delete_not_before` (+30 dias). O lakeFS 1.86 não deixa marcar um
  repositório existente como `read_only`; a proteção `*` faz o mesmo para escritas.
- **Pausa:** como o `restore-mode.sh` (Argo CD sem auto-sync, writer e scheduler a 0), mas o lakeFS fica no ar. O
  collector continua a encher o spool: nada se perde.
- **`delete-old`:** recusa antes de `delete_not_before`, se o `lake.env` não nomear o repositório para onde rodou, sem
  25 releases e `LATEST_STABLE` no novo, sem um ensaio de restauro do novo com sucesso (Oracle), se a reconciliação
  falhar, ou se outro repositório usar o mesmo bucket; depois pede o nome **escrito à mão** e apaga repositório e bucket.
- **Repetível:** se um `--apply` parar a meio, correr o mesmo comando continua (o seed reconhece-se pelo commit).

## 8. Ensaio no local (2026-12-09/10)

`industrial-lake` (s3://lake) → `industrial-lake-drill` (s3://lake-drill), no cluster local, e depois de volta. Os
componentes passaram a usar o novo à mão (o Argo CD local segue o `main` do GitHub, onde isto ainda não está):
ConfigMaps `lake-repository` gerados de uma cópia do `envs/local/lake` com o nome de ensaio, `kubectl set env` no writer
e a variável acrescentada ao modelo de pod das tarefas do Airflow (os mesmos dois diffs que ficam por aplicar).

**O que se mediu** (dry run em 14 s; os números são do local, que é pequeno):

| | |
|---|---|
| main do `industrial-lake` | 921 objetos, 221,7 MB (bronze 91 MB, silver 128 MB, gold 0,4 MB, ml 1,9 MB) |
| bucket `lake` inteiro | 93 039 objetos, **3 753 MB, dos quais 1 783 MB de metadados `_lakefs/`** |
| bucket `lake-drill` depois da cópia | 224 MB: o caderno novo é **17× mais pequeno** que o antigo |
| registo exportado | 7 016 commits do main → `_archive/industrial-lake/commits.jsonl` (2,7 MB) |

**Tempos** (`rotate --apply`, corrida limpa, 20:23 UTC):

| Fase | Tempo |
|---|---|
| verificações (medir main e bucket, disco) | 10 s |
| 1 pausa (Argo CD, writer e scheduler a 0, esperar tarefas) | 32 s na 1.ª vez (2 s se já pausado) |
| 2 bucket + repositório + proteção + regras de GC | < 1 s |
| 3 cópia: 917 objetos, 221,6 MB, ~256 objetos/s, + registo + verificação | 5 s (cópia 3,6 s) |
| 4 hooks (`install_hooks.py`) | 1 s |
| 5 release de arranque + `LATEST_STABLE` | 1 s |
| 6 antigo só de leitura | < 1 s |
| troca à mão dos componentes (no local) | < 1 min |
| `resume`: retomar, writer reiniciado, 1.º commit de bronze no novo | 61 s |
| reconciliação spool ↔ bronze no novo | 13 s |

O writer esteve parado ~3 min (20:20:50 → 20:23:57), contando duas paragens por erros do script (abaixo). Na Oracle
juntam-se o commit + `promote-oracle.sh` + a sincronização do Argo CD (minutos) e a cópia maior: com ~30–50 mil
objetos a ~250/s, 2–4 min. Nenhuma amostra se perde (o spool guarda).

**Provas** (output guardado nas notas da sessão):
- cópia conferida objeto a objeto: `917 in industrial-lake, 917 in industrial-lake-drill: missing 0, extra 0, different 0`;
- release de arranque `gold-v1.0.0_202612081251` (o antigo não tinha `LATEST_STABLE`, por isso a mais recente; G3
  `warn`): tag criada no novo com o hook `release_pre_create_tag` a passar, e `LATEST_STABLE` escrito por merge com o
  hook `release_pointer_pre_merge` a passar;
- writer: `LAKEFS_REPOSITORY in its pod: industrial-lake-drill`, 1.º lote no novo 61 s depois; reconciliação
  **OK** (0 em falta, 0 a mais, 0 duplicados; 1 797 236 amostras exportadas);
- silver: a hora 19 (só 6 min de dados, a VM tinha arrancado às 19:54) foi **recusada pelo G2** no novo (branch de
  autópsia no `industrial-lake-drill`, nenhum no antigo: a tarefa usou o novo); a hora 20 passou o G2 e entrou no main
  do novo às 22:42 (49 121 linhas);
- gold: o dia 2026-12-05 refeito no novo (G3 `warn`, 1 027 076 amostras) deu exatamente o mesmo gold, e a release
  reconheceu-a como a release de arranque (`created=False`): a cópia é fiel até aos checksums;
- hooks: um merge de silver sem atestação G2 foi recusado (`HTTP 412 … pre-merge hook aborted … g2_attestation`);
- antigo só de leitura: criar um branch passa, mas escrever nele ou no main dá `HTTP 403 cannot write to protected branch`;
- `delete-old industrial-lake` recusou: `its 30 days are not over (delete_not_before 2027-01-08…)`.

Durante a noite (o Mac dormiu) várias corridas do Airflow falharam por **não conseguirem clonar o repositório do
GitHub** (sem rede) e algumas horas pelo G2 (dados parciais): nada disto vem da rotação.

**Achados corrigidos no ensaio:**
1. `scripts/lakefs-repo.sh` saía sempre com erro (1 ou 143) depois de fazer tudo: o `set -e` aplica-se dentro do `trap`
   e o `kill`/`wait` do port-forward falhavam. Corrigido (`|| true`); já acontecia antes, ninguém via o código de saída.
2. `lakefs_rotate.py`: um parâmetro `path` da função da API colidia com o parâmetro `path` do lakeFS. Corrigido.
3. Um `--apply` que pare a meio agora continua ao repetir o comando (antes recusava por o novo já existir).
4. O teste do CI apanhou o nome `s3://lake` num comentário do próprio script, e um `.pyc`: corrigido (`grep -I`).
5. Para desfazer à mão: o **selfHeal do Argo CD não tira** uma variável acrescentada com `kubectl set env` (o campo não
   é dele): teve de se tirar à mão. Numa rotação real isto não acontece (a variável vem do git).

**Volta ao estado anterior** (10-12, 15:05–15:11 UTC, ~6 min): writer e scheduler a 0; os 43 lotes que o writer tinha
exportado para o ensaio voltaram a `pending` no spool e foram reescritos no `industrial-lake` pelo caminho normal (G1);
proteção do `industrial-lake` reposta (`main`) e metadados da rotação apagados (`undo-read-only`); ConfigMaps de ensaio
apagados; modelo de pod do Airflow reposto; cópia do ponteiro no Postgres do BI (`serving.latest_stable`, escrita
pela corrida de gold do ensaio) apagada; Argo CD de novo com auto-sync (todas as aplicações Synced/Healthy); a hora 20
de silver repetida no `industrial-lake`; reconciliação no `industrial-lake` **OK** (0/0/0, 1 906 178 amostras); repositório
`industrial-lake-drill` e bucket `lake-drill` apagados. Ficam no Airflow, como histórico, a corrida manual de gold e a
de silver do ensaio.

**Por fazer antes de 1-1-2027:** aplicar os diffs pendentes (writer e Airflow lerem `LAKEFS_REPOSITORY` do ConfigMap;
`restore-from-oracle.sh` com a pasta por bucket), rever e fazer commit, promover para a Oracle e confirmar lá que todos
os componentes leem a variável; dar à chave `lake-reader` o bucket `lake-2027` (dezembro); um dry run na Oracle para
ver os números reais; o lembrete no calendário; a rotação no dia (runbook da plataforma).
