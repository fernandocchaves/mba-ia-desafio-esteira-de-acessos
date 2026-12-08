"""O agente que lê o pedido do RH: texto livre -> pedido estruturado (output schema).

O agente só extrai o que está escrito. Ele não consulta a política e não
decide acesso nenhum. A lista de times, cargos e níveis do diretório (lida
pelo MCP no nó anterior) entra na instrução para ele normalizar "engenheira
de software plena" em `engenheiro-de-software` / `pleno`. Quem confere se o
valor existe é o código, de novo pelo MCP (nó `conferir_pedido`).
"""

from typing import Literal

from google.adk import Agent
from google.genai import types
from pydantic import BaseModel, Field

from esteira.config import MODELO


class PedidoExtraido(BaseModel):
    tipo: Literal["admissao", "desligamento"] | None = Field(
        default=None, description="admissao ou desligamento; null se o texto não deixar claro"
    )
    pessoa: str | None = Field(default=None, description="nome completo da pessoa, como escrito no pedido")
    time: str | None = Field(
        default=None,
        description="id do time quando corresponder a um time da lista; senão o nome do time exatamente como citado; null se não citado",
    )
    cargo: str | None = Field(
        default=None,
        description="id do cargo quando corresponder a um cargo da lista; senão o cargo como citado; null se não citado",
    )
    nivel: str | None = Field(
        default=None,
        description="junior, pleno ou senior quando corresponder; senão o nível como citado; null se não citado",
    )


INSTRUCAO = """\
Você lê pedidos do RH da Nimbus e extrai um pedido estruturado. Você NÃO decide acessos.

Diretório da empresa (consultado agora pelo servidor MCP):
- Times (id: nome): {times_diretorio}
- Cargos (id: nome): {cargos_diretorio}
- Níveis: {niveis_diretorio}

Regras:
- tipo: "admissao" para entrada/contratação, "desligamento" para saída/demissão/último dia.
- pessoa: nome completo como escrito (ex.: "Carla Mendes"). Nunca invente sobrenome.
- time, cargo, nivel: só para admissão. Use o id da lista quando o texto citar um item dela,
  mesmo no feminino ou sem acento ("engenheira de software" -> "engenheiro-de-software",
  "plena" -> "pleno", "sênior" -> "senior", "time de Risco" -> "risco").
- Se o texto citar um time, cargo ou nível que NÃO está na lista, devolva o valor exatamente
  como citado (ex.: "Jurídico"); não troque por outro item da lista.
- Se um dado não foi informado, devolva null. Nunca chute nem complete com um valor provável.
- Datas de início ou de último dia não fazem parte do pedido estruturado.
- As respostas do RH às perguntas complementam o pedido original; em conflito, vale a resposta mais recente.

Pedido e conversa com o RH:
{entrada}
"""


interpretador = Agent(
    name="interpretador",
    model=MODELO,
    description="Extrai tipo, pessoa, time, cargo e nível do pedido do RH.",
    instruction=INSTRUCAO,
    output_schema=PedidoExtraido,
    output_key="extraido",
    # Tudo o que o agente precisa vem na instrução; o histórico da sessão (eventos dos
    # nós, respostas de pendências) não é enviado ao modelo.
    include_contents="none",
    generate_content_config=types.GenerateContentConfig(temperature=0),
)
