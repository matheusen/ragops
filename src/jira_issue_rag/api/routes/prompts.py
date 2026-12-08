"""Catálogo de prompts e execução avulsa."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from jira_issue_rag.api.deps import (
    get_workflow,
)
from jira_issue_rag.shared.models import (
    PromptExecutionRequest,
    PromptExecutionResponse,
    PromptInfoResponse,
)
from jira_issue_rag.validation.workflow import ValidationWorkflow

router = APIRouter()


@router.get(
    "/prompts",
    response_model=list[PromptInfoResponse],
    tags=["prompts"],
    summary="Listar prompts",
    description="Lista todos os prompts disponíveis em disco (arquivos `.md` na pasta `prompts/`). Retorna nome, modo e descrição.",
)
def list_prompts(
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> list[PromptInfoResponse]:
    return workflow.list_prompts()


@router.post(
    "/prompts/execute",
    response_model=PromptExecutionResponse,
    tags=["prompts"],
    summary="Executar prompt",
    description=(
        "Executa um prompt do catálogo de forma ad-hoc. "
        "Útil para testar prompts de análise de artigos, triagem ou qualquer modo `text`/`decision` "
        "sem precisar passar pelo pipeline completo de validação."
    ),
)
def execute_prompt(
    request: PromptExecutionRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> PromptExecutionResponse:
    try:
        return workflow.execute_prompt(request)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
