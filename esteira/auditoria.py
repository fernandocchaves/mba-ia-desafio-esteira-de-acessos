"""Plugin do ADK que alimenta a trilha de auditoria com o que passa pelo Runner.

A trilha de cada pedido (GET /pedidos/{id}/trilha) junta duas fontes, na ordem
em que acontecem:

- este plugin: a mensagem do RH, cada resposta humana que retoma o workflow,
  cada pausa (RequestInput), cada nó concluído e erros de execução;
- os próprios nós e o cliente dos sistemas: o pedido extraído pelo agente, o
  pedido estruturado, as perguntas, a decisão do gestor, a política aplicada e
  cada chamada HTTP aos sistemas com status e resultado.

A saída do agente com output_schema não chega aqui como saída de nó, por isso
quem registra o pedido extraído é o nó `conferir_pedido`.
"""

from typing import Any

from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

from esteira import armazem

PEDIDO_DE_INPUT = "adk_request_input"


def _resumo(valor: Any) -> Any:
    if hasattr(valor, "model_dump"):
        return valor.model_dump()
    return valor


class AuditoriaPlugin(BasePlugin):
    def __init__(self) -> None:
        super().__init__(name="auditoria")

    async def on_user_message_callback(
        self, *, invocation_context: InvocationContext, user_message: types.Content
    ) -> types.Content | None:
        pedido_id = invocation_context.session.id
        for parte in user_message.parts or []:
            if parte.text:
                armazem.registrar(pedido_id, "pedido_recebido", {"texto": parte.text})
            if parte.function_response:
                armazem.registrar(
                    pedido_id,
                    "resposta_humana",
                    {"pendencia_id": parte.function_response.id, "resposta": parte.function_response.response},
                )
        return None

    async def on_event_callback(self, *, invocation_context: InvocationContext, event: Event) -> Event | None:
        pedido_id = invocation_context.session.id
        for chamada in event.get_function_calls():
            if chamada.name == PEDIDO_DE_INPUT:
                armazem.registrar(
                    pedido_id, "workflow_pausado", {"pendencia_id": chamada.id, "mensagem": (chamada.args or {}).get("message")}
                )
        caminho = event.node_info.path if event.node_info else None
        if event.output is not None and caminho:
            armazem.registrar(pedido_id, "no_concluido", {"no": caminho, "saida": _resumo(event.output)})
        return None

    async def on_run_error_callback(self, *, invocation_context: InvocationContext, error: Exception) -> None:
        armazem.registrar(invocation_context.session.id, "erro", {"tipo": type(error).__name__, "mensagem": str(error)})
