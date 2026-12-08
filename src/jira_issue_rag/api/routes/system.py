"""Saúde da API e configurações expostas ao dashboard."""
from __future__ import annotations

from fastapi import APIRouter, Depends

from jira_issue_rag.core.config import Settings, get_settings
from jira_issue_rag.shared.models import (
    HealthResponse,
)

router = APIRouter()


@router.get(
    "/health",
    response_model=HealthResponse,
    tags=["core"],
    summary="Health check",
    description="Retorna o status da aplicação, nome e ambiente. Use para verificar se o servidor está no ar.",
)
def health(settings: Settings = Depends(get_settings)) -> HealthResponse:
    return HealthResponse(status="ok", app_name=settings.app_name, environment=settings.app_env)


@router.get(
    "/settings/default-provider",
    tags=["settings"],
    summary="Retorna o provider LLM padrão configurado",
)
def get_default_provider(settings: Settings = Depends(get_settings)):
    return {"provider": settings.default_provider}
