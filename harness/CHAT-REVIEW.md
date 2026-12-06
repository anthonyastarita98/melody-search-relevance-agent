# Melody chat review — playing a beginner user

Session of 2026-12-04, about 40 chat turns against the local server, plus one LLM judge run on #1 Baseline.
Total model spend for the session: about $0.17.

## What I fixed

### Wrong or made-up answers
| Found | Fix |
|---|---|
| Strategies numbered by their place in the score list ("#2 Baseline") | Chat context now carries each strategy's real label |
| Buttons offered categories that don't exist ("Brand-only", "Model number") | Chat context lists the real category names |
| "Your use case has no strong preference" without reading the use case | Rule: never describe the use case unless it was read this turn |
| Unjudged counts added up across strategies (4,793) | Context counts the best strategy's top 10 only |
| Did its own subtraction and got it wrong mid-reply ("0.371 vs 0.384 … is actually lower, so no") | Performance check now returns per-category differences between two strategies; rule: never subtract yourself |
| Rank moves described in the wrong direction | Compare summaries start with "From #A to #B:" |
| Corrected itself mid-reply ("0.528? No, correction:") | Rule: tool results in this turn are newer than the starting state; give only the final answer |
| Exact-match field explained wrongly (whole-value match) | Prompt now states how the measure scores: BM25 per field, exact match +2.5, title phrase +1.5 |
| Grade scale mixed up ("2 = partly") because Performance said "0s 1s 2s" | Performance page now says grade 1 / 2 / 3; prompt states the scale |
| "Your saved rules say fuzziness must not ship" (those were Melody's rules) | Rule: give the engineering stance as Melody's own advice |
| "182 queries have no relevant document" warning | It ignored the dataset's own labels. The real number is 15 |

### Claims that weren't measured
- **Analyzer changes were never measured.** "#3 Stemming analyzer on title" only changed the brand weight from 2 to 1, but the reply said it stemmed titles. Stemming and fuzzy matching are now real per-field options (`analysis`) in the local ranker. They also go into the Elasticsearch mapping (`minimal_english` stemmer) and the query (`fuzziness: AUTO:5,8`, `prefix_length: 1`). Creating or editing a strategy now reports exactly what changed, as measured.
- **Client code was ignored when no strategy library is connected.** The measure only loaded `expand()` from the library's `api.py`. It now falls back to the code saved on the strategy.
- **No-op client code went unnoticed.** Lowercasing and dropping "for" changes nothing, because the search already does both. Editing client code now reports how many judged queries reach search with different words.
- **The worst-query evidence picked queries with no relevant document** (for example "men's jackets"). Melody then blamed stemming for them. Those queries are now skipped and counted separately.

### Replies that didn't answer
- "Do I have to answer all 30 questions?" got back only a button question. Choice cards now require an `answer` field, and replies must answer first.
- Code Melody wrote was dropped. The "ask with buttons" retry threw away the first reply's text. That text is now kept.
- "I can't write client code." The prompt now explains the `expand(text)` client step and asks Melody to show the code.
- No way to accept the default rubric from chat. `answer_question` now takes `default_rubric` (one category or "all").

### Judge
- One-line replies, and up to 40 documents per call within one category.
- **Replies were cut off.** The output limit allowed 7 tokens per document, but real replies use about 20, so about a third of grades were lost. The limit is raised, and documents a reply skips are retried once.
- Cost estimate: input is measured at 2.4 characters per token, and after a run it uses the billed cost per document. Measured cost is about $0.00003 per document, about $0.06 for 2,000 judgments.
- The judge can run on one chosen strategy (picker beside the button, with a per-strategy cost).

### Compare page
- **Brand facet.** The filter code worked, but brand is empty on 312 of 336 documents, and counts came from the whole catalog. Counts now come from the query's matching documents. A note says when a facet is filled on fewer than half the documents.
- Documents scoring 0 are no longer listed as results (Elasticsearch wouldn't return them).
- Judged-query picker (grouped by category), swap button, clear filters, match counts per side.
- The right-hand strategy no longer defaults to the same strategy as the left.
- A new query clears old facet filters.

## New tools and abilities
- `find_documents`: search the catalog text without ranking. Answers "is there a dried mango product?" (0 of 336) and "how many titles mention Nike?" (2).
- `results`: now shows each hit's grade and who graded it, where the relevant documents rank, and relevant documents that don't match at all.
- `schema` read: reports how many documents fill each field.
- `performance` with `left` and `right`: per-category differences and which settings differ.
- `edit_strategy`:
  - `as_new` runs the change on a copy, so the strategy you named keeps its score. Melody now uses copies for experiments.
  - `new_name` renames a strategy.
  - Also turns stemming (`stem_field`), fuzzy matching (`fuzzy_field`), or an exact-match boost (`exact_field`) on or off.
- The tool cap test went from 27 to 28 for `find_documents`.

## Still open
- Melody sometimes saves client code without showing it, if the user didn't say "show me". The prompt asks for it, but it isn't enforced.
- Replies sometimes run past 60 words, and the "Measured:" labels repeat ("Measured: … Measured: …"), which reads stiffly for beginners.
- 30 document questions were capped and left open after the judge run. There's no "accept the judge's proposed grades" action yet.
- The rubric step asks 2 questions per category (30 in total) before any grading. The default-rubric path helps, but the page could offer it as a button.
- Brand is in the title text for most products but not in the brand field. Ingest enrichment (pull brand from title) is the real fix, and Melody can't draft or measure it yet.

## Tools worth adding next
1. **Accept judge grades in bulk**: confirm or reject all open document questions for a category.
2. **Explain one document's score**: per-field BM25 contributions, exact-match and phrase boosts, for "why is X ranked first?"
3. **Ingest enrichment preview**: extract a field from another (brand from title), report coverage, and measure a strategy that uses it.
4. **Strategy history**: score over time per strategy, from the runs list, for "did my last change help?"
5. **Query lookup across categories**: "which categories is 'running shoes' in, and how does each strategy do on it?"

## Round 2 (2026-12-05)
- **Judging page**: judge controls, rubric questions, and documents to check moved off Performance. "Keep the judge's grades automatically" is on by default; it closes waiting questions after each run. A bulk button keeps the judge's grade per category.
- **No more re-searching on every grade**: rankings are cached per strategy settings. Performance after a grade: 0.02 s (was 3.4 s). Judge pools: 0.12 s (was 21 s). The first load after a restart still runs every search once (about 8 s).
- **Rubric clarification**: a grade you give that differs from the judge by 2, or from your own earlier grade, or two smaller disagreements in one category, opens a "rubric clarification" question. Answering adds your clarification to the rubric and clears the judge's grades in that category so its next run regrades them. "Keep the rubric" closes it.
- **Client code location**: every reply after client code is saved ends with where it lives (repo path, or that no library is connected).
- **Enrichment** (`enrich_preview`, `edit_strategy enrich_*`): brand from title by known values (24 → 26, with one wrong "Apple" from "apple cider vinegar") or by LLM (24 → 130 for $0.0024, cached). Measured on a copy: 0.559 → 0.561, because few judged queries name a brand.
- **New tools**: `explain_score` (points per field and word, boosts, vs rank 1), `performance history`, `results all_strategies`.
- **Prompt**: no index setup when no cluster is connected; never promise later work.

## Round 3 (2026-12-05): Agent SDK chat, a second use case, and a cleaner UI

### What changed
- **Chat runs on the Claude Agent SDK** (`claude-agent-sdk`, Claude Code's agent loop). Melody's tools are served in-process over MCP; OpenCode's Anthropic-compatible endpoint is the model endpoint (`ANTHROPIC_BASE_URL`, key from `OPENCODE_API_KEY`). Sessions live in `data/agent/`, not in your own Claude Code setup. Each chat tab resumes its own session, so follow-ups see earlier tool results (a follow-up answered in 3 s). The daily cap passes through as `max_budget_usd`. With a strategy library connected, the agent also gets Read/Grep/Glob/Edit, limited to that checkout.
- **Chat tabs** above the chat box (+ for new, × to close). The Chat history and Documentation pages are gone.
- **Datasets**: Use case page has a dataset picker. Each dataset keeps its own workspace file (`workspace-<name>.json`); spend is shared in `spend.json`, so switching cannot dodge the $40 cap. Added `data/datasets/nfcorpus.json`: 104 health questions and topics, 900 research abstracts, graded labels from BeIR/nfcorpus.
- **One general rubric** (3 best / 2 relevant / 1 not relevant, one rule about named details) on the Judging page, editable, with optional notes per category. No rubric questions before grading. After a change, "Regrade with this rubric" clears the judge's grades (that category, or all) and runs it again.
- **Foldable notes**: Performance opens with a ranking table; warnings, spend, and "how to read this" fold away (remembered). Strategy cards collapse except the best.
- **Compare**: shows up to 10 hits per side, grade badges, a note when few documents match (e.g. "test": only 3 of 336 contain the whole word; 9 more say "tested"/"testing", which plural-only stemming does not match), no facet column when the dataset has none, no "unchanged" badges.
- **Replies** render light Markdown (paragraphs, bullets, bold, code blocks).

### Found while playing the health use case (all fixed)
| Found | Fix |
|---|---|
| Daily spend reset to $0 after switching dataset | Spend moved to a shared file |
| Answer printed twice when Melody wrote more text after showing buttons | Text after the choice card is dropped |
| Splitting categories invented 18 new unlabeled searches | New `move` action; prompt says to re-sort existing judged queries |
| Category replace said "8 lanes" and Melody couldn't confirm grades survived | Summary says how many queries were kept and that grades follow the query text |
| "Why is X weak" ignored that 236 of its results were unjudged | Prompt: check unjudged share first, lead with it, offer the judge |
| Suggested a change "for this category only" | Prompt: a strategy applies to every query |
| Client code with a table above `def expand` failed to compile; nested blocks lost their indentation | Whole functions are kept as written; bodies keep their indentation; same safety check |
| Reply text garbled when a quoted query ended in "?" | Only a closing question is removed; quoted searches stay |
| Client-code check said "changes none" because it compared with the previous code | Compares with the searcher's own words |
| Judge said it "asks you to confirm" while automatic grading was on | Context includes the auto-grade setting and categories with notes |
| Use case hints were shopping-only | Hints are domain-neutral |
| Compare searches logged into the chat; judge progress repeated 4 times | Removed; repeated progress lines are skipped |
| Chat tab row collapsed to a sliver | Fixed flex sizing |

### Scores on the health dataset (fully judged)
#3 Title stemmed 0.318 · #4 + medical-term client code 0.316 · #1 Baseline 0.298 · #2 Title heavier 0.280. Stemming helps "avocados" (two graded avocado articles enter the top 3). The medical-term code changes 3 judged queries and did not help. Session spend for round 3: about $0.08.

### Still open
- The chat's first reply in a new tab takes 15 to 20 s (Claude Code start-up plus tool calls); resumed turns are 3 to 8 s.
- The legacy `optimize` prompt and some tool text still speak of shoppers and brands.
- `fastapi` in the environment is 0.142, above the 0.115.6 pin in requirements.txt.

## Round 4 (2026-12-05): speed, routing, misspellings, Compare details

- **First reply 18-20 s → 6 s.** The Agent SDK itself starts in 0.4 s and a model turn takes ~0.6 s; the wait was Melody ranking every strategy cold (5 s). Rankings now warm in the background at server start and after a dataset switch.
- **Wording**: the create-strategy prompt read hard-coded title/brand/description; it now uses the dataset's own fields. Shopper/catalog wording removed from prompts, tools, and the generated api.py.
- **requirements.txt** matches the installed versions; startup moved to a FastAPI lifespan (no deprecation warning).
- **Performance**: each strategy shows its own last measure (date, and cluster stats only when a cluster is connected) and a **Download CSV** link (one row per query: score, first relevant rank, grade counts, top 10 with grades). The newest run per strategy is shown (it showed the oldest before).
- **New queries must be answerable**: adding queries has the judge grade their top results from every strategy plus a wide pool (stemming and fuzzy on every field); a query with no document graded 2 or 3 is left out and named.
- **Compare**: each result folds out "Matched title: fruit (5.4) · text: …" and all its fields; rank moves only on the right; the long movement summary is gone; client code now runs in Compare (it never did), with a note like "Client code searched 'Dragon Fruit' with #2's settings".
- **Kinder default rubric**: same subject and useful = 2, different words for the same thing count, torn between 1 and 2 → 2, misspellings read as meant. "Protein and coronary heart disease" for "stopping heart disease" is now a 2. Existing judge grades were not regraded (that clears ~1,000 grades; it is the user's call).
- **Greeting**: plain text, no clickable starters.
- **Query routing**: client code may return `{"text": ..., "strategy": "#2"}`; the measure ranks routed queries with that strategy, Compare shows it, and api.py carries every strategy's query body as ROUTES. `import re` is allowed in client code. Result on the health data: stripping yes/no framing helped questions (0.483 → 0.491); routing one-word queries to #2 hurt (foods −0.039).
- **Misspellings**: the judge used to grade "avacado" results 1; with the new rubric line and wide pool, a misspelled category was added (4 queries) and fuzzy title matching lifts it from 0.000 to 0.500 at a cost of 0.006 on questions.
- **Measure availability**: without a strategy library, measuring is always offered (it only scores locally); the tool description steers reads to the performance check.

## Round 5 (2026-12-05): why the judge was too strict

- **Bug: the judge only saw titles on the health dataset.** It built each document from hard-coded shopping fields (title, brand, description). NFCorpus keeps its abstract in `text`, so every health grade so far was made from the title alone. The judge now reads the title plus the schema's other text fields (up to 900 characters).
- **Rubric rewritten** so each rule is concrete: grade 2 lists what counts (a different population, age group, place, or time; a short search's topic as one of several main subjects; different words for the same thing); a search that names one item stays strict about that item ("avocado" is 1 for "dragon fruit"); torn between grades → the higher one.
- **The judge thinks briefly** (adaptive thinking, effort low). Without it, Haiku applied the rules inconsistently: the adult heart disease studies stayed 1 for "Stopping Heart Disease in Childhood" even though the rubric's own example says 2. With it, the grades follow the rubric. Cost roughly doubles (about $0.00005 per document).
- Dry-run checks: "serotonin" 0 → 2 of 4 relevant; "avocados" 0 → 3 of 3 (all grade 3); "Stopping Heart Disease in Childhood" 1 → 8 of 10; "Is Dragon Fruit Good For You?" stays 0 (the collection has no dragon fruit article).

## Round 6 (2026-12-05): regrade, and removing queries the collection cannot answer

- Regraded the health dataset with the fixed judge (it reads abstracts, thinks briefly): 1,486 results, about $0.07. Best strategy 0.376 → 0.465.
- **Why dragon fruit was in the dataset**: NFCorpus labels each query with the articles its NutritionFacts video cites. "Is Dragon Fruit Good For You?" is labeled with 12 Crohn's and gut papers; none mentions dragon fruit. Melody trusted those labels, so the query looked answerable.
- **New `audit` action on the category tool**: the judge reads each query's labeled documents and its best candidates (every strategy plus a wide stemming/fuzzy pool) and removes queries with nothing graded 2 or 3. Melody offers it when a query has no relevant document. Run on the health data: 11 removed (Is Dragon Fruit Good For You?, airport scanners, poisonous plants, Convergence of Evidence, Fosamax, fenugreek, Yale, apnea, pineapples, Peoria, eggnog), 98 left, about $0.09.
- **Bug caught while running it**: the first audit saved its grades over 1,031 dataset labels (798 lower), which pushed the best score to a false 0.634. Those grades were removed so the dataset labels count again, and the audit now never saves over your grades or the dataset's labels (tested). Best strategy after: 0.505 over 98 queries.

## Round 7 (2026-12-05): Melody stops giving up on vocabulary gaps

- **The problem**: asked why foods was weak, Melody called "Splenda" a vocabulary gap and then "can't test that locally". Asked about "worms", she said the collection had nothing, though 12 neurocysticercosis (pork tapeworm) papers are labeled relevant. The cause was in `melody/agent.py` (`CHAT_SYSTEM`): "Do not offer to build or measure a change the local measure cannot apply… Say it needs a connected Elasticsearch cluster", "A query with no matching document cannot be fixed by search changes", and "no search change can lift them". The document search also matched whole words only, and the audit pooled candidates from word matching only.
- **New layers the local measure applies**:
  - Vector search / hybrid (`melody/vectors.py`, `vector_weight` 0–1): a small sentence-transformers retrieval model from the local cache (no download), top 50 by meaning, blended like Elasticsearch's linear retriever with minmax.
  - LLM query rewriting (`melody/rewrite.py`, `llm_rewrite`): one general instruction adds the words documents would use (Splenda → sucralose, artificial sweetener). Cached per search and versioned by the instruction. About $0.001 per 25 searches.
  - Everyday-terms enrichment (`llm_terms`): the LLM writes lay search terms per document into a new weighted field (`search_terms`). 900 documents in about 45 calls, run 6 at a time.
- **Prompt**: every layer is now fair game. A missing word is a vocabulary gap to fix, not a missing answer. A query is unanswerable only after word, meaning, and rewritten-search candidates are checked. Melody never offers a layer a strategy already has. She explains score shifts after judging and flags loose labels.
- **Tools**:
  - The document search reports matches inside longer words and the closest documents by meaning.
  - The results check lists graded-relevant documents that search misses, and the text actually searched.
  - The audit and new-query check also pool meaning and rewritten-search candidates.
  - Compare says when a result was found by meaning.
- **Played (no hints about vectors)**:
  - Foods → Melody proposed rewriting, a title analyzer change, and hybrid vector. She built #9 (hybrid 0.4 + rewriting), judged it, and re-measured: **0.564 vs 0.486**, Splenda 0.085 → relevant at rank 1.
  - "worms" → after rewrite and vector fell short, she went to the documents: #10 (+ everyday terms) **0.591**, worms 0 → relevant at rank 1.
  - "Dr. Walter Willett" → she flagged the coconut-oil labels as loose and offered an audit.
- **Not done**: the generated api.py and the Elasticsearch query body do not ship the vector leg, rewriting, or terms enrichment yet. They are measured locally only.

## Round 8 (2026-12-05): playbook, prompt tests, a shorter prompt, and the new layers in Elasticsearch

- **Knowledge**: `past_projects/knowledge.txt` is rewritten as general principles; the original is in `knowledge.original.txt`. `knowledge/playbook.md` catalogs every technique by layer, each with what it fixes, when to use and avoid it, its cost, the Elastic feature, and whether it is measured here. It also has a procedure for deciding whether a query is impossible and a symptom-to-technique table. Melody reads it by section or keyword through a playbook tool, which replaces the unused documentation tool.
- **Prompt tests** (`prompt_tests/`): 19 cases tied to the prompt rules they guard. The runner works on a throwaway copy of the workspace. `--coverage` lists unguarded rules; `--drop` with `--rule` tests whether a rule is still needed.
- **Prompt trimmed** from 2,967 words and 70 rules to about 2,000 words and 50 rules. Duplicates were merged, technique knowledge moved to the playbook, and "lane" was removed from the rules.
  - On the trimmed prompt, 19 of 19 cases pass, with the two flaky ones confirmed 3 of 3.
  - Dropping "say category, not lane" still passed 3 of 3, so that half of the rule was removed.
  - Dropping the pronoun rule failed 1 of 3, so it stays.
- **Found by the tests**:
  - Melody called Splenda "maybe unanswerable" without reading its results. Restored the rule: read a query's results before calling it unanswerable.
  - She called the category tool when asked only for a proposal. Added a rule: show the proposal and change nothing.
- **Elasticsearch**:
  - A strategy with a vector weight gets an `embedding` dense_vector field, built with the same model at index time, and a linear retriever that blends the word query with kNN using minmax normalization.
  - Enrichment fields such as `search_terms` are mapped and indexed.
  - The generated api.py embeds the query and runs the LLM rewrite, using the same instruction and a cache.
  - Fixed a bug: indexing hard-coded the shopping fields, so other datasets lost their text.
- **Every rule guarded** (32 cases, 50 of 50 rules). On the trimmed prompt, 31 of 32 passed on the first full run. The miss was real: Melody wrote "his" about a named person, so the pronoun rule now spells out the words to avoid, and the case passes 3 of 3. Two cases were rewritten because Melody beat their expectation: she tested a per-category request on a copy and explained why it can't be per category, and she answered a "why might X hurt" question with measured numbers instead of a guess. The runner now waits for any judge run a case starts, so nothing writes to the real workspace after the copy is removed.

## Round 9 (2026-12-06): samples, bring-your-own lists, inferred categories, and an honest Architecture tab

- **Use case**:
  - Three sample buttons, each with a description and a filled-in use case: Online store, Nutrition research library, and a new Gaming Q&A forum. The gaming sample uses CQADupStack gaming: 1,200 forum questions and 120 searches, each labeled with its duplicate.
  - A Clear use case button empties the use case to start from scratch.
- **Your judgment lists and query logs**:
  - `melody/imports.py` reads the strategy library's `judgments/` and `query-logs/` folders and the read-only checkouts in CSV, TSV, TREC qrels, JSON, and JSON lines. Grades on any scale map to 1 to 3.
  - Your grades rank above the dataset's labels and the LLM judge; grades given in Melody rank above yours. Judged queries join a category automatically.
  - The library now has both folders, each with a README and example files.
- **Infer from documents** (a Categories button and the `infer` action): proposes categories and searches from a document sample, the use case, and query logs, then keeps only searches the judge finds a relevant document for. On gaming: 28 searches in 7 categories, with logged searches used word for word and 7 unanswerable ones left out.
- **Performance**:
  - Each card says what the strategy does in plain words.
  - Copies are named for what they change ("Vector search 30% (from #1)").
  - The unclear health strategy names were replaced.
  - "How to read this" defines nDCG@10 and explains Measure and Download CSV.
- **Compare in context**: each comparison is saved, and the latest two go to Melody. The current state now travels with every message: a resumed chat kept its first system prompt, so a comparison made later was invisible.
- **Architecture** (verified):
  - The rendered query now runs client code, routing, and LLM rewriting. "Are Dental X-Rays Safe?" becomes "Dental X-Rays radiography radiation exposure dose" on #10, where it used to claim "no client code".
  - The flowchart draws only the steps that run.
  - The title-phrase and exact boosts are labeled local-only.
  - The body asks for 10 results, not 8.
  - It shows the strategy's own index mapping, or the planned one, instead of the cluster's default index.
  - Stale renders no longer overwrite newer ones.
- **Removed**:
  - The Shipping tab.
  - The Pull button: the library pulls at startup and when it is saved.
  - PRs to search-api and search-ui, which are read-only.
- **Gaming play**:
  - Weakest category: game plus item names, at 0.506.
  - Melody proposed hybrid search and built "Words and meaning combined" (from #1): 0.742, judged 0.769.
  - "Why did #3 rank that first?" was answered from the comparison.
  - LLM rewriting on top was flagged as unreliable until judged (625 unjudged).
- **Prompt tests**: 32 cases, 29 of 32 on the first run. Two failures were a test regex and the "#10 #9 +" naming, both fixed and now 3 of 3. The pronoun rule is still flaky (2 of 3).

## Round 10 (2026-12-06): DBpedia-Entity v2 replaces the gaming sample

- New sample "Encyclopedia entity search": DBpedia-Entity v2, with 120 searches in four types (named entities, keyword topics, lists of things, natural questions). The searches use 2,852 Wikipedia entities: up to 14 graded-relevant and 4 judged-not-relevant per search, plus 1,100 random ones. DBpedia grades 2/1/0 become 3/2/1.
- The 1.8 GB corpus was streamed once and filtered, never stored.
- First chat: natural questions is weakest (0.457 on #1). For "Give me all Argentine films", the top hit is a list article instead of the films, which is the list rule in this sample's use case.
- Performance "How to read this" now explains points: discounted gain received in the top 10, over what the best order of the graded documents would earn.

## Round 11 (2026-12-06): logo, chat color, working timers, 10+ inferred categories

- **Logo** redrawn as one SVG like the reference: a red-to-blue pill, five staff lines with the clef on them, "for search tuning" in a clean gap in the middle lines, and two eighth notes on the staff.
- **Chat**:
  - Red/blue accents: a gradient Melody name and header rule, a soft gradient on your bubbles, a gradient stripe on Melody's, gradient choice buttons, and a gradient Send button.
  - The working card has a shimmer bar, and each step gets its own spinner and timer, frozen at its duration when it finishes. Infer from documents shows a spinner and elapsed time.
  - Fixed while checking: the card collapsed to 18px (overflow plus flex shrink) and showed template line breaks.
  - The model's own "(recommended)" is stripped from button labels.
- **Artifacts**: Strategy library is listed first.
- **Infer from documents** asks for 10 to 12 categories from a checklist of shapes, and moves existing queries into the narrower ones (labels kept). On DBpedia: 15 categories, 101 queries moved, 54 new searches added, 6 left out. People, places, organizations, works, misspellings, acronyms, single words, foreign titles, and number queries are now separate. Duplicate names are merged and names use sentence case.

## Round 12 (2026-12-06): decisions are the user's call; experiments; vector settings

- **How #5 was made**: its vector weight of 0.3 was Melody's guess, following a prompt hint. The fields (title + text, joined), k 50 with 100 candidates, linear fusion, and the model were hard-coded and never shown to the user.
- **Vector settings per strategy**: `vector_fields`, `vector_k`, `vector_fusion` (linear or RRF), `vector_model`, and `vector_weight`. They are measured locally and shipped to the Elasticsearch body (linear or rrf retriever), the index embedding, and api.py.
- **Experiment tool**: sweeps one setting on unsaved copies (vector weight, fields, k, fusion, model, a field weight, stem, fuzzy, exact, or LLM rewriting). It reports each value's score, the winner's biggest category gain and loss, and an unjudged-bias warning. `save_best` forks the winner and measures it. `list_strategies` was folded into `read_strategy` to stay within 30 tools.
- **Auto-accept toggle** in the chat header, off by default. When off, `suggest_change` shows the finding, a Suggestion with every setting spelled out, and Why (the alternatives, plus which settings are untested defaults), with three buttons: Accept, Run an experiment, Reject. When on, Melody acts, runs experiments when unsure, and explains her choice.
- **Talking through decisions**: a rule that she says what she chose, the alternatives, why, and which values are defaults. Decision replies may run to 130 words. A bug that dropped the Suggestion and Why text from the card is fixed.
- **Docs**: playbook §14 lists the user's decisions with their defaults, trade-offs, and the experiment that settles each, plus how to read an experiment. knowledge.txt gains "Suggest; let the owner decide."
- **Played (DBpedia)**:
  - A sweep of #5's vector weight found 0.5 best (Lists 0.564 to 0.602, overall 0.698 to 0.710). Foreign titles dropped 0.108, and 48 more results were unjudged. This was offered as a decision.
  - "Add vector search to #2" produced a full decision card. Accepting it built #6 at 0.629.
- **Prompt tests**: 38 cases, 58 of 58 rules guarded. 35 of 38 passed on the first run; the 3 failures were stale or narrow tests, now fixed and passing 3 of 3.
- **Known slow spot**: the first scoring after a server restart takes about 80 s on DBpedia (pure-Python BM25 over 2,852 documents × 210 queries × 6 strategies), then 0.9 s.

## Round 13 (2026-12-06): first scoring after a restart, 87 s to 16 s

- **Profiled a cold performance pass on DBpedia (87 s).** Query embeddings took 33 s, done one at a time. The schema was re-read 2,268 times from the 1.2 MB workspace file (22 s). The BM25 scorer rebuilt a word count for every document and field on every search (18 s). Document text was rebuilt and hashed for every vector search (14 s).
- **Fixes**:
  - Inverted indexes (term to documents, counts, and length norms) built once per field, so a search touches only matching documents.
  - Rankings are kept as ids instead of copying every document.
  - Fuzzy expansions are cached.
  - The schema is cached until the workspace file changes, and defaults are built only when a key is missing.
  - All of a strategy's searches are embedded in one batch.
  - The document matrix is remembered per document list.
- **Same results**: 3,524 rankings across the three samples are identical before and after, and the strategy scores are unchanged (#5 0.698, #6 0.629).
- **Timing**: a cold pass takes 16 s (plus 4 s of library import), and a warm pass under 1 s. The first chat reply after a restart takes 23 s instead of about 80 s, and the next took 5 s.

## Round 14 (2026-12-06): cleaner Home; playing for decisions and guidance

- **Home** rebuilt:
  - A status card: the sample, the best strategy's nDCG@10 with a bar marking the 60% pass line, the weakest category, and counts of test queries, categories, strategies, judged share, and spend.
  - Next steps worked out from the state: infer categories, run the judge, ask why the weakest category is weak, connect the library, compare the top two.
  - A ranked strategy list with score bars and plain descriptions, plus the last five measures.
  - The seven link cards are gone. Runs of deleted strategies say "(deleted)" instead of a raw id.
- **Bugs found while playing (DBpedia)**:
  - Melody couldn't give judge costs. Fix: the judge tool's `estimate` returns documents and dollars, falling back to the last billed cost from any workspace and counting thinking tokens. She must quote the figure before offering a run. 455 documents went from an estimated $0.01 to $0.04, against $0.02 billed.
  - Experiments could only score, not judge their unsaved variants, so a winner could lead on unjudged results. Fix: `judge` grades every variant's unjudged top 10 first (`estimate` first). Rewriting on #5, judged on both sides: 0.731 against 0.698.
  - Melody couldn't explain an experiment's losses. Fix: experiments return the queries that gained and lost most, with the text actually searched. Rewriting turns "Java" into island words plus programming words, and its score goes from 1.0 to 0.0.
  - Experiments weren't in Melody's context, so a new chat said the drop "is not from rewriting". Fix: the latest two experiments go into the state.
  - The decision card failed four times because the model wrote its later fields inside the first one. Fix: those fields are recovered, and only the finding is required.
  - **Routing plus rewriting**: a search routed to another strategy still got the router's LLM rewrite. Fixed in measuring, Compare, Architecture, and api.py (ROUTE_REWRITE), with a regression test. The routed copy #7 went from 0.731 to 0.743, and single ambiguous words recovered to 0.893.
  - The judge's candidate pool ignored routing. Fixed.
  - "Lane" came back in replies after the half-rule was removed, because a tool's output says lane. The rule is restored.
- **Guidance rules**:
  - Recommend the fix for the cause just found, and judging only when more than a third of results are unjudged.
  - Never word a change as applying to one category.
  - When the suggestion is itself an experiment, the experiment button offers a real alternative.
  - Use the decision card, not plain buttons, for decisions.
