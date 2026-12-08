"""Configuração lida do ambiente (.env na raiz do projeto)."""

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

# O ADK usa a Gemini API do Google AI Studio (e não a Vertex AI) com GOOGLE_API_KEY.
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "FALSE")

MODELO = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
SISTEMAS_URL = os.environ.get("NIMBUS_SISTEMAS_URL", "http://localhost:8100").rstrip("/")
DIRETORIO_MCP_URL = os.environ.get("NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp")
API_HOST = os.environ.get("ESTEIRA_HOST", "127.0.0.1")
API_PORTA = int(os.environ.get("ESTEIRA_PORTA", "8000"))

CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"
PASTA_ESTADO = Path(os.environ.get("ESTEIRA_ESTADO", RAIZ / "var" / "esteira"))
BANCO_PEDIDOS = PASTA_ESTADO / "pedidos.db"
BANCO_SESSOES = PASTA_ESTADO / "sessoes.db"
