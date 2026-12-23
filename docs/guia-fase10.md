# Guia da Fase 10: a interface própria

Para perceberes a fase como se a tivesses feito tu. Foi um pedido teu (05-12): "uma UI toda bonita e não o Grafana".
Decisões: `docs/adr/029-interface-propria.md`. O código está noutro repositório, `~/industrial-ui`.

👉 **Imagem 32** (`docs/img-32-a-tua-interface.svg`): de onde a página lê, e porque nunca toca no lake.

---

## 1. A ideia, numa frase

Quem usa o produto (operador ou gestor) vê **uma** aplicação tua, com o aspeto que escolheste, em vez de três
ferramentas de engenharia. O Grafana, o Superset e o OpenMetadata **ficam**, mas para quem constrói, não para quem usa.

## 2. As restrições que tinhas (e que decidiram quase tudo)

- **Custo zero e memória:** a Oracle estava a ~60-67 %. A UI tinha um teto de **256 MiB** e não podia precisar de uma
  base nova.
- **Só ler, e só do Postgres:** `serving` (gold, ml, quality) e `live`, com um papel novo, `ui_reader`, só com
  `SELECT`. **Nunca** o lake, nunca escrever.
- **Ao vivo < 5 s**, como o Grafana.
- **Acesso só pela tailnet** (HTTPS do Tailscale, como os outros serviços); sem login na 1.ª versão, porque quem está
  na tailnet já é de confiança.
- Imagem nossa, fixada por digest, sem CVE críticas.

## 3. As perguntas que farias, e o que escolheste

| Pergunta | Opções | A tua escolha |
|---|---|---|
| Que stack? | A: FastAPI + página estática · B: só Python com htmx · C: Streamlit · D: Next.js · E: tema no Grafana | **A** |
| Que framework da página? | Svelte (mais simples) ou React (mais usado no mercado) | **React** |
| Página inicial para quem? | operador (ao vivo) ou gestor (KPIs) | **as duas**, em vistas |
| Estilo? | claro ou escuro | **os dois, alternável** |
| Onde vive o código? | dentro do modbus ou à parte | **repositório próprio**, um projeto novo na plataforma |

Porque A? A página é **ficheiros estáticos** servidos pela própria API: não há servidor Node em produção (ao contrário
de D), cabe folgado (medido: **57 MiB**), e a API em Python reutiliza o que já sabias (`psycopg`, `pytest`). O
Streamlit (C) seria o mais rápido a começar e o mais difícil de tornar bonito, com ~300 MB por sessão.

Porque um repositório à parte? Porque obriga a UI a depender do modbus **só por um contrato** (as vistas do Postgres),
nunca pelo código. Esse contrato está copiado em `api/app/sources.py` e fixado por `api/tests/test_contract.py`: se o
modbus mudar uma vista, o teste da UI parte.

## 4. Como funciona o "ao vivo" (SSE)

**SSE** (*Server-Sent Events*) é um pedido HTTP que fica aberto e por onde o servidor empurra eventos. É mais simples
do que WebSocket e passa no Traefik e no Tailscale sem configuração. A API faz **uma** consulta a cada 2 s ao `live` e
partilha o resultado com **todos** os browsers abertos (dez separadores não fazem dez consultas). Se a base cair, a
API responde 503 e a página mostra "Sem ligação" até voltar.

## 5. Os números certos (o mesmo cuidado do Superset)

- Os rácios de vários turnos são **rácio das somas** (ADR-026), testados contra o Superset.
- A release vem de `gold.release_status` (a do `LATEST_STABLE`).
- O estado de cada máquina vem do enum `state` do equipamento, e não de "potência acima de X" (isso nunca mostraria
  uma avaria nem uma manutenção).
- O **cartão de risco** (pedido teu, 15-12) mostra o T1 como **baixo / médio / alto**, pela distância ao limiar do
  alarme, **nunca como percentagem**: o score do modelo não está calibrado, e "73 % de risco" seria mentir. O chiller
  diz "sem modelo" em vez de inventar. Sem previsão há mais de 3 h, diz "sem previsão".

## 6. Como se provou (Oracle, 20-12)

| DoD | Resultado |
|---|---|
| latência ao vivo p95 < 5 s | `latency.py --via ui` (20 picos lidos pelo SSE da página): mediana 2,96 s, **p95 3,29 s** |
| memória ≤ 256 MiB | pod **57 MiB**; nó a 59 % |
| responder só na UI a (a) que ativo está pior e porquê, (b) kWh/m³ da bomba por turno na última semana = Superset, (c) o modelo avisou antes da última avaria?; e funcionar no telemóvel | **por fazer, és tu que respondes** |

Quando responderes às três perguntas e abrires a UI no telemóvel, a Fase 10 fecha.

## 7. O que correu mal (e o que ensina)

- **O modo real nunca tinha sido provado:** o esqueleto só funcionava com dados de demonstração. Contra o modbus real
  lia uma vista que não existia, sinais com nomes errados e valores típicos inventados. Uma avaliação independente
  apanhou-o. **Lição:** um ecrã bonito com dados falsos não prova nada; liga-o aos dados reais cedo.
- **Uma consulta passou de 1,5 s para 35 s** e estourou o `statement_timeout` do `ui_reader`, deixando a página sem
  dados. Procurava "o último estado de sempre" de cada máquina, e para um par que não existe (chiller + alarme) lia um
  dia inteiro de leituras. Com o snapshot de 5 em 5 min (ADR-032), passou a procurar só nos últimos 15 min: **26 ms**.
  **Lição:** "o último valor de sempre" é uma consulta que piora todos os dias; dá-lhe um limite no tempo.
- **O ritmo do SSE derrapava:** a consulta lenta somava-se aos 2 s de espera (eventos de 3,5 em 3,5 s, e um pico de 3 s
  podia passar despercebido). O ciclo passou a descontar o tempo da consulta.
- **A promoção levou mais do que a UI:** o `promote-oracle.sh` leva **tudo o que está no `main`** da plataforma; foram
  junto dois commits da aplicação de despesas. Lição: antes de promover, vê o `git log oracle..main`.

## 8. Explica-o tu

1. Porque é que a UI nunca lê o lake?
2. Porque é que um repositório à parte, e o que é que o teste de contrato protege?
3. O que é SSE, e porque é que dez browsers não fazem dez consultas?
4. Porque é que o risco não é uma percentagem?
5. Porque é que a consulta do estado passou de 35 s para 26 ms, sem mudar de índice?
