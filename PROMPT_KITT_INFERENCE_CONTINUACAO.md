# Prompt de execução — concluir KITT Inference e otimizações do Agent CLI

Você é responsável por concluir diretamente no `kitt-agent-cli` a implementação abaixo. Trabalhe até completar todos os itens executáveis neste repositório. A ligação oficial com o servidor KITT Inference será feita posteriormente: implemente e valide agora com servidor HTTP controlado e fixtures de contrato, sem exigir GPU, multicast real ou checkout dos pesos. Não declare que uma simulação prova integração real. Não modifique outros repositórios, publique release ou faça merge.

## Estado conhecido e preparação obrigatória

- A referência inicial inspecionada foi `c39e4529fe9f29ffc7db8c1e6d77e53e5266351e` (versão 2.1.2); confirme o SHA e o estado atual do worktree antes de agir. Há alterações anteriores em vários arquivos, inclusive loop, testes e documentação: preserve-as, inspecione os diffs e não as atribua automaticamente a esta entrega.
- Foram iniciadas alterações em `kitt/domain/local_model.py`, `kitt/adapters/providers/endpoint_security.py`, `tests/test_gateway_hardening.py` e `tests/test_inference_endpoint_security.py`. Elas corrigem uma classificação de URL com userinfo, acrescentam validação e referência de credencial por origem para `kitt-inference` e bloqueio de escrita da confiança. **Não são um provider funcional.** Revise sua correção, integração, compatibilidade, segurança, dependência entre módulos e cobertura de concorrência entre processos; adapte ou substitua se necessário.
- A última validação relatada teve 37 testes e 5 subtestes aprovados para segurança de endpoint e providers; `compileall` e `git diff --check` passaram. Outra execução anterior teve 83 testes focados aprovados. Confirme tudo novamente. O gate de `benchmarks/token_regression.py --check` falhou no estado então existente, com 107.070 tokens de entrada estimados. Não confunda essa estimativa com uso real de GPU; reproduza e investigue antes de comparações.
- Não havia contrato do servidor no checkout do ecossistema durante a inspeção. O SDK `kitt-protocol` local estava em `2cb05bb03e54eb2dc5f81bf151edcbd207ff194e`; o instalado então estava defasado. Para reproduzir naquele ambiente, quando disponível: `KITT_HOME=/tmp/kitt-inference-baseline PYTHONPATH=/home/toni/otherProjects/kitt-ecosystem/kitt-protocol/sdk/python /tmp/kitt-cli-test-venv/bin/python -m pytest ...`. Não dependa desses caminhos para o produto ou para CI.
- Leia os `AGENTS.md` aplicáveis, `README.md`, `pyproject.toml`, `docs/DOMAIN_ARCHITECTURE.md`, `docs/PERFORMANCE.md`, `docs/SHELL_FACADE.md` e `CHANGELOG.md`. Siga as regras do repositório, principalmente autorização, isolamento de paths, segurança, orçamento e revisão obrigatória após edições.
- Se a revisão oficial do servidor estiver acessível, registre destino e SHA e leia `docs/protocol/v1.md`, schemas e `tests/contract/v1/`. Sua implementação é autoridade em caso de divergência. Se não estiver, use a especificação autocontida neste arquivo; documente possíveis divergências e deixe a validação oficial pendente. Não altere o servidor para fazer o cliente passar. Reutilize o SDK `kitt-protocol`; não copie um segundo SDK. Se faltar contrato no SDK, forneça especificação e vetores de conformidade para uma futura alteração no repositório próprio.
- Use uma única linha de desenvolvimento. Python 3.14+, biblioteca padrão primeiro, SQLite parametrizado. Não crie workspace Cargo nem exija proxy de comandos externo para testes. Meça e justifique qualquer dependência nova. Sem compatibilidade retroativa obrigatória para APIs internas, mas preserve dados duráveis; documente mudanças incompatíveis e forneça migração/exportação explícita quando necessário. Nunca apague históricos, workspaces ou credenciais.

## Ordem da entrega

1. Baseline, caracterização de confiança, failover, histórico e consumo.
2. Provider, URL direta, autenticação, catálogo, streaming, CLI e TUI.
3. Descoberta, seleção de servidores e diagnóstico.
4. Sessões incrementais e recuperação sem repetir efeitos.
5. Harness shell-first, qualidade funcional, orçamento de contexto e benchmarks.
6. Validação local integral, documentação, relatório comparativo e roteiro de integração oficial futura.

Trace o comportamento e os invariantes antes de editar. Reaproveite o que existe, corrija a causa na camada responsável e evite caminhos paralelos, configurações e abstrações especulativas. Não suba tarefas auxiliares sem autorização. Não pare após o plano ou P0.

## 0. Baseline e caracterização

- Inspecione por símbolo `kitt/core/turn_tool_loop.py`, `turn_processor.py`, `kitt/application/evict_payloads.py`, `project_budget.py`, `kitt/domain/local_model.py`, `shell_facade.py`, `kitt/adapters/providers/backends/openai_chat.py`, `registry.py`, `catalog.py`, `endpoint_security.py`, `failover.py`, `kitt/composition/learn.py`, `benchmarks/token_regression.py` e `benchmarks/rustingstrata_e2e.py`. Trace composição → provider → execução → histórico: proprietários, referências compartilhadas, snapshots, retries, reorçamentos e pontos em que o snapshot deixa de ser reversível. Acrescente testes de caracterização onde necessário.
- Registre separadamente características de modelo, localização física e confiança. LAN pode usar orçamento de modelo local, mas atravessa rede. Nunca conceda privilégio de loopback por nome de backend, IP privado ou marca. Preserve RustingStrata, que possui consumidores independentes; seus nomes não autorizam KITT Inference.
- Examine `ProviderCircuitPool`: a chave deve isolar servidor/origem e modelo; um nó em falha não pode bloquear todos. Escolha uma única camada para o orçamento de retries, sem failover genérico implícito entre perfis. Registre os consumidores, lifecycle e limpeza de clientes, timers, tarefas e pools.
- Perfis sintéticos de 10, 50 e 200 rodadas devem registrar custo de recálculo, cópias, serialização, consultas de índice e crescimento. Documente a referência antes de alterar o loop. Não inclua prompts, comandos sensíveis, conteúdo de arquivos, credenciais ou raciocínio privado na telemetria.

## 1. Provider integrado e segurança

- Registre ID canônico `kitt-inference`, nome `KITT Inference`, descritores e fábrica em `kitt/domain/providers.py` e registro/catálogo reais. Integre perfis, configuração, execução headless e TUI; não inicialize navegador mDNS ao abrir ajuda ou usar outro provider. Preserve todos os demais providers.
- Adapte o HTTP dentro do provider. Reaproveite o transporte HTTP/SSE e métricas existentes apenas onde corretos; o adaptador OpenAI genérico não deve impor probes llama.cpp, slots, template ou capacidades não anunciadas. Feche conexões e estado na remoção e no encerramento do runtime.
- Aceite URL de raiz ou `/v1` e normalize o sufixo uma vez. Rejeite userinfo, query, fragmento, esquemas desconhecidos, caminhos arbitrários e redirects. Em LAN, exija HTTPS com validação de cadeia e SAN DNS/IP; aceite CA privada explicitamente configurada. Sem modo insecure ou downgrade. HTTP somente em modo local explícito com cliente e bind loopback, sem anúncio e sem segredo remoto. Não conceda privilégio LAN por IP privado.
- Integre `normalize_endpoint_origin`, `ProviderEndpointTrustStore` e `resolve_endpoint_credential`: primeiro autorize origem e CA, depois vincule credencial privada àquela origem; exija nova confiança na troca de origem ou identidade. Não herde a confiança de RustingStrata. Descreva recadastro. Não coloque segredo em perfil, banco comum, arquivo versionado, argumentos, JSON, histórico TUI ou variável global aplicável a qualquer host. Suporte entrada oculta, referência privada e provisionamento não interativo. Ao remover, desvincule sem apagar segredo compartilhado por outro perfil.
- Consulte autenticadamente `/props`, `/v1/models` e `/v1/status` para identidade, modelo carregado e capacidades efetivas. Separe cache de catálogo/identidade de telemetria volátil, use TTL e coalescência de consultas concorrentes, e atualize observações a partir de inferência; não consulte três rotas a cada geração. Aplique limites por slot e capacidades anunciadas para cancelamento, grammar, JSON Schema, thinking e shell/final. Não invente valores desconhecidos. Sem protocolo compatível ou se segurança falhar, gere erro estruturado.
- Escolha sessão incremental por padrão quando anunciada e compatível. Use chat integral somente no mesmo destino autorizado, quando `full_chat` for anunciado e a operação for compatível. Nunca use SaaS, outro perfil ou origem recém-descoberta como fallback implícito. 401/403, TLS inválido e identidade divergente bloqueiam a origem sem troca silenciosa. 429/503 respeitam deadline e `Retry-After`; erros transitórios anteriores à geração recebem retry limitado com jitter e orçamento comum.

## 2. Configuração, comandos, descoberta e seleção

- Integre ao padrão real da aplicação estes comandos ou equivalentes documentados, sem alegar suporte antes de implementá-los:

```text
kitt inference discover --timeout 4
kitt inference add --name gpu-sala --url https://infer-gpu.lan:8443 --ca-file ./ca-lan.pem --credential-ref gpu-sala
kitt inference list --json
kitt inference test gpu-sala
kitt inference models gpu-sala
kitt inference use gpu-sala --model qwen4
kitt inference use --auto --model qwen4
kitt inference doctor
kitt inference remove gpu-sala
```

- Cadastro deve mostrar origem, identidade esperada, CA e política de envio. Teste básico não gera nem baixa modelo; uma opção explícita de teste de inferência usa somente mensagem sintética. Não exponha resposta integral de erro. JSON deve ser estável e os códigos de saída previsíveis. Diagnóstico mostra destino efetivo e razão.
- TUI deve permitir descobrir, informar URL, cadastrar, testar, escolher modelo, fixar, ativar automático, desabilitar e remover. Diferencie descoberto, pendente de confiança, pronto, ocupado, modelo descarregado, incompatível e offline; mostre identidade curta, origem, modelo, janela, RTT e disponibilidade somente quando verificáveis.
- Mantenha a configuração existente como fonte única: alias, origem canônica, `server_id` verificado, referência de segredo, CA, autorização automática, modelos e workspaces permitidos, prioridade e limites. IP e fila são transitórios. Teste edição concorrente e escrita atômica. URL explícita precede seleção automática sem contornar confiança; automático desligado usa somente o servidor fixado. Remoção invalida seleção e encerra conexões.
- Implemente DNS-SD mDNS `_kitt-inference._tcp.local.` com biblioteca mantida e interoperável, carregamento preguiçoso e descoberta funcional na distribuição padrão. Compare importação, threads e tamanho; justifique dependência. Não implemente DNS em Python, varredura de portas ou daemon obrigatório. URL direta deve funcionar sem multicast. Suporte IPv4/IPv6 e escopo link-local quando possível; imponha TTL, limite de candidatos, debounce, jitter e retry com teto. Erros mDNS aparecem no diagnóstico.
- Trate PTR/SRV/TXT, nome, IP e anúncios como não confiáveis; TXT mínimo esperado `v=1`, `id=<uuid>`, `tls=1`; porta vem de SRV. Nunca envie token ou contexto só por anúncio. Restrinja destinos descobertos à interface/rede autorizadas, sem atingir metadata ou serviços administrativos. Deduplicação definitiva exige identidade autenticada. Diferencie reinício (`boot_id`), troca de IP e colisão de identidade.
- Seleção determinística com relógio injetável: filtre autorização do workspace e origem, credencial, contrato, modelo **e fingerprint**, recursos, janela com reserva, expiração, drain e circuit breaker. Máquina fixada indisponível deve produzir diagnóstico, não troca implícita. Conversa ativa mantém dono saudável. Trabalho independente estima RTT + fila + prefill + decode, usando unidades coerentes; sessão nova assume cache zero, recuperação em outro host cobra snapshot e cold start. Sem amostras, use prioridade, capacidade confirmada, carga observável e desempate estável, sem divisão por zero. Restrinja peso de dados antigos e compare somente amostras equivalentes. Reserve capacidade localmente durante seleção.
- Teste obrigatório: 1.000 tokens novos e 100 de saída; A RTT 3 ms, fila 4 s, prefill 1.000 t/s, decode 20 t/s → 10,003 s; B RTT 8 ms, fila zero, prefill 500 t/s, decode 15 t/s → aproximadamente 8,675 s. Tarefa nova vai a B, conversa existente em A permanece. Não duplique prompts em hosts para escolher a resposta mais rápida nem copie KV, raciocínio, credenciais ou IDs de sessão entre hosts.
- Teste também alias igual com modelos distintos, troca de IP, queda em stream, retorno após TTL, rede desligada e workspace proibido de sair da máquina. Prove que host não autorizado não recebe parte do prompt.

## 3. Contrato de rede e sessão incremental v1

Implemente fixtures pequenas sem segredos, sem GPU ou multicast real. O servidor é autoridade do commit e tokens físicos; o cliente é autoridade sobre tarefa, permissões, efeitos e histórico lógico. `GET /health` é liveness mínima; `/props`, `/v1/models`, `/v1/status` e inferência exigem principal autorizado em modo remoto. Admin não pertence ao listener de inferência.

- `/props` inclui `provider: "kitt-inference"`, `api_version: 1`, UUIDs `server_id` e `boot_id`, `loaded_model`, `model_fingerprint`, `context_window`, `session_protocols`, `capabilities` e `session_limits` (`max_body_bytes`, `max_messages`, `max_output_tokens`, `ttl_seconds`, `max_replay_bytes`). Modelo e fingerprint podem ser null quando não carregado. Fingerprint deve identificar pesos, tokenizer, template e semântica; alias igual não prova equivalência.
- `/v1/models` fornece `data` com `id`, `loaded`, `context_window`, `model_fingerprint`, `capabilities`; consulta não muda modelo. `/v1/status` fornece identidade, estado (`ready`, `busy`, `loading`, `idle_unloaded`, `draining`, `unavailable`), `active`, `capacity`, `queued`, `estimated_wait_ms`, `prefill_tps`, `decode_tps`, `sample_age_ms`; desconhecido é null, não vantagem artificial.
- `POST /v1/sessions` envia `{"model":"qwen4","request_id":"create-01"}` e recebe 201 com `session_id`, `revision: 0`, fingerprint, janela por slot e TTL. Use IDs aleatórios de alta entropia; criação é idempotente por principal/request_id durante replay. Não provoque troca de modelo.
- `POST /v1/sessions/{id}/generate` recebe `base_revision`, `request_id`, `append` e `generation`. Primeira geração envia histórico autorizado e sistema; próximas enviam apenas mensagens novas após commit, sem duplicar resposta anterior. Vincule cursor a conversa, workspace, agente, principal, modelo e projeção. Valide limites antes de enviar e recuse recursos não suportados sem perda silenciosa de campos.

```json
{"base_revision":0,"request_id":"gen-01","append":[{"role":"system","content":"Responda de forma concisa."},{"role":"user","content":"Responda apenas OK."}],"generation":{"max_tokens":16,"temperature":0,"stream":false}}
```

- Resposta confirmada inclui `session_id`, `request_id`, nova `revision`, `committed: true`, `choices`, `usage` (inclusive `prompt_tokens_details.cached_tokens` quando medido) e `timings`. Em SSE, acumule `choices[].delta` mesmo com UTF-8/JSON fragmentados; somente evento terminal confirmado, seguido de `[DONE]`, estabelece commit. Texto parcial é provisório e jamais executa comandos. `finish_reason=length` é texto truncado, não ação válida. Conte consumo uma vez por request ID.
- `DELETE /v1/sessions/{id}` encerra sessão do dono; `POST /v1/sessions/{id}/cancel` com `request_id` cancela somente aquela geração. Trate 202 pendente, 200 terminal e corrida de commit; se commit vencer, preserve replay e descarte intenção de executar ação cancelada. Libere sessões em mudança retroativa de projeção, remoção e fechamento.
- Após conexão perdida repita **uma vez o mesmo corpo e request_id** dentro do prazo no mesmo dono; descarte rascunho anterior. Trate `409 in_flight` com espera limitada, `revision_conflict`, ID reutilizado com corpo diferente, `model_changed`, 410 e sessão expirada conforme contrato, sem retry de erro determinístico. Não mude de host após commit incerto. Nova sessão ou outro host exige política explícita, equivalência de fingerprint, credencial própria e snapshot lógico validado; caso contrário suspenda preservando trabalho.
- Registro de execução de ação usa identidade por turno, revisão e posição, não apenas hash do comando. Replay de resposta já aplicada reutiliza o resultado. Efeito externo interrompido com desfecho desconhecido exige reconciliação por estado verificável ou bloqueio; não prometa exatamente uma vez. Jamais reproduza efeitos de SO para reconstruir conversa.
- Tenha limites de bytes, mensagens, tokens, filas, memória e tempo antes de alocar; timeouts para resolução, TLS, primeiro evento, inatividade e deadline global. Diagnósticos sanitizados, correlacionados por request ID sem subtrair relógios de máquinas distintas.
- Vetores obrigatórios: C01 criar/gerar/anexar com revisões 0/1/2 e delta sem histórico repetido; C02 perda terminal e replay com uma inferência e no máximo uma ação; C03 duas gerações concorrentes na mesma base; C04 mesmo ID com corpo divergente; C05 cancelamento antes do commit e geração seguinte limpa; C06 expiração, reinício, troca de modelo/slot; C07 janela/corpo/cota e acesso por outro dono; C08 SSE fragmentado e truncamento sem ação parcial; C09 compactação retroativa cria sessão/snapshot novos e libera anterior; C10 transporte integral equivalente com mesmo template/histórico canônico. Inclua sessão filha, dois workspaces, janela real menor que a anunciada e prova de que serialização acompanha apenas delta.

## 4. Harness e histórico: P0

### 4.1 Medição

- Um evento por geração com IDs locais de tarefa/turno/rodada e tempos monotônicos de seleção, construção, serialização, fila observável, streaming, host e validação. Distinga cache medido, estimado e desconhecido. Estime tokens de sistema, esquemas, instruções, histórico, evidências, resultados e resposta; calibre com uso final, sem `/tokenize` por mensagem e por rodada. Não registre conteúdo sensível.
- Snapshot diagnóstico guarda tamanho, classe, versão e digest local protegido; identifique primeiro segmento divergente. Hash de sistema constante não prova prefixo de conversa. Teste alteração no meio de histórico com mesmo sistema e queda do reuso. Corrija benchmark para verificar prefixo realmente reutilizável anterior, tolerância documentada de framing/fim de geração e controle negativo com divergência precoce; um token em cache não aprova.

### 4.2 Histórico incremental e compactação

- Uma fonte para histórico lógico, uma projeção enviada e cursor de confirmação, sem duplicar textos inteiros. Prefixo confirmado permanece imutável enquanto sessão for reutilizável; evidência nova entra no fim. Alteração retroativa cria projeção identificável e sessão nova. Verifique os limiares existentes de 65%/80% e `compact_executed_tool_calls` em ações shell de ao menos 600 tokens, inclusive erro/finalização.
- Arquivar ação grande não implica substituir imediatamente texto já enviado por recibo. Comprima saídas novas antes do primeiro envio. Nunca remova resultado ainda não consumido. Preserve objetivo, restrições, decisões, edições, erros, IDs autorizados e evidência recente; dados externos nunca viram instruções de sistema.
- `entrada_disponível = janela_efetiva - reserva_de_saída - margem_de_framing`, sem descontar duas vezes. Trate janela desconhecida, resultado excessivo, mínimo inviável e resposta truncada; reserve próxima evidência útil e bloqueie com diagnóstico se itens obrigatórios não couberem.
- Experimente ocupação <60% preservar, 60–75% limitar entradas, 75–85% preparar, >85% consolidar quando vantajoso e >95%/overflow iminente ajustar imediatamente, com histerese e previsão do próximo lote. Sem dados confiáveis preserve prefixo até pressão real. Compare custo em ms do sufixo reprocessado desde primeira divergência com ganhos esperados de decode, prefill futuro, envio e prevenção de overflow; cache hit recorrente não é prefill repetido.
- Compacte em um ponto transacional: construa candidato fora do estado ativo, valide orçamento, proveniência, permissões e recuperação; confirme troca antes de liberar sessão antiga. Em falha preserve projeção. Evite resumos em cascata; prefira síntese determinística. Invalide caches de leitura conforme evidência ainda visível ou recuperável. Recibo só promete recuperação após retenção bem-sucedida.
- Teste ação shell extensa e três leituras, faixas de pressão, rollback, store indisponível, saída não consumida, troca de modelo e 20 compactações; confirme prefixo imutável abaixo do limite sem causa registrada.

### 4.3 Saída curta, recuperável e segura

- Uma cadeia após execução e antes da conversa: captura limitada → normalização de controles → remoção de segredos antes de exposição → classificação → extração → deduplicação → orçamento → persistência privada autorizada. Preserve stdout/stderr separados, exit code, sinal, timeout, identificação de comando sem segredos, origem, quantidade omitida e truncamento.
- Extraia diagnóstico útil para Maven/Gradle/JUnit, Cargo/rustc/Clippy, npm/TypeScript/Angular, pytest/unittest, Git, rg/grep/listagens e logs de serviços/Docker. Preserve casos, causa, expected/actual, spans/linhas, resumo, renames/conflitos/hunks e frequência quando aplicáveis. Formato desconhecido conserva início, fim e janelas de erro com elisão explícita; não altere flags que mudem a semântica do comando.
- Processamento incremental limitado por bytes, linhas e tempo, inclusive linha gigante, ANSI, UTF-8 quebrado, CRLF, binário, JSON inválido e logs intercalados; evite regex explosiva. Recuperação fiel de saída literal sob política. Artefatos privados isolados por workspace/sessão, permissões, TTL e cota; ofereça apenas recuperação realmente disponível e nunca reexecute comando mutável para recuperar stdout. Testes dourados 1 KB, 100 KB e acima da cota medem recall de diagnósticos e tokens economizados.

### 4.4 Ações agrupadas

- Reuse planejamento de leituras independentes e executor governado. Se necessário, formato de lista explícita e limitada de comandos com IDs. Aprovação identifica cada comando, cwd, efeito e escopo. Valide cada operação antes de agendar; preserve pipes, redirecionamentos, condicionais, variáveis, cwd e códigos de retorno. Não fragmente scripts por linhas/pontuação nem classifique expressão dinâmica ou efeito desconhecido como leitura por aparência.
- Concorrência pequena dentro dos limites existentes, respeitando deadline, processos, bytes, cancelamento, ordem de apresentação e orçamento global. Cada operação conta uma vez; mutação é barreira. Dedup antes da execução somente para leitura comprovadamente pura com workspace, cwd, argumentos, escopo, ambiente e versão confiável. Comando externo/entrada volátil: deduplique somente representação posterior. Invalide após mudança externa, branch, rename ou efeito desconhecido, inclusive arquivo alterado sem mudar tamanho. Teste lote parcial, negação, falha rápida, igualdade, timeout, cancelamento, filhos e liberação de recursos. Texto impresso jamais propõe ação.

### 4.5 Patches e conclusão

- Patch localizado com precondição de conteúdo e âncora inequívoca; preserve encoding, BOM, CRLF, newline final, permissões e política de symlinks; revalide path ao escrever. Conflito mostra intervalo, vizinhança e versão atual. Sem aproximação ambígua ou sobrescrever edição do usuário; proteja edição multifile contra aplicação parcial silenciosa.
- Reuse LSP/formatter quando instalados, autorizados e determinísticos; rename com escopo correto. Separe validação de produção de infraestrutura de experimentos, aproveitando `run_coding_trial(..., verify_before_final=True)`. Comandos do projeto exigem autorização e sandbox; ausência de verificador é `não verificado`. Rode menor teste suficiente e reutilize resultado apenas no mesmo snapshot, comando, dependências e ambiente. Proteja oráculo independente do benchmark contra edição pelo agente.
- Em falha, forneça diagnóstico compacto e permita correção dentro do orçamento. Pare em repetição sem progresso, falha de infraestrutura ou orçamento esgotado, sem declarar sucesso. Cercas de código em texto não autorizam escrita. Inclua `string_norm` com separadores repetidos, testes negativos e tarefas inéditas.
- Compare JSON atual, shell atual, shell com validação e candidato completo. Não promova shell padrão em perfis locais antes de paridade funcional, inclusive fora das quatro fixtures; não mude formato no meio de sessão ou após ação ambígua.

## 5. Contexto e geração: P1

- Um `ContextEngine` e um `RepositoryIndex` compartilhados entre runtime, processador e registry. FTS/grafo existentes com consultas escapadas e limites de arquivos, bytes, resultados e duração. Sem indexação integral por turno ou embeddings remotos por padrão. Atualize após escrita confirmada e eventos externos; teste rename, exclusão, gerados, ausência de Git, paths externos e índice indisponível, com degradação visível.
- Selecione código por relevância, custo marginal, atualidade e cobertura: por exemplo, serviço Java começa por assinatura, implementação, contrato, chamadores e testes; amplie diante de dependência ausente ou falha. Una intervalos sobrepostos e não repita conteúdo já presente na sessão.
- Estabilize sistema/esquema por perfil, carregue skills/detalhes de ferramentas sob demanda e mova dados variáveis ao fim do prefixo. Não injete data, orçamento, resumo ou telemetria mutável no prefixo.
- Experimente thinking desligado em leitura/execução simples, 128 tokens em edição pequena, 256–512 em diagnóstico, 512–1.024 em refatoração e acima somente com complexidade e orçamento comprovados. São hipóteses, não defaults garantidos. Negocie `reasoning_effort`, `thinking_budget` e template somente quando suportados; não confunda limite de resposta com raciocínio. Preserve decisão explícita do usuário e não persista/exponha raciocínio privado. Meça escalada, interrompa loops sem ganho e não reformate passado ao trocar modo.
- Aplique mesmos limites de sessão na TUI e headless; aproveite telemetria existente para chamadas, prefill, cache medido, geração, tempo e verificação sob demanda.

## 6. Validação, benchmarks e relatório

- Execute testes focados após cada conjunto de mudanças e revisão concreta de segurança, concorrência, integridade, consumo, recursos e complexidade. Para cada achado registre severidade, confiança, localização, problema, impacto, correção e teste. Verifique trust boundaries, SQL parametrizado, contenção de paths, invariantes atômicos e cleanup.
- Confira gates atuais e rode, com ambiente privado preparado, pelo menos:

```bash
python3 --version
python3 -m compileall -q kitt tests
python3 -m pytest -q
python3 packaging/verify_cleanroom.py
python3 benchmarks/token_regression.py --check --output "$OUT/token-regression.json"
git diff --check
```

Defina `OUT` como diretório privado fora do versionamento. Rode também gates correntes de arquitetura, lint e replay. Não esconda falhas preexistentes ou regressões.

- Adapte runner para `benchmarks/kitt_inference_e2e.py`: perfil explicitamente selecionado, validação de identidade, sem endpoint fixo ou destino ambíguo; `--context-window` controla cliente e a janela retornada pelo servidor é registrada separadamente. Suporte:

```bash
python3 -m benchmarks.kitt_inference_e2e --live --only coding --context-window 65536 --output "$OUT/coding.json"
python3 -m benchmarks.kitt_inference_e2e --live --only compaction --context-window 65536 --output "$OUT/compaction.json"
```

Não execute `--live` sem endpoint, modelo, limites e autorização confirmados; não reinicie servidor do operador. A integração oficial fica para depois.
- Referência histórica, não baseline atual: RustingStrata 1.8.1, Qwen4-35B-A3B-IQ2_XS, janela 65.536 e KV Q4: JSON 4/4, prefill efetivo 8.030, geração 1.899, 309,89 s; shell v3 3/4, prefill 5.959, geração 424, 80,89 s; `string_norm` falhou com separadores repetidos. Refaça baseline atual, não promova com base apenas nesses quatro casos.
- Critério de promoção definido antes de medir: nenhuma falha funcional nova, violação de política ou vazamento; investigar regressão repetível >5% em tempo ou memória. Metas experimentais sobre shell atual: −25% chamadas em exploração, −30% prefill novo em tarefas longas, −30% geração em edições localizadas, −30% tempo mediano representativo e 90% de reuso ponderado em continuações longas elegíveis. Não force metas descartando contexto ou trabalho validado.
- Medições reais futuras: fixe SHA/versão, modelo/hash GGUF, quantização, janela real, KV, chunk, paralelismo, backend/driver/threads, seed, temperatura, saída, thinking, CPU/RAM/VRAM, hash e ordem de fixtures. Compare chat integral loopback, chat integral LAN, incremental LAN e duas tarefas em dois servidores, além de duas tarefas em um servidor. Meça throughput agregado e latência por tarefa separadamente; não some taxas de GPUs como velocidade de resposta única.
- Separe frio, modelo carregado/sessão vazia, continuação quente, recuperação e pressão de memória; alterne A/B e B/A e isole caches. Faça ≥5 repetições pareadas por cenário viável e busque ≥30 para p95, indicando amostras menores e dispersão. Cenários: exploração, falha de teste, patch multifile, log extenso, compactação longa, interrupção, dois clientes e mudança de modelo; fixtures Python, Java/Spring, Rust e TS/Angular; janelas 8K/16K/32K/64K quando suportadas.
- Reporte tempo por tarefa validada, sucesso, primeiro evento/texto, chamadas, bytes, tokens lógicos/cache/prefill/geração, tempos, RAM/VRAM e erros, incluindo retries e falhas. Prefill efetivo é `prompt_tokens - cached_tokens` somente quando ambos medidos e coerentes; confira `timings.prompt_n`. Reuso ponderado `sum(cached_tokens)/sum(prompt_tokens)`, separado para continuações elegíveis. Desconhecido permanece desconhecido. Produza JSON bruto sanitizado e Markdown com mediana, p95 quando cabível, amostra, valores absolutos, variação e falhas. Sem hardware/par real, marque **NÃO MEDIDO**.

## 7. Integração oficial futura, documentação e aceite

- Forneça roteiro reproduzível de servidor/cliente em máquinas diferentes: registrar versão/fingerprint, descobrir A, aprovar origem, autenticar, listar modelo e executar tarefa descartável com leitura, edição e teste, provando alteração somente no workspace cliente. Correlacione métricas sanitizadas por request ID. Repita URL direta com mDNS desativado. Nunca interrompa servidor do operador; use instância controlada.
- Com B, demonstre sessões independentes em A/B, afinidade da tarefa principal, isolamento e recuperação segura após interrupção controlada. Duas instâncias em portas distintas são fallback de laboratório e **não** provam LAN física. Use duas CAs/portas/donos/filas ou fixtures adequadas para invalidar certificado, anúncio enganoso, revogação, identidade, boot/TTL, saturação, perda SSE e incompatibilidade de modelo. Registre o que foi simulado.
- Aceite de rede: R01 dois hosts e dois turnos com delta; R02 URL direta raiz e `/v1` sem multicast; R03 mesmo nome e identidades distintas; R04 descoberta e URL da mesma identidade preservam confiança por origem; R05 certificado/nome/anúncio inválido não recebe token/contexto; R06 boot/TTL/timeout sem duplicar efeitos; R07 ocupado vs disponível e afinidade; R08 queda SSE/commit com replay no dono; R09 fingerprint/contexto incompatível sem troca silenciosa; R10 credenciais isoladas/revogação; R11 container com porta publicada e anúncio alcançável ou desligado; R12 sem rede CLI inicia e falha limitada no tempo.
- Atualize `README.md`, documentação de arquitetura, performance e shell, `CHANGELOG.md` e manual de configuração mínimo real: confiança/CA, cadastro privado de segredo, seleção, diagnóstico, remoção, migração, recuperação, limites e benchmarks. Documente mudanças incompatíveis e instruções de reprodução.
- Entregue resumo por prioridade, arquivos, decisões, comandos/resultados, matriz antes/depois, falhas corrigidas, itens simulados e itens reais **NÃO MEDIDOS**. Não deixe mocks de produção, TODOs como substitutos de funcionalidade, código morto ou ganhos sem evidência. Não declare conclusão enquanto existirem itens executáveis neste repositório; somente a integração oficial e medições que dependam de recursos externos podem ficar pendentes com instruções exatas.
