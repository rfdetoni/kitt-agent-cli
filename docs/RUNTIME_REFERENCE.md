# KITT Runtime Operation Reference

This file is generated from the authoritative runtime operation registry.

Regenerate it with:

```bash
python scripts/generate_runtime_reference.py > docs/RUNTIME_REFERENCE.md
```

The table documents authority metadata. Operation-specific argument validation remains owned by the runtime/handler implementing the operation; callers must use the model-facing tool contract and examples supplied by the Agent.

The model-facing surface is `kitt_runtime`. Its native schema stays fixed while
`runtime.capabilities` discloses at most eight requested operations in live context.
`schema_status=delegate` identifies reused handler metadata; `unavailable` means
that no argument contract is published. Capability presence is informational and
does not bypass policy, path scope, approvals or sandbox checks. Full argument
disclosure for direct handlers remains incomplete.

Large consumed mutation arguments and results become bounded receipts with
artifact recovery. Skill bodies are paged through `skill.call` with `mode=read`.
Offline `kitt learn probe MANIFEST --profile NAME` compares two bounded local
trials; `kitt learn undo ID` restores the prior harness revision. Tool-free manifests
use `name`, `task`, `expected`, `candidate`, `recursion_budget: 0`. Coding manifests
replace `expected` with `fixture`, a map of 2..16 relative Python paths to file
contents (32KB total), including `test_*.py` unittest tests that initially fail.
Each arm uses the normal journal and enforced execution budget (six model calls,
eight tool actions, 600 seconds), with local semantic planning in a fresh workspace;
independent before/after unittest runs require a strong OS sandbox, unchanged
tests/layout and equal nonzero test counts. Both arms must pass the same fixture
and use fewer estimated input tokens before a candidate is composed. Retries and
recursive probes are disabled. This is a bounded Python/unittest probe, not a
benchmark of arbitrary project toolchains. Provider/cache timing evidence must
still be measured separately; host token estimates do not prove a latency gain.

| Operation | Capability | Policy action | Sensitive | Risk | Sandbox | Resume tool |
| --- | --- | --- | ---: | ---: | --- | --- |
| agents.list | repo.read | - | no | 0 | - | - |
| artifacts.hydrate | artifact.read | - | no | 0 | - | - |
| artifacts.read | artifact.read | artifact_read | no | 0 | - | - |
| artifacts.retrieve | artifact.read | - | no | 0 | - | - |
| artifacts.search | artifact.read | - | no | 0 | - | - |
| artifacts.store | artifact.write | artifact_store | yes | 1 | - | artifact_store |
| autopilot.checkpoint | repo.write | - | yes | 2 | - | - |
| autopilot.diff | repo.read | - | no | 0 | - | - |
| autopilot.publish | network.access | - | yes | 5 | - | - |
| autopilot.rollback | repo.write | - | yes | 4 | - | - |
| autopilot.transaction.abandon | repo.write | - | yes | 2 | - | - |
| autopilot.transaction.start | repo.write | - | yes | 3 | - | - |
| autopilot.transaction.status | repo.read | - | no | 0 | - | - |
| autopilot.verify | process.run | - | yes | 3 | - | - |
| backend.compile | repo.read | - | no | 0 | - | - |
| backend.plan | repo.read | - | no | 0 | - | - |
| backend.validate | repo.read | - | no | 0 | - | - |
| browser.click | browser.write | browser.click | yes | 1 | - | - |
| browser.close | browser.write | browser.close | yes | 1 | - | - |
| browser.diagnose | browser.read | - | no | 0 | - | - |
| browser.inspect | browser.read | - | no | 0 | - | - |
| browser.open | browser.read | - | no | 0 | - | - |
| browser.screenshot | browser.read | - | no | 0 | - | - |
| browser.type | browser.write | browser.type | yes | 1 | - | - |
| children.inspect | child.inspect | - | no | 0 | - | - |
| children.observe | child.inspect | - | no | 0 | - | - |
| children.passivate | child.message | - | no | 0 | - | - |
| children.revive | child.spawn | - | no | 0 | - | - |
| children.send | child.message | - | no | 0 | - | - |
| children.spawn | child.spawn | child_spawn | yes | 2 | - | child_spawn |
| computer.run | process.run | run_command | yes | 0 | - | - |
| computer.status | repo.read | - | no | 0 | - | - |
| flow.execute | - | - | no | 0 | - | - |
| git.action | process.run | run_command | yes | 3 | workspace-write | run_command |
| goal.inspect | goal.manage | - | no | 0 | - | - |
| goal.update | goal.manage | goal_update | yes | 0 | - | - |
| handles.resolve | - | - | no | 0 | - | - |
| harness.refine.apply | memory.write | memory_save | yes | 0 | - | - |
| harness.refine.prepare | memory.write | memory_save | yes | 0 | - | - |
| harness.refine.rollback | memory.write | memory_save | yes | 0 | - | - |
| heartbeat.set | goal.manage | goal_update | yes | 0 | - | - |
| mcp.call | mcp.call | mcp_call | yes | 0 | - | - |
| mcp.describe | mcp.call | - | no | 0 | - | - |
| mcp.discover | mcp.call | - | no | 0 | - | - |
| memory.concept | memory.write | memory_save | yes | 0 | - | - |
| memory.correct | memory.write | memory_save | yes | 0 | - | - |
| memory.link | memory.write | memory_save | yes | 0 | - | - |
| memory.query | memory.read | - | no | 0 | - | - |
| patch.apply | repo.write | apply_patch | yes | 1 | - | apply_patch |
| plan.checkpoint | repo.read | - | no | 0 | - | - |
| plan.dispatch | child.spawn | - | no | 0 | - | - |
| plan.dispatch_ready | child.spawn | - | no | 0 | - | - |
| plan.inspect | repo.read | - | no | 0 | - | - |
| plan.next | repo.read | - | no | 0 | - | - |
| plan.patch | repo.read | - | no | 0 | - | - |
| plan.submit | repo.read | - | no | 0 | - | - |
| plan.verify | process.run | - | no | 0 | - | - |
| process.read | process.run | - | no | 0 | - | - |
| process.resume | process.run | - | yes | 0 | - | - |
| process.run | process.run | run_command | yes | 3 | workspace-write | run_command |
| process.signal | process.run | - | yes | 0 | - | - |
| process.start | process.run | run_command | yes | 3 | workspace-write | - |
| process.stdin | process.run | - | yes | 0 | - | - |
| process.stop | process.run | - | yes | 0 | - | - |
| program.execute | - | - | no | 0 | - | - |
| program.session.clear | repo.read | - | no | 0 | - | - |
| program.session.execute | repo.read | - | no | 0 | - | - |
| program.session.get | repo.read | - | no | 0 | - | - |
| project.build | process.run | run_command | yes | 3 | workspace-write | run_command |
| project.probe_env | repo.read | - | no | 0 | - | - |
| project.test | process.run | run_command | yes | 3 | workspace-write | run_command |
| re.lab.analyze | process.run | re_lab_analyze | yes | 3 | - | - |
| re.lab.images | repo.read | - | no | 0 | - | - |
| recipe.apply | repo.write | write_file | yes | 2 | - | - |
| recipe.inspect | repo.read | - | no | 0 | - | - |
| recipe.list | repo.read | - | no | 0 | - | - |
| recipe.preview | repo.read | - | no | 0 | - | - |
| recipe.rewind | repo.write | write_file | yes | 3 | - | - |
| recipe.run | repo.read | - | no | 0 | - | - |
| repo.batch_read | repo.read | - | no | 0 | - | - |
| repo.call_hierarchy | repo.search | search | no | 0 | - | - |
| repo.context_map | repo.search | search | no | 0 | - | - |
| repo.create_directory | repo.write | create_directory | yes | 1 | - | create_directory |
| repo.definition | repo.read | read_file | no | 0 | - | - |
| repo.delete | repo.write | write_file | yes | 4 | - | - |
| repo.diagnostics | repo.read | read_file | no | 0 | - | - |
| repo.edit_symbol | repo.write | write_file | yes | 1 | - | - |
| repo.hover | repo.read | read_file | no | 0 | - | - |
| repo.inspect_symbol | repo.read | read_file | no | 0 | - | - |
| repo.list | repo.read | list_files | no | 0 | - | - |
| repo.move | repo.write | write_file | yes | 1 | - | - |
| repo.outline | repo.read | read_file | no | 0 | - | - |
| repo.read | repo.read | read_file | no | 0 | - | - |
| repo.read_symbol | repo.read | read_file | no | 0 | - | - |
| repo.ref.create | repo.read | read_file | no | 0 | - | - |
| repo.ref.read | repo.read | - | no | 0 | - | - |
| repo.ref.write | repo.write | write_file | yes | 1 | - | - |
| repo.references | repo.search | search | no | 0 | - | - |
| repo.references_semantic | repo.search | search | no | 0 | - | - |
| repo.rename | repo.write | write_file | yes | 1 | - | - |
| repo.search | repo.search | search | no | 0 | - | - |
| repo.write_file | repo.write | write_file | yes | 1 | - | write_file |
| review.apply | repo.write | write_file | yes | 2 | - | - |
| review.diff | repo.read | - | no | 0 | - | - |
| review.preview | repo.read | - | no | 0 | - | - |
| review.rewind | repo.write | write_file | yes | 3 | - | - |
| runtime.capabilities | - | - | no | 0 | - | - |
| sandbox.python | compute.safe | python_compute | no | 0 | - | - |
| sandbox.run | process.run | - | yes | 3 | workspace-write | - |
| sandbox.wasm | compute.safe | python_compute | no | 0 | - | - |
| schedule.cancel | goal.manage | goal_update | yes | 0 | - | - |
| schedule.create | goal.manage | goal_update | yes | 0 | - | - |
| schedule.list | goal.manage | - | no | 0 | - | - |
| security.scan | repo.search | search | no | 0 | - | - |
| session.search | memory.read | - | no | 0 | - | - |
| skill.call | repo.read | - | no | 0 | - | - |
| state.get | repo.read | - | no | 0 | - | - |
| state.list | repo.read | - | no | 0 | - | - |
| state.set | repo.write | - | no | 0 | - | - |
| surface.action | - | - | no | 0 | - | - |
| surface.capabilities | - | - | no | 0 | - | - |
| surface.delete | - | - | no | 0 | - | - |
| surface.get | - | - | no | 0 | - | - |
| surface.patch | - | - | no | 0 | - | - |
| surface.publish | - | - | no | 0 | - | - |
| test.run | process.run | run_command | yes | 3 | workspace-write | run_command |
| web.fetch | web.read | - | no | 0 | - | - |
| web.search | web.read | - | no | 0 | - | - |

`KITT_HOME=/absolute/private/directory` selects private state for the process,
including provider endpoint trust/cache, workspace persistence, global KITT
skills and plugins. It leaves the OS home and personal configuration unchanged.
Existing explicit path arguments still take precedence. Use a dedicated directory;
the root, home itself and symlink components are rejected. The directory is owned
by the current user and hardened to 0700. This is an operator environment setting,
not a workspace instruction or a sandbox substitute.

In stateless tool loops, older consumed tool payloads are replaced in batches
by recoverable receipts as their token mass grows, even before the advertised
model window approaches saturation. This keeps repeated logs from crowding out
task context on smaller models. The early pass leaves the two latest consumed
results and the latest host-reported failure intact. A receipt is used only
after the redacted original has been stored and the replacement saves tokens.
This does not call a model and does not change reverse-proxy history.

Automatic history compaction now folds consumed increments after the existing
compaction prefix. Earlier summary entries remain verbatim until at least two
summaries dominate the eligible raw increment; only then may they form a higher
tier. The first two entries and the recent tail remain protected. If the tail
starts within a turn, that whole turn remains verbatim. A fold still needs at
least 10% token reduction; a lossless mandatory-fact check and the transaction's
active-head check can refuse it.

Each new checkpoint stores structured JSON with exact source entry IDs, types,
turns, payloads and hashes in a private, conversation-scoped artifact. Historical
context exposes its `artifact:<id>` recovery locator for the existing bounded
`artifacts.read` operation. `CompactionService.recover(conversation_id, entry_id)`
returns one source tier without editing the active context view; recursive tiers
retain the lower-tier IDs. Older checkpoints remain readable in their original
text format. Sources are never deleted by a fold.

This independently implemented policy takes conceptual inspiration from
[billion-context](https://github.com/ranxianglei/billion-context). No upstream
code, proxy, dependency or extra persistence layer is included. Its published
cache percentages are not KITT measurements. Tier selection currently uses local
token mass, not a model of provider cache pricing or cache lifetime.

`ModelProfile.wire_format` defaults to `"json"`. Setting `wire_format = "shell"`
on a supported GBNF provider routes model actions through the bounded virtual Unix
dialect (`kitt-shell/v1`) documented in `docs/SHELL_FACADE.md`, retaining identical
`kitt_runtime` capability, policy, approval, containment, and receipt enforcement.
Unsupported providers fail closed. In live `Qwen4-35B-A3B-abliterated-UD-IQ2_XS`
A/B trials (`2026-12-15`), `"json"` remains the promoted default (`4/4` tasks
passed vs `0/4` for `"shell"` due to post-write read loops hitting the 6-call budget).


## Operações de projeto para modelos pequenos

Com `KITT_PROJECT_TOOL_WIRE=1`, o catálogo JSON pode anunciar
`project.probe_env`, `project.build` e `project.test` e só sugere operações
suportadas pelo projeto. O catálogo congelado padrão não muda. O host
seleciona a linha de comando isolada e reaproveita a política de execução,
as aprovações e o sandbox. O retorno de um shell composto, por si só, não
é evidência de build verificado. Veja [medições e limites](LOCAL_MAVEN_HARNESS.md).

## Verificação de builds no sandbox

- Execute comandos de build/teste isoladamente. Um comando composto como
  `mvn test; echo pronto` ou `mvn test | tail -20` pode devolver o código do
  último comando. Esse resultado não conta como verificação bem-sucedida.
- Um comando Maven isolado (`mvn` ou `./mvnw`) em um sandbox forte e gravável
  recebe por padrão o repositório `.kitt-maven-cache/repository` no workspace.
  Um `-Dmaven.repo.local=...` explícito continua sendo respeitado. O cache é
  excluído do índice do agente; adicione `.kitt-maven-cache/` ao `.gitignore`
  local do projeto para não versionar dependências. O wrapper ainda pode
  precisar da distribuição Maven previamente provisionada.
- A verificação automática de compilação e testes Maven usa o mesmo cache,
  executa em modo offline e exige um sandbox forte com escrita no workspace.
  Se o worker, o JDK ou as dependências não estiverem disponíveis, a
  verificação informa o bloqueio. Não troca a versão do projeto nem executa
  diretamente no host como fallback. Quando o Docker está disponível, a
  verificação usa o mesmo worker preferido dos builds interativos; uma imagem
  ausente precisa ser preparada pelo operador, pois a verificação não a baixa.
- Sem rede, o build precisa de um cache preparado. Preencha-o por uma execução
  de Maven com rede autorizada e use depois o mesmo cache em modo offline.
  O CLI não modifica `~/.m2`, não lê credenciais de `settings.xml` para
  preencher o cache e não libera a rede sozinho.
- Leituras repetidas, inclusive scripts de inspeção com `2>&1`, são
  interrompidas quando não produzem evidência nova. Redirecionar stderr não
  altera nenhuma autorização nem as regras de isolamento do sandbox.

## Segunda opinião em itens sem progresso

A segunda opinião é opcional e fica desligada por padrão. Configure dois
perfis que apontem para modelos diferentes. Use o nome exato do perfil de
diagnóstico, como aparece em `profiles` da configuração do roteador, no
ambiente que inicia o KITT:

```sh
export KITT_GOAL_RESCUE_PROFILE=diagnostico-local
kitt
```

Quando uma tarefa autônoma de programação fica sem progresso, o segundo modelo
pode selecionar uma hipótese verificável para uma falha de asserção, símbolo
não encontrado ou tipos incompatíveis. Ele não recebe ferramentas, diff nem
logs brutos e não pode executar comandos ou alterar o workspace. Só o mesmo
modelo principal pode fazer uma única retomada, com as permissões da tarefa.
A conclusão continua a exigir os checks do host e as aprovações normais.

Se não houver hipótese útil, o perfil não estiver disponível ou a tentativa
não passar na validação, o item pausa. Bloqueios já identificados, como cache
Maven vazio offline ou ausência do JDK, não acionam outra consulta. Prefira um
perfil local para o diagnóstico; o encaminhamento de contexto continua
sujeito à política de privacidade.

Veja [como comparar os dois modos](GOAL_RESCUE_EVAL.md).

## Arquivos fora do workspace

Forneça o caminho absoluto de um arquivo comum quando precisar consultá-lo fora
do workspace. Leitura direta de arquivos de texto elegíveis não abre uma
solicitação de aprovação. Arquivos protegidos, links simbólicos e acessos que
escapem do escopo de um agente filho continuam bloqueados.

Para substituir um arquivo externo, o KITT mostra o caminho exato e pede sua
autorização. Ao confirmar, o KITT lembra a autorização de escrita para o mesmo
arquivo e a mesma identidade de execução naquele workspace. Isso não autoriza
a pasta, arquivos vizinhos, curingas nem outros workspaces. Limpar permissões
salvas do workspace revoga o acesso lembrado.

O acesso externo direto é limitado a arquivos de texto regulares existentes,
em host POSIX compatível, e respeita as permissões do processo. Autorizar uma
escrita externa não muda as montagens do sandbox: comandos, verificações e
plugins não recebem acesso irrestrito ao host. Para operações de diretório ou
outros tipos de mudança, selecione explicitamente o workspace apropriado.


### Aprovações no terminal

Uma solicitação válida abre um popup e sinaliza a pendência na barra superior.
A ação fica pausada sem prazo automático. O popup permanece até o KITT confirmar
a decisão; Esc e Ctrl+C não descartam a solicitação. Use `y` para permitir,
`n` para negar, ou escolha uma ação com Tab/setas e confirme com Enter.

No terminal interativo, o título da janela (ao lado dos botões de minimizar,
maximizar e fechar) é `K.I.T.T.`. Enquanto há uma solicitação, o título inclui
`Aprovação pendente`. O emulador pode ignorar a mudança de título; o popup e o
alerta dentro do KITT continuam visíveis nesse caso.

Um erro de escopo de pasta não é uma solicitação de aprovação. O popup não
libera diretórios ou amplia o acesso do sandbox.
