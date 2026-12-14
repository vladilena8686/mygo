# Go Knowledge Graph for AI Go Education

Source-grounded, version-controlled knowledge graph separating **Terms**
(linguistic layer) from **Concepts** (Go knowledge), with typed relations,
a curriculum layer, and mechanically validated SGF examples.

## Layout

```
go-knowledge/
  schema/    concept/term/relation/example/source/curriculum JSON Schemas
  data/      concepts.jsonl terms.jsonl relations.jsonl examples.jsonl
             sources.jsonl curriculum.jsonl        (canonical, editable)
  docs/      ontology.md terminology_policy.md relation_dictionary.md
             source_policy.md coverage_report.md integration.md
  scripts/   validate_graph.py  build_database.py  retrieval.py
  build/     graph.db (generated SQLite + FTS5)
```

The public dataset includes six constructed examples. For runtime retrieval, a file in the ignored `local-data/` directory overrides its same-named file in `data/`. Validation and SQLite builds read the public dataset in `data/`. Use a fresh clone when packaging a public build.

## Quick start

```bash
python scripts/validate_graph.py     # all integrity + SGF replay checks
python scripts/build_database.py     # build/graph.db
python ../test_go_knowledge.py       # 13 tests (from repo root)
```

```python
import sys; sys.path.insert(0, "scripts")
from retrieval import KnowledgeGraph
g = KnowledgeGraph()
g.resolve_term("倒扑")          # -> go.technique.dao_pu with full context
g.explain_technique("go.technique.dao_pu")
```

Seed case: `go.technique.dao_pu` （倒扑/snapback) — see
`docs/coverage_report.md`. Terminology was verified by batch web research
against Sensei's Library and other glossaries; see `docs/terminology_policy.md`.
