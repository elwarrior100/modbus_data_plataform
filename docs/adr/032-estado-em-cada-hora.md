# ADR-032: O estado de cada ativo em cada hora (snapshot das flags no collector)

**Estado:** aceite (Stéphane, 17-12: "avança com o estado das máquinas").
**Liga a:** ADR-019 (G2), `ingest/src/ingest/collector.py`, `pipelines/src/gold/build.py` (estado por segundo, transições
por `lag`), ADR-027 (o `ml_hourly` só prevê com o ativo a trabalhar).

## 1. O problema (visto a 15/16-12 no cluster local)
O `state`, o `alarm` e o `Connected` são publicados pelo gateway **só quando mudam**: o último valor pode ter dias. O gold
sabe o estado de uma hora pela última amostra antes dela (no próprio dia, ou o `value_end` de D−1). Depois de uma
paragem longa, a primeira hora tem a amostra do estado (o collector recebe o valor em vigor ao subscrever) mas está
incompleta: o G2 recusa-a, como deve. Com ela vai a única amostra do estado: as horas seguintes ficam **"sem dados" a
hora inteira** no gold (disponibilidade e KPIs errados) e o `ml_hourly` não prevê nada (salta o ativo "parado"), até
o estado mudar por acaso. Na Oracle (sempre ligada) acontece só depois de uma paragem longa, mas aí deixa dados errados.

## 2. Opções
- **A. Snapshot no collector (escolhida).** De 5 em 5 min, alinhado ao relógio (:00, :05, ...), e logo ao ligar, o
  collector lê o valor em vigor das flags e grava-o com o **instante da leitura** (SourceTimestamp = ServerTimestamp =
  agora). "Às 22:00:00 o estado era RUN" é uma observação verdadeira. Cada hora começa com o estado conhecido.
  Custo: 9 nós × 12 por hora ≈ 2600 linhas/dia (contra ~1 milhão). As avarias e os alarmes contam-se por transições
  (`lag` no gold), por isso repetir o mesmo valor não cria eventos; nenhuma regra do G1 recusa repetições.
- B. Afrouxar o G2 para a primeira hora depois de uma paragem: aceitaria silver incompleta, que o G2 existe para impedir.
- C. O gold ir buscar o estado ao bronze quando a silver não o tem: mistura camadas e quebra a regra de que o gold só lê
  a silver (e a reprodutibilidade das releases).
- D. Inferir o estado pelos outros sinais (potência > 0 ⇒ RUN): um palpite onde há um registo de verdade.

## 3. Consequências
- Configurável por `SNAPSHOT_S` (por omissão 300; 0 desliga). Sem mudanças no gold, na silver nem no G2.
- O SourceTimestamp da leitura **não** se usa: é o da última mudança, e a amostra cairia numa hora antiga do bronze
  (bronze atrasado, ADR-031).
- Os primeiros segundos de uma hora antes da 1.ª leitura continuam "sem dados" se a hora anterior não chegou à silver:
  no máximo até ao snapshot das :00.
