# Diário do projeto

Registo cronológico que vivia na secção 13 do `docs/PLAN.md` até 09-12 (avaliação de 08-12, achado M3: o PLAN misturava
plano e diário). Mantém o texto e a numeração dos itens tal como estavam, por isso as referências antigas ("PLAN, item
39") apontam para aqui. O plano (objetivos, fases, DoD) continua no `docs/PLAN.md`; as decisões, nos ADRs.

## Fase 0: o primeiro passo (texto original)

A Fase 0 **não** começa pelo k3s. Começa por matar a incerteza mais cara.

### Tarefa 1 — `git init` (10 min)
Repo, estrutura de pastas da §12, commit inicial com `CLAUDE.md` e `docs/PLAN.md`.
Ritual barato que dá casa a tudo o resto.

### Tarefa 2 — Spike lakeFS ↔ DuckDB (timebox: 2 h, fora do k3s)
**Porquê primeiro:** todo o desenho das Fases 4-8 assume que se lê Parquet a partir de um
branch lakeFS com o DuckDB, através do gateway S3. Se isso tiver fricção séria, o plano muda.
É a suposição com maior custo de estar errada e das mais baratas de testar — logo, é a
primeira. Fazer isto **em Docker no Mac**, não no k3s: o objetivo é responder à pergunta em
duas horas, não construir infraestrutura.

Passos e perguntas a responder:

1. lakeFS + SeaweedFS a correr localmente (quickstart oficial do lakeFS); repositório `spike`.
2. Criar branch `test` a partir de `main`.
3. Escrever ~100k linhas de Parquet particionado por dia para `test`, sob `bronze/dt=…/`.
4. **Isolamento:** o ficheiro aparece em `test` e **não** aparece em `main`? (Se falhar aqui,
   pára tudo — não percebeste o modelo do lakeFS.)
5. **Leitura:** o DuckDB lê via gateway S3, com o branch no caminho? Faz *glob* de partições
   (`**/*.parquet`)? Precisa de credenciais próprias do lakeFS ou reutiliza as do SeaweedFS?
6. **Performance:** ler as 100k linhas demora quanto, comparado com ler direto do SeaweedFS?
   Ordem de grandeza chega — só interessa se for 10× pior.
7. Commit no branch, merge para `main`, confirmar que agora aparece em `main`.
8. Criar uma tag e ler a partir dela (é assim que o ML e o BI vão consumir).
9. **Ler duas refs em simultâneo** (branch vs `main`) na mesma query. Isto é o que torna os
   gates de reconciliação do G3 possíveis — se não der, o G3 precisa de outro desenho.

**Entregável:** `docs/adr/000-spike-lakefs-duckdb.md` — o que funcionou, o que doeu, tempos
medidos, e a decisão: seguir com o desenho da §2, ou ajustá-lo. Curto: uma página chega.

**Critério de sucesso:** os 9 pontos respondidos com evidência. Não é "correu bem" — é
"o passo 9 funciona/não funciona, e aqui está o output".

### Tarefa 3 — ADR-001 (runtime k8s)
Defende k3s em VM Lima contra k3d em Docker, em duas frases. Só depois se instala fosse o
que for de k3s.

---

### O que eu faço enquanto fazes isto
*(Texto histórico da Fase 0, de quando a regra era o Stéphane escrever o código. Desde 2026-10-24 o Claude escreve o
código e explica-o; ver CLAUDE.md.)*
18. ✅ (2026-11-15) HTTPS `https://<serviço>.taila669aa.ts.net` por Tailscale Services na VM (sem operador: proxies
   privilegiados); proteção de ramos no GitHub (`main`, `oracle`); CPU/memória reservadas ao k3s (causa do incidente);
   OpenMetadata e OpenSearch emagrecidos (~800 MB livres); teste de arranque do zero nos dois ambientes (apanhou os
   projetos do Argo CD criados depois das aplicações: corrigido com sync-wave -1).
19. ⬜ Ideia: `scripts/new-project.sh <nome>` (namespace, rede, AppProject, segredos, pasta de manifests) e um token
   do GitHub para o CI do projeto atualizar sozinho a imagem/DAG bundle na plataforma.
20. ✅ (2026-11-15) 9.ª revisão: **86,25/100**. Corrigido logo: despejo por memória no kubelet (k3s `config.yaml`) e
   comentários falsos sobre prioridade; `promote-oracle.sh` só aceita commits do `main`; sinal de vida da GC só conta
   execuções do CronJob. Por fazer (9.ª): teste de arranque com as aplicações filhas no commit em teste; sweep com
   lista visível e marca recente (< 48 h); regra de saída para a API só no pod gc-freshness e IP privado fixo no
   Terraform; política do Tailscale no git; re-scan semanal de todas as imagens; disco só de leitura no backup/ops.
21. ✅ (2026-11-15) **Custo zero reposto**: a cópia do lake e o ensaio passavam os 50 mil pedidos grátis do Object
   Storage (88 mil em 2 dias, €0,012). Agora em pacotes (ADR-016): ~4 pedidos por noite; ensaio a partir dos pacotes
   (1890/1890 MD5); alarme se um dia passar de 1 500 pedidos. Também: disco só de leitura no backup/ops, teste de
   arranque da árvore toda no commit, poda/GC com lista à vista, scan semanal de todas as imagens (apanhou o modelo
   das tarefas do Airflow em 3.2.2), política do Tailscale no git, `new-project.sh`.
   - ✅ (2026-11-16) Cópia antiga objeto a objeto apagada (12 913 objetos) a pedido do Stéphane; bucket só com
     bundles/ e catalog/; regra de ciclo de vida temporária retirada.
22. ✅ (2026-11-15) 10.ª revisão: **88,4/100**. Corrigido logo: sinal de vida da GC ignora corridas manuais (com período
   de graça), lake-sync falha num erro de listagem e repõe o completo se o dia 1 falhar, `pipefail`, poda guiada pelos
   catálogos, envios a meio abortados em 2 dias, despejo por memória com 60 s, orçamento que avisa ao primeiro cêntimo.
23. ✅ (2026-11-16) Auditoria de custos (conta PAYG): retenção da spool (7 dias exportados / 30 rejeitados), cópia do
   lake com completo semanal e remoção automática aos 9 dias, alarme do total de Object Storage > 15 GB, ABORT de
   multipart nos dumps, alarmes de "sinal em falta" corrigidos ([1d]/[3h].absent()).
   - ✅ ADR-016 atualizado (completo semanal + remoção aos 9 dias).
   - ✅ Remoção da GC ligada (22-11). ⬜ Atualizar o livro com as lições da auditoria (no fim do projeto).
24. ✅ (2026-11-16) **Corta-custos automático (ADR-017)**: ops/cost-guard de hora a hora; a €1,00 no mês põe quotas
   a zero (48 famílias) e faz SOFTSTOP à VM, nunca apaga dados. Retoma com `scripts/cost-guard-resume.sh`. Testado:
   dry-run na VM, regras de quota aceites (compartimento de teste, apagado), corrida real a €0,0198. Substitui as
   "quotas preventivas" do item 23: as quotas só entram quando o limite é atingido.
   - ✅ Teste real a 2026-11-16 (07:21): quota criada, VM STOPPED em ~1,5 min, retoma com o script, 19 apps
     Healthy em ~10 min. O script já não etiqueta `cost-guard-ack` se o gasto estiver abaixo de €1.
25. ✅ (2026-11-16) **Memória aparada sem perder funções** (aprovado pelo Stéphane, só o que não baixa o score):
   - **Prometheus:** deixou de guardar 8 histogramas internos do k3s que ninguém usa; ficam o SLI do API server e
     `workqueue_queue_duration` (painel do dashboard do API server). Séries do kubelet ~51k → ~26k, do apiserver
     ~35k → ~19k. Memória 700 → 493 Mi (desce mais quando a "head" compactar).
   - **Grafana:** datasources carregados por um init container (modo LIST) e alertas do Grafana desligados.
     Memória 685 → 325 Mi.
   - **Airflow:** o processador de DAGs passou a usar 1 processo (273 → 255 Mi); as 3 DAGs carregam sem erros.
   - **Ficou de fora de propósito:** Argo CD (já afinado), baixar os requests (desprotegia o Postgres) e desligar o
     OpenMetadata.
   - ✅ 11.ª revisão de production readiness: **89,0/100** (+0,6). Subiu a segurança de custos; desceu pelo CI
     vermelho (o check GC ≥ dumps lia também a regra ABORT nova) e pelo runbook desatualizado.
26. ✅ (2026-11-16) Correções da 11.ª revisão (todas grátis):
   - **CI** de novo verde; o `promote-oracle.sh` recusa promover um commit sem CI verde (testado: recusou com o CI a
     correr e promoveu depois de ficar verde).
   - **Alertas do Prometheus chegam ao email:** o `node-health` publica `prometheus_alerts_firing` e há um alarme
     na Oracle acima de 0 (hoje: 0).
   - **Runbook:** o restauro do lake por pacotes, a limpeza automática aos 9 dias e as tabelas de alarmes e
     salvaguardas atualizadas.
   - **Corta-custos:** lê qualquer número, a métrica já não o pode parar, e um mês retomado tem teto (gasto na
     retoma + €1).
   - **Reconciliação** (`tests/phase3/reconcile.py`): "a mais" conta só a janela que o spool guarda. Local: OK,
     0/0/0, com 1 512 808 eventos na janela.
   - ✅ 12.ª revisão: **90,2/100** (+1,2). Os 5 pontos foram verificados.
27. ✅ (2026-11-16) Performance (agente de performance; tudo grátis, nada desligado):
   - **Verificação de saúde do Airflow** passou de cada 60 s para cada 300 s. Cada verificação gastava ~3,4 s de CPU,
     ~22% da CPU de todos os contentores.
   - **Postgres:** `wal_compression=lz4`, `checkpoint_timeout=15min` e `max_wal_size=2GB`. Escrevia ~16 GB de WAL em
     47 h, 95% em páginas completas.
   - **DAGs relidas de 300 em 300 s** e o bundle de 600 em 600 s (o código está fixado num commit).
   - **Correções da 12.ª revisão:** o corta-custos ignora um gasto calculado antes do mês atual (viragem do mês); o
     runbook diz para religar a VM em menos de 9 dias; o texto do alarme de pedidos diz ~6 por noite.
   - **Custo de novembro:** €0,0198 a 16-11 (budget calculado às 09:03). A limpeza manual da cópia antiga gastou
     ~20 mil pedidos e passou o limite grátis do mês; o alarme de pedidos apaga-se quando a janela de 1 dia passar.
     Lição: apagar muitos objetos faz-se com uma regra de ciclo de vida (grátis), não objeto a objeto.
   - ⬜ Correr `tests/phase3/run.sh` contra a Oracle (a ferramenta de segurança bloqueou o acesso aos segredos de
     produção; corre o Stéphane, ou dá permissão).
   - ✅ (21-11) Medido: scheduler do Airflow 0,079 → 0,038 núcleos, processador de DAGs 0,082 → 0,022 (~0,1 núcleo
     poupado). WAL do Postgres ~347 → ~286 MB/h (−18%, abaixo dos 2–2,5× estimados: as páginas completas vêm sobretudo
     do índice UUID aleatório e do insert + update da spool; o remédio de fundo é mudar o desenho da spool, não
     urgente com o disco a 1–2% de utilização).
28. ✅ (2026-11-16) RAM, agente de memória, pontos 1 a 6 (aprovados: não baixam o score nem limitam projetos futuros):
   - **k3s:** `GOMEMLIMIT=900MiB` (547 MB vivos; o GC só limpava a 1,12 GB). RSS 1,48 → 1,04 GB.
   - **lakeFS:** cache de sstables em memória 100 MB (era 400) e 5 ligações paradas (eram 25). 331 → 75 Mi, acabado
     de arrancar.
   - **Argo CD:** controller com `GOMEMLIMIT=512MiB`. 391 → 313 Mi.
   - **Grafana:** 13 datasources desligados. Processos de plugins 14 → 1.
   - **OpenMetadata:** pool de ligações com máximo 20 e 5 paradas. Antes, o máximo de 100 podia esgotar as 100
     ligações do Postgres. Ligações ~30 → 15.
   - **VM:** fwupd, ModemManager, udisks2 e multipathd mascarados.
   - **Resultado na VM:** usada 7,26 → 6,54 GB; disponível 4,66 → 5,38 GB.
   - ⬜ Ficaram por fazer: plugins do OpenSearch (risco médio; testar a pesquisa do OpenMetadata) e plugins do Oracle
     Cloud Agent na consola (Custom Logs, Run Command), a fazer pelo Stéphane.
29. ✅ (2026-11-17) **Incidente da noite e auditorias de "bombas-relógio" e de código/segurança** (tudo grátis):
   - **Incidente:**
     - a cópia do lake e o backup do Postgres passam a enviar num só pedido (multipart precisa de `OBJECT_OVERWRITE`,
       que a VM não tem de propósito);
     - o ensaio tem SeaweedFS com volumes maiores, 1 GiB de memória, índice em disco e prazo de 1 h;
     - o lakeFS ficou com `range_raggedness_entries=1000`: os índices crescem ~67 MB/dia (eram ~600);
     - as reservas de CPU baixaram de 97% para 79%.
   - **Bombas-relógio:** GC com prazo de 3 h; disco temporário da cópia 20 Gi; dumps guardados 7 dias (eram 14).
   - **Segurança:**
     - o Grafana já não lê segredos (ClusterRole próprio, só configmaps);
     - as tarefas do Airflow ficam sem token do Kubernetes;
     - a chave do lakeFS chega só às tarefas, e não ao scheduler, à API nem ao processador de DAGs;
     - a regra de admissão verifica também os contentores de depuração e as capacidades extra, e só abre hostPath ao
       node-exporter.
   - **Dados:**
     - alarme "silver hours missing or late" (horas sem silver ou bronze chegado depois);
     - a limpeza da spool guarda sempre o evento mais recente de cada sensor (evita duplicados ao fim de 7 dias).
   - **Runbook:** o procedimento "lakeFS ilegível" foi corrigido e há um novo, "perdi a VM inteira".
   - ⬜ **Ainda por fazer:**
     - ✅ (21-11) pacote completo partido em partes de ≤3 GiB de objetos (ADR-016, revisão de 21-11), testado na Oracle;
     - medir a GC de 22-11 (tempo e memória com mais commits);
     - regras do Tailscale na consola (Stéphane; texto dado na conversa de 17-11).
34. 🟡 (2026-11-22) **A primeira GC semanal agendada falhou** às 05:00: o lakeFS demorou a listar o que não estava
   commitado em **4 464 branches** (um `etl-*` por lote, guardados 7 dias), e o cliente da GC desistiu pelo tempo de
   espera por omissão ("postgres scan: context canceled"). Uma bomba-relógio que a auditoria não apanhou.
   - **Plataforma (feito e promovido):** a GC ganhou tempos de espera do cliente: ligação 60 s, leitura 30 min.
   - **Projeto (no disco, por rever):** o writer apaga o branch do lote logo a seguir ao merge (os recusados ficam).
     Testes contra um Postgres real, incluindo matar o writer em cada passo: 29 passam.
   - **O pacote completo semanal (03:00) e o ensaio (04:15) correram bem:** 33 389 objetos, 904 MB, 1 parte.
   - ✅ A GC manual (só marcar, 11 min) correu bem com os tempos novos: marcou **2 objetos** órfãos. Só 2 porque o lake da
     Oracle só existe desde ~14-11, e o apagado fica 15 dias: a GC liberta espaço a sério a partir de dezembro.
   - ✅ **Remoção revista** (Stéphane: "sim"): o Job apagou exatamente essa marcação em 37 s, e confirmou-se no SeaweedFS
     que os 2 objetos desapareceram. O `lakefs-gc-sweep.sh` encravou no passo de pré-visualização (o port-forward morreu
     pelo relay do Tailscale); como a lista já tinha sido revista, correu-se só o passo final, igual ao do script.
   - ✅ **A GC semanal passa a marcar E apagar** (`GC_SWEEP=true`), promovida para a Oracle.
   - ✅ **Código revisto em produção** (commit 82f3868 do projeto, aceite pelo Stéphane): writer de 5 em 5 min, silver
     às :15, o branch do lote apagado depois do merge, OpenMetadata. O silver das 13:15 na Oracle deu "pass" limpo (sem
     o aviso falso do G2-02) e enviou o catálogo e o G2 para o OpenMetadata da Oracle.
33. 🟡 (2026-11-21) **OpenMetadata: catálogo, linhagem e histórico do G2** (Fase 5; ADR-009, decisão 5). Código do
   projeto **no disco, sem commit, por rever**:
   - `pipelines/src/silver/openmetadata.py`: cria e mantém o serviço `lakefs` → `industrial_lake` → `bronze.events` e
     `silver.readings`, com as colunas dos contratos. Também a linhagem bronze → (`silver_hourly`) → silver e os 7
     casos de teste G2-01…G2-07. Envia um resultado por regra e por hora (passa → Success; aviso ou bloqueio → Failed,
     com o texto a dizer qual). É sempre "melhor esforço": se o OpenMetadata estiver em baixo, o silver não falha.
   - `run.py` chama-o depois do G2; `tests/test_openmetadata.py` tem 3 testes.
   - **Testado no OpenMetadata local:** o catálogo, a linhagem, os 7 testes e um resultado de exemplo (já apagado).
   - **Histórico real no OpenMetadata local** (21-11): 36 atestações do lakeFS local enviadas com
     `python -m silver.openmetadata` (31 horas aprovadas, 5 recusadas). **Achado:** o G2-02 deu aviso em TODAS as 36
     horas (leituras do mesmo sensor no mesmo instante com valores diferentes). **Causa encontrada (21-11):** o
     `source_ts` tem precisão de 1 segundo, e o simulador atualiza ~1 vez por segundo. Duas leituras verdadeiras,
     ~1 s uma da outra, ficam com o mesmo `source_ts`; o `server_ts` (ms) mostra que são diferentes. Exemplo:
     PUMP-01.flow_rate 219,4 e 224,2 em `09:02:24`, `server_ts` `.839` e `25.838`. 196 de 43 810 linhas (0,45%), em
     sinais rápidos (vibração, potência, caudal). Não são dados errados. **Decidido: solução intermédia (ADR-018).** O `source_ts`
     fica honesto, o G2-02 desempata pelo `server_ts`, a silver ordena-se pelo `server_ts` dentro do mesmo segundo
     (`silver_version` "2"), e os contratos dizem a precisão. Código por rever; em 11 horas reais, 2 542 → 0 falsos
     conflitos, e um conflito verdadeiro continua a ser apanhado (teste).
   - **Plataforma preparada:** `scripts/openmetadata-bot-token.sh`, os ExternalSecrets e as variáveis nas tarefas do
     Airflow, já a funcionar no local. Na Oracle falta o token no cofre: a ferramenta de segurança não me deixou criá-lo;
     corre `KUBECONFIG=~/.kube/oracle.yaml ./scripts/openmetadata-bot-token.sh oracle` e eu promovo a seguir.
   - ⬜ **Para chegar à Oracle, depois de reveres e fazeres commit:**
     1. guardar no cofre o token do bot de ingestão (`airflow-openmetadata-bot`, prefixo permitido no namespace
        airflow);
     2. criar um ExternalSecret no airflow, `OPENMETADATA_URL` e `OPENMETADATA_TOKEN` no `workers.env` e uma regra de
        entrada no namespace openmetadata para as tarefas do Airflow;
     3. imagem nova do pipelines e `tracking_ref`.
32. ✅ (2026-11-21) **Reparação real do lakeFS local** com o runbook "lakeFS main is unreadable": o `main` perdeu o
   índice do último commit (a VM local foi desligada sem `vm-stop.sh`). Foi feito hard reset para o último commit
   legível, e o único lote perdido voltou à fila e foi reescrito. O runbook ganhou três lições:
   - o Argo CD desfaz o "parar o writer";
   - a proteção pede `If-Match`;
   - o branch `etl-*` do lote perdido não se apaga (410): faz-se hard reset dele para o `main`, senão um lote encravado
     bloqueia todos os seguintes.
31. ✅ (2026-11-21) **Custo escondido nas leituras dos alarmes** (encontrado por um agente auditor de custos):
   - **O problema:** os 4 alarmes `[1d].absent()` (backup, cópia, ensaio, verificação da GC) liam ~110 milhões de
     pontos por dia. O grátis é 1 000 milhões por mês; acabaria a ~25-11, com novembro a ~€0,6–0,8 e ~€3/mês daí em
     diante. O corta-custos não ajudava: os alarmes correm na Oracle, não na VM.
   - **A correção:** `ops/job-freshness` envia de 30 em 30 min as horas desde o último sucesso de cada CronJob
     (`lastSuccessfulTime`); os alarmes passam a "mais de 26 h" numa janela de 1 h (a GC, "mais de 194 h"); e há um
     alarme `[3h].absent()` para o próprio verificador.
   - **Testado:** um alarme temporário (GC > 100 h, emails suprimidos) passou a FIRING em ~4 min e foi apagado; todos os
     alarmes reais estão OK.
   - ⬜ Confirmar a 22/23-11 nos dados de uso que as leituras caíram para poucos milhões por dia.
   - **Regra nova:** nunca janelas `[1d]` em alarmes da Oracle.
30. ▶️ (2026-11-17 → 2026-11-21) **Projeto modbus esteve em PAUSA na Oracle; retomado a 21-11** a pedido do
   Stéphane, com o MESMO código de antes. As mudanças por rever abaixo continuam por aplicar (passos 1 e 2 da retoma).
   Retoma feita: patch removido, `modbus_running = true`, deployments a 1 pelo Argo CD, DAGs ativas (o catchup percorre
   as horas da pausa, sem bronze; a hora 10 de 17-11 ficou parcial e o G2 recusa-a, como deve).
   - **Parado:** ot-edge, collector e writer estão a 0, por esta ordem, depois de a spool ficar vazia (0 por atribuir,
     0 pendentes). As DAGs `silver_hourly` e `lake_housekeeping` estão em pausa. O Argo CD da Oracle não sincroniza os
     projetos (patch em `envs/oracle/apps/kustomization.yaml`). Os alarmes do silver estão desligados
     (`modbus_running = false`).
   - **Continua a correr:** a plataforma, os backups, a cópia do lake, o ensaio, a GC, o corta-custos e os alarmes. O
     lake fica congelado (~1 GB) e a spool encolhe até 1 evento por sensor ao fim de 7 dias. Custo: €0.
   - **Por rever, no projeto (no disco, sem commit; testes a passar):**
     - `pipelines/src/silver/run.py`: lê o bronze do `target`, e não do branch, para repetir uma hora falhada
       funcionar mesmo que tenha chegado bronze depois;
     - `ingest/src/ingest/collector.py`: a fila em memória tem teto (~3 h); acima disso descarta as amostras novas,
       com aviso, em vez de morrer por falta de memória;
     - `pipelines/dags/silver_hourly.py`: o silver passa a correr à hora e 15, para ir junto com o writer a 5 min;
     - `tests/phase3/reconcile.py`: só compara a janela que a spool guarda (de 16-11).
   - **Para retomar, por esta ordem:**
     1. rever e fazer commit do código acima; CI das imagens; atualizar `MODBUS_PIPELINES_IMAGE`/`tracking_ref` e a
        imagem do ingest na plataforma;
     2. pôr `BATCH_AGE_S=300` em `projects/modbus/k8s/ingest/ingest.yaml`, só JUNTO com a DAG às :15;
     3. apagar a linha `remove .../automated` do kustomization da Oracle e pôr `modbus_running = true`, depois
        `terraform apply`;
     4. pôr o writer, o collector e o ot-edge a 1 (o Argo CD repõe-nos) e tirar as DAGs de pausa;
     5. em 1 h, o alarme das horas de silver deve ficar em 0.
35. 🟡 (2026-11-22) **Fase 6a: fontes mais completas** (ADR-019, D11). Código **no disco, sem commit, por rever**:
   - **Simulador:** `PUMP-01.power_kw` e `MOTOR-01.power_kw` (derivadas dos outros sinais), `PUMP-01.inlet_pressure`,
     `CHILLER-01.chw_flow`; ativo parado com valores de repouso (o processo a 0, as temperaturas a arrefecer); cenários
     `trip`, `planned_stop` e `maintenance`; avarias aleatórias (`--trip-rate-per-day`); plano semanal em hora de Lisboa
     (`plan.yaml`, `--plan builtin`). `run_hours` só conta a funcionar. **Mudança de comportamento:** o `drift` também
     para a máquina quando chega à falha (antes, em FAULT a bomba continuava a vibrar).
   - **Contratos e espelhos:** `register-map.md` (sinais, 7.1 ativo parado, cenários, plano), `devices.yaml`,
     `opcua-address-space.md`, `nodes.yaml` (G1), `catalog.yaml` (+ `moves_with_run`), `gates-contract.md`.
   - **G2-06:** um ativo parado a hora toda já não dá aviso de "sensor parado".
   - **Testes:** simulador 56, gateway 23, pipelines 48 (+14 com lakeFS), ingest 15 (+21 com Postgres), todos a passar.
     DoD das Fases 1 e 2 para os sinais novos: um cliente Modbus independente lê-os em TCP e RS-232, um cliente OPC UA
     vê-os GOOD, com unidades e `EURange`.
   - ⬜ **Depois de reveres e fazeres commit:** imagens no CI; na plataforma, `PLAN=builtin` e `TRIP_RATE_PER_DAY=1` no
     `ot-edge` (primeiro local, depois a Oracle); medir o volume real (+~20% previsto) e uma hora de silver com G2 limpo.
   - ⬜ **Depois:** o gold (ADR-019): T1 na silver, gold K3, G3 + hooks, releases + rollback, OpenMetadata.
   - 🟡 (2026-11-23) **No disco, por rever, sem commit** (ADR-019 secção 8): T1 na silver; gold K3 (`pipelines/src/gold/`,
     9 tabelas por dia); G3 com 6 regras e a atestação; hooks G3 e das tags escritos mas **não instalados**; `run_day`
     e o DAG `gold_daily`. Medido: ~2 s e ~420 MB de pico por dia (1,2 M amostras). ⬜ releases + `LATEST_STABLE` +
     rollback; ⬜ OpenMetadata (M1); ⬜ provar os hooks num repositório descartável; ⬜ retenção da silver (3 meses).
36. 🟡 (2026-11-22) **Crescimento do lake e metadados do lakeFS** (ADR-020). Medido: 80% do lake são metadados do lakeFS
   (1,02 GB de 1,31 GB na Oracle), que nunca se apagam e crescem com os commits; a silver cresce ~36 MB/dia e também não se
   apaga. Sem mudanças, os 20 GB grátis do Object Storage acabariam em meados de 2027.
   - **Fase 6a implantada no cluster local** (plataforma `1e5edd6` + `912b886`): 52 578 amostras/h (+18,6%), 0 lotes
     recusados pelo G1, memória igual.
   - **No disco, por rever:** writer com lotes de 15 min (`BATCH_AGE_S=900`, `BATCH_ROWS=20000`, plataforma) e a silver
     às :25 (projeto). 3× menos commits. Testes todos verdes, incluindo contra o PostgreSQL e o lakeFS reais do cluster
     local (ingest 36, pipelines 62).
   - ✅ **Retenção da silver: 3 meses** (Stéphane, 22-11). ⬜ Implementar no `lake_housekeeping` junto com o gold: um dia só
     sai se o gold dele estiver numa release.
   - ⬜ Medir os metadados por dia uma semana depois de implantar.
37. 🟡 (2026-11-23) **Revisão de production readiness: 87/100** (agente, só de leitura). Pronto para o âmbito, com prazo:
   silver, metadados do lakeFS e tempo da GC crescem sem teto.
   - ✅ **Plataforma `3fce2c8`, em produção:** o alarme da GC conta um ciclo feito à mão (evitou um falso alarme a 24-11);
     horas aceites no alarme da silver (`SILVER_ACCEPTED_GAPS`); repetições e prazo nos 11 pedidos ao IMDS; o token das
     tarefas do Airflow dura 30 min e os pods falhados são apagados; alarme de pedidos `[1h] > 200` (`terraform apply`, 1 recurso);
     runbook. Testado na Oracle: os 3 verificadores correram bem.
   - **No disco, por rever:** OpenMetadata atualiza o resultado quando uma hora se repete (409 → PATCH; provado no
     OpenMetadata local); o simulador esquece cenários acabados há mais de 1 h; ADR-020 com as contas corrigidas
     (dumps ~2,3 GB, bronze ~1,7 GB; data limite da retenção da silver: fevereiro de 2027); ADR-019 com a silver às :25.
   - ✅ **ADR-021 aceite** (23-11): um repositório lakeFS por ano, a 1 de janeiro (o único teto para os metadados e a GC);
     o antigo fica 30 dias só de leitura (sem GC, fora da cópia) e depois apaga-se; primeira rotação a **1-1-2027**.
     ⬜ Antes disso: `scripts/lakefs-rotate.sh` com ensaio, o nome do repositório numa só variável, ensaio no local,
     runbook, lembrete no início de dezembro.
38. 🟡 (2026-11-23) **Fase 6: gold, G3 e T1 no disco, por rever** (ADR-019 §8 e §8.1). T1 (a silver regista o commit de
   bronze), gold K3 (9 tabelas por dia, ~2,2 s e pico 382 MB num dia real), G3 (6 regras) e os hooks, a execução diária e a
   DAG `gold_daily` (02:40; 1.º dia 23-11). Escolhas do Stéphane aplicadas: parado = 0 kW, teto por sinal (300 s nos
   lentos), `memory_limit` 256 MB. **Achado:** dois hooks Lua em paralelo derrubam o lakeFS 1.86; G2 e G3 passam a ser
   hooks da mesma ação. Testes: 91 + 17 saltados; 108/108 contra o lakeFS real do local.
   - ✅ (no disco) **Releases:** tag `gold-v1.0.0_AAAAMMDDHHmm` + manifest + `LATEST_STABLE` com hook + rollback + trace
     (ADR-019 §8.2). No lakeFS real: rollback em 0,12 s; o hook recusa um ponteiro falso; gold lido pela tag por S3.
     Achado: `+` no nome de uma tag parte os hooks Lua (400) → `_`. Testes: 99 + 18; 117/117 com o lakeFS real.
   - ✅ **Implantado** (projeto `8741773`, plataforma `e1ea6c5`; local 14:05, Oracle 14:26): `gold_daily` às 02:40 nos dois
     clusters; hooks do gold no `industrial-lake` (local 13:00, Oracle 14:28; merges do writer e da silver a passar, lakeFS
     estável); silver local das 14:25 com G2 `pass` e o `bronze_commit` registado (T1).
   - ✅ DoD na Oracle (05-12): 15 releases (`gold-v1.0.0_202611240240` a `_202612050240`); `trace` da atual até aos 26
     commits de bronze (uma por hora da janela); **rollback em 0,33 s** para a release anterior aprovada e reposição em
     0,35 s (pod temporário no cluster, credenciais do Secret; o ponteiro ficou como estava).
   - ✅ (no disco) **OpenMetadata do gold (M1)** e **retenção da silver** (92 dias, só com release de D e D+1; em
     simulação). ADR-019 §8.3. Testes: pipelines 107 + 19 saltados; o M1 provado no OpenMetadata local.
   - ⬜ Ligar `SILVER_APPLY` em fevereiro de 2027, depois de rever o primeiro relatório com dias a sair.
39. 🟡 (2026-11-23) **Fase 7 começada: ADR-022 aceite (L1, S1, B1, P1) com as condições de uma revisão independente.**
    **Decisão do Stéphane (03-12):** a revisão de todo o código (era "antes da Fase 8", commit 915a3df) passa para o
    **fim do projeto**; não trava a Fase 8. Até lá vale a regra de sempre: nada de commits sem ele pedir, exceto
    commits de correção de um passo já aprovado.
    Caminho live (L1, fecha o que faltava da Fase 3) no disco, por rever. É o trigger na spool que copia cada amostra
    para a hypertable `live.readings` e nunca faz falhar o collector.
   - ✅ Testes: `ingest/tests/test_live.py`, 8 testes contra o TimescaleDB real.
   - ✅ Ensaio de falha no cluster local: 0 perdas e 0 duplicados.
   - ✅ Restauro sem o `live` ensaiado.
   - ✅ Caminho dos dados medido: mediana 1,97 s, máximo 2,00 s.
   - ✅ Plataforma no `main` (6ecbe99) e aplicada no cluster local: extensão, papel `grafana_live`, Grafana com
     refresh de 1 s, dashboard "Modbus · Live" e dumps sem o `live`.
   - ✅ **Latência pelo Grafana (local, 20 corridas):** dados mediana 1,98 s, p95 2,02 s; no ecrã, p95 3,02 s.
     O DoD 1 da Fase 7 (< 5 s) está cumprido no cluster local.
   - ⬜ Oracle: criar o segredo `monitoring-grafana-live-oracle`, fazer a imagem do collector com o `live.py` (precisa
     do commit do projeto) e a promoção, correr o bootstrap e repetir a medição.
   - 🟡 **S1, o gold no Postgres por release:** o código está no disco do projeto, com os testes (5 + pipelines 112).
     A plataforma (base `serving`, segredo, env das tarefas) está no disco do repo `platform`, à espera do commit e do push.
     O ensaio ponta a ponta precisa de uma release real no cluster local (a 1.ª é a 24-11 às 02:40) e da imagem nova.
   - ✅ (23-11, 21:56 UTC) **Promovido para a Oracle** (platform b271363, imagens 915a3df), com as imagens descarregadas antes.
     Verificado por um agente independente: "em ordem com ressalvas", nada que impeça a release das 02:40.
     - live: atraso de 0,16 s e 0 falhas; os jobs do Timescale correm; a spool ~14,7/s;
     - Grafana: o datasource e o dashboard foram provisionados; o papel `grafana_live` só lê `live`;
     - `gold_daily`: com as tarefas `silver_to_gold` e `serve`, e o segredo `serving-db` sincronizado;
     - o dump das 02:30 foi ensaiado com as flags novas; custo €0.
   - ⚠️ **Ressalva 1:** perderam-se ~520 amostras na origem (buracos de 4–13 s às 21:57 e às 22:01), por causa de dois
     reinícios do collector. O primeiro veio da promoção; o segundo foi manual, porque o collector arrancou antes de a
     extensão existir. A subscrição OPC UA não guarda nada enquanto está desligada. Lição: o collector deve voltar a
     tentar instalar o live sozinho (por exemplo, a cada 5 min), sem precisar de ser reiniciado. 🟡 (24-11) Corrigido no
     disco, por rever: um vigia (`live.keep_installed`, numa thread do collector) verifica a cada 5 min (`LIVE_CHECK_S`)
     o trigger e a hypertable, e reinstala o que faltar. Testes do ingest: 41 passam, 4 deles novos. ✅ Na Oracle às
     21:35 UTC (projeto f94cf4b, plataforma 007b2e3): um buraco de 12 s na troca do collector (o último por esta razão),
     0 falhas no live e 0,13 s de atraso; as 19 aplicações Synced/Healthy.
   - ✅ **Ressalva 2:** testar a ligação do datasource de ponta a ponta na Oracle (abrir o dashboard "Modbus · Live").
     Medir a latência na Oracle numa altura em que 20 spikes não contem: eles entram na silver e no gold do dia.
     *Feito (08-12):* dashboards vistos pelo Stéphane; `tests/phase7/run.sh` na Oracle (agente-01), 20 spikes de 3 s na
     pressão da bomba: dados mediana 1,98 s, p95 2,13 s, máx. 2,24 s; ecrã p95 3,13 s, máx. 3,24 s; DoD < 5 s cumprido.
     Gravado em `quality.latency_runs`. Os spikes entram na silver e no gold de 08-12 (um G3 `warn` nesse dia não é avaria).
   - ⬜ **Ressalva 3:** o commit da correção das tags `gold-v*` fora do formato (está no disco, com testes). Só afeta
     o cluster local, que tem a `gold-v0.1.0` do spike.
   - 🟡 (25-11) **MOTOR-01 "sem dados" no gold (dias 22 e 23-11), apesar de as leituras estarem GOOD.** Havia duas causas.
     A primeira: o 1.º dia do gold não tinha D−1, e o estado do motor (RUNNING desde 22-11 22:29) estava fora da janela.
     A segunda: no mesmo segundo, um BAD do gateway ganhava à leitura do PLC (o que contraria o ADR-018). A correção está
     no disco, por rever: o estado inicial procura-se na silver anterior, a ordem dentro do segundo é pelo `server_ts`,
     e há uma regra nova, o G3-07 (`warn`). Ver o ADR-024. Testes: 127 passam, mais 19 com o lakeFS real (30-11).
   - ✅ (30-11) **Na Oracle** (projeto `1ac700c`, plataforma `209346c`). Reprocessados 23-11 → `gold-v1.0.1_202611302213`
     e 24-11 → `gold-v1.0.1_202611302227`, ambos com G3 `pass`. O MOTOR-01 passou de 86 400 s "sem dados" para 86 400 s
     a trabalhar (dia 23), e no dia 24 de 39 000 s para 0. **Atenção (Airflow 3):** um *clear* normal repete a corrida
     com a versão da DAG **e da imagem** da 1.ª vez (a 1.ª tentativa refez o gold antigo, sem release nova). Para
     reprocessar com o código novo é preciso o "Run on latest version" (UI) ou `dag.clear(..., run_on_latest_version=True)`.
     O KPI do dia de produção 24-11 (turnos de 24-11 06h a 25-11 06h) fica na release do dia 25-11, por isso também se
     reprocessou o 25-11 → `gold-v1.0.1_202611302235` (G3 `pass`), e o `LATEST_STABLE` avançou para ela. No BI, o
     MOTOR-01 tem agora 0 s sem dados e cobertura 1 em todos os dias de produção, de 22 a 28-11.
   - ✅ (24-11) **1.ª release real na Oracle, com o S1:** `gold-v1.0.0_202611240240` do dia 23-11 (G3 `pass`,
     1 264 537 amostras), o `LATEST_STABLE` movido e o OpenMetadata atualizado. A tarefa `serve` copiou 42 598 linhas
     para a base `serving` (15 MB), e as vistas `gold.*` mostram essa release. O dump das 02:30 saiu completo com as
     flags novas. A retenção da silver das 03:30 (simulação) não tirou nenhum dia. O live tem 0 falhas e 0,87 s de atraso.
   - ✅ (25-11) 2.ª release real na Oracle: `gold-v1.0.0_202611250240` (dia 24-11, G3 `pass`), copiada pelo `serve`.
   - 🟡 (25-11) **Ressalva 2:** o datasource funciona de ponta a ponta na Oracle (as consultas do Grafana respondem `ok`).
     Mas os 3 painéis "agora" mostravam "No data": filtravam um campo `value` que a transformação `rowsToFields` já
     tinha renomeado com o nome de cada sinal. Corrigido (plataforma `0e2e1d1`, na Oracle a 29-11).
     Falta ver no ecrã.
   - 🟡 (25-11) **Dashboard de qualidade, ADR-023 aceite** (Q1, com as 8 condições de uma revisão independente). No
     disco, por rever:
     - G2/G3 em `quality.gate_runs` + `gate_findings` (`pipelines/src/silver/gate_results.py`), gravados depois do merge
       ou no fail; o `serve` (agora `all_done`) reconcilia todos os dias com o lakeFS;
     - G1 por um trigger em `batches` → `live.g1_batches` (o Grafana nunca lê a spool);
     - o papel `grafana_serving`, a datasource `serving-pg`, e todas as bases fechadas a PUBLIC (antes qualquer papel se
       ligava a qualquer base, incluindo a `ingest`);
     - o dashboard "Modbus · Qualidade" (20 painéis, gerado por `scripts/modbus-dashboard-quality.py`);
     - a latência gravada por `tests/phase7/run.sh` em `quality.latency_runs`.
     Testes: pipelines 121 + 8 novos (com o lakeFS real), ingest 42. No cluster local já correram o bootstrap, o
     backfill (48 do main + 141 branches) e todas as consultas dos painéis com os papéis do Grafana.
   - ✅ (29-11) **Na Oracle** (projeto `7bfd7b8`, plataforma `0e2e1d1`): bootstrap do `serving` feito (todas as bases
     sem CONNECT para PUBLIC); backfill de 265 partições do `main` + 3 branches por juntar (G2 de 14-11 a 29-11: 166
     pass, 93 warn, 3 fail; G3: 3 pass, 3 warn com o G3-06 PSI em 26–28-11); vista `gold.release_status` criada (um
     `serving.sync` à mão, o mesmo do `serve`). O 1.º lote em `live.g1_batches` entrou às 11:37 (`pass`, 8 790 linhas).
     Condição 1: o `EXPLAIN` do painel G1 só usa o índice da `g1_batches` (Bitmap Index Scan), nunca a `events`. Os
     papéis `grafana_serving` e `grafana_live` leem todas as tabelas dos painéis. ✅ Ver os dois dashboards no ecrã
     (o Stéphane, 08-12); ✅ `tests/phase7/run.sh` na Oracle: 1.ª linha de `quality.latency_runs` (08-12, p95 2,13 s).
   - 🔎 (29-11) O `LATEST_STABLE` continua na release de 25-11: as de 26, 27 e 28-11 saíram com G3 `warn` (G3-06, PSI
     0,26–0,60 no CHILLER-01 e no MOTOR-01), e o ponteiro só avança com `pass` (ADR-019 D9, como pretendido). Mas
     assim o BI fica dias atrás.
   - 🟡 (30-11) **G3-06: o aviso era ruído (ADR-025, escolhida a B).** Com 24 médias horárias, o PSI passa 0,25 por
     acaso em ~2/3 dos sinais (medido: 65 % nos dados reais, 68 % em ruído puro). O limite passa a depender do número
     de pontos (≈ 1,03 com 24 contra 168). Sobre 26–29-11: 0 avisos (antes 9 a 14 por dia); uma deriva de 2 sd continua
     a ser apanhada. No disco, por rever. ⬜ commit, promoção; o `LATEST_STABLE` volta a avançar a partir da 1.ª noite.
   - ⚠️ (25-11) Achado pelo dashboard: na Oracle, o MOTOR-01 tem `no_data_s` = 86 400 (cobertura 0) nos dias 22 e
     23-11, com 100 % de leituras GOOD e o sinal `state` com só 3 amostras em 2 dias. O G3 deu `pass` na mesma.
     Investigado: ver o item "MOTOR-01 sem dados" acima e o ADR-024 (29-11: a correção já está neste disco, por rever).
   - 🟡 (01-12) **Dashboard executivo, ADR-026 aceite com condições** (E1 Superset, P2a OpenMetadata por horário, C1
     Superset como código), com a revisão independente e um passo de poupança de memória pedido pelo Stéphane.
     Medido pelo revisor: domingo às 05:15 ≈ 88 % do alocável; com o Superset e tudo ligado seria ≈ 95 %, por isso a
     P2a vem primeiro. O Prometheus só guarda 2 dias: a medição da semana passa a usar uma métrica no OCI. Plano de
     11 passos no ADR-026 §7. ✅ passo 1 (ADR e PLAN revistos). 🟡 passo 2 (01-12, plataforma `96c9c52`): o `node-health`
     envia `node_mem_ws_pct` (71,2 % às 11:00) e `node_swap_used_mib` (164) à OCI; alarmes > 90 % e > 1 GiB em `OK`.
     ⬜ Fecha a 03-12 com 48 h de pontos. 🟡 passo 3 (01-12, plataforma `1fab155`, só no local): o Prometheus deixa
     de guardar a cópia que o kubelet traz das métricas do API server/etcd/kine (local: `/metrics` do kubelet de
     21 920 para 3 618 séries; total recolhido de 55 559 para 38 014; regras sem falhas, `job="apiserver"` intacto); o
     OpenSearch passa a heap de 384m (reindex completo de 1 753 registos sem erros, geração velha no máximo 185 MiB,
     sem GC completo, 0 reinícios). Mais o lakeFS (`b58e1fd`): a cache em disco de 1 GiB para 100 MiB tira-lhe duas
     tabelas de 10 M contadores (~96 MiB de heap, visto com pprof na Oracle); local 168 → 65 Mi, `silver_hourly` igual
     (13 s). ⬜ Na Oracle depois de fechar o passo 2, medindo antes e depois.
     ✅ passo 4 (01-12, plataforma `73c5560` + `3e4aa8b`, só no local): CronJob `openmetadata/openmetadata-window`
     a cada 5 min (janela 02:50–03:25 UTC, ou um `scripts/om.sh up [horas]` com validade), Argo CD a ignorar as
     réplicas. Testado: desce os dois; sincronização forçada deixa-os a 0 com as apps `Synced`/`Healthy`; o PVC fica;
     `om.sh up 1` sobe em 1 min 51 s; token do bot válido e pesquisa com as 11 tabelas depois de religar; uma
     validade vencida desce sozinha. Desvio ao revisor: em vez da imagem `kubectl` (sem shell), o Python da imagem
     `oci-cli` já fixada pelos jobs de `ops`, a falar com a API (permissões só ao `scale` dos dois, por nome).
     ✅ passo 5 (01-12, projeto `bbae573` + `79b045f`, plataforma `8d7d706` + `f32ced6`): DAG `catalog_sync` às 03:05 (`gold/catalog_sync.py`)
     reenvia do lakeFS o G2 das últimas 26 h, o catálogo e o G3 dos últimos 3 dias e a release do `LATEST_STABLE`;
     idempotente; falha se o OpenMetadata não responder em 10 min na janela. Local: com o OpenMetadata desligado falha
     aos 10 min 5 s; ligado, envia em 10 s (as 5 horas de G2 que o lake local tem; sem G3 nem ponteiro, a VM não está
     ligada às 02:40); o `silver_hourly` com o OpenMetadata desligado demora 8 s (antes 10–13 s). Achado no teste: com
     `catchup=False` o Airflow corre logo a última noite em falta (VM ligada à tarde, scheduler reiniciado), fora da
     janela, e falhava aos 10 min. Corrigido (`79b045f`): fora da janela só envia se o OpenMetadata responder logo;
     senão salta (skipped, provado: 6 s, execução `success`). 9 testes.
     ✅ passo 7 (01-12, plataforma `f269414`…`edda7e3`, só no local; §8 do ADR-026: S3, manifests e imagem nossos).
     Imagem `superset` na CI de imagens: base oficial `6.1.0-py312` + driver do Postgres; as 16 vulnerabilidades
     críticas da imagem oficial corrigidas, nenhuma aceite (Pillow 13.0.0 — a que o `master` do Superset fixa, exige
     Python ≥ 3.11 —, PyJWT, brotli, certifi, brotli/perl do Debian, cabeçalhos do kernel e `uv` removidos). Medido:
     pico do pod 221 Mi com o `db upgrade`/`init` (init 13 s, pronto 4 s depois), 220 Mi parado; request 256 Mi,
     limite 768 Mi. `superset_reader`: vê `gold`; `serving` e `quality` dão permission denied; sem acesso a outras
     bases; timeout 30 s. Teste de fumo pela API (ligação, dataset, gráfico, dashboard): dados em 0,04 s, páginas 200,
     objetos apagados. Achados: o Service `superset` injetava `SUPERSET_PORT=tcp://…` (`enableServiceLinks: false`).
     Para o passo 8: o lake local não tem gold (a VM não está ligada às 02:40) — é preciso correr o `gold_daily`
     à mão para ter dados a comparar.
     ✅ passo 8 (01–03-12, plataforma `b3b5012`, só no local): `scripts/modbus-superset-dashboard.py`
     (métricas do §1.1, datasets com o `dim_asset` por (release, asset_id), 7 gráficos, filtros Período/Ativo/Turno)
     constrói no Superset local e exporta para `platform/k8s/superset/assets/modbus/` (uuids estáveis, password
     mascarada, `type: assets`); `import-job.yaml` (PostSync, `ImportAssetsCommand`, password do cofre) e
     `kustomization.yaml`; a CI ignora `assets/` no kubeconform e falha com uma password por mascarar (provado).
     Dados: uma semana SIMULADA (2–8-11, 7 releases) no `serving` local, com o código do `serve` (apagar no fim).
     Verificado: importar 2× não duplica (1 dashboard, 7 gráficos, 2 datasets, 1 ligação); uma métrica mudada no
     YAML chega ao Superset e repor o YAML repõe-na; `scripts/modbus-superset-check.py`: 8 casos (semana por ativo e
     no total, um turno de cada ativo contra as colunas do próprio gold, o dia incompleto 01-11), 0 diferenças; os 7
     gráficos devolvem dados. Achados: o export escreve `type: Dashboard` (o importador exige `assets`); os gráficos
     feitos pela API não traziam `query_context` (acrescentado). Depois do commit: objetos apagados à mão, o hook
     PostSync do Argo CD reimportou-os sozinho (1/7/2/1), a comparação deu de novo 0 diferenças, CI verde. A semana
     simulada fica no `serving` local até o Stéphane ver o dashboard; depois apaga-se.
     ✅ passo 2 (03-12): 60 h de `node_mem_ws_pct` na OCI (70,3–77,6 %), swap 100–176 MiB, alarmes em `OK` (sem domingo:
     fica para o passo 11).
     🟡 passos 3 e 6 na Oracle (03-12 22:1x, promoção `4171430..b3b5012`, autorizada): 19 apps `Synced`/`Healthy`; a
     janela desligou o OpenMetadata e o OpenSearch às 22:20; nó de **8 109 Mi (74 %) para 5 427 Mi (49 %)** fora da
     janela (−2,6 GiB; o revisor previa ~2,1). Antes: Prometheus 67 767 séries (24 495 do `/metrics` do kubelet),
     OpenSearch heap 309/512 MiB, lakeFS 458 Mi. ⬜ Medir o depois do Prometheus e do lakeFS; 2 noites (04 e 05-12):
     OpenMetadata pronto na janela, `catalog_sync` com sucesso, G2 das 24 h no catálogo, token válido, 0 alarmes.
     ✅ (03-12) **Linhagem desde a origem** (DoD da Fase 5): o gateway OPC UA no catálogo (serviço de mensagens
     `opcua-gateway`, um tópico por ativo com os seus nós) → pipeline `modbus-ingest.collector-writer` → `bronze.events`
     → `silver_hourly` → `silver.readings` → `gold_daily` → as 9 tabelas. Provado no OpenMetadata local; projeto
     `f17d2f7`, plataforma `a748acb`, promovido à Oracle (chega ao catálogo na `catalog_sync` das 03:05).
     ✅ (03-12) **Governança completa** (Fase 5, além do DoD): equipas donas ("Dados industriais (modbus)" nos dados,
     "Operação da fábrica" no glossário e no dashboard), Tier1/2/3 e PII.NonSensitive, glossário "Fabrica" (12 termos
     com as fórmulas do ADR-026 §1.1, ligados às colunas do gold), e a camada de BI no catálogo (vistas `serving` e o
     dashboard do Superset com os 7 gráficos): a linhagem vai do OPC UA ao dashboard. Aplicada todas as noites pela
     `catalog_sync` (`gold/governance.py`). Projeto `72746b9`, plataforma `8ce3955`, Oracle: 14/14 tabelas com owner e
     Tier, glossário com 12 termos, dashboard com owner.
40. 🟡 (2026-12-03) **Fase 8 planeada: ADR-027** (por rever). Escolhas aceites pelo Stéphane: histórico gerado offline
    com o simulador (`ml-history`) + `drift` agendado na Oracle para validar ao vivo; T1 avaria nas próximas 6 h (recall
    com ≤ 1 falso/ativo/semana, baseline: limiar de vibração) e T2 temperatura da hora seguinte (MAE, 3 baselines);
    MLflow sem servidor permanente (base no Postgres, artefactos no SeaweedFS, interface a pedido); modelos leves
    (HistGradientBoosting, Isolation Forest). Acrescentado pelo Stéphane (03-12): **T4 degradação lenta dos
    equipamentos** (tendência do rendimento/COP/kWh/m³; cenário novo `wear`) e **T5 saúde dos sensores** (resíduo
    medido − esperado; cenário novo `sensor_bias`). Plano de 10 passos no ADR-027 §7.
    **Progresso (05-12):** passos 2–7 feitos (cenários `wear`/`sensor_bias`, ponto de funcionamento variável,
    gerador, features/etiquetas com auditoria de leakage, MLflow, baselines, modelos); sensor novo
    `CHILLER-01.ambient_temp`; histórico `ml-history-v3` (180 dias) para afinar e `ml-holdout-v1` (semente 28) só para
    o número final. Detalhe e números no ADR-027 §7. A seguir: passo 8 (inferência diária → dashboard).
    **Passo 8 (05-12, no local):** inferência de hora a hora (`ml_hourly`, gold provisório com o mesmo código),
    modelos aprovados no lakeFS (`ml/models/*/APPROVED`), `ml.predictions` no Postgres → dashboard executivo, linhagem
    no OpenMetadata. Falta a imagem nova (CI no `main`) para a DAG correr; depois o passo 9.
    **Passo 9 (05-12):** G3-06 com a pergunta nova (mediana do dia fora do normal das 4 semanas, nas horas a funcionar;
    0 avisos em 45 dias com avarias); simulador ao vivo no mundo do treino (`VARIABLE=1`, `RANDOM_FAULTS`, trips 0,15,
    diário `/truth`); `ml_hourly` a correr no local; modelos aprovados no lake da Oracle; Superset com destino à Oracle.
    Validação ao vivo (passo 10) a acumular-se em `ml.validation` a partir daqui.
41. 🟡 (2026-12-10) **Avaliação independente "10-12b"** (relatório nas notas da sessão) e correções no disco, por rever
    (sem commit): compare-and-set do `LATEST_STABLE` na release diária (um rollback a meio já não é desfeito; M4 de
    10-12), `python -m ml.registry seal` para selar os modelos publicados antes de 09-12 e `ML_REQUIRE_SHA256=1` para
    tornar o sha256 obrigatório depois, teste que liga o índice dos ADRs aos cabeçalhos (ADR-018, 024 e 027 corrigidos),
    README honesto sobre o G1 (o bronze não tem hook) e sobre a CI, PLAN §13 atualizado (o `b52f4df` ainda não está em
    produção). Na `industrial-ui`: o modo real lia uma vista que não existe (`gold.latest_stable`), sinais com nomes
    errados (`vibration`, `temperature`) e valores típicos inventados, o estado por um limiar de potência (nunca
    mostrava avarias) e a disponibilidade como média de rácios; tudo corrigido, com testes do contrato.
