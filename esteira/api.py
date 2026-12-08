"""API da esteira de acessos (contrato do enunciado) sobre o Runner do ADK.

Cada pedido é uma sessão do ADK (session_id = pedido_id) guardada em SQLite.
Uma chamada só devolve quando o workflow termina ou para esperando uma resposta
humana. A resposta a uma pendência retoma o workflow com um FunctionResponse
para o `adk_request_input` pendente, inclusive depois de reiniciar a API.
"""

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import BaseModel, Field

from esteira import armazem
from esteira.auditoria import PEDIDO_DE_INPUT, AuditoriaPlugin
from esteira.config import API_HOST, API_PORTA, BANCO_SESSOES
from esteira.workflow import esteira

NOME_APP = "esteira_de_acessos"
USUARIO = "rh"
log = logging.getLogger("esteira")


class NovoPedido(BaseModel):
    texto: str = Field(min_length=1)


class Resposta(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


class Motor:
    """Runner + sessões persistentes. Um pedido por vez (o avaliador abre um por vez)."""

    def __init__(self) -> None:
        BANCO_SESSOES.parent.mkdir(parents=True, exist_ok=True)
        self.sessoes = SqliteSessionService(str(BANCO_SESSOES))
        self.runner = Runner(
            app=App(name=NOME_APP, root_agent=esteira, plugins=[AuditoriaPlugin()]),
            session_service=self.sessoes,
        )
        self.trava = asyncio.Lock()

    async def executar(self, pedido_id: str, mensagem: types.Content) -> None:
        try:
            async for _ in self.runner.run_async(user_id=USUARIO, session_id=pedido_id, new_message=mensagem):
                pass
        except Exception as erro:  # o pedido termina como "falhou", com o motivo na trilha
            log.exception("pedido %s falhou", pedido_id)
            armazem.registrar(pedido_id, "erro", {"tipo": type(erro).__name__, "mensagem": str(erro)})
            armazem.definir(pedido_id, situacao="falhou", pendencia=None)
            return
        pedido = armazem.ler_pedido(pedido_id)
        if pedido["situacao"] == "aguardando_resposta" and pedido["pendencia"]:
            return
        if pedido["situacao"] != "concluido":
            armazem.registrar(pedido_id, "erro", {"mensagem": "o workflow terminou sem concluir nem pausar"})
            armazem.definir(pedido_id, situacao="falhou", pendencia=None)

    async def abrir(self, texto: str) -> str:
        pedido_id = str(uuid.uuid4())
        async with self.trava:
            armazem.criar_pedido(pedido_id, texto)
            await self.sessoes.create_session(app_name=NOME_APP, user_id=USUARIO, session_id=pedido_id)
            await self.executar(pedido_id, types.Content(role="user", parts=[types.Part(text=texto)]))
        return pedido_id

    async def responder(self, pedido_id: str, pendencia_id: str, resposta: dict[str, Any]) -> None:
        async with self.trava:
            pendencia = armazem.tomar_pendencia(pedido_id, pendencia_id)
            if pendencia is None:
                raise HTTPException(409, {"erro": "não existe pendência com esse id nesse pedido"})
            erro = _validar_resposta(pendencia["tipo"], resposta)
            if erro:
                armazem.devolver_pendencia(pedido_id, pendencia)
                raise HTTPException(422, {"erro": erro})
            parte = types.Part(
                function_response=types.FunctionResponse(id=pendencia_id, name=PEDIDO_DE_INPUT, response=resposta)
            )
            await self.executar(pedido_id, types.Content(role="user", parts=[parte]))


def _validar_resposta(tipo: str, resposta: dict[str, Any]) -> str | None:
    if tipo == "aprovacao":
        if not isinstance(resposta.get("aprovado"), bool):
            return 'a resposta de uma aprovação é {"aprovado": true} ou {"aprovado": false}'
    elif not isinstance(resposta.get("texto"), str) or not resposta["texto"].strip():
        return 'a resposta a um dado faltante é {"texto": "..."}'
    return None


def objeto(pedido_id: str) -> dict[str, Any]:
    pedido = armazem.ler_pedido(pedido_id)
    if pedido is None:
        raise HTTPException(404, {"erro": "pedido não encontrado"})
    return {
        "pedido_id": pedido["id"],
        "situacao": pedido["situacao"],
        "pendencia": pedido["pendencia"],
        "pedido": pedido["pedido"],
        "acessos": {"criados": pedido["criados"], "revogados": pedido["revogados"]},
    }


@asynccontextmanager
async def ciclo(app: FastAPI):
    app.state.motor = Motor()
    yield


app = FastAPI(title="Esteira de acessos da Nimbus", lifespan=ciclo)


@app.exception_handler(HTTPException)
async def erro_http(_, erro: HTTPException) -> JSONResponse:
    conteudo = erro.detail if isinstance(erro.detail, dict) else {"erro": erro.detail}
    return JSONResponse(status_code=erro.status_code, content=conteudo)


@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: NovoPedido) -> dict[str, Any]:
    pedido_id = await app.state.motor.abrir(corpo.texto)
    return objeto(pedido_id)


@app.post("/pedidos/{pedido_id}/respostas")
async def responder_pendencia(pedido_id: str, corpo: Resposta) -> dict[str, Any]:
    objeto(pedido_id)  # 404 antes de 409
    await app.state.motor.responder(pedido_id, corpo.pendencia_id, corpo.resposta)
    return objeto(pedido_id)


@app.get("/pedidos/{pedido_id}")
async def consultar_pedido(pedido_id: str) -> dict[str, Any]:
    return objeto(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    objeto(pedido_id)
    return armazem.ler_trilha(pedido_id)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    print(f"Esteira de acessos em http://localhost:{API_PORTA}")
    uvicorn.run(app, host=API_HOST, port=API_PORTA)


if __name__ == "__main__":
    main()
