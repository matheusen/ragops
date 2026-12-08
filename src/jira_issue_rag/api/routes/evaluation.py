"""Avaliação (golden set, comparação de providers, replay) e resultados de auditoria."""
from __future__ import annotations

from fastapi import APIRouter, Depends

from jira_issue_rag.api.deps import (
    get_workflow,
)
from jira_issue_rag.core.config import Settings, get_settings
from jira_issue_rag.shared.models import (
    ComparisonRequest,
    ComparisonResponse,
    EvaluationRequest,
    EvaluationResponse,
    ReplayRequest,
    ReplayResponse,
)
from jira_issue_rag.validation.workflow import ValidationWorkflow

router = APIRouter()


@router.post(
    "/evaluate/golden",
    response_model=EvaluationResponse,
    tags=["evaluation"],
    summary="Avaliar golden dataset",
    description=(
        "Executa o pipeline de validação contra o golden dataset e retorna métricas RAGAS-style: "
        "`classification_accuracy`, `faithfulness_proxy`, `context_precision_proxy`, etc. "
        "O campo `needs_improvement` indica se a acurácia ficou abaixo do `AUTO_IMPROVEMENT_THRESHOLD`."
    ),
)
def evaluate_golden(
    request: EvaluationRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> EvaluationResponse:
    return workflow.evaluate_golden_dataset(request)


@router.post(
    "/evaluate/compare",
    response_model=ComparisonResponse,
    tags=["evaluation"],
    summary="Comparar cenários",
    description="Avalia múltiplos cenários (combinações de provider, reranker, Qdrant, etc.) sobre o golden dataset e gera relatório comparativo em disco.",
)
def evaluate_compare(
    request: ComparisonRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> ComparisonResponse:
    return workflow.compare_golden_dataset(request)


@router.post(
    "/evaluate/replay",
    response_model=ReplayResponse,
    tags=["evaluation"],
    summary="Replay de auditorias",
    description="Re-executa validações a partir dos arquivos de auditoria salvos em `data/audit/`. Útil para regredir resultados após mudanças de prompt ou provider.",
)
def evaluate_replay(
    request: ReplayRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> ReplayResponse:
    return workflow.replay_audit_dataset(request)


@router.get(
    "/audit/results",
    tags=["audit"],
    summary="Listar todos os resultados de auditoria",
    description="Varre `data/audit/` e retorna um resumo de cada resultado ordenado do mais recente para o mais antigo.",
)
def list_audit_results(
    settings: Settings = Depends(get_settings),
) -> list[dict]:
    import orjson

    base = settings.audit_dir
    entries: list[dict] = []
    if not base.exists():
        return entries
    for issue_dir in sorted(base.iterdir()):
        if not issue_dir.is_dir():
            continue
        for filepath in sorted(issue_dir.glob("*.json"), reverse=True):
            try:
                raw = orjson.loads(filepath.read_bytes())
                decision = raw.get("decision", {})
                issue = raw.get("issue", {})
                timestamp = filepath.stem
                entries.append({
                    "id": f"{issue_dir.name}__{timestamp}",
                    "issue_key": issue_dir.name,
                    "timestamp": timestamp,
                    "summary": issue.get("summary", ""),
                    "classification": decision.get("classification", ""),
                    "is_bug": decision.get("is_bug", False),
                    "is_complete": decision.get("is_complete", False),
                    "ready_for_dev": decision.get("ready_for_dev", False),
                    "confidence": decision.get("confidence", 0.0),
                    "provider": decision.get("provider", ""),
                    "requires_human_review": decision.get("requires_human_review", False),
                    "financial_impact_detected": decision.get("financial_impact_detected", False),
                    "generated_at": decision.get("generated_at", ""),
                })
            except Exception:
                continue
    entries.sort(key=lambda e: e["generated_at"], reverse=True)
    return entries


@router.get(
    "/audit/results/{issue_key}/{timestamp}",
    tags=["audit"],
    summary="Buscar resultado de auditoria completo",
    description="Retorna o JSON completo de uma auditoria específica, incluindo issue, artefatos, evidências recuperadas e decisão.",
)
def get_audit_result(
    issue_key: str,
    timestamp: str,
    settings: Settings = Depends(get_settings),
) -> dict:
    import orjson
    from fastapi import HTTPException

    filepath = settings.audit_dir / issue_key / f"{timestamp}.json"
    if not filepath.exists():
        raise HTTPException(status_code=404, detail=f"Audit not found: {issue_key}/{timestamp}")
    return orjson.loads(filepath.read_bytes())
