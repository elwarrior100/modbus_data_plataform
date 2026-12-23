# ADR-029: A interface própria (Fase 10)

**Estado:** aceite (10-12): respostas na secção 8. **DoD cumprido a 20-12 (§11): Fase 10 fechada.**
**Liga a:** PLAN Fase 10; ADR-026 (Superset e dashboard executivo), ADR-023 (Grafana live e qualidade), ADR-027 (ML:
`ml.predictions`, `ml.validation`), ADR-014 (Tailscale), PLAN §9 (orçamento de memória da Oracle).

## 1. O que se pede
O Stéphane (05-12): "uma UI toda bonita e não o Grafana". Quem usa o produto (operador, gestor) vê **uma** aplicação
nossa, com o aspeto que escolhermos, em vez de três ferramentas de engenharia (Grafana, Superset, OpenMetadata). Mostra:
1. **Ao vivo:** estado de cada ativo (a funcionar / parado / avaria), os sinais principais a mexer, alarmes ativos.
2. **KPIs do gold:** disponibilidade, energia, consumo específico, COP, MTBF/MTTR, por dia e por turno.
3. **ML:** risco de avaria nas próximas 6 h (T1), temperatura prevista vs. medida (T2), e o quanto o modelo acertou.
4. **Confiança nos dados:** cobertura, último lote do G1, última release do gold e os gates (pass / warn / fail).

O Grafana, o Superset e o OpenMetadata **ficam** como ferramentas de engenharia e de análise ad hoc; a UI não os
substitui por dentro, substitui-os **para o utilizador final**.

## 2. Restrições
- **Custo zero** e **memória**: a Oracle está a ~60 % (6,4 GiB, `kubectl top node`, 08-12, com o Superset). A UI tem um
  orçamento de **≤ 256 MiB** (pedido 128 MiB) e não pode precisar de uma base nova nem de um serviço pago.
- **Só lê** do Postgres `serving` (schemas `gold`, `ml`, `quality`) e `live`, com um papel só de leitura novo
  (`ui_reader`), como o `grafana_live` e o `superset_reader`. **Nunca** lê do lake nem escreve.
- **Acesso** só pela tailnet (`svc:ui`, HTTPS como os outros, ADR-014); sem login próprio na 1.ª versão (quem está na
  tailnet já é de confiança). Se um dia sair da tailnet, o login passa a ser uma decisão nova.
- **Ao vivo < 5 s** como o Grafana (DoD da Fase 7).
- Imagem nossa, fixada por digest, construída na CI como as outras (`images.yml`), sem CVE críticas.

## 3. Opções de stack

| | Como é | Memória | Bonita? | Ao vivo | Custo de manter |
|---|---|---|---|---|---|
| **A** | **API pequena em Python (FastAPI) + página web estática** (Svelte ou React, construída na CI, servida pela própria API); gráficos com ECharts | ~80–120 MiB | total liberdade de design | SSE (o servidor empurra) a partir de `LISTEN/NOTIFY` ou de uma consulta a cada 2 s | dois mundos (Python + JS), mas pequenos |
| **B** | **Só Python, páginas geradas no servidor** (FastAPI + templates + htmx), gráficos ECharts | ~70–100 MiB | boa, menos fluida (cada atualização troca um pedaço de HTML) | htmx com SSE | um só mundo (Python), menos código |
| **C** | **Streamlit / Dash** (Python, componentes prontos) | ~250–400 MiB (por sessão) | "cara de Streamlit"; pouco controlo do aspeto | refresh periódico (recarrega a página toda) | o mais rápido a começar, o mais difícil de tornar bonito |
| **D** | **Next.js** (Node, tudo em JS) | ~150–250 MiB | total | SSE/WebSocket | um runtime novo (Node) a manter e a corrigir CVEs |
| **E** | **Grafana com tema e kiosk** (não fazer UI) | 0 | limitada | já existe | nenhum — mas não é o que foi pedido |

Leituras de dados (iguais em A–D): a API faz **consultas fixas** (nada de SQL vindo do browser) às vistas que já
existem — `gold.kpi_asset_day/shift`, `ml.predictions`, `ml.validation`, `quality.*`, `live.*` — e devolve JSON. As
fórmulas dos rácios repetem as do ADR-026 §1.1 (soma do numerador ÷ soma do denominador), testadas contra o Superset.

## 4. Recomendação
**A, com Svelte** (ou React, se o Stéphane preferir aprender o mais usado no mercado):
- dá a liberdade de design que é o motivo da fase, cabe folgado na memória, e a API em Python reutiliza o que já se
  sabe (`psycopg`, os testes com `pytest`);
- a página é ficheiros estáticos: não há servidor Node em produção (ao contrário de D);
- o "ao vivo" usa **SSE** (um pedido HTTP que fica aberto e recebe eventos): mais simples do que WebSocket, passa no
  Traefik e no Tailscale sem configuração; começa com uma consulta a cada 2 s à `live` (já indexada) e só passa a
  `LISTEN/NOTIFY` se a medição o pedir;
- **B** é a alternativa se a prioridade for menos código e um só idioma; perde-se fluidez, não dados.

## 5. Como fica (proposta)
- Repositório do projeto: `ui/api/` (FastAPI, consultas, testes) e `ui/web/` (Svelte + ECharts, 4 páginas: Ao vivo,
  KPIs, ML, Dados). Imagem `ui` multi-stage (constrói a web, copia para a imagem da API).
- Plataforma: `platform/k8s/ui` (Deployment 1 réplica, `requests 64Mi/limits 256Mi`, sem privilégios, só leitura do
  disco), Service, Ingress `ui.localhost` / `ui.taila669aa.ts.net`, ExternalSecret `ui-db` (cofre, papel `ui_reader`),
  app na lista partilhada do Argo CD; `svc:ui` no `tailscale-services.sh`.
- Bootstrap: `bootstrap-postgres-serving.sh` cria o `ui_reader` com `SELECT` só nos schemas acima.

## 6. Plano e Definition of Done
1. ADR aceite (stack e desenho escolhidos pelo Stéphane, com um esboço das 4 páginas antes de código).
2. API com as consultas e testes (os números da página KPIs batem com o Superset para o mesmo período, 0 diferenças).
3. Página "Ao vivo" com SSE; medir a latência com `tests/phase7/latency.py` apontado à UI (**< 5 s**, p95).
4. Páginas KPIs, ML e Dados.
5. Imagem na CI (digest, Trivy), manifests, local primeiro; depois a Oracle (promoção), memória medida antes/depois.

**DoD:** o Stéphane responde, só na UI, a (a) "que ativo está pior agora e porquê", (b) "consumo específico da bomba
por turno na última semana" (igual ao Superset), (c) "o modelo avisou antes da última avaria?"; latência ao vivo
p95 < 5 s medida; a UI usa ≤ 256 MiB na Oracle e `node_mem_ws_pct` continua < 90 %; funciona no telemóvel.

## 7. Perguntas ao Stéphane
1. Stack: **A (recomendada)**, B, C, D ou E?
2. Se A: **Svelte** (mais simples, menos código) ou **React** (mais usado no mercado)?
3. Para quem é a página inicial: **operador** (ao vivo primeiro) ou **gestor** (KPIs primeiro)?
4. Estilo: escuro (como o Grafana/Superset hoje) ou claro? Alguma referência visual de que gostes?

## 8. Respostas do Stéphane (10-12)
1. Stack **A**: API FastAPI + página web, com gráficos ECharts e atualização ao vivo por SSE.
2. Framework: **React**.
3. Página inicial com **as duas visões**: operador (ao vivo) e gestor (KPIs), lado a lado ou em separadores.
4. Estilo **claro e escuro, alternável**.
5. **Num repositório separado** deste (como um projeto novo na plataforma, ADR-010), a ler o modbus só pelo Postgres
   do BI (`ui_reader`) e pelo live, sem dependência do código.

**Memória (medida na Oracle a 10-12, 19 h):** a VM usa 7,3 GiB dos ~10,6 GiB alocáveis (67 %); os pedidos somam
5,2 GiB (48 %). A interface com limite de 256 MiB cabe (+2,4 %). O pico do OpenMetadata na sua janela diária e a
semana de memória do Superset (até 12-12) dizem a folga real; uma segunda aplicação do Stéphane cabe se for pequena
(≤ 512 MiB), senão vai para a Micro grátis à parte (o "tesouro").

## 9. Correções da avaliação de 10-12b (no disco do `industrial-ui`, por rever)
O esqueleto só tinha sido provado em modo de demonstração; contra o modbus real falhava. Corrigido: a release lê-se de
`gold.release_status` (não há `gold.latest_stable`); os sinais e os valores típicos são os do `register-map.md`
(`vibration_rms`, `winding_temp`, `bearing_temp`…); o estado vem do enum `state` do equipamento (mostra avarias,
manutenção e arranques), com "sem dados" se a recolha parar ou o gateway disser `Connected = 0`; os rácios de vários
turnos são rácio das somas (§3, "testadas contra o Superset"); uma só consulta ao vivo a cada 2 s para todos os browsers;
503 com a base em baixo. O contrato copiado fica fixado por `api/tests/test_contract.py`. **Por provar no cluster:** as
consultas com o `ui_reader`, a latência p95 e a memória (DoD §6).

## 10. Risco de avaria (pedido do Stéphane, 15-12)
Um cartão por ativo, nas vistas Visão geral e Operação, com o que o ML da Fase 8 já escreve de hora a hora em
`ml.predictions` (o `ui_reader` já lê o schema `ml`; nada muda no modbus nem na plataforma):
- **T1 (avaria em breve):** o nível **baixo / médio / alto** pela distância ao limiar do alarme (`score ÷ threshold`:
  ≥ 1 alto, ≥ 0,5 médio). **Nunca uma percentagem:** o score não está calibrado, "73 % de risco" seria enganador.
  Tendência (última hora contra a média das 6 anteriores), as 24 h hora a hora com a linha do alarme, alarmes em 24 h.
- **T2:** a temperatura prevista para a próxima hora (rolamento da bomba, enrolamento do motor).
- **Sem previsão há mais de 3 h:** "sem previsão" (o `ml_hourly` não prevê com o ativo parado ou em falha).
  **O chiller não tem modelo:** o cartão diz isso, em vez de inventar um risco.
- O T4 (degradação lenta) e o T5 (saúde dos sensores) só existem no backtest; entram no cartão quando escreverem ao vivo.
- A página diz "em validação ao vivo até janeiro" até a Fase 8 fechar (~05-01-2027).
Código: `api/app/risk.py` (a regra, com testes), rota `/api/risk`, `web/src/components/RiskCard.tsx`.

## 11. DoD medido na Oracle (20-12)
- **Latência ao vivo:** `tests/phase7/latency.py --via ui` (20 picos de 3 s na pressão da bomba, lidos pelo SSE da
  página): mediana 2,96 s, **p95 3,29 s** (< 5 s), máx. 5,11 s; gravado em `quality.latency_runs` (via `ui`).
- **Memória:** pod `ui` 57 MiB (limite 256 MiB); nó a 59 %.
- **Corrigido pelo caminho:** a consulta ao vivo das flags (o último valor de sempre por `LATERAL`) chegou a 35 s e
  estourou o `statement_timeout`; passou a ler os últimos 15 min (o collector grava-as de 5 em 5 min, ADR-032): 26 ms.
  O ciclo do SSE passou a descontar o tempo da consulta (eventos de 2 em 2 s, eram de 3,5 em 3,5 s).
- **As 3 perguntas, só na página (https://industrial.taila669aa.ts.net, 20-12 ~17:00 UTC; o Stéphane pediu ao Claude
  para as responder e verificar):**
  - (a) **PUMP-01**: avaria das 14:31 às 15:36, 4 h em alarme do modelo nas 24 h, sem previsão até uma hora inteira
    a trabalhar (o MOTOR-01 está "Low", com uma avaria de 2 min às 09:14).
  - (b) Consumo específico da bomba por turno, 13 a 19-12: A 0,120, B 0,119, C 0,120, semana 0,120 kWh/m³; o mesmo
    cálculo do Superset (Σ energy_kwh ÷ Σ volume_m3) no `gold.kpi_asset_shift`: 0,1200 / 0,1189 / 0,1200 / 0,1196.
    **0 diferenças.**
  - (c) **Sim:** "The model warned 3 h 31 min ahead: alarm from the 10:00 hour, fault at 14:31" (antecedência
    contada desde que a previsão existe, o fim da hora prevista).
  - Telemóvel (375 px): sem scroll horizontal (`scrollWidth` = 375), tudo legível.
- **A Fase 10 fecha a 20-12.** Por afinar (não bloqueia): o resumo do topo diz "nothing unusual" logo depois de uma
  avaria com aviso do modelo; podia mencioná-la.
