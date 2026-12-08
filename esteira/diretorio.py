"""Cliente do diretório da Nimbus, que só responde por MCP (somente leitura).

O diretório nunca é lido de dados/diretorio.json: toda conferência de time,
cargo, nível e colaborador passa pelo servidor MCP em NIMBUS_DIRETORIO_URL, e
cada consulta fica em var/diretorio-consultas.log (gravado pelo servidor).
"""

import json
import unicodedata
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from esteira.config import DIRETORIO_MCP_URL


class DiretorioIndisponivel(RuntimeError):
    pass


async def _chamar(ferramenta: str, argumentos: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        async with streamable_http_client(DIRETORIO_MCP_URL) as (leitura, escrita, _):
            async with ClientSession(leitura, escrita) as sessao:
                await sessao.initialize()
                resultado = await sessao.call_tool(ferramenta, argumentos or {})
    except Exception as erro:  # rede, protocolo: o nó que chamou é repetido pelo workflow
        raise DiretorioIndisponivel(f"diretório MCP falhou em {ferramenta}: {erro}") from erro
    if resultado.isError:
        raise DiretorioIndisponivel(f"diretório MCP devolveu erro em {ferramenta}: {resultado.content}")
    if resultado.structuredContent is not None:
        conteudo = resultado.structuredContent
        # FastMCP embrulha retornos que não são objeto em {"result": ...}.
        return conteudo.get("result", conteudo) if set(conteudo) == {"result"} else conteudo
    texto = "".join(getattr(parte, "text", "") for parte in resultado.content)
    return json.loads(texto)


async def listar_times() -> list[dict[str, Any]]:
    return (await _chamar("listar_times"))["times"]


async def consultar_time(nome_ou_id: str) -> dict[str, Any] | None:
    resposta = await _chamar("consultar_time", {"nome_ou_id": nome_ou_id})
    return resposta if resposta.get("encontrado") else None


async def listar_cargos() -> dict[str, Any]:
    """{"cargos": [{"id", "nome"}], "niveis": [...]}"""
    return await _chamar("listar_cargos")


async def consultar_colaborador(nome_ou_email: str) -> dict[str, Any] | None:
    resposta = await _chamar("consultar_colaborador", {"nome_ou_email": nome_ou_email})
    return resposta if resposta.get("encontrado") else None


def normalizar(texto: str) -> str:
    """Minúsculas, sem acento, hífens e espaços equivalentes."""
    decomposto = unicodedata.normalize("NFKD", texto.strip().casefold())
    sem_acento = "".join(c for c in decomposto if not unicodedata.combining(c))
    return " ".join(sem_acento.replace("-", " ").replace("_", " ").split())
