"""Routers da API, agrupados por domínio. `router` agrega todos (prefixo aplicado em main.py)."""
from fastapi import APIRouter

from jira_issue_rag.api.routes import (
    articles,
    evaluation,
    flows,
    knowledge,
    linkedin,
    prompts,
    publishing,
    roadmap,
    roadmap_studio,
    system,
    validation,
)

router = APIRouter()
for _module in (system, validation, prompts, evaluation, flows, articles, knowledge, roadmap, roadmap_studio, linkedin, publishing):
    router.include_router(_module.router)
