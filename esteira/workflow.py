"""O workflow (grafo do ADK 2) da esteira de acessos.

    START -> receber_pedido -> consultar_diretorio -> interpretador (LLM) -> conferir_pedido
    conferir_pedido --perguntar-->     perguntar_rh -> receber_resposta_rh -> consultar_diretorio (laço)
    conferir_pedido --reinterpretar--> consultar_diretorio
    conferir_pedido --admissao-->      aplicar_politica -> (criar_email, criar_github, criar_chat, criar_nuvem,
                                                            pedir_aprovacao -> registrar_decisao -> criar_sensiveis)
                                        -> junta_admissao -> concluir_admissao
    conferir_pedido --desligamento-->  planejar_desligamento -> (revogar_email, revogar_github, revogar_chat,
                                                                 revogar_nuvem) -> junta_desligamento
                                        -> concluir_desligamento

Só `interpretador` usa o modelo. Todo o resto é nó de código determinístico.
"""

import uuid
from typing import Any

from google.adk import Context, Event, Workflow
from google.adk.events import RequestInput
from google.adk.workflow import JoinNode, RetryConfig, node

from esteira import armazem, diretorio, sistemas
from esteira.agente import PedidoExtraido, interpretador
from esteira.politica import PlanoDeAcessos, calcular_acessos, endereco_de_email, escopo_desligamento

# Garantia 3 / 5: os nós que escrevem nos sistemas são repetidos pelo ADK enquanto um
# sistema estiver fora do ar. Cada repetição recomeça pela conferência (esteira/sistemas.py),
# então repetir nunca duplica. O limite só existe para não girar para sempre se um sistema
# morrer de vez: ~30 tentativas com espera de até 5 s, além das repetições por operação.
REPETIR_SISTEMA = RetryConfig(
    max_attempts=30,
    initial_delay=0.5,
    max_delay=5.0,
    backoff_factor=2.0,
    jitter=0.2,
    exceptions=[sistemas.SistemaInstavel, diretorio.DiretorioIndisponivel],
)
REPETIR_DIRETORIO = RetryConfig(max_attempts=5, initial_delay=1.0, exceptions=[diretorio.DiretorioIndisponivel])
# Erros transitórios do Gemini (429/503) não derrubam o pedido de primeira.
REPETIR_MODELO = RetryConfig(max_attempts=4, initial_delay=3.0, max_delay=20.0)
MAX_REINTERPRETACOES = 3


def _pedido_id(ctx: Context) -> str:
    return ctx.session.id


# --- Entrada e interpretação -----------------------------------------------------


def receber_pedido(ctx: Context, node_input: str) -> None:
    ctx.state["texto"] = node_input
    ctx.state["conversa"] = []
    ctx.state["reinterpretacoes"] = 0


@node(retry_config=REPETIR_DIRETORIO)
async def consultar_diretorio(ctx: Context) -> None:
    """Lê times, cargos e níveis pelo MCP para a instrução do agente e monta a entrada dele."""
    times = await diretorio.listar_times()
    cargos = await diretorio.listar_cargos()
    ctx.state["times_diretorio"] = "; ".join(f"{t['id']}: {t['nome']}" for t in times)
    ctx.state["cargos_diretorio"] = "; ".join(f"{c['id']}: {c['nome']}" for c in cargos["cargos"])
    ctx.state["niveis_diretorio"] = ", ".join(cargos["niveis"])
    linhas = [f"Pedido do RH: {ctx.state['texto']}"]
    for troca in ctx.state.get("conversa", []):
        linhas.append(f"Pergunta ao RH: {troca['pergunta']}")
        linhas.append(f"Resposta do RH: {troca['resposta']}")
    ctx.state["entrada"] = "\n".join(linhas)


def _cargo_do_diretorio(valor: str, cargos: list[dict[str, str]]) -> str | None:
    procurado = diretorio.normalizar(valor)
    for cargo in cargos:
        if procurado in (diretorio.normalizar(cargo["id"]), diretorio.normalizar(cargo["nome"])):
            return cargo["id"]
    return None


def _nivel_do_diretorio(valor: str, niveis: list[str]) -> str | None:
    procurado = diretorio.normalizar(valor)
    return next((n for n in niveis if diretorio.normalizar(n) == procurado), None)


@node(retry_config=REPETIR_DIRETORIO)
async def conferir_pedido(ctx: Context):
    """Confere no diretório (MCP) tudo o que o agente extraiu. Faltou ou não existe: pergunta ao RH."""
    pedido_id = _pedido_id(ctx)
    bruto = ctx.state.get("extraido")
    try:
        extraido = PedidoExtraido.model_validate(bruto)
    except Exception:  # resposta vazia ou fora do schema
        armazem.registrar(pedido_id, "extracao_invalida", {"saida_do_agente": bruto})
        tentativas = ctx.state.get("reinterpretacoes", 0) + 1
        ctx.state["reinterpretacoes"] = tentativas
        if tentativas > MAX_REINTERPRETACOES:
            raise RuntimeError("o agente não devolveu um pedido estruturado válido")
        yield Event(route="reinterpretar")
        return
    armazem.registrar(pedido_id, "pedido_extraido", extraido.model_dump())

    faltas: list[str] = []
    pessoa = (extraido.pessoa or "").strip()
    estruturado: dict[str, Any] = {"tipo": extraido.tipo, "pessoa": pessoa or None}

    if extraido.tipo is None:
        faltas.append("O pedido é de admissão ou de desligamento?")
    if not pessoa or len(pessoa.split()) < 2:
        faltas.append("Qual é o nome completo (nome e sobrenome) da pessoa?")

    if extraido.tipo == "desligamento" and pessoa:
        colaborador = await diretorio.consultar_colaborador(pessoa)
        if colaborador is None or colaborador.get("situacao") != "ativo":
            faltas.append(f'Não encontrei "{pessoa}" entre os colaboradores ativos. Qual é o nome completo ou o e-mail da pessoa?')
        else:
            estruturado.update(pessoa=colaborador["nome"], email=colaborador["email"], time=colaborador["time"])

    if extraido.tipo == "admissao":
        quem = pessoa or "a pessoa"
        tabela = await diretorio.listar_cargos()
        estruturado.update(time=None, cargo=None, nivel=None)
        if not extraido.time:
            faltas.append(f"Qual é o time de {quem}?")
        else:
            time = await diretorio.consultar_time(extraido.time)
            if time is None:
                nomes = ", ".join(t["nome"] for t in await diretorio.listar_times())
                faltas.append(f'O time "{extraido.time}" não existe no diretório. Qual é o time de {quem}? Times: {nomes}.')
            else:
                estruturado["time"] = time["id"]
                ctx.state["gestor"] = time["gestor"]
                ctx.state["nome_time"] = time["nome"]
        if not extraido.cargo:
            faltas.append(f"Qual é o cargo de {quem}?")
        else:
            cargo = _cargo_do_diretorio(extraido.cargo, tabela["cargos"])
            if cargo is None:
                nomes = ", ".join(c["nome"] for c in tabela["cargos"])
                faltas.append(f'O cargo "{extraido.cargo}" não existe no diretório. Qual é o cargo de {quem}? Cargos: {nomes}.')
            estruturado["cargo"] = cargo
        if not extraido.nivel:
            faltas.append(f"Qual é o nível de {quem} (júnior, pleno ou sênior)?")
        else:
            nivel = _nivel_do_diretorio(extraido.nivel, tabela["niveis"])
            if nivel is None:
                faltas.append(f'O nível "{extraido.nivel}" não existe. Qual é o nível de {quem} ({", ".join(tabela["niveis"])})?')
            estruturado["nivel"] = nivel

    armazem.definir(pedido_id, pedido={k: v for k, v in estruturado.items() if k != "email"})
    if faltas:
        ctx.state["pergunta"] = " ".join(faltas)
        yield Event(route="perguntar")
        return
    ctx.state["pedido"] = estruturado
    armazem.registrar(pedido_id, "pedido_estruturado", estruturado)
    yield Event(route=extraido.tipo)


def perguntar_rh(ctx: Context):
    """Para o fluxo e pergunta ao RH. Nada foi criado até aqui."""
    pendencia = {"id": f"rh-{uuid.uuid4().hex[:12]}", "tipo": "dado_faltante", "mensagem": ctx.state["pergunta"]}
    armazem.definir(_pedido_id(ctx), pendencia=pendencia, situacao="aguardando_resposta")
    armazem.registrar(_pedido_id(ctx), "pergunta_ao_rh", pendencia)
    yield RequestInput(interrupt_id=pendencia["id"], message=pendencia["mensagem"], payload=pendencia)


def receber_resposta_rh(ctx: Context, node_input: Any) -> None:
    resposta = node_input.get("texto", "") if isinstance(node_input, dict) else str(node_input)
    armazem.registrar(_pedido_id(ctx), "resposta_do_rh", {"pergunta": ctx.state["pergunta"], "resposta": resposta})
    ctx.state["conversa"] = [*ctx.state.get("conversa", []), {"pergunta": ctx.state["pergunta"], "resposta": resposta}]
    ctx.state["reinterpretacoes"] = 0


# --- Admissão ----------------------------------------------------------------------


def aplicar_politica(ctx: Context) -> None:
    """Garantia 1: acessos = política(time, nível), em código. O modelo não entra aqui."""
    pedido = ctx.state["pedido"]
    email = endereco_de_email(pedido["pessoa"])
    plano = calcular_acessos(pedido["time"], pedido["nivel"])
    ctx.state["email"] = email
    ctx.state["plano"] = plano.como_dict()
    armazem.registrar(_pedido_id(ctx), "politica_aplicada", {"email": email, **plano.como_dict()})


def _plano(ctx: Context) -> PlanoDeAcessos:
    return PlanoDeAcessos.de_dict(ctx.state["plano"])


async def _criar(ctx: Context, sistema: str) -> list[str]:
    acessos = _plano(ctx).do_sistema(sistema)
    await sistemas.garantir(_pedido_id(ctx), ctx.state["email"], acessos)
    return [a.recurso for a in acessos]


@node(retry_config=REPETIR_SISTEMA)
async def criar_email(ctx: Context) -> list[str]:
    return await _criar(ctx, "email")


@node(retry_config=REPETIR_SISTEMA)
async def criar_github(ctx: Context) -> list[str]:
    return await _criar(ctx, "github")


@node(retry_config=REPETIR_SISTEMA)
async def criar_chat(ctx: Context) -> list[str]:
    return await _criar(ctx, "chat")


@node(retry_config=REPETIR_SISTEMA)
async def criar_nuvem(ctx: Context) -> list[str]:
    return await _criar(ctx, "nuvem")


def pedir_aprovacao(ctx: Context):
    """Garantia 2: sensíveis esperam o gestor do time. Só este ramo pausa; os irmãos seguem."""
    sensiveis = _plano(ctx).sensiveis
    if not sensiveis:
        yield {"aprovado": None}
        return
    gestor = ctx.state["gestor"]
    pedido = ctx.state["pedido"]
    lista = [a.como_dict() for a in sensiveis]
    descricao = ", ".join(f"{a.sistema}: {a.recurso}" for a in sensiveis)
    pendencia = {
        "id": f"aprovacao-{uuid.uuid4().hex[:12]}",
        "tipo": "aprovacao",
        "mensagem": (
            f"{gestor['nome']}, gestor(a) do time {ctx.state['nome_time']}, aprova os acessos sensíveis "
            f"de {pedido['pessoa']} ({descricao})? Responda {{\"aprovado\": true}} ou {{\"aprovado\": false}}."
        ),
        "gestor": gestor,
        "acessos_sensiveis": lista,
    }
    armazem.definir(_pedido_id(ctx), pendencia=pendencia, situacao="aguardando_resposta")
    armazem.registrar(_pedido_id(ctx), "aprovacao_solicitada", pendencia)
    yield RequestInput(interrupt_id=pendencia["id"], message=pendencia["mensagem"], payload=pendencia)


def registrar_decisao(ctx: Context, node_input: Any) -> dict[str, Any]:
    aprovado = node_input.get("aprovado") if isinstance(node_input, dict) else None
    if aprovado is not None:
        armazem.registrar(
            _pedido_id(ctx),
            "decisao_do_gestor",
            {"gestor": ctx.state["gestor"], "aprovado": aprovado, "acessos_sensiveis": ctx.state["plano"]["sensiveis"]},
        )
    return {"aprovado": aprovado}


@node(retry_config=REPETIR_SISTEMA)
async def criar_sensiveis(ctx: Context, node_input: dict[str, Any]) -> list[str]:
    """Só cria os sensíveis com aprovação explícita. Recusa: termina sem eles, sem erro."""
    if node_input.get("aprovado") is not True:
        return []
    plano = _plano(ctx)
    por_sistema = [plano.do_sistema(s, sensiveis=True) for s in sistemas_com_sensiveis(plano)]
    await sistemas.em_paralelo([sistemas.garantir(_pedido_id(ctx), ctx.state["email"], lista) for lista in por_sistema])
    return [a.recurso for a in plano.sensiveis]


def sistemas_com_sensiveis(plano: PlanoDeAcessos) -> list[str]:
    return sorted({a.sistema for a in plano.sensiveis})


def concluir_admissao(ctx: Context, node_input: dict[str, Any]) -> None:
    pedido_id = _pedido_id(ctx)
    armazem.definir(pedido_id, situacao="concluido", pendencia=None)
    armazem.registrar(pedido_id, "pedido_concluido", {"acessos": armazem.ler_pedido(pedido_id)["criados"]})


# --- Desligamento -------------------------------------------------------------------


def planejar_desligamento(ctx: Context) -> None:
    pedido = ctx.state["pedido"]
    ctx.state["email"] = pedido["email"]
    ctx.state["escopo"] = escopo_desligamento()
    armazem.registrar(_pedido_id(ctx), "revogacao_planejada", {"email": pedido["email"], **ctx.state["escopo"]})


@node(retry_config=REPETIR_SISTEMA)
async def revogar_email(ctx: Context) -> str:
    await sistemas.revogar_email(_pedido_id(ctx), ctx.state["email"])
    return "ok"


@node(retry_config=REPETIR_SISTEMA)
async def revogar_github(ctx: Context) -> str:
    await sistemas.revogar_github(_pedido_id(ctx), ctx.state["email"], ctx.state["escopo"]["times_github"])
    return "ok"


@node(retry_config=REPETIR_SISTEMA)
async def revogar_chat(ctx: Context) -> str:
    await sistemas.revogar_chat(_pedido_id(ctx), ctx.state["email"], ctx.state["escopo"]["canais"])
    return "ok"


@node(retry_config=REPETIR_SISTEMA)
async def revogar_nuvem(ctx: Context) -> str:
    await sistemas.revogar_nuvem(_pedido_id(ctx), ctx.state["email"])
    return "ok"


def concluir_desligamento(ctx: Context, node_input: dict[str, Any]) -> None:
    pedido_id = _pedido_id(ctx)
    armazem.definir(pedido_id, situacao="concluido", pendencia=None)
    armazem.registrar(pedido_id, "pedido_concluido", {"revogados": armazem.ler_pedido(pedido_id)["revogados"]})


# --- Grafo -----------------------------------------------------------------------------

interpretar = node(interpretador, retry_config=REPETIR_MODELO)
junta_admissao = JoinNode(name="junta_admissao")
junta_desligamento = JoinNode(name="junta_desligamento")

esteira = Workflow(
    name="esteira_de_acessos",
    edges=[
        ("START", receber_pedido, consultar_diretorio, interpretar, conferir_pedido),
        (
            conferir_pedido,
            {
                "perguntar": perguntar_rh,
                "reinterpretar": consultar_diretorio,
                "admissao": aplicar_politica,
                "desligamento": planejar_desligamento,
            },
        ),
        (perguntar_rh, receber_resposta_rh, consultar_diretorio),
        # Garantia 4: os quatro sistemas em ramos paralelos, mais o ramo da aprovação.
        (aplicar_politica, (criar_email, criar_github, criar_chat, criar_nuvem, pedir_aprovacao)),
        (pedir_aprovacao, registrar_decisao, criar_sensiveis),
        ((criar_email, criar_github, criar_chat, criar_nuvem, criar_sensiveis), junta_admissao, concluir_admissao),
        # Garantia 5: revogação nos quatro sistemas, também em paralelo.
        (planejar_desligamento, (revogar_email, revogar_github, revogar_chat, revogar_nuvem)),
        ((revogar_email, revogar_github, revogar_chat, revogar_nuvem), junta_desligamento, concluir_desligamento),
    ],
)
