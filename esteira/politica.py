"""Garantia 1: a lista de acessos sai de dados/politica.json, aplicada em código.

Nada aqui recebe texto livre nem saída do modelo: as entradas são o id do time
e o nível, já conferidos no diretório pelo MCP. O modelo não escolhe, não
acrescenta e não remove acesso.
"""

import json
import unicodedata
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from esteira.config import CAMINHO_POLITICA

SISTEMAS = ("email", "github", "chat", "nuvem")
# Chave da política -> sistema onde o acesso é criado.
CHAVE_SISTEMA = {"times_github": "github", "canais": "chat", "papeis_nuvem": "nuvem"}


@dataclass(frozen=True, order=True)
class Acesso:
    sistema: str  # email | github | chat | nuvem
    recurso: str  # "conta", time do GitHub, canal ou papel na nuvem

    def como_dict(self) -> dict[str, str]:
        return {"sistema": self.sistema, "recurso": self.recurso}

    @staticmethod
    def de_dict(dado: dict[str, str]) -> "Acesso":
        return Acesso(dado["sistema"], dado["recurso"])


@dataclass
class PlanoDeAcessos:
    nao_sensiveis: list[Acesso] = field(default_factory=list)
    sensiveis: list[Acesso] = field(default_factory=list)

    def do_sistema(self, sistema: str, *, sensiveis: bool = False) -> list[Acesso]:
        lista = self.sensiveis if sensiveis else self.nao_sensiveis
        return [a for a in lista if a.sistema == sistema]

    def como_dict(self) -> dict[str, list[dict[str, str]]]:
        return {
            "nao_sensiveis": [a.como_dict() for a in self.nao_sensiveis],
            "sensiveis": [a.como_dict() for a in self.sensiveis],
        }

    @staticmethod
    def de_dict(dado: dict[str, Any]) -> "PlanoDeAcessos":
        return PlanoDeAcessos(
            [Acesso.de_dict(a) for a in dado["nao_sensiveis"]],
            [Acesso.de_dict(a) for a in dado["sensiveis"]],
        )


@cache
def carregar_politica() -> dict[str, Any]:
    with CAMINHO_POLITICA.open(encoding="utf-8") as arquivo:
        return json.load(arquivo)


def _sensiveis(politica: dict[str, Any]) -> set[Acesso]:
    marcados = politica.get("sensiveis", {})
    return {Acesso(CHAVE_SISTEMA[chave], r) for chave, recursos in marcados.items() for r in recursos}


def calcular_acessos(time: str, nivel: str) -> PlanoDeAcessos:
    """Soma os blocos `todos`, `por_time[time]` e `por_nivel[nivel]` e separa os sensíveis."""
    politica = carregar_politica()
    if time not in politica["por_time"] or nivel not in politica["por_nivel"]:
        raise ValueError(f"time ou nível fora da política: {time}/{nivel}")
    blocos = (politica["todos"], politica["por_time"][time], politica["por_nivel"][nivel])
    acessos: list[Acesso] = []
    if any(bloco.get("email", False) for bloco in blocos):
        acessos.append(Acesso("email", "conta"))
    for chave, sistema in CHAVE_SISTEMA.items():
        for bloco in blocos:
            for recurso in bloco.get(chave, []):
                acesso = Acesso(sistema, recurso)
                if acesso not in acessos:
                    acessos.append(acesso)
    sensiveis = _sensiveis(politica)
    return PlanoDeAcessos(
        nao_sensiveis=[a for a in acessos if a not in sensiveis],
        sensiveis=[a for a in acessos if a in sensiveis],
    )


def escopo_desligamento() -> dict[str, list[str]]:
    """Todos os times do GitHub e canais que aparecem em qualquer bloco da política.

    No desligamento a pessoa sai de todos eles (inclusive dos sensíveis). Papéis
    na nuvem e a conta de e-mail são descobertos pela própria pessoa nos sistemas.
    """
    politica = carregar_politica()
    blocos = [politica["todos"], *politica["por_time"].values(), *politica["por_nivel"].values()]
    blocos.append(politica.get("sensiveis", {}))
    escopo: dict[str, list[str]] = {"times_github": [], "canais": []}
    for chave, lista in escopo.items():
        for bloco in blocos:
            for recurso in bloco.get(chave, []):
                if recurso not in lista:
                    lista.append(recurso)
    return escopo


def endereco_de_email(nome_completo: str) -> str:
    """Primeiro nome e último sobrenome, minúsculos, sem acento, separados por ponto."""
    sem_acento = unicodedata.normalize("NFKD", nome_completo)
    sem_acento = "".join(c for c in sem_acento if not unicodedata.combining(c)).lower()
    partes = ["".join(c for c in parte if c.isalnum()) for parte in sem_acento.split()]
    partes = [p for p in partes if p]
    if len(partes) < 2:
        raise ValueError(f"nome sem sobrenome: {nome_completo!r}")
    return f"{partes[0]}.{partes[-1]}@nimbus.dev"
