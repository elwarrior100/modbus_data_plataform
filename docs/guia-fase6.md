# Guia da Fase 6: gold, gate G3 e releases (o "Publish")

Este guia conta a fase pela ordem em que tu próprio terias de pensar nela, para a perceberes como se a tivesses feito
tu: o problema, as perguntas que farias, as opções, porque se escolheu cada uma, como se provou, e o que correu mal.
As decisões completas estão no `docs/adr/019-gold-e-releases.md` (e nos ADR-020, 024 e 025, que o corrigiram depois).

👉 **Imagem 28** (`docs/img-28-do-silver-a-release.svg`): o caminho de um dia, da silver à release e ao BI.
👉 **Imagem 27** (`docs/img-27-release-e-rollback.svg`): o ponteiro `LATEST_STABLE` e o rollback.

---

## 1. A ideia, numa frase

Uma vez por dia, transformas as leituras limpas (silver) em **números de negócio** (gold: disponibilidade, energia,
kWh/m³), verificas que fazem sentido (**G3**), e congelas o resultado numa **release** com nome. Os consumidores leem
só a release que um ponteiro diz ser a boa, e voltar atrás é mudar esse ponteiro.

É a última letra do **Write-Audit-Publish** do PLAN: o bronze foi o *Write*, os gates G1/G2 o *Audit*, e esta fase é
o *Publish*.

## 2. O problema que tinhas à frente

No fim da Fase 5 tinhas ~43 mil linhas de silver por hora, limpas e com o G2. Mas ninguém na fábrica quer linhas:
quer saber **"a bomba esteve disponível quanto tempo no turno da noite, e quanto gastou por m³?"**. E quer que esse
número **não mude às escondidas** (se mudar, tem de haver uma versão nova e uma forma de voltar à anterior).

O DoD do PLAN pedia três coisas concretas:
1. pelo menos 3 releases;
2. um rollback demonstrado em **menos de 1 minuto**;
3. a partir do manifest de uma release, saber **que commit de bronze a originou**.

## 3. As perguntas que farias, e o que se respondeu

### 3.1 "Os dados chegam para os KPIs?" (antes de escrever uma linha)

A primeira coisa que fizeste foi ir ver o simulador e o `catalog.yaml`, sinal a sinal. Encontraste três buracos:
- a **bomba não tinha potência** (só corrente), por isso o kWh/m³ teria de ser estimado;
- o **simulador quase nunca avariava** (só no fim de um `drift`), por isso a disponibilidade dava ~100 % e o MTBF
  "sem falhas";
- **não havia plano de produção**, por isso não se distinguia "parado porque avariou" de "parado porque era fim de
  semana".

Podias estimar e rotular (opção E1), mas escolheste **corrigir a fonte**: a **Fase 6a** acrescentou ao simulador
`power_kw` à bomba e ao motor, `inlet_pressure`, o caudal de água gelada do chiller, avarias aleatórias (`trip`),
paragens planeadas e manutenção, e um plano semanal em hora de Lisboa (`plan.yaml`). Isto mexeu em cinco contratos já
fechados (mapa de registos, gateway, catálogo…), mas os KPIs passaram a ser **medidos**, não inventados.

**Lição:** antes de desenhar uma tabela de negócio, verifica se a fonte tem o sinal. Estimar um número que se pode
medir é dívida que paga quem lê o dashboard.

### 3.2 "Uma média simples serve?" (não)

O gateway só escreve **quando o valor muda**. Se a temperatura fica parada 10 minutos, aparece uma linha; se oscila,
aparecem 600. Uma média das linhas pesaria o ruído. Por isso todas as médias, energias e volumes do gold são
**ponderados pelo tempo**: cada valor vale até à leitura seguinte, com um teto (60 s nos sinais rápidos, 300 s nos
lentos). Acima do teto, o tempo conta como **"sem dados"**, nunca é inventado.

### 3.3 "Que dia é este?" (hora do evento vs. hora de receção)

A silver está partida pela hora em que **chegou** (receção); o gold conta pela hora em que **aconteceu** (`ts_utc`).
Uma leitura das 23:59:59 pode estar na partição da 00h do dia seguinte. Por isso o gold do dia D lê a silver de
**D−1 23h a D+1 01h** e filtra o dia D. Linhas com o relógio do equipamento errado (`clock_skew`) usam o `server_ts`.

### 3.4 "Que tabelas?" (D1: escolheste K3)

| Opção | O que tem |
|---|---|
| K1 | só por tag e hora |
| K2 | + por ativo e hora (segundos em cada estado, kWh, m³, avarias), paragens, KPIs por turno e por dia |
| **K3 (escolhida)** | K2 + a tabela ao minuto, para o BI ter detalhe |

O gold tem **9 tabelas por dia**: `dim_asset`, `dim_tag`, `dim_time`, `fact_tag_minute`, `fact_tag_hour`,
`fact_asset_hour`, `fact_downtime`, `kpi_asset_shift`, `kpi_asset_day` (`pipelines/src/gold/build.py`).

A regra de ouro do desenho: **guardar só medidas que se somam** (segundos, kWh, m³, contagens). Um KPI de turno, de
dia ou de mês faz-se somando numerador e denominador e dividindo no fim; **nunca média de médias** (um turno quase
parado pesaria tanto como um turno cheio). Esta regra volta na Fase 7 (Superset) e na Fase 10 (a tua UI).

### 3.5 "Quando corre?" (D5: diário, às 02:40 UTC)

O "agora" ia ser trabalho da Fase 7 (o caminho live, < 5 s). Então o gold podia ser **diário**: a DAG `gold_daily`
às 02:40 UTC calcula o dia anterior, quando a última silver do dia já está feita. Uma release por dia. Ficou escolhido
também o `memory_limit` de 256 MB no DuckDB: medido, um dia leva **~2,2 s e 382 MB de pico** (1,2 milhões de amostras).

### 3.6 "Quem garante que o gold está certo?" (D6: o G3)

Mesma ideia do G2: **o Python escreve a prova, o hook Lua do lakeFS confere-a.** A atestação fica em
`_gates/g3/dt=AAAA-MM-DD.json`, com o checksum de cada ficheiro do gold.

| Regra | Pergunta | Resultado |
|---|---|---|
| G3-01 reconciliação | as amostras no gold batem com as linhas da silver, por ativo e tag? | bloqueia |
| G3-02 buracos | cada ativo tem as 24 horas (uma hora sem dados aparece com cobertura 0, nunca falta)? | bloqueia |
| G3-03 física | segundos por hora = 3600, disponibilidade em [0,1], energia ≥ 0, kWh/m³ em [0,05; 2], COP ≤ 12? | bloqueia |
| G3-04 cobertura | quantas horas do dia a silver recusou? | aviso; > 6 h bloqueia |
| G3-05 volume | linhas do dia contra a média dos 7 dias anteriores (±20 %) | aviso |
| G3-06 deriva | a mediana do dia está muito fora do normal das últimas 4 semanas? | aviso |
| G3-07 estado | um ativo passou o dia "sem estado" com leituras boas? (ADR-024) | aviso |

A deriva é só aviso de propósito: num simulador, uma deriva é muitas vezes um cenário (`drift`) que a Fase 8 precisa
de ver no gold. Bloquear tiraria ao ML os dados de que precisa.

### 3.7 "Como se congela uma versão?" (D7: tag + manifest)

Cada release é uma **tag do lakeFS** `gold-v1.0.0_AAAAMMDDHHmm` mais um **manifest** em
`_releases/<tag>/manifest.json`, escrito **no mesmo commit** que a tag marca. O manifest diz que ficheiros tem (com
checksum), que código os fez (commit e imagem), os resultados dos gates e as partições de silver que leu, cada uma com
o seu `bronze_commit`.

A versão segue SemVer: uma release diária de dados novos **só muda o carimbo**; `PATCH` sobe num reprocessamento,
`MINOR` numa coluna nova, `MAJOR` numa quebra de esquema.

### 3.8 "Como sei de que bronze veio?" (D8: T1)

Aqui descobriste um buraco no próprio código: a silver lia o bronze do `main` **pelo nome**, e o `main` avança
enquanto se lê. Não ficava registado *de que commit* se tinha lido. A correção (**T1**) foi pequena: a silver
resolve `main` → ID do commit **antes** de listar, lê tudo desse commit fixo e grava o `bronze_commit` na atestação
G2. O gold copia-o para o manifest. Assim, de uma release chega-se, por IDs, aos commits de bronze de cada hora.

**Limite honesto:** o ID do commit fica para sempre, mas os **ficheiros** do bronze só vivem 15 dias (ADR-015).
Rastrear sempre; reconstruir ao byte, só dentro da janela.

### 3.9 "Como se volta atrás em menos de 1 minuto?" (D9: S1)

Uma tag do lakeFS **não se move**. Então o "isto é o bom" tem de ser outra coisa. Pensaste em três:

| Opção | O ponteiro | Imposto pela infraestrutura? |
|---|---|---|
| **S1 (escolhida)** | um ficheiro `_releases/LATEST_STABLE` no `main` com o nome da tag | **sim**: um hook só aceita a mudança se a tag existir e tiver G3 `pass`/`warn`; cada mudança fica no histórico |
| S2 | um branch `stable` posto em cima da tag | não: o lakeFS não tem hook para *reset* |
| S3 | uma linha no Postgres | não, e a verdade ficava fora do lake |

Escolheste S1 porque segue a ideia de todo o projeto: **o que importa é imposto pelo lakeFS**, não por boa vontade.
O ponteiro só avança sozinho com G3 `pass`; com `warn` a release existe mas o ponteiro fica onde estava.

### 3.10 "E o catálogo?" (D10: M1)

Cada tabela gold no OpenMetadata tem as propriedades `release` e `lakefs_commit`, atualizadas a cada release e
rollback. Uma etiqueta por release (M2) acumularia 365 etiquetas por ano.

## 4. As peças

| Peça | O que faz | Onde |
|---|---|---|
| `build.py` | lê a silver da janela e constrói as 9 tabelas com DuckDB | `pipelines/src/gold/` |
| `g3.py` | as 7 regras e a atestação | `pipelines/src/gold/` |
| `release.py` | `release_day`, `point`, `rollback`, `unfreeze`, `trace` | `pipelines/src/gold/` |
| `run.py` | o dia inteiro: branch → build → G3 → merge → tag → ponteiro | `pipelines/src/gold/` |
| `gold_daily.py` | a DAG às 02:40 UTC | `pipelines/dags/` |
| `g3_pre_merge.lua` | recusa gold sem atestação certa e qualquer remoção de `gold/` | `quality/hooks/` |
| `release_pre_create_tag.lua` | só aceita uma tag `gold-v*` com G3 `pass`/`warn` | `quality/hooks/` |
| `release_pre_delete_tag.lua` | recusa apagar tags `gold-v*` (no lakeFS uma tag apaga-se!) | `quality/hooks/` |
| `release_pointer_pre_merge.lua` | só aceita um `LATEST_STABLE` que aponte para uma release válida | `quality/hooks/` |
| `retention.py` | a silver com mais de 92 dias só sai se o gold desse dia estiver numa release | `pipelines/src/gold/` |

## 5. Como foi feito, por ordem (para o repetires)

1. **ADR primeiro**, com as opções e uma recomendação para cada decisão; escolheste K3, E2 (sinal novo em vez de
   estimar), P1 (partição por dia), C1 (diário), T1, S1 e M1.
2. **Fase 6a**: os sinais novos no simulador, nos contratos e no gateway, com o DoD das Fases 1 e 2 repetido para eles.
3. **T1 na silver** (pequeno, e desbloqueia a rastreabilidade).
4. **O gold com testes**: reprocessar um dia dá **os mesmos bytes**; a reconciliação com a silver bate.
5. **O G3 e os hooks**, provados num repositório lakeFS descartável antes de tocar no verdadeiro.
6. **Releases, ponteiro, rollback e trace**, cronometrados.
7. **OpenMetadata (M1)** e a retenção da silver (em simulação até fevereiro de 2027).
8. **DoD na Oracle**.

## 6. Como se provou (DoD na Oracle, 05-12)

| Pedido | Resultado |
|---|---|
| ≥ 3 releases | **15 releases**, de `gold-v1.0.0_202611240240` a `_202612050240` |
| rollback < 1 min | **0,33 s** para a release aprovada anterior, e reposição em 0,35 s |
| trace até ao bronze | da release atual até aos **26 commits de bronze** (um por hora da janela) |

A 1.ª release real (24-11) tinha 1 264 537 amostras e G3 `pass`.

## 7. O que correu mal pelo caminho (e o que ensina)

- **Dois hooks Lua em paralelo derrubavam o lakeFS 1.86.** Solução: o G2 e o G3 passaram a ser hooks **da mesma
  ação**. Lição: um sistema pode aceitar a configuração e cair só com carga real; prova sempre com o servidor real.
- **`+` no nome de uma tag partia os hooks Lua** (erro 400). O PLAN dizia `gold-v1.0.0+…`; passou a `_`.
- **Um ASOF JOIN com `threads=1` levava minutos.** Trocado por uma janela `last_value … IGNORE NULLS` (< 1 s).
- **MOTOR-01 "sem dados" um dia inteiro com leituras boas** (ADR-024). Duas causas: o primeiro dia do gold não tinha
  D−1 para saber o estado inicial, e um BAD do gateway ganhava a uma leitura boa no mesmo segundo. Corrigido (estado
  inicial procurado na silver anterior, desempate pelo `server_ts`) e criada a regra **G3-07** para nunca mais passar
  calado. Reprocessaram-se os dias como `gold-v1.0.1_…` (PATCH).
- **O G3-06 avisava quase todos os dias** (ADR-025). Com 24 médias horárias, o PSI passa 0,25 **por acaso** em ~2/3
  dos sinais (medido: 65 % nos dados reais, 68 % em ruído puro). E como o ponteiro só avança com `pass`, o BI ficava
  dias atrás. Primeiro o limite passou a depender do número de pontos; depois (Fase 8) a regra mudou de pergunta para
  "a mediana do dia está fora do normal das últimas 4 semanas?": 0 avisos em 45 dias com avarias, e continua a
  apanhar erros grosseiros. **Lição:** um aviso que dispara sempre é igual a não ter aviso; mede a taxa de falsos
  alarmes antes de confiar numa regra.
- **Airflow 3: um *clear* repete a corrida com a versão antiga da DAG e da imagem.** Para reprocessar com código novo
  é preciso "Run on latest version".

## 8. Explica-o tu (perguntas para teres a certeza)

1. Porque é que o gold guarda segundos e kWh e não percentagens?
2. Porque é que o gold do dia D lê silver do dia D−1 e do dia D+1?
3. O que é que o manifest não pode conter sobre o próprio commit, e porquê?
4. Porque é que o `LATEST_STABLE` é um ficheiro e não um branch?
5. Que hook impede que alguém apague uma release, e porque é preciso (as tags não são imutáveis?)
6. Uma release saiu com G3 `warn`. O que acontece ao ponteiro, e quem decide?
7. Se um utilizador perguntar "de que dados veio o número de ontem?", que passos dás até ao bronze?
8. Porque é que um aviso que dispara em 2/3 dos dias é pior do que não ter aviso?
