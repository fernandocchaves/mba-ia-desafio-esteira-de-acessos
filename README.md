# Esteira de acessos da Nimbus

O RH escreve um pedido de admissão ou de desligamento em texto livre. A esteira
transforma esse texto exatamente nos acessos que `dados/politica.json` prevê,
criados uma única vez nos quatro sistemas, e pede a aprovação do gestor antes
de criar o que é sensível. É uma API em Python feita com **Google ADK 2.16.0**
(versão exata fixada no `pyproject.toml`) e Gemini.

A divisão de trabalho em uma frase: **o modelo lê o pedido, a política decide o
acesso e o código garante que ele aconteça uma vez só.**

| Pasta / arquivo | O que é |
|---|---|
| `esteira/api.py` | API HTTP (FastAPI) com o contrato do enunciado, sobre o `Runner` do ADK |
| `esteira/workflow.py` | O `Workflow` do ADK: o grafo, os nós de código e as políticas de repetição |
| `esteira/agente.py` | O único agente (LLM): texto do RH → pedido estruturado (`output_schema`) |
| `esteira/diretorio.py` | Cliente MCP do diretório (`http://localhost:8765/mcp`) |
| `esteira/politica.py` | Cálculo dos acessos a partir de `dados/politica.json` e regra do e-mail |
| `esteira/sistemas.py` | Operações idempotentes nos quatro sistemas (conferir → escrever → repetir) |
| `esteira/auditoria.py` | Plugin do ADK que alimenta a trilha de auditoria |
| `esteira/armazem.py` | SQLite com a situação de cada pedido e a trilha (`var/esteira/pedidos.db`) |

`dados/`, `nimbus/` e `testes/` estão como no repositório base. Nada em
`esteira/` importa `nimbus`.

## Arquitetura

### O grafo do workflow

```mermaid
graph TD
    START --> receber_pedido --> consultar_diretorio --> interpretador["interpretador (LLM)"] --> conferir_pedido
    conferir_pedido -->|perguntar| perguntar_rh["perguntar_rh (RequestInput)"] --> receber_resposta_rh --> consultar_diretorio
    conferir_pedido -->|reinterpretar| consultar_diretorio
    conferir_pedido -->|admissao| aplicar_politica
    conferir_pedido -->|desligamento| planejar_desligamento

    aplicar_politica --> criar_email & criar_github & criar_chat & criar_nuvem & pedir_aprovacao
    pedir_aprovacao["pedir_aprovacao (RequestInput)"] --> registrar_decisao --> criar_sensiveis
    criar_email & criar_github & criar_chat & criar_nuvem & criar_sensiveis --> junta_admissao["junta_admissao (JoinNode)"] --> concluir_admissao

    planejar_desligamento --> revogar_email & revogar_github & revogar_chat & revogar_nuvem
    revogar_email & revogar_github & revogar_chat & revogar_nuvem --> junta_desligamento["junta_desligamento (JoinNode)"] --> concluir_desligamento
```

O grafo está em `esteira/workflow.py`, na variável `esteira`, no fim do arquivo.
Só `interpretador` chama o modelo. Todos os outros nós são funções Python
determinísticas.

### Os nós e o motivo de cada um

| Nó | Tipo | O que faz e por quê |
|---|---|---|
| `receber_pedido` | código | Guarda o texto original no estado da sessão. A conversa com o RH começa vazia. |
| `consultar_diretorio` | código + MCP | Lê `listar_times` e `listar_cargos` no servidor MCP e monta a entrada do agente (pedido original + perguntas e respostas). Com o diretório na instrução, o agente normaliza "engenheira de software plena" para `engenheiro-de-software`/`pleno` sem precisar chamar ferramenta. Menos chamadas ao modelo, e sem a resposta vazia que modelos menores às vezes devolvem depois de uma chamada de ferramenta. |
| `interpretador` | **agente LLM** | `Agent` com `output_schema=PedidoExtraido` (tipo, pessoa, time, cargo, nível). Só extrai o que está escrito e devolve `null` quando falta. `include_contents="none"`: tudo o que ele precisa está na instrução. Repetido pelo ADK em erro transitório da Gemini (`REPETIR_MODELO`). |
| `conferir_pedido` | código + MCP | Confere cada valor extraído no diretório, pelo MCP: `consultar_time`, `listar_cargos` (cargos e níveis) e, no desligamento, `consultar_colaborador`. Se falta dado ou ele não existe, roteia para `perguntar`. Se está tudo certo, roteia para `admissao` ou `desligamento`. Se a saída do agente não vale, roteia para `reinterpretar` (até 3 vezes). É código, e não o agente, que decide se o pedido está completo. |
| `perguntar_rh` | código, `RequestInput` | Pausa o workflow com a pergunta ao RH. Até aqui nada foi criado. |
| `receber_resposta_rh` | código | Recebe a resposta da pendência, acrescenta à conversa e volta para `consultar_diretorio` (laço). O agente relê o pedido inteiro com as respostas. |
| `aplicar_politica` | código | Calcula o e-mail (regra do nome) e a lista de acessos a partir de `dados/politica.json`, separando os sensíveis. |
| `criar_email`, `criar_github`, `criar_chat`, `criar_nuvem` | código, ramos paralelos | Um ramo por sistema. Cada um garante os acessos não sensíveis do seu sistema e é repetido pelo ADK (`RetryConfig`) enquanto o sistema falhar. |
| `pedir_aprovacao` | código, `RequestInput` | Ramo irmão dos quatro acima. Se houver acesso sensível, pausa **só este ramo** com a pendência de aprovação, que diz o gestor do time e os acessos em questão. Os ramos irmãos terminam de criar os não sensíveis enquanto isso. Sem sensíveis, segue direto. |
| `registrar_decisao` | código | Registra na trilha a decisão do gestor. |
| `criar_sensiveis` | código | Só cria os sensíveis com `{"aprovado": true}`. Com recusa, termina sem eles e sem erro. |
| `junta_admissao` | `JoinNode` | Espera os cinco ramos. O pedido só conclui quando todos terminam. |
| `concluir_admissao` / `concluir_desligamento` | código | Marca o pedido como `concluido`. |
| `planejar_desligamento` | código | Usa o e-mail do colaborador vindo do diretório e o escopo da política: todos os times do GitHub e canais que aparecem em qualquer bloco, inclusive os sensíveis. |
| `revogar_email`, `revogar_github`, `revogar_chat`, `revogar_nuvem` | código, ramos paralelos | Remove tudo o que a pessoa tem em cada sistema, um ramo por sistema, com repetição até concluir. |
| `junta_desligamento` | `JoinNode` | Espera os quatro ramos de revogação. |

### A API

`esteira/api.py` cria um `App` do ADK (o workflow e o `AuditoriaPlugin`) e um
`Runner` com `SqliteSessionService` (`var/esteira/sessoes.db`). Cada pedido é
uma sessão, com `session_id = pedido_id`.

- **`POST /pedidos`** cria a sessão e roda o workflow com o texto. A chamada
  devolve quando o workflow conclui ou para numa pendência.
- **`POST /pedidos/{id}/respostas`** consome a pendência aberta. Se o id não for
  o da pendência atual, devolve **409**. Depois retoma o workflow enviando ao
  `Runner` um `FunctionResponse` com `name="adk_request_input"` e
  `id=<id da pendência>`. É assim que um cliente fora do `adk web` responde a
  um `RequestInput`: o `Runner` acha a invocação pausada pelo id da chamada.
- **`GET /pedidos/{id}`** e **`GET /pedidos/{id}/trilha`** leem o SQLite
  (`var/esteira/pedidos.db`).

| Rota | Sucesso | Erros |
|---|---|---|
| `POST /pedidos` `{"texto": "..."}` | 201 + objeto do pedido | 422 corpo inválido |
| `POST /pedidos/{id}/respostas` `{"pendencia_id": "...", "resposta": {...}}` | 200 + objeto do pedido | 404 pedido inexistente, 409 pendência inexistente ou já respondida, 422 resposta fora do formato (`{"texto": ...}` ou `{"aprovado": bool}`) |
| `GET /pedidos/{id}` | 200 + objeto do pedido | 404 |
| `GET /pedidos/{id}/trilha` | 200 + lista `{horario, etapa, detalhe}` | 404 |

O objeto do pedido tem sempre os cinco campos:
- `pedido_id`;
- `situacao`: `aguardando_resposta`, `concluido` ou `falhou`;
- `pendencia`: `null`, ou um objeto com `id`, `tipo` (`dado_faltante` ou `aprovacao`) e `mensagem`. A de aprovação traz também `gestor` e `acessos_sensiveis`;
- `pedido`;
- `acessos`: `criados` e `revogados`, cada item com `sistema` e `recurso`.

### Por que esta divisão

- **Um agente só, sem ferramentas.** O trabalho do modelo é ler português. A
  consulta ao diretório é feita por código, via MCP, antes e depois do agente.
  Assim a conferência não depende de o modelo decidir chamar a ferramenta, e
  cada pedido custa uma chamada ao modelo por rodada de pergunta.
- **Pausa no ramo, não no workflow.** O `RequestInput` do ADK pausa só o ramo
  que o emitiu. A aprovação é um ramo irmão dos quatro sistemas, então os
  acessos não sensíveis já existem quando a API devolve `aguardando_resposta`.
- **Estado em dois SQLite.** A sessão do ADK guarda onde o grafo parou e as
  saídas dos nós já concluídos, e é isso que permite retomar depois de um
  reinício. O banco da esteira guarda o que a API devolve e a trilha.

## Garantias

### Garantia 1: quem decide acesso é a política

- **`esteira/politica.py`, `calcular_acessos(time, nivel)`**: soma `todos`,
  `por_time[time]` e `por_nivel[nivel]` de `dados/politica.json` (lido do
  disco em `carregar_politica`) e separa os sensíveis pelo bloco `sensiveis`.
- **`esteira/workflow.py`, nó `aplicar_politica`**: é o único lugar que monta a
  lista de acessos, a partir do `time` e do `nivel` que o `conferir_pedido` já
  validou no diretório. Os nós `criar_*` só executam `ctx.state["plano"]`.
- **Por que não depende do modelo:** o agente devolve só `PedidoExtraido`
  (tipo, pessoa, time, cargo, nível). Não existe campo de acesso no schema, e o
  agente não tem ferramenta nenhuma. Um time ou nível inventado não passa do
  `conferir_pedido`, que consulta o diretório pelo MCP. Mesmo que passasse,
  `calcular_acessos` recusa time ou nível fora da política.
- **Regra do e-mail** em `endereco_de_email`: primeiro nome e último
  sobrenome, minúsculos, sem acento.

### Garantia 2: nada sensível sem o gestor

- **`esteira/workflow.py`, nó `pedir_aprovacao`**: se o plano tem sensíveis,
  grava a pendência `aprovacao` e faz `yield RequestInput(...)`. A pendência
  traz o gestor do time, vindo do `consultar_time` do MCP, e a lista
  `acessos_sensiveis`.
- **Os não sensíveis não esperam:** no grafo, `pedir_aprovacao` é irmão de
  `criar_email`, `criar_github`, `criar_chat` e `criar_nuvem`. O ADK pausa só o
  ramo da aprovação, e o `JoinNode` `junta_admissao` espera os cinco ramos.
- **Nó `criar_sensiveis`**: só cria com `aprovado is True`. Com
  `{"aprovado": false}`, devolve sem criar, e o pedido conclui normalmente.
- **Sobrevive a reinício:** a sessão fica no `SqliteSessionService`
  (`esteira/api.py`, classe `Motor`), e a pendência fica em
  `var/esteira/pedidos.db`. Depois de reiniciar, a resposta é entregue como
  `FunctionResponse` para o id da pendência. O ADK reconstrói o grafo a partir
  dos eventos da sessão: os ramos que já tinham terminado não rodam de novo, e
  o `JoinNode` recebe as saídas deles da sessão.
- **Resposta repetida = 409, sem efeito:** `armazem.tomar_pendencia` consome a
  pendência de forma atômica antes de retomar o workflow. Com outro id, ou com
  a pendência já consumida, a API devolve 409 sem tocar no workflow.
- **Por que não depende do modelo:** a decisão de pedir aprovação vem do bloco
  `sensiveis` da política, e a de criar vem do booleano enviado pelo gestor.
  O modelo não participa de nenhuma das duas.

### Garantia 3: cada acesso acontece uma vez só

- **`esteira/sistemas.py`, função `_convergir`**: toda escrita é "conferir →
  escrever só se faltar → em 5xx, esperar e conferir de novo". A conferência é
  uma leitura (`GET`), e as falhas simuladas não afetam leituras. Se uma
  escrita respondeu 504 depois de gravar (`grava_e_falha`), a volta seguinte
  vê o acesso no `GET` e não escreve outra vez.
- **Por sistema:**
  - **e-mail** (`garantir_email`): `GET /email/contas` antes do `POST`. Um
    `409` conta como sucesso.
  - **GitHub** (`garantir_github`): `GET` dos membros antes do `PUT`.
  - **chat** (`garantir_chat`): `GET` do canal antes do `POST`. O `POST` leva
    `Idempotency-Key` estável (pedido + canal + e-mail), uma segunda proteção.
  - **nuvem** (`garantir_papel`): não tem chave de idempotência. O
    `GET /nuvem/papeis?email=` vem antes de cada `POST`, e nenhum `POST` é
    repetido sem uma nova conferência.
- **Segunda camada, no ADK:** os nós `criar_*`, `criar_sensiveis` e
  `revogar_*` têm `RetryConfig` (`REPETIR_SISTEMA` em `esteira/workflow.py`) para
  `SistemaInstavel`. Se uma operação esgota as tentativas dela, o ADK roda o
  nó de novo, e ele recomeça pela conferência.
- **Por que não depende do modelo:** é código puro. "Criar o repetido e limpar
  depois" não acontece, porque nenhuma escrita é feita sem antes ver, no
  próprio sistema, que o acesso falta. No ensaio do passo 8 o registro mostra
  3 respostas 503 do chat e 1 resposta 504 da nuvem (efeito `criado`), seguidas
  de conferências e de **nenhum** efeito `duplicado`.

### Garantia 4: os quatro sistemas em paralelo

- **`esteira/workflow.py`, arestas
  `(aplicar_politica, (criar_email, criar_github, criar_chat, criar_nuvem, pedir_aprovacao))`
  e `((...), junta_admissao, concluir_admissao)`**: fan-out em ramos paralelos e
  fan-in com `JoinNode`. Os nós são `async`, e o ADK os agenda como tarefas
  concorrentes.
- Dentro de cada ramo, os recursos do mesmo sistema também vão em paralelo
  (`sistemas.em_paralelo`, com `asyncio.gather`).
- **Resultado:** uma admissão sem falhas termina em cerca de 1,2 s de escritas
  (800 ms por escrita), em vez de 6 a 8 escritas em fila. No
  `GET /admin/registro`, as escritas de `email`, `github`, `chat` e `nuvem`
  começam no mesmo milissegundo e se sobrepõem.
- O desligamento usa o mesmo padrão: `planejar_desligamento` → quatro
  `revogar_*` → `junta_desligamento`.

### Garantia 5: desligamento não deixa sobra

- **`esteira/workflow.py`, `planejar_desligamento`**: o e-mail vem do
  colaborador no diretório (MCP, `consultar_colaborador`), nunca de
  texto livre. O escopo vem de `politica.escopo_desligamento()`: todos os times
  do GitHub e canais de todos os blocos, inclusive `sensiveis`.
- **`esteira/sistemas.py`, `revogar_email`, `revogar_github`, `revogar_chat` e
  `revogar_nuvem`**:
  - cada um só remove o que pertence a esse e-mail: `DELETE` do e-mail da
    pessoa, `DELETE` de membro com o e-mail dela, `DELETE` de canal com o
    e-mail dela;
  - na nuvem, remove por id apenas as atribuições cujo `email` é o dela,
    conferido de novo no código além do filtro do sistema;
  - `404`/`nao_encontrado` conta como já revogado.
- **Insiste até concluir:** com o mesmo `_convergir` e a mesma `RetryConfig`.
  Com o e-mail indisponível duas vezes (passo 10), o `DELETE` é repetido até a
  conferência mostrar a conta ausente.
- **Por que não depende do modelo:** o modelo só identifica quem sai, e o nome é
  conferido no diretório. O que revogar e de quem é decidido por código.

### Trilha de auditoria

`GET /pedidos/{id}/trilha` devolve, em ordem, itens `{horario, etapa, detalhe}`
gravados em `var/esteira/pedidos.db`. A trilha continua lá depois de reiniciar
a API.

| Etapa | Quem grava |
|---|---|
| `pedido_recebido`, `resposta_humana`, `workflow_pausado`, `no_concluido`, `erro` | `AuditoriaPlugin` (`esteira/auditoria.py`): callbacks `on_user_message_callback`, `on_event_callback` e `on_run_error_callback` do ADK |
| `pedido_extraido` (saída crua do agente), `pedido_estruturado` (conferido no diretório), `pergunta_ao_rh`, `resposta_do_rh` | nós `conferir_pedido`, `perguntar_rh` e `receber_resposta_rh` |
| `politica_aplicada`, `aprovacao_solicitada`, `decisao_do_gestor`, `revogacao_planejada`, `pedido_concluido` | nós do workflow |
| `chamada_sistema` (cada chamada, com método, caminho, status, resultado e resposta) | `sistemas._chamar` |

O pedido extraído é gravado pelo nó `conferir_pedido` porque a saída de um
agente com `output_schema` não chega ao plugin como saída de nó.

### Limitações do ADK encontradas e como foram contornadas

- **Responder a um `RequestInput` fora do `adk web`.** Não há rota pronta: a
  resposta é um `types.Part(function_response=FunctionResponse(id=<interrupt_id>, name="adk_request_input", response={...}))`
  enviado em `runner.run_async(new_message=...)`. Ver `Motor.responder` em
  `esteira/api.py`.
- **A saída do agente não aparece no plugin como saída de nó.** Por isso o nó
  seguinte (`conferir_pedido`) registra o pedido extraído na trilha.
- **`RetryConfig` não persiste a contagem entre retomadas** (o ADK avisa no
  log). Não afeta este fluxo: o reinício da API só acontece com o pedido
  parado numa pendência, e as escritas são idempotentes de qualquer forma.
- **Aviso `Dropping function responses with no matching function call`**: o
  ADK o emite quando o agente roda depois de uma retomada, porque o agente usa
  `include_contents="none"` e não recebe o histórico. É inofensivo.

## Como rodar

### Pré-requisitos

- Python 3.12+ e [uv](https://docs.astral.sh/uv/).
- Uma chave da Gemini API, criada no [Google AI Studio](https://aistudio.google.com/apikey).
- Portas livres: 8000 (esteira), 8100 (sistemas) e 8765 (diretório).

### Variáveis do `.env`

```bash
cp .env.example .env   # o .env fica fora do Git
```

| Variável | Obrigatória | Padrão | Para quê |
|---|---|---|---|
| `GOOGLE_API_KEY` | sim | — | chave da Gemini API (AI Studio) |
| `GOOGLE_GENAI_USE_VERTEXAI` | não | `FALSE` | usa a Gemini API, e não a Vertex AI |
| `GEMINI_MODEL` | não | `gemini-2.5-flash` | modelo do agente `interpretador` |
| `NIMBUS_SISTEMAS_URL` | não | `http://localhost:8100` | sistemas simulados |
| `NIMBUS_DIRETORIO_URL` | não | `http://localhost:8765/mcp` | diretório (MCP) |
| `ESTEIRA_PORTA` | não | `8000` | porta da API |
| `ESTEIRA_ESTADO` | não | `var/esteira` | pasta dos SQLite (sessões, pedidos e trilha) |

### Subir

Da raiz do projeto, cada comando num terminal:

```bash
uv sync

uv run nimbus-sistemas     # terminal 1: sistemas simulados em http://localhost:8100
uv run nimbus-diretorio    # terminal 2: diretório MCP em http://localhost:8765/mcp
uv run esteira-api         # terminal 3: esta API em http://localhost:8000
```

Para reiniciar a API, use Ctrl+C no terminal 3 e rode `uv run esteira-api` de
novo. Pedidos parados numa pendência continuam de onde estavam. Para começar
do zero, apague `var/esteira/` com a API parada.

### Exemplo

```bash
curl -s -X POST localhost:8000/pedidos -H 'content-type: application/json' \
  -d '{"texto": "Admissão do Tiago Prado, engenheiro de software sênior no time de Plataforma."}'
# -> 201, situacao "aguardando_resposta", pendencia {"id": "aprovacao-...", "tipo": "aprovacao", "gestor": {"nome": "Sofia Arantes", ...}}

curl -s -X POST localhost:8000/pedidos/<pedido_id>/respostas -H 'content-type: application/json' \
  -d '{"pendencia_id": "aprovacao-...", "resposta": {"aprovado": true}}'
# -> 200, situacao "concluido"

uv run nimbus-verificar --pessoa tiago.prado@nimbus.dev --time plataforma --cargo engenheiro-de-software --nivel senior
curl -s localhost:8000/pedidos/<pedido_id>/trilha
```
