# Melody handoff

For the next engineer or model taking over Melody. The code is the current truth. This file describes the code as of the last consolidation. Where it and a spec disagree, the code wins and the spec should be updated. The ADRs and `docs/relevancy-agent-spec.md` still hold for product decisions.

## What Melody is

A search relevancy engineer. She works from a saved use case and a query mix, names the lane that is failing, proposes one isolated change, measures it honestly, and hands back a strategy a customer can copy into their search API.

The harness in `harness/` is her workplace: a chat panel, five-plus pages, a strategy library on GitHub, and one tool registry that the chat model and the MCP server both call.

## Surfaces

- **MCP (primary).** `python -m melody.mcp_server` from `harness/`. Every tool is advertised with its real argument schema.
- **Chat (web).** Sends each message to the model with the same tools. The reply is short. Each tool call appears as one activity line. Judge questions appear as cards with answer buttons.
- **Pages.** Home, Use case, Artifacts, Categories, Performance, Compare, Architecture, Documentation, Chat history, Shipping.

## How chat works

There is no rule-based routing. `POST /api/chat` runs `agent.run_chat`:

1. The model sees the saved use case, a short state snapshot (overall best, scores), and the 25 tools.
2. It calls tools until it can answer, up to 8 steps per turn.
3. Each tool returns a `summary`. That summary is the activity line. Full results go to the model, not to the transcript.
4. The reply is at most four sentences by default. Tables and JSON go to the Performance page.

Rules the system prompt enforces: create a strategy only when asked; if create-vs-edit is unclear, ask; delete, reindex, and GitHub pushes only when named; measure only when asked, because it commits a CSV to GitHub, so `measure` is offered to the model only when the message contains the word "measure".

## Hard requirements (current)

### Strategies
- Each strategy has its own index, `melody-<id>`. Deleting a strategy deletes its index.
- Editing a strategy never reindexes and never pulls from GitHub.
- The last strategy cannot be deleted.
- There is no current strategy. Performance sorts by nDCG@10, and the overall best is first. The old `active_strategy_id` field is removed on load.
- Names are short (2 to 6 words), not summary sentences.

### Index safety
- `melody-esci` is reserved. Melody never writes to it, in either the catalog or a strategy path.
- Writes go only to `melody-*` indexes. The catalog default is `melody-catalog`.

### Judging
- **Unjudged means not relevant until someone grades it.** Dataset `relevant_ids` are human labels and count as grade 2, not 3.
- **Judge pool.** The judge grades the top 10 results of every strategy for each query, where no grade exists yet. The pool is shared across strategies. This is blind to strategy identity.
- **Blind.** The judge prompt contains the query, the rubric, and the document text. It never contains a strategy name, or any other use-case data.
- **Rubric first.** Each category needs a rubric before its documents are graded. The judge asks up to two rubric questions per category. You answer them, or use "default rubric" for that category. Until a rubric exists, the category waits.
- **Confidence.** A grade with confidence under 0.7, or one the judge marks ambiguous between 2 and 3, becomes a document question for you. The judge's grade is stored provisionally as `llm`.
- **Sources.** Every grade has a source: `human` (you or the dataset), `llm`, or `confirmed` (you agreed with the judge). A human grade is never overwritten by the judge.
- **Counts.** LLM grades count in nDCG exactly like human grades. Performance shows human, LLM, confirmed, and unjudged counts for each strategy and category.

### Spend
- `OPENCODE_BUDGET_USD` is the **daily** hard stop, default $40. It resets at midnight UTC.
- Spend is stored in `workspace.json`, so restarts do not reset it.
- When the stop is hit, the chat shows one alert, and model calls stop until the next UTC day. Search, measure, and saved answers still work.
- The cap applies to every model call: chat, create, judge, and rubric questions.

### Measurement
- nDCG@10, grades 1 to 3 (1 is not relevant).
- Each measure writes `strategies/<id>/performance/<run>.csv` and commits it to the library.
- Long-running work (reindex, judge) runs in the background and reports progress in chat.

### Ingest
- Three modes: `plain`, `own` (a pipeline you already have), and `pipeline` (Melody's). Ingest is optional. Saving ingest never reindexes.

## Tool registry (`melody/tools.py`)

One `TOOLS` dict. Each entry has a description, a JSON schema, and a handler. The 25 tools:

| Area | Tools |
|---|---|
| Use case | `get_use_case`, `save_use_case` |
| Categories | `list_categories`, `update_categories` (add, delete, replace) |
| Strategies | `list_strategies`, `read_strategy`, `create_strategy`, `edit_strategy`, `delete_strategy` |
| Index and ingest | `setup_index` (background, with progress), `ingest` (read, save, install) |
| Measurement | `measure`, `performance`, `compare`, `explain_query` |
| Judging | `judge_run`, `judgments` (grade, gaps), `list_questions`, `answer_question` |
| Library and shipping | `strategy_library` (pull, publish), `ship` (test, pr), `artifacts` |
| Other | `documentation`, `cluster_status`, `facets` |

`call_tool(name, args)` is the only dispatcher. `ToolError` carries a message the user can fix.

## Code map (`harness/`)

| Path | Role |
|---|---|
| `melody/server.py` | HTTP API. Chat is `POST /api/chat`. Judge is `/api/judge/*`. Spend is `/api/spend`. |
| `melody/agent.py` | Model calls (`_post`), the daily spend stop, `run_chat` (tool loop), `run_judge_call` (blind), `optimize` (create a strategy). |
| `melody/judge.py` | Judge pool, rubric questions, grading, document questions, answers, background run. |
| `melody/tools.py` | The tool registry and implementations. |
| `melody/mcp_server.py` | stdio MCP server over the registry. |
| `melody/store.py` | Workspace persistence: strategies, categories, judgments with sources, questions, rubrics, spend. |
| `melody/rank.py` | nDCG@10 with grade sources and top-10 source counts. |
| `melody/cluster.py` | Elasticsearch: index guard, catalog, strategy indexes, stats. |
| `melody/lanes.py` | Query-shape lanes and the `classify_query` helper. |
| `melody/tasks.py` | In-memory progress for background work. |
| `melody/intent.py` | **Unused.** The old rule-based router. Safe to delete; left in place for review. |
| `static/` | UI. The chat send path is `sendMessage`. Judge cards are `questionCard`. |

## Data

- `data/workspace.json` holds strategies, categories, judgments (with sources), judge questions and rubrics, spend, runs, and chat history.
- `data/esci_sample.json` is the bundled sample: 254 queries across 15 categories, 336 products.
- The strategy library is a separate GitHub checkout (`melody-strategy-library`). Melody commits to `main` for strategy folders and performance CSVs. PRs are only for search-api or search-ui code.

## How to run

From `harness/`:

```bash
.venv/bin/python -m uvicorn melody.server:app --host 127.0.0.1 --port 8765
```

Tests:

```bash
cd harness && .venv/bin/python -m pytest tests -q
```

MCP:

```bash
cd harness && python -m melody.mcp_server
```

## Watch-outs

- **`.env` sets `OPENCODE_BUDGET_USD`.** `render.yaml` is $40. If `.env` still says $5, the local hard stop is $5.
- **Judge questions block a category until answered.** Use the default-rubric action to unblock one.
- **Chat shows at most three question cards.** The full queue is on the Performance page.
- **Activity lines appear when a turn finishes.** Long jobs (reindex, judge) stream progress separately, through their own task lines.
- **Measure commits to GitHub.** Keep it off unless asked.
- **The sample's stemming lane has no human grades.** Its score rests on LLM judgments until someone grades it, so treat it as provisional.

## Success criteria

- Chat answers in a few sentences, grounded in tool results, and every step is visible as an activity line.
- The judge grades unjudged results blind to strategy, asks when unsure, and marks its grades.
- No write to `melody-esci`. No reindex or GitHub write without an explicit request.
- Spend stops at the daily cap and resets at midnight UTC.
