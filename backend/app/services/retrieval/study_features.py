"""
Study features retrieval service — Study Map, Learning Path, Node Dossier, Communities, and Exam Gist.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

from langchain_core.prompts import ChatPromptTemplate
from neo4j.exceptions import Neo4jError, ServiceUnavailable
from pydantic import BaseModel, Field
from qdrant_client.http.exceptions import ApiException
from qdrant_client.http.models import FieldCondition, Filter, MatchValue

from app.db.neo4j import get_neo4j_driver
from app.db.qdrant import CHUNKS_COLLECTION, get_qdrant_client
from app.llm.client import get_synthesis_model
from app.llm.embeddings import get_embedding_service
from app.llm.prompts import EXAM_GIST_PROMPT, ExamGistResult

logger = logging.getLogger(__name__)


def get_study_map(document_id: str) -> dict[str, Any]:
    """
    Retrieve textbook hierarchy (Chapter -> Section -> Topic -> Subtopic)
    and construct both a nested tree and a flat nodes/edges representation.
    """
    chapters_dict: dict[str, dict[str, Any]] = {}
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []

    try:
        driver = get_neo4j_driver()
        cypher = """
        MATCH (c:Chapter {document_id: $doc_id})
        OPTIONAL MATCH (c)-[:CONTAINS_SECTION]->(s:Section {document_id: $doc_id})
        OPTIONAL MATCH (s)-[:CONTAINS_TOPIC]->(t:Topic {document_id: $doc_id})
        OPTIONAL MATCH (t)-[:CONTAINS_SUBTOPIC]->(st:Subtopic {document_id: $doc_id})
        RETURN c, s, t, st
        ORDER BY c.chapter_number, c.title, s.title, t.name, st.name
        """
        with driver.session() as session:
            result = session.run(cypher, doc_id=document_id)
            for record in result:
                c = record["c"]
                s = record["s"]
                t = record["t"]
                st = record["st"]

                if not c:
                    continue

                c_id = c["id"]
                if c_id not in chapters_dict:
                    chapters_dict[c_id] = {
                        "id": c_id,
                        "title": c.get("title", c_id),
                        "chapter_number": c.get("chapter_number"),
                        "sections": {},
                    }
                    nodes[c_id] = {
                        "id": c_id,
                        "name": c.get("title", c_id),
                        "type": "CHAPTER",
                        "description": f"Chapter {c.get('chapter_number', '')}",
                        "level": 3,
                    }

                if s:
                    s_id = s["id"]
                    if s_id not in chapters_dict[c_id]["sections"]:
                        chapters_dict[c_id]["sections"][s_id] = {
                            "id": s_id,
                            "title": s.get("title", s_id),
                            "summary": s.get("summary", ""),
                            "topics": {},
                        }
                        nodes[s_id] = {
                            "id": s_id,
                            "name": s.get("title", s_id),
                            "type": "SECTION",
                            "description": s.get("summary", ""),
                            "level": 2,
                        }
                        edges.append(
                            {
                                "source": c_id,
                                "target": s_id,
                                "relation": "CONTAINS_SECTION",
                                "description": "Chapter section",
                                "weight": 1.0,
                            }
                        )

                    if t:
                        t_id = t["id"]
                        sec_topics = chapters_dict[c_id]["sections"][s_id]["topics"]
                        if t_id not in sec_topics:
                            sec_topics[t_id] = {
                                "id": t_id,
                                "name": t.get("name", t_id),
                                "summary": t.get("summary", ""),
                                "subtopics": [],
                                "conceptually_links_to": [],
                            }
                            nodes[t_id] = {
                                "id": t_id,
                                "name": t.get("name", t_id),
                                "type": "TOPIC",
                                "description": t.get("summary", ""),
                                "level": 1,
                            }
                            edges.append(
                                {
                                    "source": s_id,
                                    "target": t_id,
                                    "relation": "CONTAINS_TOPIC",
                                    "description": "Section topic",
                                    "weight": 1.0,
                                }
                            )

                        if st:
                            st_id = st["id"]
                            sec_topics[t_id]["subtopics"].append(
                                {
                                    "id": st_id,
                                    "name": st.get("name", st_id),
                                    "summary": st.get("summary", ""),
                                    "needs_context": st.get("needs_context", False),
                                }
                            )
                            nodes[st_id] = {
                                "id": st_id,
                                "name": st.get("name", st_id),
                                "type": "SUBTOPIC",
                                "description": st.get("summary", ""),
                                "level": 0,
                            }
                            edges.append(
                                {
                                    "source": t_id,
                                    "target": st_id,
                                    "relation": "CONTAINS_SUBTOPIC",
                                    "description": "Topic subtopic",
                                    "weight": 1.0,
                                }
                            )

    except (Neo4jError, ServiceUnavailable, OSError) as exc:
        logger.warning("Neo4j study map fetch error: %s", exc)

    # Flatten nested dicts into list structures
    formatted_chapters: list[dict[str, Any]] = []
    for c_info in chapters_dict.values():
        sections_list: list[dict[str, Any]] = []
        for s_info in c_info["sections"].values():
            topics_list = list(s_info["topics"].values())
            sections_list.append(
                {
                    "id": s_info["id"],
                    "title": s_info["title"],
                    "summary": s_info["summary"],
                    "topics": topics_list,
                }
            )
        formatted_chapters.append(
            {
                "id": c_info["id"],
                "title": c_info["title"],
                "chapter_number": c_info["chapter_number"],
                "sections": sections_list,
            }
        )

    return {
        "document_id": document_id,
        "chapters": formatted_chapters,
        "nodes": list(nodes.values()),
        "edges": edges,
    }


def get_learning_path(document_id: str) -> list[dict[str, Any]]:
    """
    Generate an ordered learning path of topics and subtopics with prerequisite gates.
    """
    steps: list[dict[str, Any]] = []
    step_idx = 1
    prior_topic_names: list[str] = []

    try:
        driver = get_neo4j_driver()
        cypher = """
        MATCH (c:Chapter {document_id: $doc_id})
        OPTIONAL MATCH (c)-[:CONTAINS_SECTION]->(s:Section {document_id: $doc_id})
        OPTIONAL MATCH (s)-[:CONTAINS_TOPIC]->(t:Topic {document_id: $doc_id})
        OPTIONAL MATCH (t)-[:CONTAINS_SUBTOPIC]->(st:Subtopic {document_id: $doc_id})
        RETURN c, s, t, st
        ORDER BY c.chapter_number, c.title, s.title, t.name, st.name
        """
        seen_topics: set[str] = set()
        last_section_id: str | None = None

        with driver.session() as session:
            res = session.run(cypher, doc_id=document_id)
            for record in res:
                s = record["s"]
                t = record["t"]
                st = record["st"]

                if t and t["id"] not in seen_topics:
                    seen_topics.add(t["id"])
                    # Sibling topics under the same section can be studied interchangeably
                    curr_section_id = s["id"] if s else None
                    is_interchangeable = bool(
                        curr_section_id and curr_section_id == last_section_id
                    )
                    last_section_id = curr_section_id

                    steps.append(
                        {
                            "step_index": step_idx,
                            "id": t["id"],
                            "name": t.get("name", t["id"]),
                            "type": "TOPIC",
                            "summary": t.get("summary", ""),
                            "needs_context": False,
                            "prerequisites": list(prior_topic_names[-2:]),  # Immediate prerequisites
                            "is_interchangeable": is_interchangeable,
                        }
                    )
                    prior_topic_names.append(t.get("name", t["id"]))
                    step_idx += 1

                if st:
                    steps.append(
                        {
                            "step_index": step_idx,
                            "id": st["id"],
                            "name": st.get("name", st["id"]),
                            "type": "SUBTOPIC",
                            "summary": st.get("summary", ""),
                            "needs_context": st.get("needs_context", False),
                            "prerequisites": [t.get("name", t["id"])] if t else [],
                            "is_interchangeable": False,
                        }
                    )
                    step_idx += 1

            # Fallback for Research Mode documents (:Entity nodes instead of :Chapter/:Topic)
            if not steps:
                ent_cypher = """
                MATCH (e:Entity {document_id: $doc_id})
                OPTIONAL MATCH (pre:Entity {document_id: $doc_id})-[:CONNECTED_TO {document_id: $doc_id}]->(e)
                OPTIONAL MATCH (e)-[:CONNECTED_TO {document_id: $doc_id}]->(nxt:Entity {document_id: $doc_id})
                RETURN e,
                       collect(DISTINCT pre.name) AS prereq_names,
                       count(DISTINCT nxt) AS out_degree
                ORDER BY count(DISTINCT pre) ASC, out_degree DESC, e.name ASC
                """
                ent_res = session.run(ent_cypher, doc_id=document_id)
                for record in ent_res:
                    e = record["e"]
                    if not e:
                        continue
                    prereqs = [p for p in (record["prereq_names"] or []) if p]
                    steps.append(
                        {
                            "step_index": step_idx,
                            "id": e["id"],
                            "name": e.get("name", e["id"]),
                            "type": e.get("type", "CONCEPT"),
                            "summary": e.get("description", ""),
                            "needs_context": False,
                            "prerequisites": prereqs[:3],
                            "is_interchangeable": len(prereqs) == 0 and step_idx > 1,
                        }
                    )
                    step_idx += 1

    except (Neo4jError, ServiceUnavailable, OSError) as exc:
        logger.warning("Neo4j learning path fetch error: %s", exc)

    return steps


class CuratedSourcePassage(BaseModel):
    """A coherent, topic-focused passage extracted verbatim from the source document."""

    section_ref: str = Field(description="Source location label from the candidate passage, e.g. 'Page 3' or 'Passage #2'.")
    topic_role: str = Field(
        description="Short 2-4 word label describing how this passage relates to the topic, e.g. 'Core Definition', 'How It Works', 'Key Result'."
    )
    excerpt: str = Field(
        description=(
            "1 to 4 complete, coherent sentences copied cleanly from the provided source text "
            "that directly explain or discuss this topic. Never cut off mid-sentence and omit unrelated noise."
        )
    )


class TopicDossierSynthesis(BaseModel):
    """Structured pedagogical synthesis for the Topic Reader pane."""

    detailed_explanation: str = Field(
        description="A clear, thorough technical explanation of the topic."
    )
    source_coverage: Literal["in_source", "partially_extrapolated", "outside_source"] = Field(
        description=(
            "'in_source' if fully answered by the source excerpts; "
            "'partially_extrapolated' if partially in source and supplemented with outside knowledge; "
            "'outside_source' if not covered in the source excerpts and extrapolated from outside resources."
        )
    )
    source_coverage_note: str = Field(
        description=(
            "One clear sentence stating whether this explanation comes directly from the source "
            "material or was extrapolated using outside resources."
        )
    )
    eli10_explanation: str = Field(
        description=(
            "A complete, thorough, yet super simple explanation written as if explaining to a curious 10-year-old. "
            "Do NOT skip details: cover EVERY key idea, step, component, and connection from the topic and source "
            "passages, translating every technical term into plain everyday words and relatable analogies across "
            "clear short paragraphs."
        )
    )
    curated_passages: list[CuratedSourcePassage] = Field(
        default_factory=list,
        description=(
            "Up to 3 coherent, complete-sentence passages from the provided source document candidates "
            "that specifically explain or ground this topic. Return [] if none of the candidates are relevant."
        ),
    )


_TOPIC_DOSSIER_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are an expert academic tutor creating a focused, coherent topic reader.\n"
            "Given a topic, its graph relationships, and candidate passages from the source document:\n"
            "1. Write a thorough, well-structured `detailed_explanation`.\n"
            "2. Honestly assess `source_coverage`:\n"
            "   - Use 'in_source' ONLY if the provided source candidates actually explain this topic.\n"
            "   - Use 'partially_extrapolated' if the source mentions it briefly and you added outside knowledge.\n"
            "   - Use 'outside_source' if the source candidates do NOT cover it and you had to extrapolate from outside resources.\n"
            "3. State this clearly in `source_coverage_note`.\n"
            "4. Write `eli10_explanation` as if explaining to a curious 10-year-old, WITHOUT leaving anything out: "
            "cover EVERY detail, step, component, and relationship from the topic and source passages, translating "
            "all technical jargon into simple everyday words, relatable analogies, and clear short paragraphs so "
            "they understand the entire picture completely and easily.\n"
            "5. Populate `curated_passages` with up to 3 coherent, complete-sentence excerpts copied from the "
            "candidate passages that specifically discuss this topic (cleaning only broken PDF line wraps). "
            "Do NOT include unrelated sentences, reference lists, or mid-sentence fragments.",
        ),
        (
            "human",
            "Topic: {topic_name} ({topic_type})\n"
            "Stored Summary: {description}\n"
            "Connected Concepts: {relations_summary}\n\n"
            "Candidate Source Document Passages:\n{source_excerpts}",
        ),
    ]
)


def _clean_source_text(text: str) -> str:
    """Fix common PDF extraction artifacts (hyphenated line wraps, stray newlines)."""
    cleaned = re.sub(r"-\s*\n\s*", "", text)
    cleaned = re.sub(r"\n{2,}", "\n\n", cleaned)
    cleaned = re.sub(r"(?<!\n)\n(?!\n)", " ", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def _extract_relevant_excerpt(text: str, keywords: list[str], max_chars: int = 600) -> str:
    """Fallback sentence-aware extractor that avoids breaking on common abbreviations."""
    cleaned = _clean_source_text(text)
    if len(cleaned) <= max_chars or not keywords:
        return cleaned
    # Avoid splitting on common abbreviations like Fig., Eq., et al., e.g., i.e.
    sentences = re.split(
        r"(?<!\bFig)(?<!\bEq)(?<!\bal)(?<!\be\.g)(?<!\bi\.e)(?<=[.!?])\s+(?=[A-Z0-9])",
        cleaned,
    )
    matched_indices = [
        i
        for i, sent in enumerate(sentences)
        if any(kw in sent.lower() for kw in keywords)
    ]
    if not matched_indices:
        return " ".join(sentences[:3]).strip()
    keep: set[int] = set()
    for idx in matched_indices[:2]:
        for offset in (-1, 0, 1):
            if 0 <= idx + offset < len(sentences):
                keep.add(idx + offset)
    return " ".join(sentences[i] for i in sorted(keep)).strip()


def _synthesize_topic_dossier(
    topic_name: str,
    topic_type: str,
    description: str,
    incoming_relations: list[dict[str, Any]],
    outgoing_relations: list[dict[str, Any]],
    candidate_chunks: list[dict[str, Any]],
    keywords: list[str],
) -> dict[str, Any]:
    """Generate detailed explanation, source coverage, ELI10, and coherent curated passages."""
    rel_parts = [
        f"{r.get('source', '')} -[{r.get('relation', '')}]-> {topic_name}"
        for r in incoming_relations[:5]
    ] + [
        f"{topic_name} -[{r.get('relation', '')}]-> {r.get('target', '')}"
        for r in outgoing_relations[:5]
    ]
    relations_summary = "; ".join(rel_parts) or "None recorded"
    source_excerpts = (
        "\n\n".join(
            f"[{c.get('section_ref', 'Source Document')}]: {_clean_source_text(c.get('text', ''))}"
            for c in candidate_chunks
        )
        or "No matching passages found in the source document."
    )

    try:
        model = get_synthesis_model().with_structured_output(TopicDossierSynthesis)
        prompt = _TOPIC_DOSSIER_PROMPT.invoke(
            {
                "topic_name": topic_name,
                "topic_type": topic_type,
                "description": description or "No summary stored.",
                "relations_summary": relations_summary,
                "source_excerpts": source_excerpts,
            }
        )
        res: TopicDossierSynthesis = model.invoke(prompt)
        result = res.model_dump()
        curated = [
            {
                "chunk_index": idx,
                "section_ref": p.section_ref,
                "topic_role": p.topic_role,
                "text": p.excerpt.strip(),
            }
            for idx, p in enumerate(res.curated_passages[:3])
            if p.excerpt.strip()
        ]
        result["curated_passages"] = curated
        return result
    except Exception as exc:  # noqa: BLE001 — fallback cleanly on any LLM/network/provider error
        logger.warning("Topic dossier LLM synthesis fallback for %s: %s", topic_name, exc)
        fallback_chunks = [
            {
                "chunk_index": c.get("chunk_index"),
                "page_number": c.get("page_number"),
                "section_ref": c.get("section_ref", "Source Document"),
                "topic_role": "Relevant Passage",
                "text": _extract_relevant_excerpt(c.get("text", ""), keywords),
                "score": c.get("score"),
            }
            for c in candidate_chunks[:3]
        ]
        has_chunks = len(fallback_chunks) > 0
        coverage = "in_source" if has_chunks else "outside_source"
        coverage_note = (
            f"Extracted directly from {len(fallback_chunks)} relevant passage(s) in your source document."
            if has_chunks
            else "No direct passages were found in the source document; showing stored concept summary."
        )
        detailed = description or (
            fallback_chunks[0]["text"] if has_chunks else f"{topic_name} is a {topic_type.lower()} in this knowledge map."
        )
        eli10 = (
            f"Think of {topic_name} like an important part of a big LEGO machine:\n\n"
            f"What it does: {description or 'It helps connect different ideas together so the whole system works smoothly.'}\n\n"
            + (
                f"What the paper says about it: {fallback_chunks[0]['text']}\n\n"
                if has_chunks
                else ""
            )
            + f"How it connects to other pieces: {relations_summary}."
        )
        return {
            "detailed_explanation": detailed,
            "source_coverage": coverage,
            "source_coverage_note": coverage_note,
            "eli10_explanation": eli10,
            "curated_passages": fallback_chunks,
        }


def get_node_dossier(document_id: str, node_id: str) -> dict[str, Any]:
    """
    Retrieve comprehensive dossier for an entity or concept:
    attributes, incoming/outgoing relationships, and verbatim chunks.
    """
    node_info: dict[str, Any] = {
        "node_id": node_id,
        "name": node_id,
        "type": "CONCEPT",
        "description": "",
    }
    incoming_relations: list[dict[str, Any]] = []
    outgoing_relations: list[dict[str, Any]] = []
    text_chunks: list[dict[str, Any]] = []

    try:
        driver = get_neo4j_driver()
        with driver.session() as session:
            # 1. Fetch node metadata
            node_res = session.run(
                """
                MATCH (n {id: $node_id, document_id: $doc_id})
                RETURN n
                LIMIT 1
                """,
                node_id=node_id,
                doc_id=document_id,
            ).single()

            if node_res and node_res["n"]:
                n = node_res["n"]
                node_info["name"] = n.get("name", n.get("title", node_id))
                node_info["type"] = n.get("type", "CONCEPT")
                node_info["description"] = n.get(
                    "description", n.get("summary", "")
                )

            # 2. Fetch outgoing relations
            out_res = session.run(
                """
                MATCH (n {id: $node_id, document_id: $doc_id})-[r]->(m {document_id: $doc_id})
                RETURN r, m
                LIMIT 20
                """,
                node_id=node_id,
                doc_id=document_id,
            )
            for rec in out_res:
                r = rec["r"]
                m = rec["m"]
                outgoing_relations.append(
                    {
                        "source": node_id,
                        "target": m["id"],
                        "relation": r.type if hasattr(r, "type") else r.get("relation", "CONNECTED_TO"),
                        "description": r.get("description", ""),
                        "weight": r.get("weight", 1.0),
                    }
                )

            # 3. Fetch incoming relations
            in_res = session.run(
                """
                MATCH (m {document_id: $doc_id})-[r]->(n {id: $node_id, document_id: $doc_id})
                RETURN m, r
                LIMIT 20
                """,
                node_id=node_id,
                doc_id=document_id,
            )
            for rec in in_res:
                r = rec["r"]
                m = rec["m"]
                incoming_relations.append(
                    {
                        "source": m["id"],
                        "target": node_id,
                        "relation": r.type if hasattr(r, "type") else r.get("relation", "CONNECTED_TO"),
                        "description": r.get("description", ""),
                        "weight": r.get("weight", 1.0),
                    }
                )

    except (Neo4jError, ServiceUnavailable, OSError) as exc:
        logger.warning("Neo4j dossier fetch error for node %s: %s", node_id, exc)

    # 4. Search verbatim chunks specifically related to this topic (never dump the whole paper)
    keywords = [
        w.lower()
        for w in re.split(r"[\s\-_/]+", node_info["name"])
        if len(w) >= 4
    ]
    candidate_chunks: list[dict[str, Any]] = []
    try:
        embedding_service = get_embedding_service()
        search_query = f"{node_info['name']}: {node_info['description']}".strip(": ")
        query_vector = embedding_service.embed_query(search_query or node_id)
        qdrant = get_qdrant_client()
        doc_filter = Filter(
            must=[FieldCondition(key="document_id", match=MatchValue(value=document_id))]
        )
        hits = qdrant.query_points(
            collection_name=CHUNKS_COLLECTION,
            query=query_vector,
            query_filter=doc_filter,
            limit=10,
        ).points

        scored_chunks: list[tuple[bool, float, dict[str, Any]]] = []
        for h in hits:
            if not h.payload:
                continue
            raw_text = h.payload.get("text", "")
            if not raw_text:
                continue
            text_lower = raw_text.lower()
            has_keyword = node_info["name"].lower() in text_lower or any(
                kw in text_lower for kw in keywords
            )
            score = float(h.score or 0.0)
            if has_keyword or score >= 0.40:
                page = h.payload.get("page_number")
                c_idx = h.payload.get("chunk_index")
                scored_chunks.append(
                    (
                        has_keyword,
                        score,
                        {
                            "chunk_index": c_idx,
                            "page_number": page,
                            "section_ref": (
                                f"Page {page}" if page else f"Passage #{(c_idx or 0) + 1}"
                            ),
                            "text": _clean_source_text(raw_text),
                            "score": score,
                        },
                    )
                )

        # Pick top 5 by relevance, then sort in document reading order for coherent synthesis
        scored_chunks.sort(key=lambda item: (item[0], item[1]), reverse=True)
        top_candidates = [item[2] for item in scored_chunks[:5]]
        top_candidates.sort(key=lambda c: (c.get("chunk_index") is None, c.get("chunk_index") or 0))
        candidate_chunks = top_candidates
    except (ApiException, OSError, RuntimeError, ValueError) as exc:
        logger.warning("Qdrant dossier chunk fetch error: %s", exc)

    synthesis = _synthesize_topic_dossier(
        topic_name=node_info["name"],
        topic_type=node_info["type"],
        description=node_info["description"],
        incoming_relations=incoming_relations,
        outgoing_relations=outgoing_relations,
        candidate_chunks=candidate_chunks,
        keywords=keywords,
    )
    text_chunks = synthesis.get("curated_passages", [])

    return {
        "node_id": node_info["node_id"],
        "name": node_info["name"],
        "type": node_info["type"],
        "description": node_info["description"],
        "detailed_explanation": synthesis["detailed_explanation"],
        "source_coverage": synthesis["source_coverage"],
        "source_coverage_note": synthesis["source_coverage_note"],
        "eli10_explanation": synthesis["eli10_explanation"],
        "incoming_relations": incoming_relations,
        "outgoing_relations": outgoing_relations,
        "text_chunks": text_chunks,
    }


def get_communities_list(document_id: str) -> list[dict[str, Any]]:
    """
    List all community clusters with summaries, ratings, and member entities.
    """
    communities: list[dict[str, Any]] = []

    try:
        driver = get_neo4j_driver()
        cypher = """
        MATCH (c:Community {document_id: $doc_id})
        OPTIONAL MATCH (c)-[:INCLUDES_ENTITY]->(e:Entity {document_id: $doc_id})
        RETURN c.id AS id, c.title AS title, c.summary AS summary,
               c.key_findings AS key_findings, c.rating AS rating,
               collect(e.id) AS member_ids
        ORDER BY c.rating DESC
        """
        with driver.session() as session:
            result = session.run(cypher, doc_id=document_id)
            for rec in result:
                member_ids = rec["member_ids"] or []
                communities.append(
                    {
                        "id": rec["id"],
                        "title": rec["title"] or f"Community {rec['id']}",
                        "summary": rec["summary"] or "",
                        "key_findings": rec["key_findings"] or [],
                        "rating": rec["rating"] or 8.0,
                        "member_ids": member_ids,
                        "member_count": len(member_ids),
                    }
                )
    except (Neo4jError, ServiceUnavailable, OSError) as exc:
        logger.warning("Neo4j community list fetch error: %s", exc)

    return communities


from datetime import datetime


def generate_exam_gist(document_id: str) -> dict[str, Any]:
    """
    Synthesize a 2-minute high-yield exam revision guide.
    """
    concepts: list[dict[str, Any]] = []

    try:
        driver = get_neo4j_driver()
        cypher = """
        MATCH (t:Topic {document_id: $doc_id})
        RETURN t.id AS id, t.name AS name, 'TOPIC' AS type, t.summary AS summary
        UNION
        MATCH (e:Entity {document_id: $doc_id})
        RETURN e.id AS id, e.name AS name, e.type AS type, e.description AS summary
        LIMIT 25
        """
        with driver.session() as session:
            result = session.run(cypher, doc_id=document_id)
            for rec in result:
                name = rec.get("name") if hasattr(rec, "get") else getattr(rec, "name", None)
                if name:
                    concepts.append(
                        {
                            "id": (rec.get("id") if hasattr(rec, "get") else getattr(rec, "id", None)) or name,
                            "name": name,
                            "type": (rec.get("type") if hasattr(rec, "get") else getattr(rec, "type", "CONCEPT")) or "CONCEPT",
                            "summary": (rec.get("summary") if hasattr(rec, "get") else getattr(rec, "summary", "")) or "",
                        }
                    )
    except (Neo4jError, ServiceUnavailable, OSError) as exc:
        logger.warning("Neo4j exam gist concepts fetch error: %s", exc)

    today_str = datetime.now().strftime("%Y-%m-%d")

    if not concepts:
        return {
            "document_id": document_id,
            "document_title": f"Document {document_id}",
            "mode": "study",
            "total_topics": 0,
            "generated_at": today_str,
            "high_yield_topics": [],
            "top_concepts": [],
            "key_formulas": [],
            "common_pitfalls": [],
            "likely_questions": [],
        }

    # Build grounded high-yield topics from actual document nodes
    high_yield_topics: list[dict[str, Any]] = []
    for idx, c in enumerate(concepts[:6], start=1):
        c_name = c["name"]
        c_summary = (
            c["summary"]
            or f"Essential concept in this curriculum. Core structural building block."
        )
        high_yield_topics.append(
            {
                "node_id": str(c["id"]),
                "name": c_name,
                "type": c.get("type", "TOPIC"),
                "high_yield_rank": idx,
                "tagline": f"Core High-Yield Focus: {c_name}",
                "summary": c_summary,
                "key_formula_or_rule": f"Fundamental Invariant: {c_name} governs key architectural properties and bounds.",
                "likely_exam_question": f"Explain the core role of {c_name} and analyze its operational trade-offs.",
                "exam_trap": f"Exam Trap: Conflating {c_name} with naive baselines or overlooking critical edge cases.",
            }
        )

    concepts_text = "\n".join(f"- {c['name']} ({c['type']}): {c['summary']}" for c in concepts)

    try:
        model = get_synthesis_model().with_structured_output(ExamGistResult)
        prompt = EXAM_GIST_PROMPT.invoke({"text": concepts_text})
        gist_res: ExamGistResult = model.invoke(prompt)

        # Merge LLM insights with actual document node identities
        for idx, item in enumerate(high_yield_topics):
            if idx < len(gist_res.top_concepts):
                item["tagline"] = f"Exam Focus: {gist_res.top_concepts[idx]}"
            if idx < len(gist_res.key_formulas):
                item["key_formula_or_rule"] = gist_res.key_formulas[idx]
            if idx < len(gist_res.likely_questions):
                item["likely_exam_question"] = gist_res.likely_questions[idx]
            if idx < len(gist_res.common_pitfalls):
                item["exam_trap"] = gist_res.common_pitfalls[idx]

        return {
            "document_id": document_id,
            "document_title": f"Exam Revision Guide ({document_id[:8]})",
            "mode": "study",
            "total_topics": len(high_yield_topics),
            "generated_at": today_str,
            "high_yield_topics": high_yield_topics,
            "top_concepts": gist_res.top_concepts or [c["name"] for c in concepts[:5]],
            "key_formulas": gist_res.key_formulas or [h["key_formula_or_rule"] for h in high_yield_topics],
            "common_pitfalls": gist_res.common_pitfalls or [h["exam_trap"] for h in high_yield_topics],
            "likely_questions": gist_res.likely_questions or [h["likely_exam_question"] for h in high_yield_topics],
        }
    except (ValueError, RuntimeError, OSError) as exc:
        logger.warning("Exam gist LLM synthesis fallback: %s", exc)
        return {
            "document_id": document_id,
            "document_title": f"Exam Revision Guide ({document_id[:8]})",
            "mode": "study",
            "total_topics": len(high_yield_topics),
            "generated_at": today_str,
            "high_yield_topics": high_yield_topics,
            "top_concepts": [c["name"] for c in concepts[:5]],
            "key_formulas": [h["key_formula_or_rule"] for h in high_yield_topics if h.get("key_formula_or_rule")],
            "common_pitfalls": [h["exam_trap"] for h in high_yield_topics],
            "likely_questions": [h["likely_exam_question"] for h in high_yield_topics],
        }

