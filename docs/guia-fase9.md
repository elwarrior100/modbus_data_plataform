# Guia da Fase 9: endurecer e provar que se reconstrói

Para perceberes a fase como se a tivesses conduzido tu. As fases anteriores acrescentaram funções; esta pergunta
**"e se tudo arder?"** e **"o que é que só parte daqui a meses?"**. Decisões: `docs/adr/028-ensaio-de-reconstrucao.md`,
`020` (crescimento), `021` (rotação do lakeFS), `030` (identidades), `031` (bronze atrasado), `032` (estado em cada hora).

👉 **Imagem 31** (`docs/img-31-reconstruir-do-zero.svg`): o ensaio de 08-12, passo a passo, com os tempos.

---

## 1. A ideia, numa frase

Uma plataforma só é de produção se a souberes **reconstruir de raiz a partir do git e dos backups**, num tempo
conhecido, sem passos que só existem na tua cabeça; e se as coisas que **crescem devagar** tiverem um teto antes de
partirem.

## 2. O que se pedia

DoD do PLAN: "destruir a VM e reconstruir tudo a partir do repo em < 30 min, sem passos manuais não documentados".
Depois do ensaio, revisto (decisão tua) para **≤ 2 h a frio**: as imagens vêm da internet e uma reconstrução é rara.

## 3. As perguntas que farias, e o que se respondeu

### 3.1 "Destruo mesmo a produção?" (ADR-028: opção C)

| Opção | O que se faz | Porque sim / não |
|---|---|---|
| A | destruir a VM da Oracle e reconstruir | o DoD à letra, mas a produção para, e um disco esquecido estoura os 200 GB grátis |
| B | destruir a VM **local** e reconstruí-la com os mesmos scripts | prova o software, não os backups da produção |
| **C (escolhida)** | B **mais** restaurar na VM local nova os **backups da Oracle** (dump do Postgres e cópia do lake), com uma credencial só de leitura e temporária | prova o software **e** que os backups chegam; zero risco para a produção |
| D | A, numa janela marcada, depois de C | o DoD à letra, já ensaiado |

O que C não prova (o Terraform criar uma VM, o Tailscale juntá-la) verifica-se com um `terraform plan` sem aplicar.
**Honestidade:** esse caminho fica não ensaiado, e o PLAN di-lo (uma 2.ª VM Ampere sairia do grátis).

### 3.2 "O runbook que tenho funciona?" (não: três bloqueantes)

Antes de ensaiar, um revisor independente leu o runbook e encontrou três coisas que falhariam **mesmo na opção A**:
1. **A ordem do restauro das bases estava errada.** Os `bootstrap-postgres-*` corriam antes do `pg_restore --create` e
   já criavam as bases ("database already exists"). Ordem certa: parar as apps → papéis → `pg_restore` → bootstrap.
   Ficou em `scripts/restore-databases.sh`.
2. **"Parar" não funciona com o Argo CD.** Todas as apps têm `selfHeal`: o Argo repõe qualquer `scale 0`, e numa VM
   nova o Airflow e o writer escreveriam num lake vazio **antes** do restauro. Ficou `scripts/restore-mode.sh on|off`,
   que pausa o auto-sync (do `root`, do modelo dos ApplicationSets e de cada app) e põe os escritores a 0.
3. **O restauro só sabia autenticar-se com a identidade da VM da Oracle.** Ficou `scripts/restore-from-oracle.sh` com
   uma credencial só de leitura que o Terraform cria e retira (`restore_drill_enabled`).

Provado antes do ensaio, no cluster local, com ida e volta: **665 tabelas, 2,27 M linhas, 0 diferenças**.

**Lição:** um runbook que nunca correu é uma hipótese. Pede a alguém que o leia como se fosse executá-lo.

### 3.3 "Quanto demorou?" (o ensaio de 08-12)

| Passo | Tempo |
|---|---|
| VM nova + k3s (versão fixada `v1.36.5+k3s1`) | 2,5 min |
| Argo CD + `root` | 5 min |
| **imagens a frio** (rede móvel lenta) + segredos | **≈ 80 min** |
| papéis (`bootstrap-*`) | 3 min |
| `restore-mode on` + bases da Oracle | 51 s |
| lake da Oracle (56 603 objetos) | 2 min 20 s |
| verificação: 17 releases, `LATEST_STABLE`, gold e silver legíveis, `trace` até ao bronze | ✅ |

**Total: 1 h 37 min**, dos quais ~80 min à espera de imagens.

**O achado que valeu o ensaio:** o Argo CD **desistiu**. As apps dos segredos falharam enquanto o webhook do External
Secrets esperava pela sua imagem, esgotaram as tentativas e não voltaram a tentar: foi preciso um sync à mão (um passo
não documentado, que o DoD proíbe). Correção: `syncPolicy.retry` com 15 tentativas e recuo de 30 s a 10 min em todas
as apps. Decidiste não fazer cache de imagens nem um 2.º ensaio: o custo não compensa para uma reconstrução rara.

### 3.4 "O que só parte daqui a meses?" (as bombas-relógio de crescimento)

- **Metadados do lakeFS (ADR-020 e 021).** Medido: **80 % do lake eram metadados** do próprio lakeFS, que nunca se
  apagam e crescem com cada commit. Com a cadência antiga, os 20 GB grátis do Object Storage acabariam em 2027.
  Primeiro, menos commits (lotes de 15 min, silver às :25). Depois, o único teto verdadeiro: **um repositório lakeFS por
  ano** (`industrial-lake-<ano>`), rodado a 1 de janeiro; o antigo fica 30 dias só de leitura e depois apaga-se. O nome
  do repositório vive numa só variável (`envs/<env>/lake/lake.env`) e a rotação é um script ensaiado
  (`scripts/lakefs-rotate.sh`). A primeira é a **1-1-2027**.
- **A silver** cresce ~36 MB/dia: fica 3 meses, e um dia só sai se o gold desse dia estiver numa release (ligado em
  fevereiro de 2027, depois de veres o primeiro relatório).
- **O tempo da GC** cresce com os commits: a rotação anual também o limita.

### 3.5 "E o bronze que chega atrasado?" (ADR-031)

Se o writer ou o lakeFS pararem perto da hora certa, chegam ficheiros de bronze da hora H **depois** de a silver de H
estar feita. Antes, um alarme contava-os e a correção era manual. Agora, uma 2.ª tarefa da `silver_hourly`
(`repair_late_hours`) compara a lista de ficheiros do bronze no `bronze_commit` registado na atestação com a lista no
`main` agora. Se o bronze **cresceu** (os antigos iguais, há novos), refaz a hora pelo caminho de sempre, com o mesmo
G2. No máximo 3 horas por corrida, nas últimas 48 h. Se um ficheiro mudou ou desapareceu, não repara: avisa
(`not_growth`), porque refazer podia perder linhas. **O gold publicado não muda** (as releases são imutáveis).

**Lição:** comparar listas de ficheiros por IDs de commit é exato; comparar relógios (`mtime`) engana.

### 3.6 "Quem pode estragar o lake por dentro?" (ADR-030: deteção)

Todos os componentes usam a **chave de administrador** do lakeFS, e o lakeFS open source não tem identidades por
prefixo (o servidor ACL só tem 4 níveis fixos e é "não adequado para produção"). Fechou-se o que se podia sem
identidades: o G3 recusa remoções de `gold/`, a silver só sai com prova de retenção, e um hook protege os modelos do
ML. E escolheste a **opção A, deteção**: todos os dias, `audit_main` verifica os commits do `main` e assinala os que
não trazem a marca do dono, gravando o resultado em `quality.lake_audit`, com alarmes na OCI.

**Limite honesto:** isto protege contra enganos e deteta abusos; não impede quem tem a chave de administrador.

### 3.7 "Porque é que uma máquina aparece 'sem dados' horas a fio?" (ADR-032)

O `state`, o `alarm` e o `Connected` só se publicam **quando mudam**. Depois de uma paragem longa, a única amostra do
estado ficava na primeira hora, que o G2 recusa por estar incompleta; as horas seguintes ficavam "sem dados". Das
quatro opções (afrouxar o G2, o gold ir ao bronze, inferir pela potência), escolheste a honesta: o collector **lê e
grava o valor em vigor de 5 em 5 min** (e ao ligar), com o instante da leitura. Custa ~2 600 linhas por dia (contra ~1
milhão) e cada hora começa com o estado conhecido.

### 3.8 O resto do endurecimento

- Pods sem root, disco só de leitura, imagens fixadas por **digest** (não por tag, que se pode mover).
- Alarmes de frescura para o gold, o G1 e o ML (`pipeline-freshness`), sempre por idade numa janela de 1 h.
- CI com lakeFS e Timescale reais; branches de autópsia (um lote recusado fica para análise); rollback "congelado"
  (um ponteiro movido à mão não é desfeito pela release seguinte, com compare-and-set).
- O versionamento do SeaweedFS foi **substituído** (decisão tua) pela cópia imutável fora da VM (ADR-013).
- **Kernels fixados** (Lima no 34, Oracle no 1016-oracle): o kernel 48 instalado sozinho fazia o AppArmor negar um sinal
  ao Postgres, que ficava em "recovery mode" para sempre.

## 4. O que ficou por fazer (e está escrito)

- O caminho de infraestrutura da Oracle numa VM nova (Terraform + `bootstrap-vm.sh` + Tailscale): só `terraform plan`.
- Logs centralizados (Loki): não feito.

## 5. Explica-o tu

1. Porque é que a opção C prova mais do que a B, sem o risco da A?
2. Porque é que "pôr o writer a 0" não chega num cluster com Argo CD?
3. O que fez o Argo CD no ensaio, e como se corrigiu?
4. Porque é que os metadados do lakeFS precisam de uma rotação anual e não só de GC?
5. Como é que a silver sabe que o bronze de uma hora cresceu?
6. O que é que a auditoria diária do lakeFS consegue e não consegue garantir?
7. Porque é que gravar o estado de 5 em 5 min é melhor do que inferi-lo pela potência?
