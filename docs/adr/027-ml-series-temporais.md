# ADR-027: ML de séries temporais (Fase 8)

**Estado:** aceite e em produção (passos 1–9; o passo 10, validação ao vivo, a correr). Proposto a 2026-12-03: o Stéphane aceitou as recomendações das quatro escolhas (secção 3) ao ver o plano em
imagens; este ADR fixa-as por escrito, com as métricas declaradas ANTES de treinar (DoD da Fase 8). Por rever.
**Liga a:** PLAN Fase 8 (DoD), ADR-019 (gold, releases, `LATEST_STABLE`), ADR-026 (memória da Oracle, P2a, Superset),
o simulador (`ot/simulator`, cenários `drift`, `spike`, `noise_burst`, `sensor_stuck`).

**Atualização (09-12):** aceite e em produção (DoD 1–4 da Fase 8 cumpridos; falta a validação ao vivo, até ~05-01-2027).

## 1. O que a Fase 8 tem de provar (DoD do PLAN)
1. o modelo **bate o baseline** numa métrica declarada à partida (secção 2);
2. uma **auditoria confirma** que não há *leakage* nas features (cada feature no instante *t* só usa dados ≤ *t*);
3. as **previsões aparecem no dashboard**;
4. um **retreino a partir da tag registada** reproduz as métricas.

## 2. As tarefas e as métricas (fixadas aqui, antes de qualquer treino)
**T1 — avaria em breve (a principal).** Para cada ativo e cada hora fechada *t*: "começa um `trip` causado por `drift`
nas próximas 6 h?". Um evento conta como **apanhado** se houver um alarme do modelo entre 6 h e 15 min antes do início.
- **Métrica:** recall por evento, com o limiar escolhido no treino para dar **no máximo 1 alarme falso por ativo e por
  semana**. Desempate: a antecedência média do primeiro alarme.
- **Baseline B1:** a regra "vibração acima de um limiar", com o limiar escolhido da mesma forma (≤ 1 falso/semana).
- **Alarme falso** (fixado a 04-12, depois da revisão independente, antes de qualquer número): um alarme numa hora em
  que nenhuma avaria por `drift` começa em (fim da hora, fim da hora + 6 h] **e** fora de uma rampa de drift ativa.
  As horas dentro de uma rampa mas a mais de 6 h da falha (rampas longas) e as que têm a falha a menos de 15 min ficam
  **fora** do treino e da contagem (`t1_ignore`): o sinal já é verdadeiro, só fora da janela da pergunta.
- **Passa se:** o recall do modelo for maior do que o de B1 no backtest e na validação ao vivo (secção 4).

**T2 — previsão de série.** A média da hora seguinte da `bearing_temp` (PUMP-01) e da `winding_temp` (MOTOR-01).
- **Métrica:** MAE (°C), no backtest.
- **Baselines:** *naive* (a hora anterior), *naive sazonal* (a mesma hora de ontem), média móvel de 24 h.
- **Passa se:** o MAE do modelo for menor do que o do melhor dos três baselines.

**T4 — degradação lenta dos equipamentos (pedido do Stéphane, 03-12).** "Este ativo está a piorar ao longo de dias ou
semanas?", antes de isso virar avaria: o rendimento da bomba e do motor, o COP do chiller e o consumo específico
(kWh/m³) por dia de produção, já calculados no gold.
- **Método:** tendência robusta numa janela móvel de 14 dias (declive de Theil–Sen) e um CUSUM sobre o desvio ao
  comportamento normal do próprio ativo; o aviso diz qual o indicador, quanto piorou e desde quando.
- **Verdade conhecida:** um cenário novo do simulador, **`wear`**, que degrada devagar sem provocar avaria (no
  histórico: perda de 6–15 % do rendimento ao longo de 14–35 dias, ≈ 0,5 a 4,5 pontos por semana).
- **Métrica:** atraso da deteção (dias entre o início do `wear` e o primeiro aviso), com **no máximo 1 aviso falso por
  ativo e por mês** nos períodos sem `wear`.
- **Baseline:** um limiar fixo no indicador (por exemplo "rendimento abaixo de X %"), escolhido com a mesma regra de
  avisos falsos. **Passa se** detetar mais cedo do que o baseline, em média, com os avisos falsos dentro do limite.
- **Aviso falso** (fixado a 04-12): um aviso num dia sem `wear`. Os dias sem wear em que um `sensor_bias` mexia num
  sinal que entra no KPI (o KPI mudou mesmo, por outra razão: é o caso do T5) não contam (`t4_ignore`).

**T5 — saúde dos sensores (pedido do Stéphane, 03-12).** "Este sensor está a descalibrar ou a ficar ruidoso?" Um
sensor descalibrado engana todos os números a jusante sem que nenhum gate o veja (o G2 só apanha valores fora do
intervalo válido ou parados).
- **Método:** para cada sensor analógico, um modelo do **valor esperado** a partir dos outros sinais do mesmo ativo
  (carga, caudal, corrente, ambiente; `HistGradientBoosting`); vigia-se a **tendência do resíduo** (medido − esperado,
  para a descalibração) e a **sua variância** (para o ruído). O `sensor_stuck` fica com o G2-06, que já o apanha.
- **Verdade conhecida:** um cenário novo, **`sensor_bias`** (o desvio de um sinal cresce devagar, por exemplo 0,5 a 2 %
  do intervalo por dia), e o `noise_burst` já existente com durações longas.
- **Métrica:** atraso da deteção, com no máximo 1 aviso falso por sensor e por mês. Avalia-se nas horas em que o
  desvio é visível (`bias_visible`: parado, os sinais que vão exatamente a 0 não o mostram).
- **Baseline:** as regras de validade do G2 (intervalo válido), que só apanham erros grosseiros. **Passa se** detetar a
  descalibração antes de ela sair do intervalo válido.

**T3 — anomalias (auxiliar, não é o DoD).** Vibração e temperaturas, com z-score robusto e Isolation Forest, avaliados
contra os cenários `spike`, `noise_burst` e `sensor_stuck` injetados (verdade conhecida): precisão e recall por evento.

## 3. Decisões (aceites a 03-12)
| | Escolha | Porquê |
|---|---|---|
| **D1 dados** | **(b)** histórico **gerado offline** com o mesmo simulador e o mesmo código (bronze → silver → gold), ~120 dias com cenários aleatórios, num repositório lakeFS à parte (`ml-history`) com releases e tags; **mais (a) leve:** `drift` agendado no simulador da Oracle para validar ao vivo | a produção quase não tem avarias; esperar por ~20 eventos reais levaria meses. O mesmo código garante que o histórico tem a forma do real |
| **D2 alvo/métrica** | T1, T2, T4 e T5 como na secção 2 (T4 e T5 pedidos pelo Stéphane a 03-12) | declarados antes de treinar |
| **D3 MLflow** | **a pedido:** os treinos registam diretamente numa base `mlflow` do Postgres e os artefactos no SeaweedFS (cliente MLflow, sem servidor); a **interface** liga-se só quando se quer ver (`mlflow.sh up`, com validade, como o `om.sh`) | um servidor sempre ligado custava ~250–300 MiB numa Oracle já apertada (ADR-026) |
| **D4 modelos** | leves, só CPU: `HistGradientBoosting` (scikit-learn) para T1 e T2; z-score robusto e Isolation Forest para T3. Treino e inferência como tarefas do Airflow, na imagem do projeto, com limite de memória | sem GPU; o volume (3 ativos, horas) não pede mais |

Recusadas: (a) só dados reais (meses à espera); servidor MLflow sempre ligado (memória); modelos profundos
(LSTM/Transformers: sem ganho esperado a esta escala e caros em CPU/memória).

## 4. Validação
- **Backtest walk-forward** no histórico: treina com os dias anteriores, testa no período seguinte, avança; nunca
  k-fold aleatório. As janelas e os resultados de cada ronda ficam no MLflow.
- **Ao vivo:** o simulador da Oracle passa a ter um `drift` por ativo a cada ~3 dias, a hora aleatória (plano do
  simulador no git). As previsões diárias comparam-se com as avarias que acontecem; ~10 eventos num mês.
- **Auditoria de leakage (automatizada, nos testes):** para um instante *t*, mudar todos os dados depois de *t* não pode
  mudar nenhuma feature de *t*; e nenhuma feature usa a coluna do estado/avaria futura.
- **Reprodutibilidade:** cada treino regista no MLflow a **tag lakeFS** dos dados, o commit do código e a semente;
  retreinar a partir dessa tag tem de dar as mesmas métricas (teste no DoD).

## 5. Onde ficam as previsões
Uma tarefa diária do Airflow (depois do gold e da release) lê o modelo aprovado, calcula as previsões do dia e escreve-as
no lake (`ml/predictions/dt=…`, commit no `main`) e no Postgres `serving` (`ml.predictions`), que o Superset mostra num
gráfico novo do dashboard executivo ("risco de avaria nas próximas 6 h") e o catálogo (OpenMetadata) liga por linhagem.

## 6. Memória (Oracle)
Fora da janela do OpenMetadata o nó está a ~49 % (5,4 GiB de 10,6, medido a 03-12). O treino e a inferência são pods de
minutos (limite proposto 768 Mi), agendados fora da janela do OpenMetadata e do gold; a interface do MLflow só a pedido.
A medição da semana (ADR-026 passo 11) passa a incluir estes pods.

## 7. Plano (cada passo fecha com output real)
1. **Este ADR e o PLAN** — fecha quando o Stéphane rever.
2. **Cenários novos no simulador:** `wear` (desgaste lento do rendimento/COP) e `sensor_bias` (descalibração lenta),
   com testes, como os cenários existentes.
   *Feito no disco a 04-12 (por rever):* `wear` (parâmetro `loss`, rampa `duration_s`; sobe a potência e a corrente,
   o trabalho útil não muda) e `sensor_bias` (parâmetros `signal`, `pct_per_day`; a física, incluindo as potências
   derivadas, usa o valor verdadeiro). 7 testes novos, 64 no simulador a passar; `docs/register-map.md` §8.
3. **Gerador de histórico** (offline): 120 dias, cenários aleatórios (incluindo `wear` e `sensor_bias`), repositório
   `ml-history` no lakeFS local com releases e tag. Fecha com o número de eventos por tipo e o G2/G3 a passar.
   *Feito a 04-12 (código por rever):* `pipelines/tools/ml_history.py` (semente 27, 05-01 a 04-05-2026, leitura a cada
   30 s), com o mesmo código da produção (silver + G2, gold + G3, releases) sobre um lake em memória, e um commit por
   dia no `ml-history` local (sem o bronze, que a semente refaz). Verdade em `ml/truth/scenarios.json`, manifest em
   `ml/history.json`, tag **`ml-history-v1`**. Eventos: 56 `drift` (30 bomba, 26 motor), 52 `trip` aleatórios (sem
   precursores), 6 `wear` (2 por ativo), 10 `sensor_bias`, 8 `noise_burst`, 30 `spike`, 12 `sensor_stuck`, 12
   `comms_gap`. Gates: G2 2813 `pass` + 69 `warn`, 0 `fail`; G3 3 `pass` + 117 `warn` (todos G3-06, a mudança de
   distribuição: é o que este histórico tem de propósito), 0 `fail`; 120 releases. Corrida em memória e corrida real
   dão a mesma verdade (sha256) e os mesmos gates. O 1.º ensaio mostrou que um `sensor_bias` de +80 % no binário dá um
   rendimento > 1 (o G3-03 bloqueou 9 dias): a descalibração passou a ter teto (5 % do nominal no motor, 25 % nos
   outros). Limitações: as provas citam commits do lake em memória (a proveniência é semente + código); o manifest
   regista código "por commitar" — regenerar depois do commit (10 min, determinístico) para o registo ficar limpo,
   com outra tag (`--tag ml-history-v2`: uma tag não se move, e o commit do manifest será outro).
4. **Features e etiquetas** point-in-time, com o teste de leakage. Fecha com o teste a passar.
   *Feito a 04-12 (código por rever):* `pipelines/src/ml/` — `data.py` (o gold de todos os dias de uma tag),
   `features.py` (por hora: média, amplitude, variação, médias de 6/24 h, desvio e z de 24 h, declive de 6 h por sinal,
   e fração a funcionar, avarias, alarmes e horas desde a última avaria; por dia: os KPIs de rendimento e as médias e
   declives de 7/14 dias), `labels.py` (T1, T2, T4, T5 a partir da verdade) e `dataset.py` (junta tudo e resume).
   Regras: decisão no fim da hora (`as_of`); janelas por tempo (`RANGE … PRECEDING`), nunca por linhas nem para a
   frente; as features não recebem a verdade; o DuckDB em UTC (o fuso do Mac mudava a `hour_of_day`: apanhado pelo
   teste). Auditoria de leakage (`tests/test_ml_features.py`, 16 testes): trocar por lixo, ou apagar, tudo o que vem
   depois de t não muda nenhuma feature até t, nos 3 ativos e em 3 cortes; uma janela estragada de propósito
   (1 h para a frente) faz o teste falhar. No `ml-history-v1`: 2880 horas por ativo, 40–64 features por hora; T1 com
   148 + 162 horas positivas e **as 56 avarias por drift todas com horas positivas**; T2 com ~2870 linhas por sinal;
   T4 com 57–76 dias de desgaste por ativo; T5 com 657–837 horas de descalibração por ativo.
   **Questão para o passo 8:** o gold é diário (02:40), por isso um alarme do T1 calculado a partir do gold chega até um
   dia depois — tarde para "nas próximas 6 h". O backtest não é afetado (as features são as mesmas), mas a inferência
   ao vivo do T1 tem de correr de hora a hora a partir da silver (as mesmas contas sobre a hora fechada), ou o T1 ao
   vivo fica só como validação a posteriori. Decidir no passo 8. Também para o passo 8: o gold de uma hora inclui
   eventos recebidos até 1 h depois (a janela de receção D−1 23h–D+1 01h); a inferência ao vivo tem de usar só o que
   chegou até ao fim da hora.
   *Revisão independente (agente, 04-12):* "pronto para o passo 5, com condições"; 64 + 148 testes, todos os números
   acima conferem com o lake. Corrigido logo: `t1_ignore` e `t4_ignore` (as regras acima), `bias_visible`, o dia de
   produção real (23/25 h na mudança da hora) nas etiquetas do T4, a hora local como feature. Fica registado: os
   cenários com "ruído" (`spike`, `noise_burst`, `sensor_stuck`) mexem também no valor físico e o `sensor_bias` não
   (como antes do passo 2); os metadados das releases do histórico (`created_at`) não são determinísticos (o ML lê só
   o gold).
5. **MLflow** (base no Postgres, artefactos no SeaweedFS, `mlflow.sh up`) no cluster local — trocado com o seguinte a
   04-12: o backtest fecha "com a tabela no MLflow", por isso o MLflow vem primeiro.
   *Feito a 04-12 no cluster local (plataforma ba2f3dc, 6738dba, dcd94bb, 3e12762):* imagem própria
   `ghcr.io/elwarrior100/mlflow` (Python 3.12 slim + MLflow 3.18 e as 94 dependências fixas por versão e sha256; 0
   CRITICAL no Trivy); base `mlflow` no Postgres (papel `mlflow`, fechada ao PUBLIC); servidor desligado por omissão,
   `scripts/mlflow.sh up [h]` + CronJob de validade (como o `om.sh`); http://mlflow.localhost; 355 Mi a funcionar.
   **Desvio da D3, decidido pelo Stéphane (04-12):** os artefactos ficam num bucket próprio do SeaweedFS (`mlflow`) com
   uma identidade S3 que só lê, escreve e lista esse bucket (`scripts/mlflow-bootstrap.sh`, segredo `mlflow-mlflow` no
   cofre e a identidade acrescentada ao `data-seaweedfs-s3-config`, partilhado com a Oracle, onde fica sem uso até ao
   passo 9) — e não no lakeFS, porque o lakeFS open source não tem permissões por repositório (a API de políticas
   responde 501): uma chave lakeFS do MLflow teria acesso a todo o lake. Provado: a chave do MLflow recebe
   `AccessDenied` a listar e a escrever no bucket `lake`. Duas regras aprendidas: (1) sem servidor, o cliente não
   conhece o `--default-artifact-root`; o código de treino cria cada experiência com `artifact_location =
   s3://mlflow/artifacts/<nome>` (senão os artefactos ficam numa pasta local); (2) o MLflow 3 arranca um executor de
   jobs de IA generativa que levou o pod a OOM a 768 Mi: desligado (`MLFLOW_SERVER_ENABLE_JOB_EXECUTION=false`).
   Ponta a ponta: uma run registada do Mac diretamente no Postgres e no bucket, sem servidor, vista na interface com o
   artefacto aberto.
6. **Baselines e backtest** (T1, T2, T4, T5): os números dos baselines registados. Fecha com a tabela no MLflow.
   *Feito a 04/05-12* (`ml/baselines.py`, `ml/backtest.py`; walk-forward: 30 dias de aquecimento, rondas de 15 dias,
   treino em janela crescente, limiares só com o passado e o orçamento de avisos falsos de §2). **No histórico v1 os
   baselines ficaram degenerados:** fora dos cenários a fábrica simulada estava sempre no mesmo ponto (rendimento da
   bomba 0,650 todos os dias, vibração horária 2,50 ± 0,01). T1 B1: 40/41, 4,1 h de antecedência, 0,35 alarmes
   falsos/semana; T4: 3/3 em < 1 dia; T5: 0/9. "O modelo bate o baseline" não diria nada. Daí o passo 2b.

   **2b. Ponto de funcionamento variável no simulador** (`ot_simulator/operating.py`, `Plant(variable=True)`; feito a
   05-12, aprovado pelo Stéphane a 05-12): carga por ativo de 55 a 100 % (nível por dia, mais baixo ao fim de semana;
   alvo por turno), ambiente partilhado (estação, dia/noite, tempo), física que segue a carga (curva de rendimento da
   bomba com o melhor ponto a 85 %, rendimento do motor mais baixo com pouca carga, COP do chiller com carga parcial e
   calor), vibração depende da carga, mais vibração depois de cada arranque e sobressaltos benignos (≈ 1 a cada 2
   dias, +1 a +3 mm/s, 15–90 min). O `drift` ganhou `shape` (o desvio é progresso^shape; no histórico 2–4: acelera no
   fim, e no início fica do tamanho dos sobressaltos). Com carga 1 a 25 °C os valores são os nominais (teste). O modo
   estável continua a ser o dos testes e da fixture do bronze, e **o simulador ao vivo fica no estável** até decisão:
   com o variável o G3-06 avisa quase todos os dias (já avisava em 117 de 120 no histórico, por causa dos cenários).
   Histórico regenerado como **`ml-history-v2`** (mesma semente 27, 120 dias, 0 dias bloqueados, G3 `warn` em 117;
   `truth_sha256` aa064d09…; o manifest cita o código por commitar: se depois do commit a regeneração der o mesmo
   `truth_sha256`, a tag serve). As tags das releases no repositório são as da 1.ª geração (o gerador não as
   recria); o ML não as lê.
   **Baselines no v2** (MLflow, as mesmas 4 experiências, `data_ref=ml-history-v2`):
   T1 B1 41/41, antecedência média **3,0 h**, **1,14 alarmes falsos/semana** (no teste passa o orçamento do treino);
   T2 naive MAE 1,53 °C (bomba) e 1,80 °C (motor); T4 3/3 com atraso médio **4,9 dias** e **5,0 avisos falsos/mês**
   (chiller 19,9: o limiar aprendido no inverno avisa na primavera, quando o calor baixa o COP); T5 0/8.
   Agora há margem para um modelo mostrar valor: mais antecedência com o mesmo orçamento (T1), menos atraso e menos
   avisos falsos separando desgaste de carga e de estação (T4), e qualquer deteção no T5. Cuidado: no T4 o teste tem
   só 3 episódios (um por ativo); o passo 7 reporta-os um a um e não só a média.
7. **Modelos** (T1–T5) contra os baselines; reprodutibilidade a partir da tag. Fecha com o DoD 1 e 4 no local.
   *Feito a 05-12 (código por rever):* `pipelines/src/ml/models.py` (+ `tests/test_ml_models.py`; `scikit-learn` no
   grupo `ml`), as mesmas rondas e réguas do passo 6, registado no MLflow (`kind=model`, `data_ref=ml-history-v2`).
   Regras contra batota: **purga** (uma etiqueta só entra no treino quando já se conhecia); **o que se sabia em cada
   instante** (um desgaste ou descalibração só se conhece quando acaba — reparação/recalibração; os dias de um episódio
   ainda a decorrer contam como normais no treino, como contariam na fábrica); limiar escolhido com scores **fora da
   amostra** (T1: validação cruzada por blocos de 5 dias dentro do treino, com 6 h de purga); semente 27.
   | | Baseline | Modelo | Passa? |
   |---|---|---|---|
   | T1 (HGB, sem calendário nem "horas desde a última avaria") | 41/41, 3,0 h, 1,14 falsos/sem | 41/41, **3,3 h**, 1,49 falsos/sem | **empate** no recall (100 % nos dois); a antecedência é maior mas paga com mais alarmes falsos. **Com o mesmo nº de alarmes falsos** (limiar escolhido no teste, só para comparar): bomba 3,4 h vs 3,0; motor 3,3 h vs 3,1 — ganho real mas pequeno, e o modelo gasta mais do que o orçamento |
   | T2 (HGB sobre a variação) | naive 1,53 / 1,80 °C | **0,74 / 0,84 °C** | sim, −52 % |
   | T4 (potência esperada hora a hora + mediana de 3 dias) | 3/3, 4,9 d, 5,0 falsos/mês | 2/3, **bomba 3,5 d (5,5), motor 4,6 d (8,5)**, **0 falsos** | sim na bomba e no motor; **chiller sem modelo**: só 15 dias normais em 119 (desgaste e descalibrações quase seguidos), nenhum antes do episódio de teste — o baseline "apanhou-o" a avisar sempre (19,9/mês) |
   | T5 (valor esperado + EWMA 24 h do resíduo) | 0/8 | **7/8**, 4,5 d, 2,1 falsos/sensor·mês | **passa no critério, falha o orçamento** (o critério é fraco: o teto `MAX_BIAS` nunca deixa sair do intervalo) |
   **Desvios ao §2 (decididos aqui):** o T4 não usa CUSUM — experimentado, ficava preso no fundo depois de cada
   desgaste (a reparação não se vê nos dados) e os dias seguintes contavam como avisos falsos; usa "hoje E a mediana
   de 3 dias abaixo do normal", com o Theil–Sen da última semana para dizer o ritmo. Mínimos de engenharia nos limiares:
   T4 ≥ 3 desvios-padrão, T5 ≥ 1 % do intervalo do sensor (com pouco treino o orçamento dava limiares ~0).
   **Honestidade sobre o backtest:** o desenho dos modelos (features do T1, entradas do T5, o score do T4) foi afinado
   a ver os resultados deste mesmo período de teste; os números acima são, por isso, otimistas. O teste limpo é a
   validação ao vivo (passo 10). **Limitação:** não há sensor de temperatura exterior — é a origem da maior parte dos
   avisos falsos do T5 (temperaturas que seguem o tempo); um tag de ambiente no simulador e no catálogo resolvia-o.
   **Revisão independente (agente, 05-12):** nenhuma fuga bloqueante (purga, "o que se sabia", validação cruzada,
   causalidade do T4/T5 confirmadas, com ficheiro e linha); HGB idêntico bit a bit com 1, 2 e 8 threads. Corrigido a
   seguir: a purga da validação cruzada do T1 era de 5 h (passou a 6); os baselines passam a usar as MESMAS regras do
   modelo (purga e "um episódio só se conhece quando acaba" — antes favoreciam o baseline); o `--reproduce` recusa se o
   código não é o do run e compara o `resultado.json` inteiro (limiares e eventos), e os runs registam as versões do
   sklearn/numpy; a temperatura exterior entra nos três ativos (`plant_ambient`). Por fazer: um teste de leakage ao
   modelo inteiro (hoje os testes cobrem as peças); o desgaste não aquece o rolamento no simulador (o T5 fica mais
   fácil do que numa fábrica). A crítica de fundo fica escrita: o histórico de validação elimina a afinação ao sorteio
   do período de teste, não a afinação ao gerador (o simulador mudou depois de ver resultados) — o teste limpo
   continua a ser o passo 10.

   **Melhorias pedidas pelo Stéphane (05-12) e o método para as medir sem batota:**
   - sensor novo `CHILLER-01.ambient_temp` (simulador, gateway, ingest, catálogo, docs), contexto `plant_ambient` em
     todos os ativos; features dos minutos para os precursores do T1 (`__last15`, `__max15`, `__slope30`, com teste
     de leakage a cortar a meio de uma hora);
   - gerador v3: 180 dias, `CLEAR_DAYS` = 7 dias normais entre episódios longos do mesmo ativo (chiller: 61 dias
     normais em 180, contra 15 em 119); tag `ml-history-v3` — o v2 já não se refaz (a tag nova muda o sorteio);
   - **histórico de validação** `ml-holdout` (repositório e bucket próprios, criados com `scripts/lakefs-repo.sh`),
     semente 28, tag `ml-holdout-v1`. Afina-se só no v3; no holdout corre-se UMA vez, com o código commitado, e
     publica-se o resultado seja qual for.
   - **Critérios finais, fixados ANTES de abrir o holdout** (complementam o §2, que tinha o T1 saturado):
     T1 — **antecedência média com o mesmo orçamento de alarmes falsos** (o limiar de cada um escolhido no teste para
     dar 1 falso/ativo/semana; `mesmos_alarmes_falsos`): passa se a do modelo for maior com recall não menor; reporta-se
     também o resultado com o limiar escolhido no treino e os falsos que gasta. T2 — MAE menor do que o do melhor
     baseline nas mesmas linhas. T4 — atraso médio menor, com ≤ 1 aviso falso/ativo/mês no teste, episódio a
     episódio. T5 — deteta mais episódios do que o G2 **e** ≤ 1 aviso falso/sensor/mês no teste (o orçamento é
     critério, não nota). Com tão poucos episódios no T4/T5, cada um é reportado um a um.
   **Resultado oficial (05-12, commit `66bf0c3`, histórico de validação `ml-holdout-v1` corrido UMA vez; proveniência
   confirmada: regenerar a partir do commit dá a mesma verdade, sha 153ca32b no v3 e 62488cc2 no holdout):**
   | | Baseline (holdout) | Modelo (holdout) | Critério fixado antes | Passa? |
   |---|---|---|---|---|
   | T1 | B1 71/71, 3,2 h, 1,21 falsos/sem | 71/71, 3,9 h, 1,52 falsos/sem | antecedência com o mesmo orçamento | **sim**: bomba 3,8 h vs 3,2 (36/36 vs 35/36), motor 3,9 h vs 3,4 (35/35 vs 33/35) |
   | T2 | naive 1,51 / 1,86 °C | **0,61 / 0,78 °C** | MAE menor do que o melhor baseline | **sim** (−59 % / −58 %) |
   | T4 | 5/5, 3,2 d, 2,3 falsos/mês | 5/5, 4,0 d, **0 falsos** | atraso médio menor com ≤ 1 falso/mês | **não**: o modelo fica dentro do orçamento e o baseline não, mas o baseline é mais rápido em média (chiller 1,5 d à custa de 5,7 falsos/mês; motor 3,4 d modelo vs 4,9; bomba igual 3,1) |
   | T5 | G2 0/10 | 8/10, 4,2 d, 1,8 falsos/sensor·mês | mais episódios do que o G2 e ≤ 1 falso/mês | **não** (falha o orçamento) |
   No v3 (onde se afinou): T1 73/73 3,8 h vs 72/73 3,2 h; T2 −60/−55 %; T4 5/6 3,6 d 0,7 falsos/mês vs 6/6 6,9 d
   5,0/mês; T5 7/7 4,4 falsos/mês. **DoD 1 cumprido** (T1 e T2 batem o baseline na métrica declarada, num histórico
   que não foi usado para afinar). T4 e T5 ficam como estão, sem afinar a ver o holdout: o T4 precisaria de um
   critério com o mesmo orçamento (como o T1) — a decidir antes de um novo holdout; o T5 precisa de resíduos
   estruturados (um modelo por sensor suspeito, sem ele nas entradas: um sensor descalibrado faz os vizinhos parecerem
   errados — o isolamento simples por "quem passa mais o limiar" só baixou os falsos de 222 para 213 no v3).
   **DoD 4 no holdout (05-12):** `--reproduce` dos 4 runs do `ml-holdout-v1` com o código em `66bf0c3`: o
   `resultado.json` inteiro (métricas, limiares e eventos) é igual nas 4 tarefas. Os runs ficaram com o `code_commit`
   "por commitar" porque a função olhava para o repositório inteiro (o PLAN e o livro estavam por commitar); verificado
   à mão que `pipelines/`, `ot/` e `ingest/` estavam limpos, e corrido com `--force`. Corrigido a seguir.
   **DoD 4 (05-12):** `python -m ml.models --reproduce <run_id>` nos 4 runs (T1 31c26cf4, T2 4c985955, T4 f2868d92,
   T5 0a242bdf): lê a tag do run, confirma que ainda aponta para o mesmo commit, retreina e compara — 119 métricas,
   **0 diferentes**. (O `code_commit` dos runs ainda diz "alterações por commitar": repetir depois do commit.)
8. **Inferência diária** → `ml/predictions` → `serving` → no dashboard: "risco de avaria nas próximas 6 h" e uma
   página "saúde dos ativos e sensores" (o que está a piorar, quanto e desde quando); linhagem no catálogo.
   **Decisões do passo 8 (05-12, antes de implementar):**
   - **I1 cadência: de hora a hora, não diária.** O T1 responde "avaria nas próximas 6 h"; a partir do gold (02:40) o
     aviso chegava até um dia depois. Uma DAG `ml_hourly` ao minuto 40 (a silver da hora fechada fica no `main` às
     :25) calcula um **gold provisório** do dia em curso — o MESMO `gold.build.build_day`, em memória, sem commit nem
     G3 — e daí as mesmas features do treino. Assim não há duas versões das contas (o que daria *training/serving
     skew*). Entre as 00:00 e as 02:40, o dia anterior ainda não tem gold: calcula-se provisório também. Só usa o que
     chegou até à hora da corrida (a janela de receção do gold diário apanha mais 1 h de atrasos: diferença pequena,
     registada). Recusado: inferência diária (tarde para o T1); refazer as agregações à mão a partir da silver (skew).
   - **I2 só T1 e T2 vão para produção** (passaram no holdout). T4 e T5 ficam no backtest até passarem.
   - **I3 o modelo aprovado vive no lakeFS da produção**, não só no MLflow: `ml/models/<tarefa>/<versão>/model.joblib`
     + `card.json` (tag dos dados, commits, código, limiar, resultados do holdout, features), e a aprovação é um
     ponteiro `ml/models/<tarefa>/APPROVED` (um commit à parte, como o `LATEST_STABLE`). A inferência só precisa das
     credenciais do lakeFS que já tem (nenhum segredo novo no Airflow); o treino regista o mesmo ficheiro no MLflow.
     O `joblib` é um pickle: só se carrega do nosso próprio lake.
   - **I4 previsões: Postgres à hora, lakeFS ao dia.** Cada hora escreve em `serving.ml.predictions` (o que o
     Superset lê); uma vez por dia (na `gold_daily`, depois da release) as previsões do dia vão para o lakeFS
     (`ml/predictions/dt=D/data.parquet`, um commit). Um commit por hora duplicaria os commits do lake (ADR-020).
   - **I5 aviso honesto no dashboard:** o simulador ao vivo está no modo fixo e sem `drift` até ao passo 9; os modelos
     treinaram no modo variável. Até lá as previsões ao vivo não querem dizer nada (risco ~0 sempre): o passo 8 prova
     o caminho, o passo 9 liga o mundo do treino.
   *Feito a 05-12 no local (código por rever e por commitar):* `ml/registry.py` (publicar ≠ aprovar; recusa um modelo
   de outra versão do scikit-learn, que passa a dependência principal, versão exata, para ir na imagem), `ml/train.py`
   (T1 e T2 com todo o `ml-history-v3`, limiar do T1 por validação cruzada com purga; cartão com dados, código,
   versões e o resultado do holdout; registado no MLflow `kind=final`), `ml/live.py` (gold provisório = `build_day`
   em memória; previsões; `ml.predictions` no Postgres; `publish_day` para o lakeFS), DAG `ml_hourly` (:40,
   `catchup=False`), tarefa `ml_predictions` na `gold_daily`, linhagem no OpenMetadata (gold → `ml_hourly` →
   `serving.ml.predictions` → dashboard) e, na plataforma, o esquema `ml` com leitura para o `superset_reader` e três
   gráficos + uma nota honesta no dashboard executivo (gerador e YAML exportado). Testes: o gold provisório é igual
   ao gold oficial do mesmo dia (as 3 tabelas, linha a linha); previsões só nas horas a funcionar; publicar não
   aprova. **Verificado no cluster local:** modelos `v1` publicados e aprovados no `industrial-lake` local (cartão
   com código "por commitar" — refazer como `v2` depois do commit), 6 horas reais inferidas a ~4 s cada (o lake
   local não tem gold diário: tudo provisório), risco ~0 (como esperado, I5), T2 55,3 °C previsto vs 55,2 medido;
   dashboard importado no Superset local e os 3 gráficos novos devolvem dados pela API. **Falta:** a DAG no Airflow
   (precisa da imagem nova, que a CI só constrói a partir do `main`), o commit e o push dos dois repositórios.
9. **`drift`, `wear` e `sensor_bias` agendados** no simulador da Oracle (raros, a horas aleatórias) e **promoção**;
   memória medida. **Decidir antes:** com G3 `warn` o `LATEST_STABLE` não avança sozinho, e o G3-06 (mudança de
   distribuição) avisou em 117 dos 120 dias do histórico; com estes cenários na produção o ponteiro pode ficar parado.
   *Medido a 05-12 (21 dias simulados, SEM cenários nem avarias, só em memória):* modo fixo 3/21 dias com G3-06
   (sempre `bearing_temp` da bomba, aos domingos); **modo variável 18/21**, em quase todos os sinais que seguem a carga,
   com o PSI até 2,3× o limite. Não é acaso: com a carga a mudar de nível por dia (e menor ao fim de semana), a
   distribuição de um dia é mesmo diferente da dos 7 anteriores — o G3-06 responde certo a uma pergunta que deixa de ser
   útil. Decidido com o Stéphane a 05-12: o simulador ao vivo passa a `--variable` no passo 9 (o mesmo mundo do treino),
   **só depois** de o G3-06 mudar de pergunta (por exemplo: comparar com o mesmo tipo de dia, ou com uma referência de
   várias semanas, ou só avisar quando a mudança persiste vários dias); primeiro na VM, alguns dias, depois na Oracle.
   *G3-06 resolvido (05-12, antes de ligar o variável):* medidas as alternativas em 42 dias simulados sem avarias
   (fixo e variável), com erros injetados: o PSI com referência de 7 ou 28 dias, ou só com o mesmo tipo de dia,
   avisava em 13–34 dos dias no variável (a carga muda MESMO a distribuição); com o limite aprendido do próprio sinal,
   0 avisos mas não via nem um ×10 (o PSI mede a forma e satura). **Pergunta nova:** a mediana do dia está fora de
   [mín − L, máx + L] das medianas diárias dos últimos 28 dias, L = largura desse intervalo (mínimo 2 % da mediana ou
   1 % do intervalo válido). Resultado: 0 dias com aviso em 28 nos dois modos; apanha os erros grosseiros (×10 no
   caudal, +2 °C na água gelada; no fixo também ×1,1 e +5 °C no rolamento). Os subtis no variável (×1,5 no caudal) ficam
   para o T5 do ML — um gate não os separa da carga. O G3 passa a ler 28 dias de `fact_tag_hour` (era 7; o G3-05 continua
   com 7): +21 leituras por dia no Object Storage, dentro do grátis. Mínimo de 7 dias de histórico (antes 3).
   *Simulador (05-12):* `--random-faults` / `RANDOM_FAULTS` (drift, wear, sensor_bias por ativo e por dia, Poisson,
   os mesmos intervalos do histórico, wear/bias afastados 7 dias), `--variable` / `VARIABLE`, e o diário da verdade
   `GET /truth` (35 dias, hora real; o `/scenarios` esquece ao fim de 1 h): é daí que a validação ao vivo vai buscar o
   que foi injetado. Taxas propostas: drift 0,33/dia (≈ 1 a cada 3 dias por ativo, como o ADR §4), wear 0,016, bias 0,03.
   *Revisão independente (agente, 05-12) e o que mudou:* bloqueante corrigido — o G3-05 dividia por zero quando só
   havia gold com mais de 7 dias (depois de uma paragem longa: o gold_daily ficava a falhar); passa a `info`. O G3-06
   ficou robusto: (1) medianas só nas horas em que o ativo funcionou ≥ 50 min (`fact_asset_hour` dos 28 dias: +28
   leituras por dia) — um dia parado já não é aviso nem entra na referência (com mín–máx deixava o G3-06 cego 28 dias);
   (2) intervalo pelos percentis 10–90 das medianas, não mín–máx: um erro que fica é visto ~3 dias (com mín–máx só 1);
   (3) uma tag sem 7 dias de referência (a `ambient_temp` nova) fica num `info` "não verificada". Medido com o
   `run_day` verdadeiro em 45 dias simulados COM avarias (20 drift, wear, bias, trips, ruído): G3 `pass` nos 45 dias.
   Simulador: o processo é agora o do gerador (deriva seguinte 2–6 dias depois da rampa, não Poisson — Poisson dava
   40 % mais avarias e seguidas; wear 3–20 dias depois do arranque e depois 20–45; bias ~1 a cada 12 dias na fábrica);
   as taxas são multiplicadores do histórico (`RANDOM_FAULTS="drift=1,wear=1,sensor_bias=1"`); o `/truth` dá a hora do
   arranque e o coletor fecha nessa hora os episódios que um reinício cortou (`cut_by_restart`). **Avisos que ficam:**
   um deploy do `ot-edge` reinicia o simulador e corta os wear/bias a meio (a validação do T4/T5 ao vivo sofre);
   ao vivo não há `noise_burst`/`spike`/`sensor_stuck` ao acaso; a VM passa de 1 trip por dia para 0,15 (o do histórico).
   **T4 e T5 — melhorados no v3 e critérios para um 2.º holdout (05-12, fixados ANTES de o gerar):** o 1.º holdout já
   foi aberto, por isso os números novos do T4 e do T5 vêm de `ml-holdout-v2` (semente 29, o mesmo repositório
   `ml-holdout`, tag nova; corrido uma vez). Afinado no v3: T5 com **resíduos estruturados** (para cada sensor X, os
   modelos dos vizinhos SEM X; "X descalibrado" só se X passa o limiar e os modelos sem X ficam normais) — no v3 os
   falsos passaram de 213 para 113 (o caudal contagiado pela pressão: 127 → 27), 7/7 com 2,4 dias; T4 sem mudanças.
   Critérios: **T4** — atraso médio com o MESMO orçamento de avisos falsos (o limiar de cada um escolhido no teste para
   ≤ 1 aviso falso/ativo/mês; `mesmo_orcamento`), passa se o do modelo for menor com recall não menor (no v3: chiller
   1,5 vs 3,0 dias, bomba 2,0 vs 16,5, motor 6,8 vs 6,8). **T5** — como no §7 (mais episódios do que o G2 e ≤ 1 aviso
   falso/sensor/mês com o limiar escolhido no treino).
   **Implantado (05-12):** local (plataforma `79bc380`, `2b4b4a0`, `600da24`) e **Oracle** (`promote-oracle.sh 600da24`,
   20:41 UTC, com uma silver das :25 já feita, para a imagem nova chegar antes da 1.ª hora com `ambient_temp`):
   `ml_hourly` a correr de hora a hora; `ot-edge` com `VARIABLE=1`, `RANDOM_FAULTS="drift=1,wear=1,sensor_bias=1"` e
   trips 0,15; coletor com 30 variáveis; modelos T1/T2 publicados e aprovados no lake da Oracle como `v1` (cópia exata
   da `v2` local, sha256 no cartão; pod temporário com as credenciais do Secret, nada lido fora do cluster); Superset na
   Oracle com o dashboard e os gráficos do ML (`superset.100.108.9.15.sslip.io` a responder; o nome Tailscale espera
   pelo `svc:superset` na consola). Memória da Oracle depois: 57 % (era 53 %). Nota: o `ml-holdout-v2` (como o v1)
   guarda o gold só 8 dias, por isso nele o G3-06 tem no máximo 7 dias de referência e avisou em 29 dias; na produção
   o gold fica e a referência é de 28 dias (o ensaio de 45 dias com 29 dias de gold: 0 avisos).
   **Auditoria de leakage ao modelo inteiro (05-12, `python -m ml.audit`):** corte a 15-04 no `ml-history-v3`;
   estragado tudo o que vem depois (features por hora e por dia trocadas por lixo; a verdade mudada — os cenários
   futuros deixam de existir, os que decorriam nunca acabam — e as etiquetas recalculadas dela): **0 de 20 355
   decisões anteriores ao corte mudaram** (alarmes do T1, avisos do T4 e do T5). A 1.ª passagem acusou 214: eram do
   diagnóstico "com o mesmo orçamento", que escolhe o limiar com o teste inteiro de propósito (só para comparar) e que
   o espião da auditoria apanhava; desligado na auditoria.
   **Resultado no 2.º holdout (`ml-holdout-v2`, semente 29, código `500b9f9`, corrido uma vez, 05-12):**
   **T4 passa** no critério declarado (mesmo orçamento, ≤ 1 aviso falso/ativo/mês): chiller 4,5 vs 9,0 dias, motor
   2,0 vs 4,0, bomba 5,2 vs 6,2, 6/6 nos dois; com o limiar do treino o modelo dá 5/6 com 0,16 avisos falsos/mês contra
   o baseline 6/6 com 3,05/mês (fora do orçamento). **T5 não passa**: 9/9 contra 0/9 do G2, 3,5 dias de atraso, mas 2,4
   avisos falsos/sensor/mês (o orçamento é 1); o contágio entre sensores já não é a causa principal (resíduos
   estruturados), ficam os sinais que derivam com a estação. T1 e T2 confirmam-se (T1 com o mesmo orçamento: bomba
   3,9 vs 3,4 h, motor 3,8 vs 3,0 h; T2 0,63/0,89 °C vs naive 1,57/1,92). **Resumo da Fase 8 no backtest: T1, T2 e T4
   batem o baseline; o T5 deteta o que o G2 não vê, mas com avisos falsos a mais — fica fora da produção.**
10. **Validação ao vivo** (~1 mês, pode correr em paralelo com a Fase 9) e fecho do DoD da Fase 8.
   **Proposta (09-12, avaliação de 08-12, achado I10):** o histórico e o ao vivo vêm do mesmo gerador de avarias, por
   isso "bater o baseline" mede sobretudo se o modelo reaprende a física do simulador. Antes de fechar a fase, juntar à
   validação ao vivo uma semana de cenários que o treino **nunca viu** (deriva noutra forma e duração, ruído mais
   alto, um sensor parado ao mesmo tempo que uma deriva), com a métrica e o limiar **declarados aqui antes** de os
   correr: recall do T1 com o mesmo orçamento de avisos, e o erro do T2 contra o naive. Por decidir com o Stéphane
   (não muda nada na Oracle além do plano de cenários do simulador; €0).
