"""Roadmaps: geração, CRUD, revisão, expansão e chat."""
from __future__ import annotations

import json as _json_mod
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException

from jira_issue_rag.api.deps import (
    _chats_col,
    _format_knowledge_context,
    _roadmap_col,
    _roadmap_graph,
    _strip_json,
    _strip_mongo_id,
    get_article_store,
    get_workflow,
)
from jira_issue_rag.knowledge.store import ArticleStore
from jira_issue_rag.shared.models import (
    PromptExecutionRequest,
    RoadmapConnection,
    RoadmapGenerateRequest,
    RoadmapGenerateResponse,
    RoadmapPhase,
    RoadmapTopicItem,
)
from jira_issue_rag.validation.workflow import ValidationWorkflow

router = APIRouter()


@router.post(
    "/roadmap/generate",
    response_model=RoadmapGenerateResponse,
    tags=["knowledge"],
    summary="Gerar roadmap de aprendizado/desenvolvimento",
    description=(
        "Busca os documentos mais relevantes da base de conhecimento para o objetivo informado "
        "e usa um LLM (OpenAI, Gemini ou Ollama) para gerar um roadmap estruturado em fases "
        "com tópicos, recursos e prerequisitos."
    ),
)
def generate_roadmap(
    request: RoadmapGenerateRequest,
    store: ArticleStore = Depends(get_article_store),
    workflow: ValidationWorkflow = Depends(get_workflow),
) -> RoadmapGenerateResponse:
    import json as _json

    # ── 1. Catálogo: documentos e seus tópicos relevantes (do grafo em cache) ─
    catalog: dict[str, dict] = {}  # doc_id → {title, topics}
    try:
        for node in store.knowledge_graph().nodes:
            catalog[node.doc_id] = {"title": node.title, "topics": node.topics}
    except Exception:
        catalog = {}

    # ── 2. Busca híbrida em todas as coleções da base ─────────────────────────
    query = request.context_query or request.goal
    top_k = max(request.top_k, 30)  # sempre pelo menos 30 chunks
    results = store.search_knowledge(query=query, top_k=top_k)

    # ── 3. Monta contexto: catálogo + trechos relevantes ─────────────────────
    catalog_lines: list[str] = []
    for info in catalog.values():
        topics_str = ", ".join(info["topics"][:8]) if info["topics"] else "sem tópicos"
        catalog_lines.append(f"- {info['title']} (tópicos: {topics_str})")

    chunk_parts: list[str] = []
    for r in results:
        snippet = r.content[:500].strip()
        chunk_parts.append(f"[{r.title}] {snippet}")

    context_text = ""
    if catalog_lines:
        context_text += "=== LIVROS/DOCUMENTOS DISPONÍVEIS NA BASE ===\n" + "\n".join(catalog_lines)
    if chunk_parts:
        context_text += "\n\n=== TRECHOS MAIS RELEVANTES ===\n" + "\n\n".join(chunk_parts)
    if not context_text.strip():
        context_text = "Nenhum documento disponivel na base de conhecimento."

    # Execute roadmap generation prompt
    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="roadmap_generate",
                content=context_text,
                provider=request.provider,
                title=request.goal,
                metadata={"goal": request.goal, "context_docs": len(results)},
            )
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    raw_output = exec_result.output_text.strip()

    # Parse JSON output
    phases: list[RoadmapPhase] = []
    connections: list[RoadmapConnection] = []
    title = request.goal
    goal = request.goal

    try:
        # Strip markdown code fences if present
        clean = raw_output
        if clean.startswith("```"):
            lines = clean.split("\n")
            clean = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
        data = _json.loads(clean)
        title = data.get("title", request.goal)
        goal = data.get("goal", request.goal)
        for ph in data.get("phases", []):
            topics = [
                RoadmapTopicItem(
                    id=t.get("id", ""),
                    title=t.get("title", ""),
                    description=t.get("description", ""),
                    resources=t.get("resources", []),
                    prerequisites=t.get("prerequisites", []),
                )
                for t in ph.get("topics", [])
            ]
            phases.append(RoadmapPhase(
                id=ph.get("id", ""),
                title=ph.get("title", ""),
                duration=ph.get("duration", ""),
                description=ph.get("description", ""),
                topics=topics,
            ))
        for conn in data.get("connections", []):
            connections.append(RoadmapConnection(**{"from": conn.get("from", ""), "to": conn.get("to", ""), "label": conn.get("label", "")}))
    except Exception:
        pass

    # ── 4. Validação determinística das referências ───────────────────────────
    # Filtra resources de cada tópico para manter apenas títulos que existem
    # no catálogo da KB (correspondência parcial, case-insensitive).
    if catalog:
        catalog_titles_lower = [t.lower() for t in (info["title"] for info in catalog.values())]
        catalog_titles_orig  = [info["title"] for info in catalog.values()]
        for phase in phases:
            for topic in phase.topics:
                validated: list[str] = []
                for res in topic.resources:
                    res_l = res.lower()
                    # keep if any catalog title contains or is contained by the resource string
                    if any(res_l in ct or ct in res_l for ct in catalog_titles_lower):
                        # store the canonical catalog title (first match)
                        match = next(
                            (catalog_titles_orig[i] for i, ct in enumerate(catalog_titles_lower) if res_l in ct or ct in res_l),
                            res,
                        )
                        if match not in validated:
                            validated.append(match)
                topic.resources = validated

    return RoadmapGenerateResponse(
        title=title,
        goal=goal,
        phases=phases,
        connections=connections,
        provider=exec_result.provider,
        model=exec_result.model,
        context_docs_used=len(catalog) or len(results),
        raw_output=raw_output,
    )


@router.post(
    "/roadmap/save",
    tags=["knowledge"],
    summary="Salvar roadmap gerado no MongoDB",
)
def save_roadmap(roadmap: RoadmapGenerateResponse):
    col = _roadmap_col()
    rid = uuid.uuid4().hex[:10]
    payload = roadmap.model_dump(by_alias=True)
    payload["id"] = rid
    payload["created_at"] = datetime.now(timezone.utc).isoformat()
    payload["examples"] = {}          # {topic_id: {topic_title, generated_at, qa_pairs}}
    payload["node_positions"] = {}
    payload["expanded_nodes"] = []    # [{id, parent_id, title, description, color}]
    col.insert_one(payload)
    # Sync to Neo4j graph
    graph = _roadmap_graph()
    if graph:
        try:
            graph.sync_roadmap(payload)
        except Exception:
            pass
        finally:
            graph.close()
    return {"id": rid, "saved": True}


@router.get(
    "/roadmap/list",
    tags=["knowledge"],
    summary="Listar roadmaps salvos",
)
def list_roadmaps():
    col = _roadmap_col()
    docs = col.find(
        {},
        {"id": 1, "title": 1, "goal": 1, "provider": 1, "model": 1,
         "created_at": 1, "phases": 1},
        sort=[("created_at", -1)],
    )
    items = []
    for d in docs:
        phases = d.get("phases", [])
        items.append({
            "id": d.get("id", str(d.get("_id", ""))),
            "title": d.get("title", ""),
            "goal": d.get("goal", ""),
            "provider": d.get("provider", ""),
            "model": d.get("model", ""),
            "created_at": d.get("created_at", ""),
            "phase_count": len(phases),
            "topic_count": sum(len(p.get("topics", [])) for p in phases),
        })
    return {"roadmaps": items}


@router.get(
    "/roadmap/{roadmap_id}",
    tags=["knowledge"],
    summary="Carregar roadmap salvo",
)
def get_roadmap(roadmap_id: str):
    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")
    return _strip_mongo_id(doc)


@router.delete(
    "/roadmap/{roadmap_id}",
    tags=["knowledge"],
    summary="Deletar roadmap salvo",
)
def delete_roadmap(roadmap_id: str):
    col = _roadmap_col()
    col.delete_one({"id": roadmap_id})
    graph = _roadmap_graph()
    if graph:
        try:
            graph.delete_roadmap(roadmap_id)
        except Exception:
            pass
        finally:
            graph.close()
    return {"deleted": True}


@router.patch(
    "/roadmap/{roadmap_id}/positions",
    tags=["knowledge"],
    summary="Salvar posições dos nós do mindmap",
)
def update_roadmap_positions(roadmap_id: str, body: dict):
    col = _roadmap_col()
    col.update_one(
        {"id": roadmap_id},
        {"$set": {"node_positions": body.get("positions", {})}},
    )
    return {"saved": True}


@router.patch(
    "/roadmap/{roadmap_id}/expansions",
    tags=["knowledge"],
    summary="Salvar nós expandidos do mindmap",
)
def update_roadmap_expansions(roadmap_id: str, body: dict):
    col = _roadmap_col()
    col.update_one(
        {"id": roadmap_id},
        {"$set": {"expanded_nodes": body.get("expanded_nodes", [])}},
        upsert=False,
    )
    return {"saved": True}


@router.post(
    "/roadmap/{roadmap_id}/review",
    tags=["knowledge"],
    summary="Revisar roadmap: corrige referências e melhora descrições via LLM",
)
def review_roadmap(
    roadmap_id: str,
    body: dict,
    store: ArticleStore = Depends(get_article_store),
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    """Valida e corrige os resources de cada tópico com base no catálogo real da KB.

    Envia ao LLM apenas IDs + títulos + resources atuais (payload mínimo)
    e aplica as correções de volta nas fases sem reescrever o roadmap inteiro.
    """
    import httpx as _httpx

    provider = body.get("provider", "gemini")

    # Load roadmap
    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")
    existing_phases: list[dict] = doc.get("phases", [])

    # Build KB catalog via Qdrant scroll
    qdrant_url = (store.settings.qdrant_url or "http://localhost:6333").rstrip("/")
    catalog_titles: list[str] = []
    try:
        with _httpx.Client(timeout=30.0) as _client:
            offset = None
            seen: set[str] = set()
            while True:
                scroll_body: dict = {
                    "limit": 250, "with_payload": True, "with_vector": False,
                    "filter": {"must": [{"key": "doc_type", "match": {"value": "article"}}]},
                }
                if offset is not None:
                    scroll_body["offset"] = offset
                resp = _client.post(f"{qdrant_url}/collections/articles/points/scroll", json=scroll_body)
                if not resp.is_success:
                    break
                data = resp.json()
                for pt in data.get("result", {}).get("points", []):
                    pl = pt.get("payload", {})
                    did = pl.get("doc_id", "")
                    title = pl.get("title") or did
                    if did and did not in seen:
                        seen.add(did)
                        catalog_titles.append(title)
                next_offset = data.get("result", {}).get("next_page_offset")
                if not next_offset or not data.get("result", {}).get("points"):
                    break
                offset = next_offset
    except Exception:
        pass

    catalog_text = (
        "Nenhum documento disponível."
        if not catalog_titles
        else "\n".join(f"- {t}" for t in catalog_titles)
    )

    # Build lean topics list (only id + title + current resources — no descriptions)
    lean_topics: list[dict] = []
    for phase in existing_phases:
        for topic in phase.get("topics", []):
            lean_topics.append({
                "id":               topic.get("id", ""),
                "title":            topic.get("title", ""),
                "current_resources": topic.get("resources", []),
            })

    topics_json = _json_mod.dumps(lean_topics, ensure_ascii=False)

    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="roadmap_validate_refs",
                content=catalog_text,
                title=doc.get("title", ""),
                provider=provider,
                metadata={"topics_json": topics_json},
            )
        )
        raw = exec_result.output_text or ""
        result = _json_mod.loads(_strip_json(raw))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro na revisão: {exc}") from exc

    # Apply updates: patch only the resources field per topic id
    updates_map: dict[str, list[str]] = {
        u["id"]: u["resources"]
        for u in result.get("updates", [])
        if "id" in u and "resources" in u
    }

    updated_phases = []
    for phase in existing_phases:
        updated_topics = []
        for topic in phase.get("topics", []):
            tid = topic.get("id", "")
            if tid in updates_map:
                topic = {**topic, "resources": updates_map[tid]}
            updated_topics.append(topic)
        updated_phases.append({**phase, "topics": updated_topics})

    col.update_one(
        {"id": roadmap_id},
        {"$set": {"phases": updated_phases, "reviewed_at": datetime.now(timezone.utc).isoformat()}},
    )

    updated_doc = col.find_one({"id": roadmap_id})
    return _strip_mongo_id(updated_doc)


@router.post(
    "/roadmap/{roadmap_id}/save-interaction",
    tags=["knowledge"],
    summary="Salvar interação (pergunta/resposta) vinculada ao roadmap",
)
def save_roadmap_interaction(roadmap_id: str, body: dict):
    """Persiste uma pergunta e resposta feita pelo usuário no painel de conhecimento."""
    col = _roadmap_col()
    interaction = {
        "asked_at": datetime.now(timezone.utc).isoformat(),
        "query":    body.get("query", ""),
        "answer":   body.get("answer", ""),
        "sources":  body.get("sources", []),
        "context":  body.get("context", ""),   # topicTitle
    }
    col.update_one(
        {"id": roadmap_id},
        {"$push": {"interactions": interaction}},
        upsert=False,
    )
    return {"saved": True}


@router.post(
    "/roadmap/{roadmap_id}/expand",
    tags=["knowledge"],
    summary="Expandir roadmap existente com novas fases via LLM",
)
def expand_roadmap(
    roadmap_id: str,
    body: dict,
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    """Carrega o roadmap, pede ao LLM novas fases e mescla no MongoDB sem perder as existentes."""
    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")

    expansion_request = body.get("expansion", "").strip()
    provider = body.get("provider", "gemini")
    model = body.get("model", None)

    if not expansion_request:
        raise HTTPException(status_code=400, detail="expansion é obrigatório")

    # Build context: summarise existing phases so the LLM doesn't repeat them
    existing_phases = doc.get("phases", [])
    phase_lines = []
    for p in existing_phases:
        topics_str = ", ".join(t.get("title", "") for t in p.get("topics", []))
        phase_lines.append(f"- Fase '{p.get('title', '')}' ({p.get('duration', '')}): {topics_str}")
    title_context = (
        f"Roadmap: {doc.get('title', doc.get('goal', ''))}\n\n"
        f"Fases existentes:\n" + "\n".join(phase_lines)
    )

    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="roadmap_expand",
                title=title_context,
                content=expansion_request,
                provider=provider,
                model=model,
            )
        )
        raw = exec_result.output_text or ""
        parsed = _json_mod.loads(_strip_json(raw))
        new_phases = parsed.get("phases", [])
        new_connections = parsed.get("connections", [])
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erro ao expandir: {exc}") from exc

    if not new_phases:
        raise HTTPException(status_code=422, detail="LLM não retornou novas fases. Tente reformular a solicitação.")

    updated_phases = existing_phases + new_phases
    existing_conns = doc.get("connections", [])
    col.update_one(
        {"id": roadmap_id},
        {"$set": {"phases": updated_phases, "connections": existing_conns + new_connections}},
    )

    updated_doc = col.find_one({"id": roadmap_id})
    return _strip_mongo_id(updated_doc)


@router.patch(
    "/roadmap/{roadmap_id}/edit-node",
    tags=["knowledge"],
    summary="Editar campos de um tópico ou fase do roadmap",
)
def edit_roadmap_node(roadmap_id: str, body: dict):
    """Atualiza title/description/resources/duration de um nó identificado pelo id."""
    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Roadmap não encontrado")

    node_id = body.get("node_id", "")
    updates = body.get("updates", {})

    if not node_id:
        raise HTTPException(status_code=400, detail="node_id é obrigatório")

    phases = doc.get("phases", [])
    changed = False

    for phase in phases:
        if phase.get("id") == node_id:
            for f in ("title", "description", "duration"):
                if f in updates:
                    phase[f] = updates[f]
            changed = True
            break
        for topic in phase.get("topics", []):
            if topic.get("id") == node_id:
                for f in ("title", "description", "resources"):
                    if f in updates:
                        topic[f] = updates[f]
                changed = True
                break
        if changed:
            break

    if not changed:
        raise HTTPException(status_code=404, detail="Nó não encontrado no roadmap")

    col.update_one({"id": roadmap_id}, {"$set": {"phases": phases}})
    return {"updated": True}


@router.post(
    "/roadmap/expand-topic",
    tags=["knowledge"],
    summary="Expandir tópico em subtópicos/conceitos-chave",
)
def expand_topic(
    request: dict,
    store: ArticleStore = Depends(get_article_store),
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    import json as _json

    topic_title: str = request.get("topic_title", "")
    topic_description: str = request.get("topic_description", "")
    roadmap_goal: str = request.get("roadmap_goal", "")
    provider: str = request.get("provider", "gemini")
    top_k: int = int(request.get("top_k", 8))

    # Busca contexto relevante em todas as coleções da base
    merged = store.search_knowledge(query=f"{topic_title}. {topic_description}".strip(" ."), top_k=top_k)
    context = _format_knowledge_context(merged, max_chars_per_chunk=700)

    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="expand_topic",
                content=context or "Sem contexto disponível na base.",
                provider=provider,
                title=topic_title,
                metadata={"title": topic_title, "description": topic_description, "roadmap_goal": roadmap_goal},
            )
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    raw = exec_result.output_text.strip()
    if raw.startswith("```"):
        lines = raw.split("\n")
        raw = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])

    try:
        data = _json.loads(raw)
        subtopics = data.get("subtopics", [])
    except Exception:
        raise HTTPException(status_code=502, detail=f"LLM retornou JSON inválido: {raw[:200]}")

    # Sync expanded subtopics to Neo4j
    if saved_id := request.get("roadmap_id", ""):
        graph = _roadmap_graph()
        if graph:
            try:
                for st in subtopics:
                    graph.sync_expanded_node(saved_id, {
                        "id": st.get("id", ""),
                        "parent_id": request.get("parent_topic_id", ""),
                        "title": st.get("title", ""),
                        "description": st.get("description", ""),
                        "color": request.get("color", ""),
                    })
            except Exception:
                pass
            finally:
                graph.close()

    return {"subtopics": subtopics}


def _build_roadmap_context(doc: dict) -> str:
    """Serializa o roadmap completo (fases, tópicos e subtópicos expandidos) para o prompt."""
    lines = [
        f"Título: {doc.get('title', '')}",
        f"Objetivo: {doc.get('goal', '')}",
        "",
    ]

    # Index expanded nodes by parent_id for quick lookup
    expanded_by_parent: dict[str, list[dict]] = {}
    for exp in (doc.get("expanded_nodes") or []):
        pid = exp.get("parent_id", "")
        if pid:
            expanded_by_parent.setdefault(pid, []).append(exp)

    for phase in (doc.get("phases") or []):
        lines.append(f"Fase: {phase.get('title','')} ({phase.get('duration','')})")
        for topic in (phase.get("topics") or []):
            tid = topic.get("id", "")
            lines.append(f"  • {topic.get('title','')}: {topic.get('description','')}")
            for sub in expanded_by_parent.get(tid, []):
                lines.append(f"    ◦ {sub.get('title','')}: {sub.get('description','')}")
    return "\n".join(lines)


@router.post(
    "/roadmap/{roadmap_id}/chat",
    tags=["knowledge"],
    summary="Enviar mensagem ao tutor do roadmap",
)
def roadmap_chat(
    roadmap_id: str,
    body: dict,
    store: ArticleStore = Depends(get_article_store),
    workflow: ValidationWorkflow = Depends(get_workflow),
):
    message:      str  = body.get("message", "").strip()
    provider:     str  = body.get("provider", "gemini")
    node_context: dict = body.get("node_context") or {}

    if not message:
        raise HTTPException(status_code=400, detail="message é obrigatório")

    node_title = node_context.get("title", "")
    node_desc  = node_context.get("description", "")
    node_ctx_text = (
        f'[Falando sobre o tópico: "{node_title}"]\n{node_desc}'.strip()
        if node_title else ""
    )
    question_for_llm = f"{node_ctx_text}\n\n{message}".strip() if node_ctx_text else message

    # ── Carrega roadmap ────────────────────────────────────────────────────────
    col = _roadmap_col()
    roadmap_doc = col.find_one({"id": roadmap_id}) or {}
    roadmap_context = _build_roadmap_context(roadmap_doc)
    roadmap_goal = roadmap_doc.get("goal", "")

    # ── Carrega histórico da conversa ─────────────────────────────────────────
    chats = _chats_col()
    chat_doc = chats.find_one({"roadmap_id": roadmap_id}) or {}
    history: list[dict] = chat_doc.get("messages", [])

    # ── Contexto do grafo Neo4j ────────────────────────────────────────────────
    # Se há nó pinado: vizinhança detalhada do nó.
    # Se não há nó pinado: contexto estrutural completo do roadmap (todos os nós).
    graph_context = ""
    graph = _roadmap_graph()
    if graph:
        try:
            _nc_id = node_context.get("id", "")
            if _nc_id:
                graph_context = graph.get_node_neighbourhood(roadmap_id, _nc_id)
            else:
                graph_context = graph.get_full_roadmap_context(roadmap_id)
        except Exception:
            pass
        finally:
            graph.close()
    if graph_context and not node_title:
        # Full graph replaces the MongoDB-serialized context (more complete)
        roadmap_context = graph_context
    elif graph_context and node_title:
        question_for_llm = f"{graph_context}\n\n{question_for_llm}"

    # ── Busca contexto da KB (articles + books) ───────────────────────────────
    search_q = f"{roadmap_goal} {node_title} {message}"[:300]
    kb_results = store.search_knowledge(query=search_q, top_k=12)
    content = "\n\n".join(
        f"[{r.title}]\n{r.content[:500].strip()}" for r in kb_results[:8]
    ) or "Sem contexto disponível na base."

    # ── Monta histórico em texto (últimas 10 trocas) ──────────────────────────
    history_text = "\n".join(
        f"{'Estudante' if m['role'] == 'user' else 'Tutor'}: {m['content']}"
        for m in history[-20:]
    ) or "(conversa nova)"

    # ── Chama LLM ─────────────────────────────────────────────────────────────
    try:
        exec_result = workflow.execute_prompt(
            PromptExecutionRequest(
                prompt_name="roadmap_chat",
                content=content,
                provider=provider,
                title=message,
                metadata={
                    "roadmap_context": roadmap_context,
                    "history": history_text,
                    "question": question_for_llm,
                },
            )
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    response_text = exec_result.output_text.strip()
    now = datetime.now(timezone.utc).isoformat()

    # ── Salva histórico ───────────────────────────────────────────────────────
    new_messages = history + [
        {"role": "user",      "content": message,       "timestamp": now},
        {"role": "assistant", "content": response_text, "timestamp": now},
    ]
    chats.update_one(
        {"roadmap_id": roadmap_id},
        {"$set": {
            "roadmap_id": roadmap_id,
            "messages":   new_messages,
            "updated_at": now,
        }},
        upsert=True,
    )

    return {"response": response_text, "messages": new_messages}


@router.get(
    "/roadmap/{roadmap_id}/chat",
    tags=["knowledge"],
    summary="Buscar histórico do chat do roadmap",
)
def get_roadmap_chat(roadmap_id: str):
    chats = _chats_col()
    doc = chats.find_one({"roadmap_id": roadmap_id}) or {}
    return {"messages": doc.get("messages", [])}


@router.delete(
    "/roadmap/{roadmap_id}/chat",
    tags=["knowledge"],
    summary="Limpar histórico do chat do roadmap",
)
def clear_roadmap_chat(roadmap_id: str):
    chats = _chats_col()
    chats.update_one(
        {"roadmap_id": roadmap_id},
        {"$set": {"messages": [], "updated_at": datetime.now(timezone.utc).isoformat()}},
        upsert=True,
    )
    return {"ok": True}


@router.get(
    "/roadmap/{roadmap_id}/progress",
    tags=["knowledge"],
    summary="Retorna o progresso (checklist) do roadmap",
)
def get_roadmap_progress(roadmap_id: str):
    col = _roadmap_col()
    doc = col.find_one({"id": roadmap_id}) or {}
    return {"progress": doc.get("progress", {})}


@router.patch(
    "/roadmap/{roadmap_id}/progress",
    tags=["knowledge"],
    summary="Salva o progresso (checklist) do roadmap",
)
def update_roadmap_progress(roadmap_id: str, body: dict):
    col = _roadmap_col()
    col.update_one(
        {"id": roadmap_id},
        {"$set": {"progress": body.get("progress", {})}},
        upsert=True,
    )
    return {"ok": True}
