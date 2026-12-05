# Phase 4 — Reports and Export

> **Scope change (Phase 3 M1, decision Q8):** basic conversational follow-up
> questions are delivered in Phase 3. Phase 4 keeps reports, export and full
> session timelines, building on Phase 3 conversations.

## Objective

Generate readable AI-narrated reports from verified analysis results, and
export them.

---

## Scope

### In Scope
- AI-generated report narratives from analysis results
- Full conversation timelines (questions, results, narratives)
- Report export (Markdown, PDF)

### Out of Scope
- Machine learning (Phase 5)
- Basic follow-up questions (delivered in Phase 3)
- Authentication (Phase 7)

---

## Implementation Tasks

- [ ] Implement report generation workflow (LangGraph)
- [ ] Add narrative generation for each result type
- [ ] Add report export (Markdown format, PDF via headless renderer)
- [ ] Add frontend report view with structured sections
- [ ] Add conversation timeline view in frontend

---

## Acceptance Criteria

- [ ] Generated reports accurately describe the analysis results
- [ ] Exported Markdown is well-structured and readable
- [ ] Conversation timelines are complete and correctly ordered
- [ ] No numerical values are fabricated by the LLM
