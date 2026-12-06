# Search relevancy tuning

Melody tunes Elasticsearch so a specific user, on a specific corpus, finds the document they already have in mind. A change is justified only when a labeled lane shows the problem it solves.

## Language

**Lane**:
One observed failure, with the queries that show it, the cause, one change, and the before-and-after top results. The top few moving the right way is the win. Rank 1 does not have to be perfect, and another category may get worse.
_Avoid_: ticket, theme, initiative

**Query category**:
A named group of queries that share an intent and should move together when a change is right, and stay still when the change is for a different lane.
_Avoid_: bucket, segment, query type (when the type is really a routing branch)

**Strategy**:
One complete ranking configuration that can be run side by side with another strategy on the same queries. It includes the query and a search API a customer can copy.
_Avoid_: algorithm, model (a model is only one part of a strategy), current strategy

**Overall best**:
The strategy with the highest nDCG at 10. It stays at the top of the performance list.
_Avoid_: current strategy, live model, production algorithm

**Strategy library**:
A repository, separate from the production search-api and search-ui, with one folder per strategy. That folder is the search API, with a README beside it. A performance evaluation adds a CSV under performance/.
_Avoid_: search-api, search-ui

**Client code**:
The part of a strategy's search API that prepares the shopper's text before retrieval.
_Avoid_: search-ui, the production service

**Strategy index**:
The index that belongs to one strategy and its API. A new strategy gets one. An edit to the API leaves that index in place. Deleting the strategy deletes the index.
_Avoid_: catalog, shared index

**Ingest**:
The optional way documents get into a strategy's index. Plain reindexing loads them with no pipeline. Own ingest uses a pipeline that already exists. A Melody pipeline is stored beside the search API and installed only when asked.
_Avoid_: the search API, the catalog ingest

**Judgment list**:
Query, document, and a grade of how useful that document is for that query. The scale is chosen for the use case: binary, 0–3, or a catalog's own labels. Grades are comparable only inside one query.
_Avoid_: ground truth, gold set (a golden query is a different thing)

**Golden query**:
A query with one expected destination, used as a pass/fail check. It does not replace a graded judgment list.
_Avoid_: judgment list, test case

**Isolated change**:
A strategy that differs from the previous strategy by one cause. One lane is the primary lane you expected to move most, and other lanes may move too.
_Avoid_: release, bundle

**Primary lane**:
The lane a strategy change was mainly meant to help. It is the first place you expect to see movement.
_Avoid_: only lane, guaranteed winner

**Spillover**:
The other lanes that moved because of the same isolated change, for better or worse.
_Avoid_: noise, surprise

**Intent**:
What the query is trying to retrieve. Some tokens are intent rather than words to match. "Form" in "observer form" is intent.
_Avoid_: query type, topic

**Content match**:
A document that already matched the words or the embedding. A boost, pin, or recency nudge may reorder a content match. It may not retrieve a document that did not match.
_Avoid_: hit, candidate

**Overshadowing**:
One field or retriever contributes so much of the score that the document the user meant cannot win.
_Avoid_: bias (bias is a property of a model or corpus; overshadowing is a scoring failure)

**Leapfrogging**:
A hard tier: no document with attribute X is allowed to rank above a document with attribute Y. A nudge is not a tier.
_Avoid_: boost, pin

**Enrichment**:
A field or text added at ingest from something already in the document, so a later query can match a structure the raw text hides.
_Avoid_: feature, annotation

**Hub**:
A landing document users mean when they type a short name. Longer lookalike titles are not the hub.
_Avoid_: pinned document, best bet

**Gazetteer**:
A catalog of real names and titles used to recognize a query before any model runs.
_Avoid_: synonym list, entity model

**Query relaxation**:
A second search with a looser or tighter clause, run only because the first search returned nothing useful or far too much.
_Avoid_: fallback query (a fallback that always runs is a tier, not relaxation)

**RAG triad**:
Three grades of an agent answer: whether the retrieved context fits the question, whether the answer fits the question, and whether the answer stays inside that context. Speed is recorded beside the triad, not inside it.
_Avoid_: relevance score, hallucination score
