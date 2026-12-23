# K.I.T.T. Agent CLI 2.9.11

No modo autônomo, comandos comuns podem baixar, instalar e atualizar dependências dentro do workspace. Escrita fora dele continua protegida. Defina `KITT_AUTOPILOT_DELEGATE_NETWORK=false` antes de iniciar para manter execução offline.

Veja o [guia de instalação e uso](README.md) e o [histórico da versão](CHANGELOG.md#270--verified-small-model-autonomy).

# Agent CLI 0.88.4 — aprovações duráveis e paralelismo sem colisões

As aprovações são persistidas antes de aparecer na interface, não reabrem após uma decisão e retomam a ação concreta com as pré-condições originais. Cancelar o turno encerra a aprovação pendente. Lotes paralelos incluem a tarefa agendada e evitam colisões entre diretórios e arquivos. Mantém os contratos de allow-all e fencing de Goals da versão 0.88.3, com regressões direcionadas e sem novas dependências.

[Detalhes da versão](docs/RELEASE_0.88.4.md).

# Agent CLI 0.88.3 — honor allow-all and resume concrete approved actions

The user's autonomous process permission now also applies to inline Python/Node commands. `evaluate_argv` still classifies those payloads as opaque; supervised/balanced modes require approval, read-only mode and hard denials remain enforced, and network/control-plane capability gates are unchanged.

[Release details](docs/RELEASE_0.88.3.md).

# Agent CLI 0.88.2 — remembered approvals resume without a loop

Saving “always allow” for a session or workspace no longer invalidates the waiting action's authority snapshot. Only explicit, action-bound approval resumes accept appended allow rules, with the entire original rule prefix preserved. Revocations, deny additions, policy/autonomy/sandbox changes, principal changes, grant mismatches and nonce replays still fail closed. Other snapshot consumers remain strict.

[Release details](docs/RELEASE_0.88.2.md).

# Agent CLI 0.88.1 — bounded planning with local validation

A valid automatic Goal plan now needs one model generation, followed by local validation of the existing size, ID, dependency, path, criterion and registered-check constraints. One structural correction is allowed when that validation fails; a second invalid result stops planning. Transport failures are not automatically replayed.

[Release details](docs/RELEASE_0.88.1.md).

# Agent CLI 0.88.0 — JSON model responses

Planning, advisory architecture, contract review, independent validation, senior review, completion reports and host-tool recovery now request ordinary JSON. Structured results use the strict shared JSON decoder; textual host actions dispatch from the canonical JSON action object. Duplicate keys, non-finite values and competing objects fail closed.

[Release details](docs/RELEASE_0.88.0.md).

## Agent CLI 0.87.29 — motor semântico local multilíngue opcional

Comandos explícitos em PT-BR, inglês e espanhol são interpretados localmente, sem chamada generativa auxiliar. O classificador E5 Q8 via Ollama é opcional e se abstém em casos incertos; o pedido original sempre prevalece na execução. **Desligado por padrão** até calibração independente. Diagnostique com `/semantic doctor` e `/semantic status`. Os instaladores só baixam pesos mediante a opção explícita `--prepare-semantic-model` (Linux) ou `-PrepareSemanticModel` (Windows). [Detalhes](docs/RELEASE_0.87.29.md).

## Agent CLI 0.87.27 — progresso visual durante planejamento

O TUI mostra etapa real (PLANNING/REVIEWING/REVISING), tentativa 1/3, tempo decorrido daquela etapa e o aviso *aguardando LLM*. A dashboard substitui a porcentagem enganosa por **AGUARDO** durante a espera. Mensagens anteriores são fechadas sem poluir o histórico. [Detalhes](docs/RELEASE_0.87.27.md).

## Agent CLI 0.87.25 — roteamento LLM independente por agente

Cada especialista suporta seleção de modelo automática, preferencial (com fallbacks) ou fixa, usando os perfis já existentes do TaskRouter. Provedores comuns, Ollama e instâncias distintas do reverse-proxy são aceitos. Use `kitt agents model critic --mode preferred --primary review-proxy --fallbacks execute` ou `/agent model critic preferred review-proxy execute`. O modelo é fixado na admissão da tarefa, com privacidade e isolamento de sessão, e o failover é limitado aos modelos configurados. Veja [detalhes](docs/RELEASE_0.87.25.md).

## Agent CLI 0.87.23 — especialistas em plugins

Inclui Code, Criativo, Investigador, Crítico e Testador, seleção automática, políticas por papel e agentes personalizados declarativos com trust por hash. Use `kitt agents create` para o assistente interativo; no TUI, `/agent` abre o menu, `/agent run` delega, `/agent team` executa uma equipe e `/agent msg` troca mensagens persistidas entre agentes. Mensagens chegam na próxima iteração do worker, não interrompem imediatamente turnos ativos. Consulte [release](docs/RELEASE_0.87.23.md).

## Agent CLI 0.87.19 — memória vetorial local opcional

Defina `KITT_MEMORY_EMBED_MODEL` para ativar embeddings usando Ollama local; `KITT_MEMORY_EMBED_URL` aceita apenas loopback HTTP (padrão `http://127.0.0.1:11434`). A indexação após gravação ocorre em fila lazy limitada e a recuperação cai para FTS5 em falhas. Requer kitt-memoryd 0.10.0. Veja [release](docs/RELEASE_0.87.19.md).

# K.I.T.T. Agent CLI

## Agent CLI 0.84.3 — refresh do control plane residente do Reverse Proxy

Start/restart gerenciado do Reverse Proxy agora recicla uma vez por processo do Agent o control plane residente antes de criar serviços. Isso corrige upgrades em que um processo antigo continuava na porta 2999 e ignorava silenciosamente os campos novos de `log_file` e ownership mesmo com o binário atual do Reverse Proxy instalado.

Quando o Agent possui logging configurado, a instância retornada também precisa informar um arquivo de log do Proxy no mesmo diretório; caso contrário o start falha explicitamente em vez de gravar silenciosamente em outro local. Restart recria a instância com as configurações de logging atuais do Agent. Veja [as notas da versão](docs/RELEASE_0.84.3.md).

## Agent CLI 0.84.2 — contratos duráveis automáticos

Turns persistidos em `mode=auto` agora usam por padrão o contrato durável Plan → Execute → Validate → Retry. O planner decompõe o pedido, o GoalScheduler executa um item por vez, falhas de validação reiteram o mesmo item e a conclusão continua exigindo todos os itens e a validação final integrada.

Instâncias do Reverse Proxy iniciadas pelo Agent herdam nível/conteúdo de log, gravam arquivo próprio no mesmo diretório de logs e ficam vinculadas ao ciclo de vida do processo do Agent. Veja [as notas da versão](docs/RELEASE_0.84.2.md).

## Agent CLI 0.84.1 — verificação de steps com responsabilidades focadas

O comportamento de contratos duráveis da 0.84.0 permanece igual, mas a implementação foi reduzida estruturalmente: `GoalStepExecutor` executa o turno e delega a verificação pós-turno. Snapshot de mutações, runtime de review adversarial e verificação de conclusão ficam em módulos focados, sem concentrar tudo no executor. Veja [as notas da versão](docs/RELEASE_0.84.1.md).

## Agent CLI 0.84.0 — contratos duráveis Plan → Execute → Validate → Retry

Pedidos grandes agora podem ser decompostos em um contrato persistente e limitado de tarefas sobre o scheduler de Goals já existente. Cada item é executado, passa por verificações pertencentes ao host, recebe validação independente e é reiterado no mesmo item até passar ou esgotar o orçamento de tentativas. O scheduler mantém a autoridade sobre lease/fencing e um contrato só chega a `SUCCEEDED` quando todos os itens, inclusive a validação final integrada, estão `DONE`.

O plano não pode conceder capabilities nem injetar argv arbitrário. `no_history=True` agora também isola o contexto local da conversa e a sessão do provider/Reverse Proxy nos turnos de planejamento e validação. Não foi necessária alteração de wire contract no KITT Protocol, Reverse Proxy ou KITT Memory.

Use `kitt -p "..." --contract --allow write,run` para planejar e revisar antes de iniciar, acrescente `--contract-yes` para iniciar imediatamente, ou use `/contract`, `/contract-status` e `/contract-resume` nas interfaces interativas. Veja [as notas da versão](docs/RELEASE_0.84.0.md).

## Agent CLI 0.83.12 — concorrência por conversa e recovery comprovado

Turns ativos da mesma conversa agora são serializados no admission path, enquanto conversas diferentes continuam executando em paralelo. A release também adiciona evidência determinística para fairness FIFO de recursos, rollback seletivo, recuperação exata por snapshot/artifact e busca/paginação bounded de artifacts grandes.

Veja [as notas da versão](docs/RELEASE_0.83.12.md).

## Agent CLI 0.83.11 — limites de concorrência e GC sem race

O Agent limita agora tanto turnos ativos quanto producers síncronos ainda vivos após cancelamento: prompts novos continuam se recuperando de calls bloqueadas, mas threads órfãs não podem crescer sem limite. O GC de artefatos também refaz a checagem de referências sob reserva de escrita SQLite imediatamente antes de remover um blob compartilhado, fechando a janela TOCTOU encontrada no review de 0.83.10.

Veja [as notas da versão](docs/RELEASE_0.83.11.md).

## Agent CLI 0.83.10 — integridade de runtime e cancelamento

Esta versão corrige três falhas concretas sem introduzir nova arquitetura: o GC de artefatos não remove mais blobs content-addressed ainda referenciados; turnos síncronos cancelados deixam de consumir permanentemente toda a capacidade global de prompts; e mutações longas renovam os leases de coordenação já existentes enquanto a tool permanece em execução.

Também endurece ownership de artefatos: `turn_id` exige uma conversa válida e correspondente.

Veja [as notas da versão](docs/RELEASE_0.83.10.md).

## Agent CLI 0.83.9 — fluxo nativo autoritativo de execução

O Agent CLI agora mantém lifecycle do turno, validação de conclusão e execução de tools nos entrypoints nativos de `TurnProcessor`, `TurnToolLoopMixin` e `ToolRegistry`, sem substituir métodos em runtime. Policy, approvals, evidência durável, replay, verificação pós-edição e cancelamento existentes continuam sendo reutilizados. Negações por policy de papel também retornam um `ToolResult` válido em vez de falhar ao construir a resposta de negação.

Nenhum campo compartilhado do Protocol ou contrato cross-repo foi alterado. Reverse Proxy **4.9.3** e KITT Protocol **0.9.0** permanecem compatíveis.

Veja [as notas da versão](docs/RELEASE_0.83.9.md).

## Agent CLI 0.83.8 — transporte canônico do Reverse Proxy

O Agent CLI fixa a fronteira com o Reverse Proxy em `tools/tool_choice` estruturais, `kitt_context` tipado e `kitt_meta` pertencente ao Protocol. A regressão agora impede a reintrodução de `functions/function_call` legados e da autoridade textual `Tool Contract`. A ponte canônica `<kitt-tool>` continua apenas como representação interna do Agent depois da extração da chamada nativa; nenhum alias semântico adicional é aceito.

Esta versão é pareada com Reverse Proxy **4.9.3** e KITT Protocol **0.9.0**.

Veja [as notas da versão](docs/RELEASE_0.83.8.md).

## Agent CLI 0.83.7 — recuperação da tentativa de retry

Retries seguros persistidos agora recuperam o `attempt_id` durável mais recente após interrupção, usam numeração determinística e rejeitam conclusão atrasada de uma tentativa anterior. Operações com side effect em estado incerto continuam fail-closed.

Veja [as notas da versão](docs/RELEASE_0.83.7.md).

## Agent CLI 0.83.6 — identidade durável de tentativas de tool

Os receipts de execução de tools agora expõem um `operation_id` lógico estável e um `attempt_id` por tentativa. Side effects confirmados continuam sendo apenas reproduzidos pelo receipt; side effects sem conclusão permanecem bloqueados como incertos; e somente retries seguros de operações sem side effect recebem uma nova tentativa sem trocar a operação lógica.

Veja [as notas da versão](docs/RELEASE_0.83.6.md).

## Agent CLI 0.83.5 — alinhamento com Memory 0.9

O Agent CLI agora resolve o KITT Protocol **0.9.0** e alinha o cliente de memória compartilhada ao KITT Memory **0.9.0**. A hidratação progressiva deixa de solicitar provenance que o Agent não utiliza; a busca passa a expor controles limitados de exclusão/context hints; e o cliente suporta baseline determinístico com ETag sem alterar o loop agêntico nem criar uma segunda autoridade de memória.

Veja [as notas da versão](docs/RELEASE_0.83.5.md).

## Agent CLI 0.83.4 — checkpoint limitado do journal de modelo

O envio ao modelo não força mais checkpoint de todas as projeções derivadas do event ledger antes da requisição ao provider. `ModelRequestPrepared` continua durável no ledger append-only; os checkpoints voltam à cadência esparsa normal e, quando necessários, são gravados em uma única transação SQLite. Isso remove aquisições redundantes de write lock do caminho Agent → Reverse Proxy sem enfraquecer o replay. A versão também remove um import duplicado de `concurrent.futures`.

Veja [as notas da versão](docs/RELEASE_0.83.4.md).

## Agent CLI 0.83.0 — ciclo de requisição limitado

Correções de privacidade, cancelamento HTTP, orçamento do proxy, paginação exata e reconciliação de Memory: [notas da versão](docs/RELEASE_0.83.0.md).


## Agent CLI 0.81.1 — migração segura de estado e bounded loops consistentes

O Agent CLI 0.81.1 restaura upgrades transacionais do estado persistido até o schema 10. Workspaces em schemas 7, 8 ou 9 deixam de falhar na inicialização depois de uma atualização. Na migração de segurança para v10 somente regras antigas de aprovação global, que não podem ser associadas com segurança a um workspace, são invalidadas; histórico de conversas, event ledger e estado de child sessions são preservados. O `kitt doctor` agora mostra explicitamente a compatibilidade do schema, o reset usa a API de backup do SQLite para capturar corretamente bancos em WAL e incompatibilidades previsíveis passam a gerar erro conciso em vez de traceback bruto.

O `agent_loop_action_budget` passa a representar a cadência de checkpoint de cada bounded loop, não um limite total de tools do turno. O teto independente contra runaway continua existindo e passa a permitir até 24 chamadas de tool por turno por padrão. Os instaladores agora exigem Python **3.14+**, em acordo com o pacote, e executam um smoke test do schema instalado.

Esta versão é pareada com o KITT Reverse Proxy **4.7.5**, que transporta contadores explícitos de loop/ação entre round trips e impede que o checkpoint desapareça depois da ação de fronteira.

[English](README.md)

## Agent CLI 0.81.0 — memória progressiva, replay seguro e transporte apenas estrutural

O Agent CLI 0.81.0 conclui a rodada atual sem criar um segundo workflow engine nem um segundo motor de memória. O transporte para providers passa a ter um único caminho autoritativo: `ContextEnvelope` tipado, definições nativas de tools e `KittRequestMetadata`. Helpers antigos de parsing/injeção por texto foram removidos. Fluxos sync, async e retries recuperáveis do Reverse Proxy preservam a mesma correlação de conversa/turn/request.

O contexto de memória agora usa o KITT Memory 0.7 de forma progressiva (`memory.search` → `memory.get`), mantendo snippets bounded quando a hidratação completa ultrapassa o budget, em vez de depender de `recall(limit=8)`. O KITT Memory continua sendo a única autoridade durável de memória semântica.

Replay/idempotência de tools mutáveis, rollback seletivo de `WorkspaceSnapshot`, lifecycle de runtime por conversa, detecção de reread sem progresso e budget global por estágio receberam regressões específicas. Classifier, condenser, execução, validação e subagentes debitam a mesma carteira do turno; a separação por estágio é somente telemetria.

Compatibilidade desta rodada: KITT Protocol **0.6.0**, KITT Memory **0.7.0**, Reverse Proxy **4.7.4** e Assistant Runtime **0.2.27**.

## Agent CLI 0.80.5 — identidade estrutural de requisição estrita

O Agent mantém `KittRequestMetadata` estrito de ponta a ponta. O boundary de streaming agora exige `conversation_id`, `turn_id` e `route` estruturados; o boundary do tool loop também rejeita execução sem uma rota explícita. Caminhos de produção passam a identidade real do turno e os testes usam fixtures estruturais explícitos, sem strings vazias, IDs falsos ou inferência de rota pelo texto do prompt.

O `request_id` continua único por chamada e correlacionado estruturalmente. `kitt_context` tipado, tools estruturais, limpeza de streaming/reasoning, telemetria TTFT e continuidade da sessão no Reverse Proxy foram preservados. Não foi restaurado parsing textual de `Memory:`, `Repo Map:` ou `Tool Contract:`.

Compatibilidade desta rodada: KITT Protocol **0.5.2**, KITT Memory **0.6.1**, Reverse Proxy **4.7.4** e Assistant Runtime **0.2.26**.

**Control plane local-first para agentes autônomos de programação.**

## Agent CLI 0.80.2 — roles estruturais, processos gerenciados e aprendizado mensurável

O Agent agora aplica estruturalmente os roles `DISCOVER`, `ARCHITECT`, `IMPLEMENT`, `VERIFY` e `REVIEW`, com tools/capabilities, mutação, contexto, modelo e orçamento próprios. O boundary de execução revalida a policy do role; persona de prompt não é mecanismo de segurança.

Processos longos podem usar `process.start/read/stdin/signal/stop/resume`. Saída e término viram eventos duráveis `PROCESS_OUTPUT`/`PROCESS_EXIT`, o buffer é limitado/redigido e operações de controle reutilizam a identidade do processo mas revalidam o `ExecutionAuthoritySnapshot` capturado no início.

`kitt learn` analisa telemetria local com assinaturas anonimizadas, detecta desperdícios como rereads/retries/compaction/context duplication e permite janelas `control/candidate` com `experiment start/switch/report`. O sistema não registra argumentos sensíveis nessa visão e nunca promove candidato automaticamente apenas por parecer menor.

A descoberta de skills recebe limites de roots/profundidade/arquivos/bytes antes da seleção semântica. Hooks públicos de lifecycle enviam somente digests de evidência para o mesmo pipeline de jobs do `kitt-memoryd`, preservando o Memory como única autoridade de memória durável.

Compatibilidade desta rodada: KITT Protocol **0.5.1**, KITT Memory **0.6.1**, Reverse Proxy **4.7.1** e Assistant Runtime **0.2.26**.

## Agent CLI 0.79.0 — loops de execução LLM-first

A execução via Reverse Proxy/WebChat agora usa o agent-contract **v2** com uma rota neutra `agent-loop`. O pedido original do usuário é encaminhado sem reescrita e passa a ser a autoridade semântica: o Agent CLI não compila, traduz, resume nem classifica lexicalmente a linguagem natural antes de o WebChat decidir a próxima ação.

O KITT continua determinístico nas responsabilidades corretas: capabilities, policy/approvals, execução de repositório/processos, evidência do host, cancelamento, limites de tokens e gates de validação. O modelo mantém um loop curto com objetivo, critérios de conclusão e status. Após `agent_loop_action_budget` round trips do host (padrão **4**), o Reverse Proxy exige um checkpoint para que o modelo reavalie a evidência real antes de continuar.

A primeira mutação do `agent-loop` exige evidência do repositório e, após qualquer mutação, a conclusão continua bloqueada até uma validação host bem-sucedida quando houver `process.run`. Esta é uma mudança interna do ecossistema: Agent CLI 0.79.0 deve ser usado com Reverse Proxy 4.7.0 e não mantém compatibilidade com agent-contract v1.

## Agent CLI 0.78.11 — cópia no transcript e continuidade WebChat

O transcript principal voltou a permitir seleção e cópia nativas pelo terminal sem desativar o mouse dos menus e modais. O aviso de `Ctrl+O` agora aparece somente no último bloco de tool/thought que o atalho realmente consegue expandir ou recolher.

Em conjunto com o KITT Reverse Proxy 4.6.8, sessões WebChat novas também recebem o contexto anterior da conversa da API uma única vez, sem reenvio crescente do histórico nos turnos seguintes.

## Agent CLI 0.78.10 — dependências K.I.T.T. seguindo main

Dependências VCS internas do ecossistema agora seguem `main` dos repositórios irmãos em vez de embutir SHAs cross-repo. O instalador raiz compõe os sources atuais e registra os SHAs efetivamente instalados apenas como proveniência.

## Agent CLI 0.78.9 — recuperação após Ctrl+C

O cancelamento agora cria uma fronteira real para a fila local do TUI. Se uma thread de provider/tool ainda estiver encerrando após **Ctrl+C**, o bridge aposenta aquele executor de worker único e permite que o próximo prompt comece em um worker novo, em vez de ficar preso atrás do turno cancelado. A limpeza por geração também impede que um consumidor antigo apague o estado do turno substituto.

Agent CLI 0.78.8 também deixou de encerrar automaticamente a conversa quando o modelo/chat responde fora do contrato. Quando o Reverse Proxy sinaliza uma falha recuperável, a sessão é preservada e o TUI apresenta **Continuar** e **Tentar novamente**, também clicáveis por mouse.

A retomada usa a mesma conversa e orienta o modelo a não repetir tools ou mutações já concluídas. Erros reais de rede/protocolo que não forem marcados como recuperáveis continuam seguindo o fluxo normal de falha.

O K.I.T.T. Agent CLI reúne inteligência de repositório, roteamento de providers/modelos, goals, subagentes, memória, políticas, aprovações, plugins, MCP e execução segura por meio do `kitt_runtime`.

A implementação principal permanece em Python. Trabalho determinístico e pesado pode usar a aceleração opcional `kitt_native`, mantida pelo `kitt-toolbox`, sem alterar a API apresentada ao modelo.

## Comece aqui

- [QUICKSTART.md](QUICKSTART.md) — instalação e primeiro uso
- [CONTRIBUTING.md](CONTRIBUTING.md) — contribuição e gates
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — arquitetura do Agent
- [docs/DOMAIN_ARCHITECTURE.md](docs/DOMAIN_ARCHITECTURE.md) — bounded contexts do ecossistema
- [docs/RUNTIME_REFERENCE.md](docs/RUNTIME_REFERENCE.md) — referência do runtime
- [docs/ACCESSIBILITY.md](docs/ACCESSIBILITY.md) — teclado, cores e alto contraste
- [docs/PERFORMANCE.md](docs/PERFORMANCE.md) — benchmarks reproduzíveis
- [docs/FIGMA.md](docs/FIGMA.md) — integração Figma via MCP oficial

## Requisitos

- Python 3.14+
- Git
- Rust/Cargo é opcional para uso standalone do Agent; o backend Python continua disponível

Para a instalação completa do ecossistema, prefira `rfdetoni/kitt`.

## Instalação

Linux/macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/rfdetoni/kitt-agent-cli/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/rfdetoni/kitt-agent-cli/main/install.ps1 | iex
```

## Uso básico

```bash
kitt
kitt --root /caminho/do/projeto
kitt models
kitt sessions
kitt learn
kitt learn suggest
kitt doctor
kitt --help
```

Na TUI, `Ctrl+P` abre a descoberta de comandos, `F12` abre a configuração de provider/modelo e `F10` alterna o suporte a mouse.

## Arquitetura do ecossistema

O ecossistema usa bounded contexts por responsabilidade:

- **Agent CLI:** orquestração e política de execução;
- **Protocol:** contratos compartilhados;
- **Memory:** memória semântica persistente;
- **Toolbox:** aceleração nativa e data plane;
- **Assistant:** daemon e control center residente;
- **AI Workers:** evals/evolução e workers isolados;
- **Reverse Proxy:** gateway autorizado para providers/API/web.

As fronteiras são mais importantes que a adoção nominal de DDD. Conceitos de domínio ficam independentes de UI, provider e persistência; detalhes de infraestrutura permanecem nos adaptadores que os possuem.

## Acessibilidade

```bash
NO_COLOR=1 kitt
KITT_HIGH_CONTRAST=1 kitt
```

A navegação por teclado continua sendo a referência funcional. Ações de mouse devem ter equivalentes por teclado.

## Desenvolvimento

```bash
python -m pip install -e '.[dev]'
python -m pytest -q
python -m compileall -q kitt tests
python packaging/verify_cleanroom.py
```

## Licença

MIT. Consulte [LICENSE](LICENSE).

> O README em inglês é a fonte canônica para detalhes extensos e notas históricas. Este documento mantém o caminho de adoção e as decisões arquiteturais essenciais em português.

### Léxico semântico local PT-BR / EN / ES

O vocabulário linguístico opcional utiliza comandos revisados e pode importar UniMorph, Open Multilingual Wordnet e enriquecimento por `wordfreq`/Snowball/spaCy **em tempo de compilação**, sem adicionar dependências de runtime. Consulte [o guia do léxico](docs/SEMANTIC_LEXICON.md) para licenças, preparação offline e configuração. O modo semântico continua desligado por padrão e não substitui as aprovações de execução.

### Modelo de decisão do agente

O KITT usa regras determinísticas e o CodeGraph primeiro. Quando a solicitação é ambígua e existe um modelo local dedicado, o modo automático pode pedir uma classificação compacta de intenção e escopo. O modelo não executa ferramentas e não concede permissões. Sem modelo elegível ou em caso de falha, o agente continua deterministicamente.

- `/model decision local ollama qwen2.5:0.5b` — define o modelo do agente (deve estar disponível no provedor).
- `/model decision local status` — consulta a configuração do projeto.
- `/model decision off` — desativa o modelo de decisão, mantendo o executor e o CodeGraph.
- `/model decision auto` — reativa a seleção automática; reaproveita o perfil dedicado ou o perfil de contexto local distinto.
- `KITT_AGENT_DECISION_MODE=off` — desativa globalmente a classificação por modelo, inclusive se um perfil estiver configurado.

Cada decisão tem até 96 tokens de saída, sem ferramentas ou thinking, e timeout de perfil de até 12 segundos. O cache é limitado e separado por conversa. O modelo principal distinto continua responsável pela execução. Provedores loopback e KITT Inference são elegíveis; a política offline/local-only bloqueia processamento remoto. Não há download automático de pesos. O comando existente `/model decision <instance> [model] [off|shadow|assist]` permanece exclusivo do Reverse Proxy.

Configure um executor de escalonamento com `/model escalation ollama <modelo>` ou pelo seletor de modelos. O KITT pode escolhê-lo antes da execução ou uma única vez quando a recuperação baseada em evidências do host se esgotar. O orçamento e as permissões são preservados; a repetição exata de uma mutação concluída é bloqueada. Veja [arquitetura e benchmark](docs/DECISION_MODELS.md).

### Benchmark local de modelos pequenos (KITT Inference + Agent)

O script Linux `scripts/benchmark-models.sh` baixa quatro Qwen3 GGUF Q4_K_M
(0,6B, 1,7B, 4B e 8B, aproximadamente 8,4 GiB no total). Os downloads retomáveis
são fixados por revisão e verificados por SHA-256 antes do uso. O modelo 8B é
o degrau mais próximo de 7B nesta família; os tamanhos não são estimativas de VRAM.
São modelos candidatos compatíveis pela arquitetura, não uma certificação de desempenho.

Requer Python 3, curl, Git, o binário `kitt-inference`, Bubblewrap funcional
e Toolbox do Agent. Use um Python 3.14+ com dependências do Agent, ou instale
`uv` para criar um ambiente isolado a partir do lock do checkout.

```bash
bash scripts/benchmark-models.sh --list-models
bash scripts/benchmark-models.sh --quick
bash scripts/benchmark-models.sh --backend cuda --model 0.6B --model 1.7B
bash scripts/benchmark-models.sh --backend vulkan --ctx 4096
bash scripts/benchmark-models.sh --download-only
bash scripts/benchmark-models.sh --backend cpu --repeats 3 --data-dir ./bench-results
```

Se o binário não estiver no PATH, passe `--inference /caminho/kitt-inference`.
Opcionalmente, `--agent-source /checkout/kitt-agent-cli` e `--agent-python /venv/bin/python`.
Requer Inference 0.2.4 ou posterior, que informa backend efetivo e capacidades
em `/props`. Para comparar a interface genérica use explicitamente `--agent-provider openai-compatible`;
isso muda apenas o protocolo do Agent, não o requisito de versão do Inference.
O script nunca troca o backend ou protocolo automaticamente.
Por padrão, a suite usa o checkout do próprio script; isoladamente, clona o
Agent e registra o SHA. Os artefatos de download e cada execução ficam no
diretório escolhido. Não altera o estado pessoal do usuário e não precisa
abrir portas à rede externa. Somente o download dos modelos e eventual
provisionamento das dependências/checkout fazem uso da internet.

O relatório CSV/JSON registra startup até o modelo estar efetivamente pronto
(incluindo eventual compilação dos kernels), TTFT observado (primeiro
conteúdo/reasoning), primeiro texto, tokens e tempos nativos quando disponíveis.
Em CUDA, somente cubins são reutilizados em `inference-cubins/`, um cache
privado do benchmark, por chave do compilador e código do kernel; os demais
arquivos (HOME/XDG, configurações e KV) continuam isolados por execução.
O frio é a primeira geração depois de pronto, não cache de SO expurgado;
o quente repete o pedido. O backend efetivo informado pelo servidor precisa
corresponder ao solicitado, mas não certifica que toda a inferência rodou na GPU. A etapa Agent invoca o harness
de avaliação do runtime real (não a TUI), com cinco tarefas Python ou uma em
modo rápido, verificadas por testes predefinidos que não podem ser alterados.
Registra taxa de conclusão, requisições e tokens completos quando mensurados,
duração por chamada e intervalo entre chamadas, ações e verificação do host
sem comandos/patches ou stdout bruto. O prewarm opcional em background é
desabilitado explicitamente na qualificação, para não esconder uma geração
extra não contabilizada. Dados ausentes ficam vazios. Falha real, falta de sandbox ou desconexão gera
código de saída não zero e logs; não relaxe a segurança para obter resultado.
