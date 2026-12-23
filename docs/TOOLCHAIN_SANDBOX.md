# Builds com cache isolado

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

Bubblewrap, Docker direto e o broker Docker/Compose usam os mesmos caches
dentro da pasta de trabalho. Maven usa `.kitt-maven-cache/`; Gradle, npm, Cargo,
uv/pip, Go e NuGet usam subdiretórios próprios de `.kitt-toolchain-cache/`.
A rede autorizada pode abastecer esses diretórios para uma execução offline
posterior no mesmo workspace. A configuração Maven com mirrors do operador
acima é do Bubblewrap; os containers não montam o HOME nem settings do host.
Executores de leitura não criam caches no workspace. O shell persistente inclui
no `PATH` os bins dos prefixos de pacotes locais; não modifica o PATH do host,
não instala runtimes ausentes e não muda a `.venv` padrão do uv.
O npm usa um prefixo dentro de `.kitt-toolchain-cache/npm/global` e um
`.npmrc` no HOME temporário do worker. Alterações com `npm config set`
valem apenas enquanto esse worker existir; cache, prefixo e isolamento de
rede continuam sendo definidos pelo host. Preparações/verificações controladas
pelo host ignoram esse npmrc mutável. Para CLIs Node ausentes, use
`npm exec --yes --package <pkg>@<version> -- <cli>` ou o prefixo local,
sem sudo nem configuração global do sistema.
Use um worker com a ferramenta e a versão de runtime já instaladas. Caches
não são um substituto para um lockfile ou uma verificação real.
Adicione ao `.gitignore` local:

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

## Recuperação de dependências e executáveis

Uma falha de ambiente isolado não é uma falha de testes do projeto. O Agent
classifica o status real do processo, impede o replay equivalente de um comando
bloqueado e procura uma receita de preparação conhecida, sem confiar em texto
emitido por um build como autorização.

Para um comando literal e projeto elegível, o popup de autorização apresenta o
toolchain, o manifesto, o cache e os dois comandos exatos: a preparação com rede
e a verificação offline. A aprovação vale apenas uma vez. A preparação usa um
worker já disponível, sem download implícito de imagens ou runtimes. Se os
manifestos mudarem, o plano anterior não pode ser executado. A verificação
offline só ocorre após uma preparação bem-sucedida; sua saída e status reais
dizem se o projeto passou.

As receitas seguras têm escopo limitado: Maven (cache padrão ou
`.mvn-local/repo`), npm com lock (sem scripts de instalação), Cargo com
`Cargo.lock`, Go com `go.mod` e `go.sum` e uv com `uv.lock` e wheels disponíveis, sem instalar Python.
Para Go, a preparação usa cópias temporárias dos manifestos ligadas à
autorização, o proxy público proxy.golang.org e o serviço sum.golang.org, sem
fallback para VCS, credenciais pessoais ou instalação automática de toolchain.
Apenas `go test ./...` ou `go vet ./...` em módulo único, sem replace, vendor
ou go.work, são elegíveis; a validação posterior executa com `-mod=readonly`
sem rede. Mudanças nos manifestos durante ou após a preparação impedem a
declaração de sucesso. Gradle, .NET e outras configurações sem receita
comprovada continuam pedindo provisionamento pelo operador.
Nenhuma receita altera globalmente o sistema ou libera a rede para o modelo.
Onde não houver receita compatível, o KITT reporta o pré-requisito ausente em vez
de repetir a tentativa, baixar executáveis arbitrários ou reclassificar o erro
como defeito de código. A autorização de preparação exige terminal interativo;
transporte não interativo não concede essa capacidade.

A recuperação também reconhece o sufixo literal de apresentação
`2>&1 | tail -N` nos comandos elegíveis: o host executa o validador diretamente
e usa seu código de saída real. Para Maven, um artefato único explicitamente
reportado como ausente (inclusive providers carregados dinamicamente pelo
Surefire) é proposto para resolução por `dependency:get`, com coordenadas
exatas exibidas na aprovação. Seletores de teste são preservados; flags que
permitem ocultar a ausência de testes não são receitas de verificação.
Nunca fabrique dependências: cópias/renomeações literais em caches conhecidos
são rejeitadas; o gerenciador de pacotes permanece responsável pela integridade.

No popup, `A` ou `Y` aprova somente a ação exibida, e `n` nega.
`G` seleciona a autorização ampla somente nos popups que a oferecem;
preparações de dependências não aceitam essa opção. Após o aceite da
autoridade, o popup fecha enquanto a preparação e a verificação continuam.
