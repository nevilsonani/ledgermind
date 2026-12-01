"""The AP copilot: natural language in, tool calls out, humans in the loop.

The agent runs as the *caller's* principal, never a privileged service
identity. It can therefore never do anything the human asking could not do
themselves, and every action it takes is attributed to them in the audit log.
Sensitive tools are proposed with a confirm token rather than executed.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ledgermind.api.dependencies import ContainerDep, requires
from ledgermind.api.schemas.ops import AgentAskRequest, AgentResponse, ToolOut
from ledgermind.domain.identity.models import Principal, Scope

router = APIRouter(prefix="/agent", tags=["agent"])


@router.get("/tools", response_model=list[ToolOut], summary="Tools this caller may use")
async def tools(container: ContainerDep,
                principal: Principal = Depends(requires(Scope.AGENT_USE))) -> list[ToolOut]:
    return [ToolOut(**tool) for tool in container.agent.tool_catalog(principal)]


@router.post("/ask", response_model=AgentResponse, summary="Ask the copilot")
async def ask(body: AgentAskRequest, container: ContainerDep,
              principal: Principal = Depends(requires(Scope.AGENT_USE))) -> AgentResponse:
    """Two-phase for anything that writes.

    A read request answers immediately. A write request comes back with
    ``requires_confirmation: true`` and a ``proposed_action`` the user can
    inspect; sending the ``confirm_token`` back executes exactly that action.
    The token encodes the tool and its arguments, so a confirmation cannot be
    replayed against a different amount or a different invoice.
    """
    result = await container.agent.ask(principal, body.prompt, confirm=body.confirm_token)
    return AgentResponse.of(result)
