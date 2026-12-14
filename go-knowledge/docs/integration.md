# Integrating into the existing educational agents

No existing application behaviour was changed. The graph is additive.

## Access points

```python
from llmboard.go_knowledge import get_graph   # ../llmboard/go_knowledge.py
g = get_graph()
g.resolve_term("倒扑")                 # -> go.technique.dao_pu, full context
g.resolve_term("snapback", "en")       # -> same concept
g.explain_technique("go.technique.dao_pu")
g.get_prerequisites("go.technique.dao_pu")
g.get_examples("go.technique.dao_pu")
g.search_positions(["go.technique.dao_pu"], difficulty=2)
```

Standalone: `sys.path` to `go-knowledge/scripts`, `KnowledgeGraph(root)`.
SQLite build (`build/graph.db`, FTS5 over terms) is optional; JSONL loaders
in `retrieval.py` are the default path.

## Mapping from the existing topic keywords

`llmboard/coach_api.py:2184-2190` `_CONCEPT_TOPIC_KEYWORDS` maps internal
course concept strings to Chinese topic keywords:

| existing string | graph concept |
|---|---|
| liberties | go.fundamental.qi |
| capture | go.fundamental.capture |
| atari | go.fundamental.atari |
| connect | go.fundamental.connection |
| snapback | go.technique.dao_pu |
| jiachi / shackle | go.technique.net |
| eyes / true-eye / false-eye | go.life_death.eye / true_eye / false_eye |
| two-eyes | go.life_death.two_eyes |
| life / death | go.life_death.alive / dead |
| pincer | go.technique.clamp (pincer sense) |
| ladder | go.technique.ladder |

Course Generator / AI Tutor should call `resolve_term` on any topic keyword
before generating content: it returns mechanism, preconditions, failure
conditions, misconceptions and validated examples, and flags ambiguous or
deprecated mappings instead of silently mistranslating (虎口 had no entry in
the old keyword table; it is now `go.shape.tiger_mouth`).

## Built-in agent access (setting, default OFF)

The built-in coach agents can query the graph through the
`query_knowledge_graph` tool (operations: `resolve_term`,
`explain_technique`, `search_terms`, `get_concept`, `get_prerequisites`,
`get_examples`, `search_positions`, `related`), implemented in
`llmboard/coach_tools.py` (runtime registry) and `llmboard/coach_agent.py`
(legacy agent), sharing `llmboard/go_knowledge.py:query`.

**Default off**: `studio.data["knowledge_graph_enabled"]` absent/false →
both paths refuse with `feature_disabled` and return no graph content.
Toggle in 设置 › 通用设置 ›「启用围棋知识图谱（默认关闭）」
(`web/ai.html` checkbox → `POST /preferences {knowledge_graph_enabled}` →
`llmboard/ai_web.py`). The getter is read live on every call, so toggling
takes effect without restart or registry rebuild.
Tests: `test_knowledge_graph_agent.py` (21 tests).

## Validation/build commands

```bash
python go-knowledge/scripts/validate_graph.py   # schema+refs+SGF replay
python go-knowledge/scripts/build_database.py   # -> build/graph.db
python -m unittest test_go_knowledge -v         # 13 tests
```
