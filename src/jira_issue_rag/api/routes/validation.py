"""Validação de issues do Jira (pipeline principal) e indexação de evidências."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, UploadFile

from jira_issue_rag.api.deps import (
    get_workflow,
)
from jira_issue_rag.shared.models import (
    DecisionResult,
    FolderValidationRequest,
    IndexIssueRequest,
    IndexResult,
    JiraFetchRequest,
    JiraFetchResponse,
    JiraValidationRequest,
    ValidationExecutionResponse,
    ValidationRequest,
    ValidationResumeRequest,
)
from jira_issue_rag.validation.workflow import ValidationWorkflow

router = APIRouter()


@router.post(
    "/validate/issue",
    response_model=DecisionResult,
    tags=["validation"],
    summary="Validar issue (JSON)",
    description=(
        "Fluxo principal de validação. Recebe uma `IssueCanonical` e opcionalmente caminhos de artefatos. "
        "Executa o pipeline completo: recuperação vetorial → reranking → avaliação de regras → juiz LLM. "
        "\n\n**Providers disponíveis:** `mock`, `ollama`, `ollm`, `openai`, `gemini`"
    ),
)
def validate_issue(
    request: ValidationRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> DecisionResult:
    return workflow.validate_issue(request)


@router.post(
    "/validate/issue/interactive",
    response_model=ValidationExecutionResponse,
    tags=["validation"],
    summary="Validar issue com pause/resume humano",
    description=(
        "Executa a validação via LangGraph com suporte a `interrupt()/resume()`. "
        "Quando o policy loop exigir revisão humana, a resposta retorna `interrupted=true`, "
        "`thread_id` e o payload de contexto necessário para retomar a execução."
    ),
)
def validate_issue_interactive(
    request: ValidationRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> ValidationExecutionResponse:
    return workflow.validate_issue_interactive(request)


@router.post(
    "/validate/issue/interactive/resume",
    response_model=ValidationExecutionResponse,
    tags=["validation"],
    summary="Retomar validação interativa",
    description=(
        "Retoma uma thread interrompida do LangGraph usando o `thread_id` e um payload "
        "de revisão humana. O backend continua a partir do último checkpoint persistido."
    ),
)
def resume_issue_interactive(
    request: ValidationResumeRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> ValidationExecutionResponse:
    return workflow.resume_interactive_issue(request)


@router.post(
    "/validate/folder",
    response_model=DecisionResult,
    tags=["validation"],
    summary="Validar pasta de artefatos",
    description=(
        "Valida uma issue a partir de uma pasta local com artefatos (logs .txt, planilhas .csv/.xlsx, PDFs). "
        "Indexa os artefatos no pipeline antes da validação."
    ),
)
def validate_folder(
    request: FolderValidationRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> DecisionResult:
    return workflow.validate_folder(request)


@router.post(
    "/validate/upload",
    response_model=DecisionResult,
    tags=["validation"],
    summary="Validar com anexos enviados",
    description=(
        "Recebe múltiplos arquivos via multipart/form-data junto com os metadados da issue. "
        "Os arquivos são salvos num diretório temporário e o pipeline de validação é executado normalmente. "
        "Suporta .txt, .csv, .xlsx, .pdf e outros formatos suportados pelo pipeline."
    ),
)
def validate_upload(
    issue_key: str | None = Form(None),
    summary: str | None = Form(None),
    description: str = Form(""),
    issue_type: str = Form("Bug"),
    priority: str | None = Form(None),
    provider: str | None = Form(None),
    prompt_name: str | None = Form(None),
    files: list[UploadFile] = File(...),
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> DecisionResult:
    import uuid

    from jira_issue_rag.shared.models import IssueCanonical

    tmpdir = tempfile.mkdtemp(prefix="ragflow_upload_")
    try:
        saved_names: list[str] = []
        for upload in files:
            fname = upload.filename or "file"
            dest = Path(tmpdir) / fname
            with dest.open("wb") as fh:
                shutil.copyfileobj(upload.file, fh)
            saved_names.append(fname)

        effective_key = (issue_key.upper().strip() if issue_key and issue_key.strip() else f"UPLOAD-{uuid.uuid4().hex[:6].upper()}")
        effective_summary = (summary.strip() if summary and summary.strip() else f"Upload: {', '.join(saved_names[:3])}{'...' if len(saved_names) > 3 else ''}")

        issue = IssueCanonical(
            issue_key=effective_key,
            summary=effective_summary,
            description=description,
            issue_type=issue_type,
            priority=priority or None,
        )
        req = FolderValidationRequest(
            issue=issue,
            folder_path=tmpdir,
            provider=provider or None,
            prompt_name=prompt_name or None,
        )
        return workflow.validate_folder(req)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@router.post(
    "/jira/fetch/{issue_key}",
    response_model=JiraFetchResponse,
    tags=["jira"],
    summary="Buscar issue do Jira",
    description="Busca uma issue diretamente da API do Jira por `issue_key` (ex: `PAY-1421`). Requer `JIRA_BASE_URL`, `JIRA_USER_EMAIL` e `JIRA_API_TOKEN` no `.env`.",
)
def fetch_jira_issue(
    issue_key: str,
    request: JiraFetchRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> JiraFetchResponse:
    return workflow.fetch_jira_issue(issue_key=issue_key, request=request)


@router.post(
    "/jira/validate/{issue_key}",
    response_model=DecisionResult,
    tags=["jira"],
    summary="Buscar + validar issue do Jira",
    description="Combina `jira/fetch` e `validate/issue` em uma única chamada: busca a issue no Jira e executa o pipeline de validação completo.",
)
def validate_jira_issue(
    issue_key: str,
    request: JiraValidationRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> DecisionResult:
    return workflow.validate_jira_issue(issue_key=issue_key, request=request)


@router.post(
    "/index/issue",
    response_model=IndexResult,
    tags=["indexing"],
    summary="Indexar artefatos de issue",
    description="Indexa artefatos textuais (logs, planilhas, PDFs) no Qdrant para que fiquem disponíveis na recuperação vetorial das validações seguintes.",
)
def index_issue(
    request: IndexIssueRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> IndexResult:
    return workflow.index_issue(request)


@router.post(
    "/jira/index/{issue_key}",
    response_model=IndexResult,
    tags=["indexing"],
    summary="Buscar do Jira + indexar",
    description="Busca os anexos de uma issue do Jira e os indexa no Qdrant. Equivale a `jira/fetch` seguido de `index/issue`.",
)
def index_jira_issue(
    issue_key: str,
    request: JiraFetchRequest,
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> IndexResult:
    return workflow.index_jira_issue(issue_key=issue_key, request=request)
