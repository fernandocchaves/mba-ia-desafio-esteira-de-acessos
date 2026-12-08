"""Estado dos pedidos e trilha de auditoria, persistidos em SQLite (var/esteira/pedidos.db).

A sessão do ADK (var/esteira/sessoes.db) guarda onde o workflow parou; este
banco guarda o que a API devolve (situação, pendência, pedido, acessos) e a
trilha. Os dois sobrevivem a um reinício da API.
"""

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from esteira.config import BANCO_PEDIDOS

_trava = threading.Lock()
_conexao: sqlite3.Connection | None = None


def _db() -> sqlite3.Connection:
    global _conexao
    if _conexao is None:
        BANCO_PEDIDOS.parent.mkdir(parents=True, exist_ok=True)
        _conexao = sqlite3.connect(BANCO_PEDIDOS, check_same_thread=False, isolation_level=None)
        _conexao.execute("PRAGMA journal_mode=WAL")
        _conexao.executescript(
            """
            CREATE TABLE IF NOT EXISTS pedidos (
              id TEXT PRIMARY KEY,
              texto TEXT NOT NULL,
              situacao TEXT NOT NULL,
              pendencia TEXT,
              pedido TEXT,
              criados TEXT NOT NULL DEFAULT '[]',
              revogados TEXT NOT NULL DEFAULT '[]',
              criado_em TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS trilha (
              seq INTEGER PRIMARY KEY AUTOINCREMENT,
              pedido_id TEXT NOT NULL,
              horario TEXT NOT NULL,
              etapa TEXT NOT NULL,
              detalhe TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS trilha_pedido ON trilha (pedido_id, seq);
            """
        )
    return _conexao


def agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def criar_pedido(pedido_id: str, texto: str) -> None:
    with _trava:
        _db().execute(
            "INSERT INTO pedidos (id, texto, situacao, criado_em) VALUES (?, ?, 'em_andamento', ?)",
            (pedido_id, texto, agora()),
        )


def ler_pedido(pedido_id: str) -> dict[str, Any] | None:
    with _trava:
        linha = _db().execute(
            "SELECT id, texto, situacao, pendencia, pedido, criados, revogados FROM pedidos WHERE id = ?",
            (pedido_id,),
        ).fetchone()
    if linha is None:
        return None
    return {
        "id": linha[0],
        "texto": linha[1],
        "situacao": linha[2],
        "pendencia": json.loads(linha[3]) if linha[3] else None,
        "pedido": json.loads(linha[4]) if linha[4] else None,
        "criados": json.loads(linha[5]),
        "revogados": json.loads(linha[6]),
    }


def definir(pedido_id: str, **campos: Any) -> None:
    """Atualiza situacao, pendencia e/ou pedido."""
    colunas = {"situacao", "pendencia", "pedido"}
    if not set(campos) <= colunas:
        raise ValueError(f"campos inválidos: {set(campos) - colunas}")
    valores = [v if k == "situacao" else (json.dumps(v, ensure_ascii=False) if v is not None else None) for k, v in campos.items()]
    atribuicoes = ", ".join(f"{k} = ?" for k in campos)
    with _trava:
        _db().execute(f"UPDATE pedidos SET {atribuicoes} WHERE id = ?", (*valores, pedido_id))


def tomar_pendencia(pedido_id: str, pendencia_id: str) -> dict[str, Any] | None:
    """Consome a pendência aberta se o id bater; devolve None (→ 409) se não houver."""
    with _trava:
        db = _db()
        linha = db.execute("SELECT pendencia FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
        if not linha or not linha[0]:
            return None
        pendencia = json.loads(linha[0])
        if pendencia.get("id") != pendencia_id:
            return None
        db.execute("UPDATE pedidos SET pendencia = NULL, situacao = 'em_andamento' WHERE id = ?", (pedido_id,))
        return pendencia


def devolver_pendencia(pedido_id: str, pendencia: dict[str, Any]) -> None:
    """Reabre a pendência quando a resposta não pôde ser entregue ao workflow."""
    definir(pedido_id, pendencia=pendencia, situacao="aguardando_resposta")


def anotar_acesso(pedido_id: str, lista: str, acesso: dict[str, str]) -> None:
    """Acrescenta um acesso a `criados` ou `revogados`, sem repetir."""
    if lista not in ("criados", "revogados"):
        raise ValueError(lista)
    with _trava:
        db = _db()
        atual = json.loads(db.execute(f"SELECT {lista} FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()[0])
        if acesso not in atual:
            atual.append(acesso)
            db.execute(f"UPDATE pedidos SET {lista} = ? WHERE id = ?", (json.dumps(atual, ensure_ascii=False), pedido_id))


def registrar(pedido_id: str, etapa: str, detalhe: Any) -> None:
    """Acrescenta um item à trilha de auditoria do pedido."""
    with _trava:
        _db().execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, agora(), etapa, json.dumps(detalhe, ensure_ascii=False, default=str)),
        )


def ler_trilha(pedido_id: str) -> list[dict[str, Any]]:
    with _trava:
        linhas = _db().execute(
            "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)
        ).fetchall()
    return [{"horario": h, "etapa": e, "detalhe": json.loads(d)} for h, e, d in linhas]
