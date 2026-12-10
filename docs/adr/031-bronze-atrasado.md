# ADR-031: Bronze atrasado: a silver refaz sozinha as horas, o gold publicado não muda

**Estado:** aceite (Stéphane, 10-12), incluindo a opção G1 para o gold (§4). Nasce da avaliação de 10-12 (achado I2, prioridade 3).
**Liga a:** ADR-019 (D8: `bronze_commit` na atestação G2; D7/D9: releases imutáveis), ADR-020 (lotes de 15 min),
`docs/silver-contract.md` §5, CronJob `silver-freshness` (repositório platform).

## 1. O problema
O bronze é particionado pela hora de **receção** e a silver da hora H corre às H+1:25. Se o writer ou o lakeFS pararem
mais de ~10 min à volta da hora certa, chegam ao `main` ficheiros de bronze da hora H **depois** de a silver de H ter
sido escrita. Nada os levava para a silver: o `silver-freshness` contava-os ("bronze after silver") e alarmava, e a
correção era manual. Se a falta fosse pequena (≥ 98 % dos minutos), o G2 deixava passar e o gold herdava a falta. O
contrato da silver (§5) dizia o contrário ("os atrasos não exigem reprocessamento").

## 2. Como detetar uma hora atrasada

| | Critério | Prós | Contras |
|---|---|---|---|
| **A** | O do `silver-freshness`: `mtime` do bronze mais recente > `mtime` da silver | já existe | depende de relógios; uma silver reescrita por outro motivo esconde o atraso |
| **B** | Lista de ficheiros do bronze no `bronze_commit` da atestação G2 ≠ lista no `main` agora | exato, sem relógios; usa o que a silver já regista (ADR-019 D8); nada novo na atestação | uma listagem do bronze por hora com silver (48 por corrida, no SeaweedFS local: custo zero) |
| **C** | Gravar a lista de ficheiros do bronze na atestação G2 (a sugestão da avaliação) | 1 leitura por hora em vez de 1 leitura + 1 listagem | muda o formato da atestação (todas as horas antigas mudavam de bytes ao repetir); precisava de B na mesma para as atestações antigas |

**Escolha: B.** E só se repara sozinho quando o bronze **cresceu** (os ficheiros antigos iguais, há ficheiros novos):
é o que o writer faz. Um ficheiro que mudou ou desapareceu não é um atraso, e refazer a silver aí podia perder linhas;
fica num aviso (`not_growth`) para uma pessoa ver. Uma hora sem `bronze_commit` (anterior ao T1) não se compara.

## 3. Quando e quanto reparar

| | Onde | Contras |
|---|---|---|
| **D1** | Antes da hora nova, na mesma tarefa | uma reparação lenta ou recusada atrasa ou faz falhar a hora corrente |
| **D2** | Uma DAG à parte (p. ex. de 30 em 30 min) | corre em paralelo com a `silver_hourly` (2 CPUs na Oracle; dois `run_hour` ao mesmo tempo) |
| **D3** | Uma 2.ª tarefa na `silver_hourly`, **depois** da hora nova, `trigger_rule=all_done` | — |

**Escolha: D3.** `repair_late_hours` corre a seguir a `bronze_to_silver`, mesmo que esta falhe; o `max_active_runs=1`
garante que nunca corre ao mesmo tempo que outra hora. Regras (`silver/late.py`):
- janela: as 48 horas fechadas antes da hora que a 1.ª tarefa tratou (as mesmas 48 h do `silver-freshness`);
- **teto de 3 horas por corrida**, as mais antigas primeiro (são as que saem primeiro da janela); o resto fica em
  `pending` para a corrida seguinte (3 por hora esvazia 48 h de atrasos em 16 h);
- cada hora refaz-se com o `run_hour` de sempre (branch → transform → G2 → merge), logo com o mesmo gate e a mesma
  idempotência; o commit leva `late_repair=true`;
- uma hora sem silver (buraco) não se toca: é o catchup/clear do Airflow e o alarme `silver_gap_hours`;
- se o G2 recusar a reparação, as outras horas continuam e a tarefa falha no fim (sem retries). A silver antiga (que
  passou o G2) fica no `main`. A corrida seguinte **não tenta outra vez** se o branch `silver-D-H` (ou a autópsia dele)
  tem um `fail` com o mesmo bronze; volta a tentar se chegar mais bronze. Sem isto, cada hora criava mais um
  `autopsy-…`.

## 4. E o gold desse dia, se já foi publicado?
Uma hora de silver entra no gold de D−1, D ou D+1 (a janela de D vai de D−1 23h a D+1 01h). Se esse gold já foi feito
(a atestação G3 do dia está no `main` e leu esta partição), foi feito com a silver antiga, e normalmente já tem release.

| | O que acontece | Contras |
|---|---|---|
| **G1** | A silver corrige-se; o gold e a release não mudam; fica um aviso | o gold publicado fica com a falta (pequena: o G2 deixou passar) |
| **G2** | A `silver_hourly` manda o `gold_daily` refazer o dia (nova release do mesmo dia) | o gold de D é o estado inicial de D+1 (sinais que só se escrevem ao mudar, turnos que atravessam a meia-noite): refazer D obriga a refazer **todos os dias seguintes**, por ordem, e a publicar uma release nova para cada um. Duas releases para o mesmo dia confundem quem consome (`LATEST_STABLE`, Superset, ML) |
| **G3** | Esperar e refazer o gold só quando um humano decide | — (é G1 + a decisão manual) |

**Escolha: G1 (com G3 como caminho manual).** As releases são imutáveis por desenho (ADR-019 D7): uma release diz
"isto foi o que se publicou, com esta silver"; o manifest regista o checksum e o `bronze_commit` de cada partição, por
isso continua verdadeiro e rastreável. O atraso que o G2 deixa passar é pequeno (< 2 % dos minutos), e refazer em
cascata todos os dias seguintes é um custo e um risco maiores do que o erro. O aviso:
- no commit da reparação, `gold_days_from_old_silver=AAAA-MM-DD[,…]` (fica no histórico do lakeFS, pesquisável);
- no log e no XCom da tarefa (`gold_stale`: hora → dias cujo G3 atestou outro checksum), com a linha
  `GOLD DESATUALIZADO`.

Se se quiser o dia corrigido: `airflow tasks clear gold_daily` a partir desse dia (por ordem, os seguintes também) e a
release nova substitui a antiga como `LATEST_STABLE`; a antiga continua a existir.

## 5. Consequências
- O alarme `silver_gap_hours` do `silver-freshness` passa a querer dizer "um atraso que a reparação automática não
  resolveu" (acima do teto há mais de 16 h, recusado pelo G2, ou que não é só crescimento). O `mtime` da silver
  reparada é posterior ao do bronze, por isso a hora sai sozinha da contagem.
- **Por fazer (repositório platform, fora deste ADR):** uma métrica `gold_stale_days` no `silver-freshness` (contar,
  nas 48 h, os commits de silver com `gold_days_from_old_silver`) e um alarme OCI informativo. Até lá o aviso está no
  lakeFS e no Airflow, sem alarme.
- Custo por corrida: 2 listagens por dia da janela (3 dias), e por hora com silver 1 leitura e 1 listagem (≈ 100
  pedidos ao lakeFS local); mais até 3 `run_hour` quando há atrasos (raro).
