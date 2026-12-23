# Guia da Fase 8: ML de séries temporais

Para perceberes a fase como se a tivesses conduzido tu. É a fase em que mais coisas **podiam parecer funcionar sem
funcionar**: o guia insiste no porquê de cada regra contra a batota. Decisões e números: `docs/adr/027-ml-series-temporais.md`.

👉 **Imagem 30** (`docs/img-30-ml-sem-batota.svg`): do histórico simulado ao modelo aprovado e à previsão de hora a hora.

---

## 1. A ideia, numa frase

Treinas modelos pequenos que avisam **antes** de uma avaria, preveem a temperatura da hora seguinte e detetam
desgaste e sensores descalibrados, e provas que são **melhores do que uma regra simples**, sem batota, com dados
cuja verdade conheces porque fizeste tu a simulação.

## 2. O que se pedia (DoD do PLAN)

1. O modelo **bate o baseline** numa métrica **declarada à partida**.
2. Uma auditoria confirma que **não há leakage** (nenhuma feature usa o futuro).
3. As previsões **aparecem no dashboard**.
4. Um **retreino a partir da tag registada reproduz** as métricas.

## 3. As perguntas que farias, e o que se respondeu

### 3.1 "Que perguntas faz o modelo?" (fixadas ANTES de treinar)

A ordem importa: se escolhes a métrica depois de ver os resultados, escolhes sempre a que te favorece. Por isso as
tarefas, as métricas, os baselines e a definição de "alarme falso" ficaram escritas no ADR antes de qualquer treino.

| Tarefa | Pergunta | Métrica | Baseline |
|---|---|---|---|
| **T1** avaria em breve | começa uma avaria por `drift` nas próximas 6 h? | recall por evento com **≤ 1 alarme falso por ativo e semana** | "vibração acima de um limiar", com o mesmo orçamento |
| **T2** temperatura | média da próxima hora (rolamento da bomba, enrolamento do motor) | MAE em °C | a hora anterior, a mesma hora de ontem, média de 24 h |
| **T4** desgaste lento (pedido teu) | o rendimento/COP/kWh/m³ está a piorar ao longo de dias? | atraso da deteção, ≤ 1 aviso falso/ativo/mês | limiar fixo no indicador |
| **T5** saúde dos sensores (pedido teu) | este sensor está a descalibrar? | atraso da deteção, ≤ 1 aviso falso/sensor/mês | as regras de validade do G2 |

Porque "com o mesmo orçamento de alarmes falsos"? Porque qualquer modelo apanha todas as avarias se puder avisar a
toda a hora. O que interessa é apanhar mais **ao mesmo custo de incómodo** para o operador.

### 3.2 "Onde arranjo meses de dados com avarias?" (D1: gerá-los)

Esperar por dados reais levaria meses, e o simulador quase não avaria. Mas tens uma vantagem rara: **o simulador é
teu, por isso sabes a verdade**. Escolheste gerar um histórico offline com o **mesmo simulador e o mesmo código** da
produção (bronze → silver + G2 → gold + G3 → releases), num repositório lakeFS à parte (`ml-history`), com cenários
aleatórios e um diário da verdade (`ml/truth/scenarios.json`).

Foram precisos cenários novos: `wear` (desgaste lento, sem avaria) para o T4 e `sensor_bias` (descalibração lenta)
para o T5.

### 3.3 "Porque é que os primeiros baselines eram perfeitos?" (o passo 2b)

No primeiro histórico, o baseline do T1 apanhava 40 de 41 avarias e o do T4 todas em menos de um dia. Parecia ótimo;
era um aviso. A fábrica simulada estava **sempre no mesmo ponto** (rendimento da bomba 0,650 todos os dias, vibração
2,50 ± 0,01): qualquer desvio saltava à vista. "O modelo bate o baseline" não provaria nada.

A correção foi tornar o mundo realista: **carga variável** (55 a 100 %, mais baixa ao fim de semana, por turno),
ambiente partilhado (estação, dia/noite), física que segue a carga, sobressaltos benignos de vibração, e um `drift`
que acelera no fim. Só aí os baselines ficaram com o que se espera (T1 3,0 h de antecedência com 1,14 alarmes falsos
por semana; T4 4,9 dias de atraso com 5 avisos falsos por mês) e havia espaço para um modelo mostrar valor.

**Lição:** um baseline que acerta tudo é sinal de que o problema é fácil demais, não de que estás pronto.

### 3.4 "Como impeço o modelo de ver o futuro?" (o leakage)

É o erro mais comum e mais caro do ML de séries temporais. As regras que aplicaste:
- cada decisão é tomada **no fim da hora** (`as_of`), só com o que se sabia nesse instante;
- janelas **por tempo** (`RANGE … PRECEDING`), nunca por linhas nem para a frente;
- as features **não recebem a verdade**;
- **purga**: uma etiqueta só entra no treino quando já se conhecia;
- **"um episódio só se conhece quando acaba"**: um desgaste a decorrer conta como normal no treino, como contaria na
  fábrica;
- **walk-forward**: treina com o passado, testa no período seguinte, avança; nunca k-fold aleatório;
- o DuckDB em UTC (o fuso do Mac mudava a `hour_of_day`: apanhado por um teste).

E provaste-o com dois tipos de auditoria:
- **nas features** (16 testes): trocar por lixo ou apagar tudo o que vem depois de *t* não muda nenhuma feature até
  *t*; uma janela estragada de propósito (1 h para a frente) faz o teste falhar;
- **no modelo inteiro** (`ml/audit.py`): **0 de 20 355 decisões** mudaram quando se alterou o futuro.

### 3.5 "E se afinei os modelos a olhar para o teste?" (o holdout)

Aconteceu, e está escrito no ADR com honestidade: o desenho dos modelos foi afinado vendo o backtest. A defesa é um
**holdout**: um histórico novo, com outra semente (`ml-holdout`, semente 28), gerado **depois** de o código estar
fechado e commitado, e **corrido uma só vez** para o número oficial. Depois, um segundo holdout (semente 29) com
critérios escritos **antes** de o gerar.

### 3.6 "Que modelos?" (D4: leves, só CPU)

`HistGradientBoosting` do scikit-learn para T1, T2 e T5; para o T4, a potência esperada hora a hora mais uma mediana
de 3 dias (o CUSUM do plano foi experimentado e ficava preso depois de cada desgaste). Nada de LSTM nem Transformers:
3 ativos e dados horários não pedem mais, e a VM não tem GPU nem memória para isso.

### 3.7 "Onde guardo as experiências?" (D3: MLflow sem servidor)

Um servidor MLflow sempre ligado custava memória que a Oracle não tem. Os treinos escrevem **diretamente** na base
`mlflow` do Postgres e os artefactos num bucket próprio do SeaweedFS (`mlflow`), com uma identidade S3 que **só** vê
esse bucket. A interface liga-se quando se quer ver (`scripts/mlflow.sh up`), com validade. Cada run regista a **tag
lakeFS dos dados**, o commit do código e a semente: é isso que permite o DoD 4.

Porque não no lakeFS? O lakeFS open source não tem permissões por repositório: uma chave do MLflow teria acesso a
todo o lake. Provado: a chave do MLflow recebe `AccessDenied` no bucket `lake`.

### 3.8 "Como chega a previsão ao ecrã?" (passo 8)

O gold é diário, por isso um alarme "nas próximas 6 h" calculado a partir dele chegaria um dia tarde. A DAG
`ml_hourly` (às :40) constrói um **gold provisório da hora com o mesmo `gold.build`** (um teste garante que dá o mesmo
que o oficial: sem diferenças entre treino e produção) e escreve as previsões em `ml.predictions` no Postgres. O
dashboard executivo e a tua UI leem-nas.

Os modelos vivem no lakeFS (`ml/models/<tarefa>/<versão>`) com um ponteiro `APPROVED`. **Publicar não é aprovar.**
Um hook (`ml_pre_merge.lua`) só aceita um modelo com o seu `card.json`, e o registo confere o **sha256** dos bytes
antes de os carregar (um ficheiro `joblib` executa código ao abrir).

## 4. Os resultados oficiais (holdout, corrido uma vez)

| Tarefa | Resultado | Passa? |
|---|---|---|
| T1 | com o mesmo orçamento de alarmes falsos: bomba 3,8 h vs 3,2 h, motor 3,9 h vs 3,4 h de antecedência | **sim** |
| T2 | MAE −59 % (bomba) e −58 % (motor) contra o melhor baseline | **sim** |
| T4 | 1.º holdout: não (4,0 d vs 3,2 d); 2.º holdout, mesmo orçamento: bate o baseline nos 3 ativos | **sim (2.º)** |
| T5 | deteta 9/9 (o G2 apanha 0/9), mas acima do orçamento de avisos falsos | **não** |

O T5 não passou e está escrito assim. Um projeto que só mostra o que funciona não merece confiança.

DoD 4: `--reproduce` a partir da tag deu **0 diferenças** nas métricas.

## 5. O que ainda está a correr

**Validação ao vivo (passo 10):** o simulador da Oracle corre no "mundo do treino" (`VARIABLE=1`, avarias aleatórias
com o espaçamento do histórico) e publica um diário da verdade (`GET /truth`). A `ml_hourly` recolhe-o para
`ml.truth`, e a `gold_daily` calcula `ml.validation` por dia com as mesmas regras do backtest. Fecha por volta de
**5-1-2027**.

## 6. O que correu mal (e o que ensina)

- **Baselines perfeitos no 1.º histórico** (3.3): o mundo era demasiado regular.
- **O G3-06 avisava todos os dias com carga variável.** Teve de mudar de pergunta antes de ligar o modo variável na
  produção (ver o guia da Fase 6).
- **Um `sensor_bias` de +80 % dava rendimento > 1** e o G3-03 bloqueou 9 dias: a descalibração passou a ter teto.
- **O MLflow 3 arrancava um executor de IA generativa** que levou o pod a OOM a 768 Mi: desligado.
- **Sem servidor, o cliente MLflow não conhece o `--default-artifact-root`**: cada experiência tem de ser criada com o
  `artifact_location` certo, senão os artefactos ficam numa pasta local.
- **A imagem do `ingest` instalou uma versão nova do asyncua** sem lockfile e o collector não arrancou na Oracle. Desde
  então as imagens instalam a partir do `uv.lock` com hashes, e a CI importa o código de cada imagem antes de a publicar.

## 7. Explica-o tu

1. Porque é que as métricas se fixam antes de treinar?
2. Porque é que comparar recall sem fixar os alarmes falsos não diz nada?
3. Dá dois exemplos de leakage que estas regras impedem.
4. Para que serve um holdout corrido uma só vez, se já tens backtest?
5. Porque é que o T1 ao vivo não pode usar o gold diário?
6. Porque é que se confere o sha256 de um modelo antes de o carregar?
7. O T5 não passou. O que dirias numa entrevista sobre isso?
