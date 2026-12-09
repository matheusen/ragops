"""Execução de flows configurados no dashboard."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from jira_issue_rag.core.config import Settings, get_settings
from jira_issue_rag.flows.runner import (
    FlowConfigurationError,
    describe_flow,
    run_flow,
)
from jira_issue_rag.shared.models import (
    FlowDescribeRequest,
    FlowDescribeResponse,
    FlowRunRequest,
    FlowRunResponse,
)

router = APIRouter()


@router.post(
    "/run-flow",
    response_model=FlowRunResponse,
    tags=["canvas"],
    summary="Executar flow dinâmico com configuração do canvas",
    description=(
        "Executa o flow selecionado no **Pipeline Canvas** usando a configuração de nós exportada pelo dashboard. "
        "Cada nó ativo e sua variante escolhida são traduzidos em flags de runtime (`enable_reranker`, `default_provider`, modelos de embedding, etc.) "
        "sem necessidade de reiniciar o servidor. O dispatcher suporta cenários como `issue-validation` e `article-analysis`. "
        "\n\n**Exemplo mínimo de nodes:**\n"
        "```json\n"
        '[{\"id\":\"provider\",\"active\":true,\"selected_variant\":\"GPT-4o\"},'
        '{\"id\":\"reranker\",\"active\":true,\"selected_variant\":null},'
        '{\"id\":\"neo4j\",\"active\":false,\"selected_variant\":null}]\n'
        "```"
    ),
)
def run_flow_endpoint(
    request: FlowRunRequest,
    settings: Settings = Depends(get_settings),
) -> FlowRunResponse:
    try:
        return run_flow(nodes=request.nodes, request=request, base_settings=settings)
    except FlowConfigurationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post(
    "/run-flow/describe",
    response_model=FlowDescribeResponse,
    tags=["canvas"],
    summary="Descrever configuração do canvas (dry-run)",
    description=(
        "Recebe a lista de nós do canvas e retorna um resumo legível de qual provider, modelo LLM, "
        "modelo de embedding e flags de retrieval seriam usados — sem executar nenhuma validação. "
        "Use para mostrar ao usuário o que o fluxo faz antes de rodar."
    ),
)
def describe_flow_endpoint(
    request: FlowDescribeRequest,
    settings: Settings = Depends(get_settings),
) -> FlowDescribeResponse:
    return FlowDescribeResponse(**describe_flow(
        request.nodes, base_settings=settings, article_collection=request.article_collection,
        article_retrieval_policy=request.article_retrieval_policy,
    ))
