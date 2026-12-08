"""Material de estudo dos roadmaps: exemplos, código, explicações, apresentação e teaching studio."""
from __future__ import annotations

import json as _json_mod
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException

from jira_issue_rag.api.deps import (
    _roadmap_col,
    _strip_json,
    _strip_mongo_id,
    get_article_store,
    get_workflow,
)
from jira_issue_rag.core.config import Settings, get_settings
from jira_issue_rag.knowledge.store import ArticleStore
from jira_issue_rag.shared.models import (
    PromptExecutionRequest,
)
from jira_issue_rag.validation.workflow import ValidationWorkflow

router = APIRouter()


@router.post(
    "/roadmap/{roadmap_id}/generate-examples",
    tags=["knowledge"],
    summary="Gerar exemplos Q&A para um tópico do roadmap",
)
def generate_topic_examples(
    roadmap_id: str,
    body: dict,
    store: ArticleStore = Depends(get_article_store),
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    """
    Busca chunks relevantes na KB e usa LLM para gerar 5 pares Q&A sobre o tópico.
    Salva no MongoDB e retorna os pares gerados.
    """
    topic_id          = body.get("topic_id", "")
    topic_title       = body.get("topic_title", "")
    topic_description = body.get("topic_description", "")
    provider          = body.get("provider", "gemini")
    model             = body.get("model", None)
    append            = bool(body.get("append", False))

    if not topic_title:
        raise HTTPException(status_code=400, detail="topic_title é obrigatório")

    # Constrói query enriquecida com descrição para melhor recall
    search_query = f"{topic_title}. {topic_description}" if topic_description else topic_title

    # Busca chunks relevantes nas duas collections
    _SCORE_MIN = 0.45
    all_results = store.search_knowledge(query=search_query, top_k=20)
    relevant = [r for r in all_results if (r.score or 0.0) >= _SCORE_MIN]
    # fallback: se nenhum chunk passou o threshold, usa os 5 melhores
    if not relevant:
        relevant = all_results[:5]

    chunk_parts = [
        f"[{r.title}] (pág {r.page_number or '?'})\n{r.content[:600].strip()}"
        for r in relevant
    ]
    content = "\n\n".join(chunk_parts) if chunk_parts else "Sem conteúdo disponível na base."

    # Títulos reais dos documentos usados — para validação posterior
    valid_source_titles: set[str] = {r.title for r in relevant if r.title}

    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="topic_examples",
                title=topic_title,
                content=content,
                provider=provider,
                model=model,
                metadata={"description": topic_description},
            )
        )
        raw = exec_result.output_text or ""
        parsed = _json_mod.loads(_strip_json(raw))
        qa_pairs = parsed.get("qa_pairs", [])
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao gerar exemplos: {exc}") from exc

    # Valida sources: remove títulos que não estão nos chunks reais usados
    for pair in qa_pairs:
        if isinstance(pair.get("sources"), list):
            pair["sources"] = [
                s for s in pair["sources"]
                if any(s.lower() in vt.lower() or vt.lower() in s.lower() for vt in valid_source_titles)
            ]

    col = _roadmap_col()

    # Se append=True, acumula os pares novos com os existentes
    if append:
        doc = col.find_one({"id": roadmap_id}) or {}
        existing_pairs = (doc.get("examples") or {}).get(topic_id, {}).get("qa_pairs", [])
        qa_pairs = existing_pairs + qa_pairs

    example_entry = {
        "topic_title": topic_title,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": exec_result.provider,
        "model": exec_result.model,
        "qa_pairs": qa_pairs,
    }
    col.update_one(
        {"id": roadmap_id},
        {"$set": {f"examples.{topic_id}": example_entry}},
        upsert=False,
    )

    return {
        "topic_id": topic_id,
        "topic_title": topic_title,
        "qa_pairs": qa_pairs,
        "provider": exec_result.provider,
        "model": exec_result.model,
    }


@router.post(
    "/roadmap/{roadmap_id}/generate-code-examples",
    tags=["knowledge"],
    summary="Gerar exemplos de código para um tópico do roadmap",
)
def generate_code_examples(
    roadmap_id: str,
    body: dict,
    store: ArticleStore = Depends(get_article_store),
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    """Busca chunks relevantes na KB e usa LLM para gerar 3 exemplos de código sobre o tópico."""
    topic_id          = body.get("topic_id", "")
    topic_title       = body.get("topic_title", "")
    topic_description = body.get("topic_description", "")
    provider          = body.get("provider", "gemini")
    model             = body.get("model", None)

    if not topic_title:
        raise HTTPException(status_code=400, detail="topic_title é obrigatório")

    search_query = f"{topic_title}. {topic_description}" if topic_description else topic_title
    results = store.search_knowledge(query=search_query, top_k=12)
    chunk_parts = [
        f"[{r.title}] (pág {r.page_number or '?'})\n{r.content[:600].strip()}"
        for r in results[:8]
    ]
    content = "\n\n".join(chunk_parts) if chunk_parts else "Sem conteúdo disponível na base."

    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="topic_code_examples",
                title=topic_title,
                content=content,
                provider=provider,
                model=model,
                metadata={"description": topic_description},
            )
        )
        raw = exec_result.output_text or ""
        parsed = _json_mod.loads(_strip_json(raw))
        code_examples = parsed.get("code_examples", [])
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao gerar exemplos de código: {exc}") from exc

    code_entry = {
        "topic_title": topic_title,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": exec_result.provider,
        "model": exec_result.model,
        "code_examples": code_examples,
    }
    col = _roadmap_col()
    col.update_one(
        {"id": roadmap_id},
        {"$set": {f"code_examples.{topic_id}": code_entry}},
        upsert=False,
    )

    return {
        "topic_id": topic_id,
        "topic_title": topic_title,
        "code_examples": code_examples,
        "provider": exec_result.provider,
        "model": exec_result.model,
    }


@router.post(
    "/roadmap/{roadmap_id}/regenerate-qa-pair",
    tags=["knowledge"],
    summary="Regenerar um par Q&A específico de um tópico",
)
def regenerate_qa_pair(
    roadmap_id: str,
    body: dict,
    store: ArticleStore = Depends(get_article_store),
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    """Gera um novo par Q&A e substitui o item no índice indicado."""
    topic_id          = body.get("topic_id", "")
    topic_title       = body.get("topic_title", "")
    topic_description = body.get("topic_description", "")
    pair_index        = int(body.get("pair_index", 0))
    provider          = body.get("provider", "gemini")
    model             = body.get("model", None)

    if not topic_title:
        raise HTTPException(status_code=400, detail="topic_title é obrigatório")

    search_query = f"{topic_title}. {topic_description}" if topic_description else topic_title
    _SCORE_MIN = 0.45
    all_results = store.search_knowledge(query=search_query, top_k=16)
    relevant = [r for r in all_results if (r.score or 0.0) >= _SCORE_MIN] or all_results[:5]
    valid_source_titles: set[str] = {r.title for r in relevant if r.title}

    chunk_parts = [
        f"[{r.title}] (pág {r.page_number or '?'})\n{r.content[:600].strip()}"
        for r in relevant
    ]
    content = "\n\n".join(chunk_parts) if chunk_parts else "Sem conteúdo disponível na base."

    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="qa_single",
                title=topic_title,
                content=content,
                provider=provider,
                model=model,
                metadata={"description": topic_description},
            )
        )
        raw = exec_result.output_text or ""
        new_pair = _json_mod.loads(_strip_json(raw))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao regenerar par Q&A: {exc}") from exc

    # Valida sources
    if isinstance(new_pair.get("sources"), list):
        new_pair["sources"] = [
            s for s in new_pair["sources"]
            if any(s.lower() in vt.lower() or vt.lower() in s.lower() for vt in valid_source_titles)
        ]

    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id}) or {}
    qa_pairs: list = (doc.get("examples") or {}).get(topic_id, {}).get("qa_pairs", [])

    if pair_index < len(qa_pairs):
        qa_pairs[pair_index] = new_pair
    else:
        qa_pairs.append(new_pair)

    col.update_one(
        {"id": roadmap_id},
        {"$set": {f"examples.{topic_id}.qa_pairs": qa_pairs}},
        upsert=False,
    )

    return {"pair_index": pair_index, "new_pair": new_pair, "qa_pairs": qa_pairs}


@router.post(
    "/roadmap/{roadmap_id}/regenerate-code-example",
    tags=["knowledge"],
    summary="Regenerar um exemplo de código específico de um tópico",
)
def regenerate_code_example(
    roadmap_id: str,
    body: dict,
    store: ArticleStore = Depends(get_article_store),
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    """Gera um novo exemplo de código e substitui o item no índice indicado."""
    topic_id          = body.get("topic_id", "")
    topic_title       = body.get("topic_title", "")
    topic_description = body.get("topic_description", "")
    example_index     = int(body.get("example_index", 0))
    provider          = body.get("provider", "gemini")
    model             = body.get("model", None)

    if not topic_title:
        raise HTTPException(status_code=400, detail="topic_title é obrigatório")

    search_query = f"{topic_title}. {topic_description}" if topic_description else topic_title
    results = store.search_knowledge(query=search_query, top_k=12)
    chunk_parts = [
        f"[{r.title}] (pág {r.page_number or '?'})\n{r.content[:600].strip()}"
        for r in results[:8]
    ]
    content = "\n\n".join(chunk_parts) if chunk_parts else "Sem conteúdo disponível na base."

    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="code_single",
                title=topic_title,
                content=content,
                provider=provider,
                model=model,
                metadata={"description": topic_description},
            )
        )
        raw = exec_result.output_text or ""
        new_example = _json_mod.loads(_strip_json(raw))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao regenerar código: {exc}") from exc

    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id}) or {}
    code_examples: list = (doc.get("code_examples") or {}).get(topic_id, {}).get("code_examples", [])

    if example_index < len(code_examples):
        code_examples[example_index] = new_example
    else:
        code_examples.append(new_example)

    col.update_one(
        {"id": roadmap_id},
        {"$set": {f"code_examples.{topic_id}.code_examples": code_examples}},
        upsert=False,
    )

    return {"example_index": example_index, "new_example": new_example, "code_examples": code_examples}


@router.post(
    "/roadmap/{roadmap_id}/code-interact",
    tags=["knowledge"],
    summary="Interagir com trecho de código selecionado (explicar / estender / novo arquivo)",
)
def code_interact(
    roadmap_id: str,
    body: dict,
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    """Ações interativas sobre um trecho de código: explain | extend | new_file."""
    action      = body.get("action", "explain")
    topic_title = body.get("topic_title", "")
    content     = body.get("content", "")   # full_code + snippet, pre-built by frontend
    provider    = body.get("provider", "gemini")
    model       = body.get("model", None)

    prompt_map = {
        "explain":  "code_explain",
        "extend":   "code_extend",
        "new_file": "code_new_file",
    }
    if action not in prompt_map:
        raise HTTPException(status_code=400, detail=f"Ação inválida: {action}")

    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name=prompt_map[action],
                content=content,
                title=topic_title,
                provider=provider,
            )
        )
        raw = exec_result.output_text or ""
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro na interação: {exc}") from exc

    return {
        "action":   action,
        "output":   raw,
        "provider": exec_result.provider,
        "model":    exec_result.model,
    }


@router.post(
    "/code/execute",
    tags=["knowledge"],
    summary="Executar código em sandbox (Piston)",
)
def code_execute(
    request: dict,
    settings: Settings = Depends(get_settings),
):
    import httpx as _httpx

    code: str = request.get("code", "")
    language: str = request.get("language", "java").lower()
    stdin: str = request.get("stdin", "")

    _lang_map = {
        "java": "java", "python": "python", "python3": "python",
        "javascript": "javascript", "js": "javascript",
        "typescript": "typescript", "ts": "typescript",
        "kotlin": "kotlin", "go": "go", "rust": "rust",
        "c": "c", "cpp": "c++", "c++": "c++", "bash": "bash", "sh": "bash",
    }
    runtime = _lang_map.get(language, language)
    piston_url = (getattr(settings, "piston_url", None) or "http://localhost:2000").rstrip("/")

    version = "*"
    try:
        with _httpx.Client(timeout=8.0) as client:
            rt_resp = client.get(f"{piston_url}/api/v2/runtimes")
            if rt_resp.is_success:
                for rt in rt_resp.json():
                    if rt.get("language") == runtime:
                        version = rt.get("version", "*")
                        break
    except Exception:
        pass

    filename = "Main.java" if runtime == "java" else f"main.{language}"
    payload = {
        "language": runtime, "version": version,
        "files": [{"name": filename, "content": code}],
        "stdin": stdin, "run_timeout": 10000, "compile_timeout": 15000,
    }

    try:
        with _httpx.Client(timeout=30.0) as client:
            resp = client.post(f"{piston_url}/api/v2/execute", json=payload)
            if not resp.is_success:
                raise HTTPException(status_code=502, detail=f"Piston error: {resp.text[:300]}")
            result = resp.json()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Piston indisponível: {exc}") from exc

    run = result.get("run", {})
    compile_ = result.get("compile", {})
    return {
        "stdout": run.get("stdout", ""),
        "stderr": run.get("stderr", "") or compile_.get("stderr", ""),
        "exit_code": run.get("code", compile_.get("code", -1)),
        "language": runtime,
        "version": version,
    }


@router.post(
    "/roadmap/{roadmap_id}/enrich",
    tags=["knowledge"],
    summary="Enriquece tópicos do roadmap com objetivo, dificuldade e tempo estimado",
)
def enrich_roadmap(
    roadmap_id: str,
    body: dict,
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    import json as _json

    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")

    provider   = body.get("provider", "gemini")
    force      = bool(body.get("force", False))
    title      = doc.get("title", doc.get("goal", ""))
    goal       = doc.get("goal", title)
    phases     = doc.get("phases", [])

    # Collect topics that need enrichment
    topics_to_enrich = []
    for p in phases:
        for t in p.get("topics", []):
            if force or not t.get("learning_objective"):
                topics_to_enrich.append({
                    "id": t["id"],
                    "title": t.get("title", ""),
                    "description": t.get("description", "")[:200],
                })

    if not topics_to_enrich:
        return _strip_mongo_id(doc)

    # Process in batches of 5 to keep requests small and avoid connection drops
    BATCH = 5
    enrichment_map: dict[str, dict] = {}

    for i in range(0, len(topics_to_enrich), BATCH):
        batch = topics_to_enrich[i : i + BATCH]
        topics_json = _json.dumps(batch, ensure_ascii=False, indent=2)
        last_exc = None
        result = None
        for attempt in range(3):
            try:
                result = workflow.execute_prompt(
                    PromptExecutionRequest(
                        prompt_name="enrich_topics",
                        content=goal,
                        provider=provider,
                        title=title,
                        metadata={"topics_json": topics_json},
                    )
                )
                last_exc = None
                break
            except RuntimeError as exc:
                last_exc = exc
                import time as _time; _time.sleep(2 ** attempt)
        if last_exc is not None:
            raise HTTPException(status_code=502, detail=str(last_exc)) from last_exc

        raw = result.output_text.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        try:
            parsed = _json.loads(raw)
            for item in parsed.get("enrichments", []):
                tid = item.get("id")
                if tid:
                    enrichment_map[tid] = item
        except Exception:
            continue

    # Write enrichment fields back into phases in MongoDB
    update_set: dict = {}
    for pi, p in enumerate(phases):
        for ti, t in enumerate(p.get("topics", [])):
            enr = enrichment_map.get(t["id"])
            if enr:
                base = f"phases.{pi}.topics.{ti}"
                update_set[f"{base}.learning_objective"] = enr.get("learning_objective", "")
                update_set[f"{base}.difficulty"]         = enr.get("difficulty")
                update_set[f"{base}.estimated_time"]     = enr.get("estimated_time", "")

    if update_set:
        col.update_one({"id": roadmap_id}, {"$set": update_set})

    updated = col.find_one({"id": roadmap_id})
    return _strip_mongo_id(updated)


@router.post(
    "/roadmap/{roadmap_id}/explain-node/{topic_id}",
    tags=["knowledge"],
    summary="Gera explicação multidimensional de um tópico (6 perspectivas)",
)
def explain_node(
    roadmap_id: str,
    topic_id: str,
    body: dict,
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    import json as _json

    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")

    provider = body.get("provider", "gemini")

    # Try to find the topic in the roadmap phases
    topic_title = (body.get("topic_title") or "").strip()
    topic_desc  = (body.get("topic_description") or "").strip()

    for phase in doc.get("phases", []):
        for t in phase.get("topics", []):
            if t.get("id") == topic_id:
                topic_title = topic_title or t.get("title", "")
                topic_desc  = topic_desc  or t.get("description", "")
                break

    if not topic_title:
        raise HTTPException(status_code=404, detail="Tópico não encontrado")

    # Return cached explanation if available
    cached = (doc.get("explanations") or {}).get(topic_id)
    if cached and not body.get("force_regen"):
        return cached

    roadmap_goal = doc.get("goal", doc.get("title", ""))

    try:
        result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="explain_node",
                content=topic_desc or topic_title,
                provider=provider,
                title=topic_title,
                metadata={"roadmap_goal": roadmap_goal},
            )
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    # Parse JSON from LLM output
    raw = result.output_text.strip()
    # Strip markdown fences if present
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    try:
        explanation = _json.loads(raw)
    except Exception:
        # Fallback: return raw text in beginner field
        explanation = {"beginner": raw, "technical": "", "analogy": "", "real_case": "", "code_example": "", "common_mistakes": ""}

    payload = {
        "topic_id": topic_id,
        "topic_title": topic_title,
        "provider": result.provider,
        "model": result.model,
        **explanation,
    }

    # Cache in MongoDB
    col.update_one(
        {"id": roadmap_id},
        {"$set": {f"explanations.{topic_id}": payload}},
    )

    return payload


@router.get(
    "/roadmap/{roadmap_id}/presentation",
    tags=["knowledge"],
    summary="Retorna apresentação salva do roadmap",
)
def get_presentation(roadmap_id: str):
    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")
    return {"presentation": doc.get("presentation")}


@router.post(
    "/roadmap/{roadmap_id}/presentation",
    tags=["knowledge"],
    summary="Gera apresentação narrativa de 5 slides do roadmap",
)
def generate_presentation(
    roadmap_id: str,
    body: dict,
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    import json as _json

    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")

    provider = body.get("provider", "gemini")
    title    = doc.get("title", doc.get("goal", ""))
    goal     = doc.get("goal", title)
    phases   = doc.get("phases", [])

    phase_lines: list[str] = []
    for p in phases:
        topics = "; ".join(t.get("title", "") for t in p.get("topics", []))
        phase_lines.append(f"Fase: {p.get('title','')} ({p.get('duration','')})\n  Tópicos: {topics}")
        for t in p.get("topics", []):
            if t.get("description"):
                phase_lines.append(f"  - {t['title']}: {t['description'][:180]}")
    roadmap_summary = "\n".join(phase_lines)

    try:
        result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="presentation_mode",
                content=goal,
                provider=provider,
                title=title,
                metadata={"roadmap_summary": roadmap_summary},
            )
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    raw = result.output_text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    try:
        data = _json.loads(raw)
        slides = data.get("slides", [])
    except Exception:
        slides = [{"index": 0, "title": title, "subtitle": "", "content": raw, "bullets": None, "highlight": None}]

    # Ensure exactly 5 slides
    slides = slides[:5]

    payload = {
        "roadmap_id": roadmap_id,
        "roadmap_title": title,
        "slides": slides,
        "provider": result.provider,
        "model": result.model,
    }

    col.update_one({"id": roadmap_id}, {"$set": {"presentation": payload}})

    return payload


@router.get(
    "/roadmap/{roadmap_id}/teaching-studio",
    tags=["knowledge"],
    summary="Retorna plano didático salvo do roadmap",
)
def get_teaching_studio(roadmap_id: str):
    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")
    plan = doc.get("teaching_studio")
    return {"plan": plan}


@router.post(
    "/roadmap/{roadmap_id}/teaching-studio",
    tags=["knowledge"],
    summary="Gera plano didático completo com base no roadmap",
)
def generate_teaching_studio(
    roadmap_id: str,
    body: dict,
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    import json as _json

    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")

    provider      = body.get("provider", "gemini")
    custom_prompt = (body.get("custom_instructions") or "").strip()

    title  = doc.get("title", doc.get("goal", ""))
    goal   = doc.get("goal", title)
    phases = doc.get("phases", [])

    # Build roadmap summary
    phase_lines: list[str] = []
    for p in phases:
        topics = "; ".join(t.get("title", "") for t in p.get("topics", []))
        phase_lines.append(f"Fase: {p.get('title','')} ({p.get('duration','')})\n  Tópicos: {topics}")
        for t in p.get("topics", []):
            if t.get("description"):
                phase_lines.append(f"  - {t['title']}: {t['description'][:200]}")
    roadmap_summary = "\n".join(phase_lines)

    custom_instructions = f"Instruções adicionais: {custom_prompt}" if custom_prompt else ""

    try:
        result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="teaching_studio",
                content=goal,
                provider=provider,
                title=title,
                metadata={
                    "roadmap_summary": roadmap_summary,
                    "custom_instructions": custom_instructions,
                },
            )
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    raw = result.output_text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    try:
        plan = _json.loads(raw)
    except Exception:
        plan = {"didactic_sequence": raw, "lesson_plan": "", "mentorship_script": "", "review_questions": ""}

    payload = {
        "roadmap_id": roadmap_id,
        "roadmap_title": title,
        "provider": result.provider,
        "model": result.model,
        **plan,
    }

    col.update_one({"id": roadmap_id}, {"$set": {"teaching_studio": payload}})

    return payload
