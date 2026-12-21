# Builds com cache isolado no Bubblewrap

Em um workspace Maven, Bubblewrap inicia o processo com `MAVEN_ARGS` sanitizado,
inclusive quando o comando contém `cd … && mvn …` ou roda em um shell persistente.
Maven 3.9+ usa as opções de execução não interativa, sem progresso de download,
e settings gerados pelo KITT. A verificação sem rede usa o modo offline e o
cache `.kitt-maven-cache/repository`. Um `-Dmaven.repo.local=…` explícito continua
valendo. Use um caminho dentro do próprio workspace para manter a escrita isolada.

O KITT gera `.kitt/toolchain/maven/settings.xml` vazio, com permissão `0600`.
Nenhum arquivo Maven, npm, Gradle ou Cargo do diretório pessoal é importado.
O diretório temporário do sandbox substitui o HOME para os toolchains detectados.
Maven Wrapper pode precisar de sua distribuição pré-provisionada nesse perfil.

Um operador pode indicar mirrors HTTPS sem credenciais em `.kitt/toolchain.json`:

```json
{"maven":{"mirrors":[{"id":"corporate","url":"https://repo.example.invalid/maven","mirror_of":"*"}]}}
```

Edite esse arquivo como operador, fora do agente. Os caminhos originais de
configuração são ocultos das ferramentas e do shell. O Maven e outros processos
no mesmo sandbox partilham o usuário do worker e podem ler a cópia gerada quando
a endereçam de propósito. Ela só contém descritores validados de mirrors
públicos, nunca credenciais, servidores autenticados ou caminhos de arquivo. Para abastecer dependências, use uma execução de Maven com rede
explicitamente aprovada no mesmo workspace. O KITT não habilita rede por conta
própria. Se o cache não estiver preparado, a falha aparece como bloqueio de
ambiente, não como build concluído.

Gradle, npm e Cargo usam os respectivos subdiretórios de
`.kitt-toolchain-cache/` no workspace. O KITT não cria montagens graváveis
fora da raiz do projeto. Adicione ao `.gitignore` local:

```gitignore
.kitt-maven-cache/
.kitt-toolchain-cache/
.kitt/toolchain/
```

A seleção continua preferindo o worker Docker conhecido quando o broker está
disponível. `kitt doctor` mostra o executor e o próximo passo. Não há fallback
para shell sem sandbox.

A recuperação host-side pode tentar novamente a preparação dos settings, uma
vez por turno, quando a falha ocorreu **antes** de iniciar qualquer subprocesso
e há orçamento. Se o comando já iniciou, texto em stdout/stderr nunca serve
para autorizar sua repetição: plugins e scripts podem escrever as mesmas
mensagens. O erro nomeado e a saída sanitizada continuam disponíveis.
