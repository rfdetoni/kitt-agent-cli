# Maven e modelos pequenos em LAN

## O que é medido

`benchmarks/local_maven_lan_scenario.py` usa o processador real do Agent CLI
com um projeto Java mínimo. Sem `--live`, intercepta a fronteira do provedor e
a do processo: o servidor simula o SSE, o sandbox e seus resultados são
simulados, e nenhuma JVM ou conexão de rede é necessária. O controle shell
reproduz o comando composto do incidente; seu retorno não é a prova final. Esse modo mede o
número de requests que o host realmente emite, estimativas calibradas de
tokens do host, estabilidade do primeiro bloco e ferramentas na fronteira
HTTP, negações e linhas de TRACE. **Ele não mede compilação, GPU, TTFT real
ou ganho de cache.** Valores de uso simulados só verificam o parser.

```bash
python benchmarks/local_maven_lan_scenario.py --check --repeats 5 \
  --output /tmp/kitt-maven-mock.json
```

O gate não aceita resposta final sem build exercitado e verificação
independente. Um sucesso com mock não se transforma em evidência live. A
saída publica métricas e hashes, nunca prompts, código, argumentos completos,
respostas do provedor ou credenciais.

## Live opt-in

1. Crie uma pasta descartável, ainda inexistente, com
   `python benchmarks/local_maven_lan_scenario.py --prepare /caminho/kitt-maven-bench`.
2. Prepare o cache **da pasta**, `.kitt-maven-cache/repository`, com uma
   compilação Maven no sandbox e com rede explicitamente autorizada para
   baixar dependências. Não importe `~/.m2`, settings ou credenciais do
   host. O benchmark usa a rede desligada para compilar e não prepara
   automaticamente o cache.
3. Rode em um host com bubblewrap funcional e Maven/JDK disponíveis no
   sandbox. Use a instância RustingStrata já em execução; o benchmark não
   instala, liga, descarrega nem reconfigura o servidor. Não troque o modelo
   residente enquanto mede.

```bash
python benchmarks/local_maven_lan_scenario.py --live \
  --workspace /caminho/kitt-maven-bench --model MODELO_RESIDENTE \
  --base-url http://127.0.0.1:8080/v1 --repeats 5 \
  --output /tmp/kitt-maven-live.json
```

Para LAN, forneça um IPv4 RFC1918 literal e `--allow-lan`. DNS, proxies
ambientes, redirecionamentos, URLs com credenciais e endpoints públicos não
são permitidos. O modelo precisa continuar sendo o primeiro descritor do
servidor. O benchmark verifica o arquivo de classe após compilar com um
comando isolado escolhido pelo host e exige uma confirmação de sandbox forte
sem rede, não apenas a resposta do modelo.

O relatório prioriza os contadores completos de `usage`. No formato nativo
compatível com llama-server, `timings.prompt_n` conta só os tokens avaliados
fora do cache; o total é `prompt_n + cache_n`. Contadores incompletos ou
inconsistentes não comprovam hit.

Separe `gates` (contratos e resultado) de `live_targets` (15 s frio,
2 s quando o prefixo está residente, hit no segundo request). Uma meta
`null` não foi observada; `false` foi medida e não atingida. Comece sem
`--check`. O modo estrito exige todas as metas em **cada** repetição,
mas o benchmark não limpa o cache entre elas; use-o só quando puder
garantir uma amostra fria por repetição em um ambiente isolado.

Para reproduzir só o efeito da agregação de logs, sem leitura ou GPU:

```bash
python benchmarks/stream_trace_overhead.py --check
```

## Comparação e rollout

Registre o commit de controle e o de candidato, hostname **não é necessário**,
modelo, contexto, versões de Java/Maven, tipo de isolamento e o mesmo estado
do cache para pelo menos cinco execuções em cada braço. Guarde p50/p95,
rounds, tokens medidos e estimados separadamente, linhas de TRACE, negações,
frames inválidos, hash do prefixo e rc do verificador.

Use o ledger existente do CLI para marcar janelas de uso comparável do
produto (um benchmark isolado não se apresenta como telemetria de uso real):

```bash
kitt learn experiment start local-maven-lan
# Rode a carga de controle no workspace acompanhado.
kitt learn experiment switch local-maven-lan candidate
# Rode a mesma carga no candidato, com o mesmo modelo/ambiente.
kitt learn experiment report local-maven-lan
```

Comece com o perfil anterior como controle. No candidato, mantenha o modo
LAN não habilitado para perfis existentes; habilite-o apenas para o endpoint
pretendido e use `tier: small` e `think: false` no perfil testado. Para
experimentar as operações `project.*` no catálogo JSON do modelo, inicie
a sessão com `KITT_PROJECT_TOOL_WIRE=1`; compare com o catálogo padrão
sem essa variável. Use `KITT_ENV_PREFLIGHT=0` para controlar apenas o
preflight automático. Se houver
regressão de validação, negações repetidas, frames inválidos ou divergência
do prefixo congelado, pare a experiência e volte ao perfil e à revisão de
controle. Não altere permissões para recuperar métricas de performance.

### Registro de intervenção: baseline determinístico

Revisão de controle: Agent CLI 2.5.7 (`e1576c7`). A baseline anterior
(`47f963f`) já divergia antes das alterações LAN ou preflight. Duas mudanças
deliberadas anteriores explicam a diferença inteira: `3544fab2` acrescentou
orientação de Maven isolado/cache à instrução shell, e `1a345d00` acrescentou
`status` aos recibos de resultados. Reproduzir os dois formatos antigos
somente em memória recuperou byte por byte as métricas do JSON anterior.

| Métrica determinística | Baseline anterior | Agent 2.5.7 |
|---|---:|---:|
| Input estimado, turno principal | 25.770 | 25.914 |
| Prefill simulado, turno principal | 8.638 | 8.678 |
| Input estimado, Strata restrito | 6.947 | 7.091 |
| Prefill simulado, Strata restrito | 3.603 | 3.643 |

A comparação mantém os mesmos cenários, a igualdade estrita de replay e os
tetos de ganhos já adotados. Não aumentamos o orçamento ou toleramos divergência
do prefixo. Esses números são contagem comparativa do fixture existente, não
tokens reais de um servidor. Motivo para preservar os campos: a instrução
evita confundir um comando composto com verificação, e o estado explícito
evita interpretar recibo de erro como sucesso. Pare ou reverta a intervenção
se o replay, as malformações, a contenção ou os tetos de ganho regredirem.
