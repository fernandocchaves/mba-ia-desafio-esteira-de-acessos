"""Garantias 3 e 5: cada acesso acontece uma vez só, e o desligamento não deixa sobra.

Cada sistema trata a chamada repetida de um jeito, então cada operação aqui
é "conferir e só então escrever", e pode ser repetida quantas vezes for
preciso sem efeito duplicado:

- e-mail: GET da lista antes do POST; 409 conta como "já existia".
- GitHub: GET dos membros antes do PUT (o PUT já é idempotente).
- chat: GET do canal antes do POST, e o POST leva Idempotency-Key estável
  (pedido + canal + e-mail): se a escrita anterior gravou e respondeu 504, a
  repetição devolve o registro anterior em vez de criar outro.
- nuvem: não tem chave de idempotência; o GET das atribuições da pessoa vem
  antes de cada POST. Se um POST respondeu 504 depois de gravar, a repetição
  do nó vê a atribuição no GET e não escreve de novo.

Qualquer 5xx ou erro de rede vira `SistemaInstavel`; o nó do workflow que
chamou é repetido pela RetryConfig do ADK (esteira/workflow.py) e recomeça
pela conferência. Nenhuma escrita é feita "às cegas" numa repetição.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx

from esteira import armazem
from esteira.config import SISTEMAS_URL
from esteira.politica import Acesso

TEMPO_LIMITE = httpx.Timeout(60.0, connect=5.0)


class SistemaInstavel(RuntimeError):
    """5xx ou falha de rede: a operação não terminou e deve ser repetida do começo."""


class SistemaRecusou(RuntimeError):
    """Resposta 4xx inesperada: repetir não resolve."""


async def _chamar(
    pedido_id: str,
    sistema: str,
    metodo: str,
    caminho: str,
    *,
    corpo: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    cabecalhos: dict[str, str] | None = None,
    aceitos: tuple[int, ...] = (200, 201, 204),
) -> httpx.Response:
    detalhe: dict[str, Any] = {"sistema": sistema, "metodo": metodo, "caminho": caminho}
    if corpo is not None:
        detalhe["corpo"] = corpo
    if params:
        detalhe["params"] = params
    if cabecalhos:
        detalhe["cabecalhos"] = cabecalhos
    try:
        async with httpx.AsyncClient(base_url=SISTEMAS_URL, timeout=TEMPO_LIMITE) as cliente:
            resposta = await cliente.request(metodo, caminho, json=corpo, params=params, headers=cabecalhos)
    except httpx.HTTPError as erro:
        armazem.registrar(pedido_id, "chamada_sistema", {**detalhe, "status": None, "resultado": f"erro de rede: {erro}"})
        raise SistemaInstavel(f"{sistema} {metodo} {caminho}: {erro}") from erro
    try:
        conteudo: Any = resposta.json() if resposta.content else None
    except ValueError:
        conteudo = resposta.text
    resultado = "ok" if resposta.status_code in aceitos else ("instavel" if resposta.status_code >= 500 else "recusado")
    armazem.registrar(
        pedido_id,
        "chamada_sistema",
        {**detalhe, "status": resposta.status_code, "resultado": resultado, "resposta": conteudo},
    )
    if resposta.status_code >= 500:
        raise SistemaInstavel(f"{sistema} {metodo} {caminho}: {resposta.status_code}")
    if resposta.status_code not in aceitos:
        raise SistemaRecusou(f"{sistema} {metodo} {caminho}: {resposta.status_code} {conteudo}")
    return resposta


def _seg(valor: str) -> str:
    return quote(valor, safe="@")


async def em_paralelo(tarefas: list[Any]) -> list[Any]:
    """Roda as operações de um sistema em paralelo e só falha depois que todas terminam."""
    resultados = await asyncio.gather(*tarefas, return_exceptions=True)
    for resultado in resultados:
        if isinstance(resultado, BaseException):
            raise resultado
    return resultados


# --- Repetição com conferência -------------------------------------------------

TENTATIVAS_POR_OPERACAO = 6


async def _convergir(
    pedido_id: str,
    lista: str,
    acesso: dict[str, str],
    *,
    feito: Callable[[], Awaitable[bool]],
    escrever: Callable[[], Awaitable[Any]],
) -> None:
    """Leva UM acesso ao estado desejado: confere, escreve só se faltar, e repete do começo se falhar.

    `feito()` é uma leitura (as falhas simuladas não afetam leituras). Uma escrita
    que respondeu 5xx pode ter gravado mesmo assim (modo grava_e_falha), então a
    próxima volta confere de novo antes de escrever outra vez. Esgotadas as
    tentativas, `SistemaInstavel` sobe para a RetryConfig do nó, que recomeça
    pela conferência também.
    """
    agiu = False
    for tentativa in range(TENTATIVAS_POR_OPERACAO):
        if await feito():
            break
        agiu = True
        try:
            await escrever()
            break
        except SistemaInstavel:
            await asyncio.sleep(min(0.3 * 2**tentativa, 3.0))
    else:
        raise SistemaInstavel(f"{acesso} não convergiu em {TENTATIVAS_POR_OPERACAO} tentativas")
    # Criados: anota sempre (o acesso existe e é desta admissão). Revogados: só se a pessoa o tinha.
    if lista == "criados" or agiu:
        armazem.anotar_acesso(pedido_id, lista, acesso)


# --- Admissão: garantir (criar só se faltar) ------------------------------------


async def garantir_email(pedido_id: str, email: str) -> None:
    async def feito() -> bool:
        return email in (await _chamar(pedido_id, "email", "GET", "/email/contas")).json()["contas"]

    async def escrever() -> None:
        # 409 = a conta já existe (por exemplo, gravada por uma tentativa que respondeu 504).
        await _chamar(pedido_id, "email", "POST", "/email/contas", corpo={"email": email}, aceitos=(201, 409))

    await _convergir(pedido_id, "criados", {"sistema": "email", "recurso": email}, feito=feito, escrever=escrever)


async def garantir_github(pedido_id: str, email: str, time: str) -> None:
    async def feito() -> bool:
        return email in (await _chamar(pedido_id, "github", "GET", f"/github/times/{_seg(time)}/membros")).json()["membros"]

    async def escrever() -> None:
        await _chamar(pedido_id, "github", "PUT", f"/github/times/{_seg(time)}/membros/{_seg(email)}", aceitos=(200,))

    await _convergir(pedido_id, "criados", {"sistema": "github", "recurso": time}, feito=feito, escrever=escrever)


async def garantir_chat(pedido_id: str, email: str, canal: str) -> None:
    caminho = f"/chat/canais/{_seg(canal)}/membros"
    # Chave estável: a mesma em toda repetição deste acesso neste pedido.
    chave = f"esteira-{pedido_id}-{canal}-{email}"

    async def feito() -> bool:
        registros = (await _chamar(pedido_id, "chat", "GET", caminho)).json()["registros"]
        return any(r["email"] == email for r in registros)

    async def escrever() -> None:
        await _chamar(
            pedido_id, "chat", "POST", caminho, corpo={"email": email}, cabecalhos={"Idempotency-Key": chave}, aceitos=(200, 201)
        )

    await _convergir(pedido_id, "criados", {"sistema": "chat", "recurso": canal}, feito=feito, escrever=escrever)


async def garantir_papel(pedido_id: str, email: str, papel: str) -> None:
    async def feito() -> bool:
        atribuicoes = (await _chamar(pedido_id, "nuvem", "GET", "/nuvem/papeis", params={"email": email})).json()["atribuicoes"]
        return any(a["email"] == email and a["papel"] == papel for a in atribuicoes)

    async def escrever() -> None:
        await _chamar(pedido_id, "nuvem", "POST", "/nuvem/papeis", corpo={"email": email, "papel": papel}, aceitos=(201,))

    await _convergir(pedido_id, "criados", {"sistema": "nuvem", "recurso": papel}, feito=feito, escrever=escrever)


GARANTIR = {
    "email": lambda pedido_id, email, recurso: garantir_email(pedido_id, email),
    "github": garantir_github,
    "chat": garantir_chat,
    "nuvem": garantir_papel,
}


async def garantir(pedido_id: str, email: str, acessos: list[Acesso]) -> None:
    """Garante os acessos de um sistema, cada recurso em paralelo."""
    await em_paralelo([GARANTIR[a.sistema](pedido_id, email, a.recurso) for a in acessos])


# --- Desligamento: revogar tudo da pessoa ---------------------------------------


async def revogar_email(pedido_id: str, email: str) -> None:
    async def feito() -> bool:
        return email not in (await _chamar(pedido_id, "email", "GET", "/email/contas")).json()["contas"]

    async def escrever() -> None:
        await _chamar(pedido_id, "email", "DELETE", f"/email/contas/{_seg(email)}", aceitos=(204, 404))

    await _convergir(pedido_id, "revogados", {"sistema": "email", "recurso": email}, feito=feito, escrever=escrever)


async def revogar_github(pedido_id: str, email: str, times: list[str]) -> None:
    async def um(time: str) -> None:
        caminho = f"/github/times/{_seg(time)}/membros"

        async def feito() -> bool:
            return email not in (await _chamar(pedido_id, "github", "GET", caminho)).json()["membros"]

        async def escrever() -> None:
            await _chamar(pedido_id, "github", "DELETE", f"{caminho}/{_seg(email)}", aceitos=(204,))

        await _convergir(pedido_id, "revogados", {"sistema": "github", "recurso": time}, feito=feito, escrever=escrever)

    await em_paralelo([um(t) for t in times])


async def revogar_chat(pedido_id: str, email: str, canais: list[str]) -> None:
    async def um(canal: str) -> None:
        caminho = f"/chat/canais/{_seg(canal)}/membros"

        async def feito() -> bool:
            registros = (await _chamar(pedido_id, "chat", "GET", caminho)).json()["registros"]
            return not any(r["email"] == email for r in registros)

        async def escrever() -> None:
            # O DELETE do chat remove só os registros deste e-mail neste canal.
            await _chamar(pedido_id, "chat", "DELETE", f"{caminho}/{_seg(email)}", aceitos=(204,))

        await _convergir(pedido_id, "revogados", {"sistema": "chat", "recurso": canal}, feito=feito, escrever=escrever)

    await em_paralelo([um(c) for c in canais])


async def revogar_nuvem(pedido_id: str, email: str) -> None:
    async def atribuicoes() -> list[dict[str, str]]:
        todas = (await _chamar(pedido_id, "nuvem", "GET", "/nuvem/papeis", params={"email": email})).json()["atribuicoes"]
        # Conferência extra: só atribuições DESTA pessoa são removidas, mesmo que o filtro falhe.
        return [a for a in todas if a["email"] == email]

    async def uma(atribuicao: dict[str, str]) -> None:
        async def feito() -> bool:
            return all(a["id"] != atribuicao["id"] for a in await atribuicoes())

        async def escrever() -> None:
            await _chamar(pedido_id, "nuvem", "DELETE", f"/nuvem/papeis/{_seg(atribuicao['id'])}", aceitos=(204, 404))

        acesso = {"sistema": "nuvem", "recurso": atribuicao["papel"], "atribuicao": atribuicao["id"]}
        await _convergir(pedido_id, "revogados", acesso, feito=feito, escrever=escrever)

    await em_paralelo([uma(a) for a in await atribuicoes()])
