# ADR-025: o limite da deriva (G3-06) tem de depender do número de pontos

**Estado:** aceite (2026-11-30): o Stéphane escolheu a **B**. No disco, por rever. Corrige o limite do G3-06 do ADR-019 (secção 8).
**Liga a:** ADR-019 (G3, D9: o `LATEST_STABLE` só avança com G3 `pass`), `docs/gates-contract.md` secção 6.

**Atualização (09-12):** implementado; o código está no `main` e corre na Oracle (ver docs/diario.md, 30-11).

## 1. O problema
O `LATEST_STABLE` ficou parado na release de 25-11 durante quatro dias: os dias 26, 27, 28 e 29-11 saíram todos com G3
`warn`, só por causa do G3-06 (deriva), em 9 a 14 dos 17 sinais analógicos por dia.

O G3-06 calcula o PSI entre as **24 médias horárias do dia** e as médias horárias dos 7 dias anteriores (até 168
pontos), com 10 intervalos, e avisa com PSI > 0,25. O 0,25 é o limite clássico do PSI, mas esse limite pressupõe
amostras grandes (milhares de pontos). Com 24 pontos, o PSI é grande só por acaso: o valor esperado quando **nada
mudou** é cerca de (intervalos − 1) × (1/24 + 1/168) ≈ 0,43.

Os dias 23, 24 e 25 não avisaram só porque tinham menos de 3 dias de histórico (o G3-06 fica `info`). O aviso
começou exatamente no 1.º dia em que o PSI passou a ser calculado.

## 2. Medições (dados reais do gold na Oracle, 23 a 29-11; script de estudo fora do repositório)
**Ruído puro** (dados gerados sem mudança nenhuma, 5 000 repetições): com 168 pontos de referência e 24 do dia, o PSI
passa 0,25 em **68 %** dos casos (mediana 0,31; percentil 99 0,73). Com 72 de referência, 76 %.

**Dados reais**, os 68 pares sinal × dia de 26 a 29-11, e a mesma coisa com a média do dia deslocada de propósito
(em desvios-padrão das médias horárias da referência), para ver se cada regra apanha uma deriva verdadeira:

| Regra | Sem mudança (falsos avisos) | Deslocada 0,5 sd | 1 sd | 2 sd |
|---|---|---|---|---|
| **A** — atual: PSI das horas > 0,25 | **65 %** | 100 % | 100 % | 100 % |
| **B** — PSI das horas > limite que depende de n | **0 %** | 75 % | 88 % | 100 % |
| C — PSI dos minutos (1 440 pontos) > 0,25 | 7 % | 91 % | 94 % | 94 % |
| D — média do dia afastada mais de 1 sd | 43 % | 41 % | 72 % | 68 % |

O cenário `drift` do simulador é uma rampa até à avaria, muito maior do que 2 sd: todas as regras o apanham.

## 3. Opções
**B — limite calibrado pelo número de pontos (recomendado).** Mesmo PSI, mesmo código, outro limite:
`limite = χ²₉ (99 %) × (1/n_dia + 1/n_referência) = 21,67 × (1/24 + 1/168) ≈ 1,03`. Sem mudança, o PSI × (n·m/(n+m))
segue aproximadamente um qui-quadrado com 9 graus de liberdade; o limite é o valor que o acaso só passa 1 vez em 100.
Com 17 sinais por dia, espera-se um aviso falso a cada ~6 dias em vez de todos os dias. Prós: muda uma linha e um
teste, a atestação continua igual (o `threshold` guardado passa a ser o calculado). Contra: deixa passar derivas
pequenas (0,5 sd: 1 em 4 escapa).

**C — PSI nos minutos.** Mais pontos, por isso o 0,25 volta a fazer sentido. Contra: os minutos seguidos não são
independentes (um minuto parece-se com o seguinte), por isso o acaso continua a dar avisos (7 % dos sinais, ou seja
quase um aviso por dia com 17 sinais), e lê uma tabela 60 vezes maior.

**D — distância das médias.** Simples de explicar, mas mede mal (43 % de falsos avisos e deteção fraca).

**E — o G3-06 deixa de travar o `LATEST_STABLE`** (o ponteiro avança com `pass` ou com `warn` só de G3-06).
Resolve o ponteiro parado, mas não o aviso diário, que continua a ser ruído no dashboard de qualidade e no
OpenMetadata; e muda o D9 do ADR-019. Pode juntar-se ao B, mas com o B deixa de ser preciso.

## 4. Proposta
**B**, em `pipelines/src/gold/g3.py`: o limite do G3-06 calculado com os n de cada sinal, um teste com dados sem
mudança (não avisa) e outro com uma deriva de 2 sd (avisa). `GOLD_VERSION` não muda (o gold é o mesmo; só a atestação
muda). Depois da promoção, os dias seguintes saem com `pass` se nada mudou e o `LATEST_STABLE` volta a avançar. Os
dias 26 a 29-11 ficam como estão (o aviso já gravado é verdade histórica do que a regra dizia); se se quiser, um
reprocessamento por ordem refaz-os com o limite novo.

## 5. Feito (2026-11-30, no disco)
`g3.psi_limit(n, m)` em `pipelines/src/gold/g3.py`; a atestação guarda o limite calculado em `threshold`. Teste
`test_g3_06_noise_alone_rarely_passes_the_limit_but_a_real_drift_does` (ruído: < 2 % de avisos; deriva de 2 sd: > 95 %).
Repetido sobre os dados reais de 26 a 29-11: 0 avisos (antes 9 a 14 por dia).
