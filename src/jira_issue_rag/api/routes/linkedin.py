"""Posts e agendamentos do LinkedIn gerados a partir dos roadmaps."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException

from jira_issue_rag.api.deps import (
    _crons_col,
    _posts_col,
    _roadmap_col,
    get_workflow,
)
from jira_issue_rag.shared.models import (
    PromptExecutionRequest,
)
from jira_issue_rag.validation.workflow import ValidationWorkflow

router = APIRouter()


@router.post(
    "/roadmap/{roadmap_id}/linkedin-post",
    tags=["knowledge"],
    summary="Gerar post LinkedIn com base no roadmap",
)
def generate_linkedin_post(
    roadmap_id: str,
    body: dict,
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")

    provider      = body.get("provider", "gemini")
    topic_focus   = (body.get("topic_focus") or "").strip()
    custom_prompt = (body.get("custom_prompt") or "").strip()

    title  = doc.get("title", doc.get("goal", ""))
    phases = doc.get("phases", [])

    # If a specific topic is focused, extract its description for richer content
    focused_desc = ""
    for p in phases:
        for t in p.get("topics", []):
            if t.get("title", "") == topic_focus:
                focused_desc = t.get("description", "")
                break

    phase_lines = []
    for p in phases:
        topics = ", ".join(t.get("title", "") for t in p.get("topics", []))
        phase_lines.append(f"- {p.get('title', '')} ({p.get('duration', '')}): {topics}")
    roadmap_summary = "\n".join(phase_lines)

    if topic_focus:
        content_for_prompt = (
            f"Objetivo do roadmap: {doc.get('goal', '')}\n\n"
            f"Tópico em foco: {topic_focus}\n"
            f"{('Descrição: ' + focused_desc) if focused_desc else ''}\n\n"
            f"Roadmap completo:\n{roadmap_summary}"
        )
    else:
        content_for_prompt = f"{doc.get('goal', '')}\n\nFases:\n{roadmap_summary}"

    custom_instructions_text = (
        f"Instruções adicionais do autor: {custom_prompt}" if custom_prompt else ""
    )

    try:
        result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="linkedin_post",
                content=content_for_prompt,
                provider=provider,
                title=title,
                metadata={
                    "topic_focus": topic_focus or "roadmap completo",
                    "custom_instructions": custom_instructions_text,
                },
            )
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    post_text = result.output_text.strip()
    now = datetime.now(timezone.utc).isoformat()
    post_id = uuid.uuid4().hex[:10]

    posts = _posts_col()
    posts.insert_one({
        "id": post_id,
        "roadmap_id": roadmap_id,
        "roadmap_title": title,
        "content": post_text,
        "topic_focus": topic_focus or "Geral",
        "custom_prompt": custom_prompt,
        "provider": provider,
        "created_at": now,
    })

    return {"post": post_text, "post_id": post_id}


@router.get(
    "/roadmap/{roadmap_id}/linkedin-posts",
    tags=["knowledge"],
    summary="Listar posts LinkedIn salvos do roadmap",
)
def list_linkedin_posts(roadmap_id: str):
    posts = _posts_col()
    docs = posts.find({"roadmap_id": roadmap_id}, sort=[("created_at", -1)])
    return {"posts": [
        {
            "id": d.get("id", str(d["_id"])),
            "content": d.get("content", ""),
            "topic_focus": d.get("topic_focus", "Geral"),
            "custom_prompt": d.get("custom_prompt", ""),
            "provider": d.get("provider", ""),
            "created_at": d.get("created_at", ""),
        }
        for d in docs
    ]}


@router.get(
    "/linkedin-posts",
    tags=["knowledge"],
    summary="Listar todos os posts LinkedIn salvos",
)
def list_all_linkedin_posts():
    posts = _posts_col()
    docs = posts.find({}, sort=[("created_at", -1)], limit=100)
    return {"posts": [
        {
            "id": d.get("id", str(d["_id"])),
            "roadmap_id": d.get("roadmap_id", ""),
            "roadmap_title": d.get("roadmap_title", ""),
            "content": d.get("content", ""),
            "topic_focus": d.get("topic_focus", "Geral"),
            "custom_prompt": d.get("custom_prompt", ""),
            "provider": d.get("provider", ""),
            "created_at": d.get("created_at", ""),
        }
        for d in docs
    ]}


@router.delete(
    "/linkedin-posts/{post_id}",
    tags=["knowledge"],
    summary="Deletar post LinkedIn salvo",
)
def delete_linkedin_post(post_id: str):
    posts = _posts_col()
    posts.delete_one({"id": post_id})
    return {"ok": True}


@router.post(
    "/roadmap/{roadmap_id}/linkedin-cron",
    tags=["knowledge"],
    summary="Criar agendamento automático de post LinkedIn",
)
def create_linkedin_cron(roadmap_id: str, body: dict):
    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")

    from jira_issue_rag.roadmap.linkedin_scheduler import (
        next_run_from_schedule,
        schedule_cron,
    )

    cron_id     = uuid.uuid4().hex[:10]
    schedule    = body.get("schedule", "weekly")   # daily | weekly | cron:<expr>
    prompt      = (body.get("prompt") or "").strip()
    topic_focus = (body.get("topic_focus") or "").strip()
    provider    = body.get("provider", "gemini")
    now         = datetime.now(timezone.utc).isoformat()

    cron_doc = {
        "id": cron_id,
        "roadmap_id": roadmap_id,
        "roadmap_title": doc.get("title", ""),
        "schedule": schedule,
        "prompt": prompt,
        "topic_focus": topic_focus,
        "provider": provider,
        "active": True,
        "next_run_at": next_run_from_schedule(schedule),
        "last_run_at": None,
        "created_at": now,
    }

    crons = _crons_col()
    crons.insert_one(cron_doc)

    # Register in live scheduler
    schedule_cron(cron_id, schedule)

    return {"id": cron_id, "ok": True}


@router.get(
    "/roadmap/{roadmap_id}/linkedin-crons",
    tags=["knowledge"],
    summary="Listar agendamentos de post LinkedIn do roadmap",
)
def list_linkedin_crons(roadmap_id: str):
    crons = _crons_col()
    docs = crons.find({"roadmap_id": roadmap_id}, sort=[("created_at", -1)])
    return {"crons": [
        {
            "id": d.get("id", str(d["_id"])),
            "schedule": d.get("schedule", ""),
            "prompt": d.get("prompt", ""),
            "topic_focus": d.get("topic_focus", ""),
            "provider": d.get("provider", ""),
            "active": d.get("active", True),
            "next_run_at": d.get("next_run_at"),
            "last_run_at": d.get("last_run_at"),
            "created_at": d.get("created_at", ""),
        }
        for d in docs
    ]}


@router.delete(
    "/linkedin-crons/{cron_id}",
    tags=["knowledge"],
    summary="Deletar agendamento de post LinkedIn",
)
def delete_linkedin_cron(cron_id: str):
    from jira_issue_rag.roadmap.linkedin_scheduler import remove_cron
    crons = _crons_col()
    crons.delete_one({"id": cron_id})
    remove_cron(cron_id)
    return {"ok": True}
