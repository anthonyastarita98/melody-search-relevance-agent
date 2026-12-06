# Search relevancy playbook

A catalog of search relevancy techniques, when to use each, and how to tell a fixable query from an impossible
one. Melody reads it by section. It builds on `past_projects/knowledge.txt` (the core principles) and on the
Elastic documentation, which has the exact syntax for each feature named here.

Each technique lists:
- **Fixes**: the failure it solves.
- **Use when / Avoid when**.
- **Cost**: build effort, ingest time, query time, upkeep.
- **Elastic**: the feature that implements it.
- **Here**: whether Melody's local measure can score it now ("measured"), or whether it needs a connected cluster ("cluster").

---

## 1. Working method

1. **Label first.** Build a categorized judgment list. Group queries by shape or intent: one-word topics, names and codes, questions, long phrases or titles, misspellings, filters written in words ("under $50"), brand or product names. Grade results 1 (not relevant), 2 (relevant), 3 (best).
2. **Find the failure.** For a weak category, read its worst queries. Note what ranked first and where the relevant documents are, or whether there are any.
3. **Name the cause and the layer.** Use the symptom table (section 3).
4. **Change one thing on a copy and measure every category.** Report the target category's change and the biggest loss.
5. **Judge before you conclude.** A change that brings new documents into the top 10 (vectors, rewriting, enrichment) leaves them unjudged. Unjudged results count as not relevant, so grade them before calling the change a win or a loss.
6. **Prefer the simplest fix that holds.** An analyzer fix beats a query rule, which beats a model. But do not stretch a simple tool past what it can do.

Rules that hold everywhere:
- A strategy applies to every query, so say which categories a change should help and which it may hurt.
- Never build a fix from the judged queries' exact words. General rules that run on every search are fine.
- Most of the query should answer observed failures, not hunches.

---

## 2. Is a query impossible?

A query is **impossible** only when no document in the collection answers it. Before saying so, check in this order:

1. **Graded relevant documents.** If any document is graded 2 or 3 for the query, the collection answers it. Read those documents: where they rank and which words they use. The fix starts there.
2. **Word matches.** Do any documents contain the query's words, including inside longer words ("worm" in "tapeworm") and in stemmed forms?
3. **Other words.** Look for the generic, scientific, or technical term, the brand's generic name, the expanded abbreviation, the corrected spelling, and the broader category. An LLM rewrite of the query is a fast way to list them.
4. **Meaning.** Read the closest documents by vector similarity. A small general model may miss brand names and jargon, so treat a miss as weak evidence.
5. **Judge the pool.** Have the judge grade the candidates from steps 2 to 4. If nothing gets a 2 or higher, the query is impossible for this collection.

Kinds of "no results", and what to do:

| Situation | Impossible? | What to do |
|---|---|---|
| The words are absent, but documents cover the subject in other words | No: a vocabulary gap | Query rewriting, document enrichment, vector or hybrid search, synonyms for fixed equivalents |
| Misspelled query | No | Fuzzy matching, spell correction, phonetic matching, LLM rewrite |
| Relevant documents exist but rank below 10 | No: a ranking problem | Field weights, phrase or shingle clauses, reranking, routing |
| The answer sits in a field that is not searched (author, date, code) | Not by search as built | Add the field to the schema or enrich it. Until then, out of scope |
| The answer needs metadata the documents do not have (price, stock, author when absent) | Yes, until the data changes | Enrich from an outside source, or remove the query |
| Labels look wrong: the "relevant" documents are not about the query | The labels are unreliable | Audit the query: judge its labeled documents, and drop or relabel it |
| Nothing in the collection is about the subject | Yes | Remove the query from the test set, or add content. A search change cannot fix it |

---

## 3. Symptom to technique

| Symptom | Likely cause | Try first | Then |
|---|---|---|---|
| Brand, lay term, or abbreviation finds nothing | Vocabulary gap | LLM query rewriting (§6.3) | Everyday-terms enrichment (§5.4), hybrid vectors (§7.4), synonyms for fixed pairs (§4.9) |
| Plural or word form misses | No stemming | Light stemmer on the field (§4.3) | Lemmatization |
| Typos miss | Exact token matching | Fuzzy on long words (§8.4) | Spell correction (§6.2), phonetic (§4.8) |
| "9v" and "9 volt" differ | Tokenization | Pattern replace or word_delimiter_graph (§4.5) | Client normalization (§6.1) |
| Off-topic documents rank first on long queries | Common words dominate; word order ignored | Stopwords (§4.2), minimum_should_match (§8.2) | Phrase or shingle clause (§4.6), reranker (§9.5) |
| Questions ("is X good for Y") match on "good" | Question framing | Strip the framing in client code (§6.6) | Route questions to their own template (§6.7) |
| A name or code returns near-matches | Analyzed field, fuzziness | Exact keyword subfield with a boost (§8.5) | Route code-shaped queries (§6.7) |
| The right document ranks 11 to 30 | Weak ranking signal | Field weights (§8.1), phrase boost (§4.6) | Cross-encoder reranker (§9.5), LTR (§9.6) |
| A noisy field drowns the title | Field overshadowing | Weight the field to 0 on a copy (§8.1) | Schema change |
| Filters typed as words ("red shoes under $50") | Free-text constraints | Extract the filters in client code or with an LLM (§6.5) | Dynamic MUST and SHOULD (§6.8) |
| Too many near-duplicate results | No diversity | collapse on a field (§9.7) | MMR diversification (§9.7) |
| Zero results for strict queries | Too strict | Query relaxation (§6.9) | Suggest removing a filter |
| Results right but in the wrong business order | Missing signals | rank_feature or function_score (§9.2) | Query rules (§9.4) |
| One must-win query keeps failing | Special case | Query rule to pin (§9.4) | Fix the underlying cause later |

---

## 4. Analysis and normalization (index and query time)

### 4.1 Lowercasing and accent folding
- **Fixes:** "Café" vs "cafe", "RESUME" vs "résumé".
- **Use when:** always on text fields. Use ICU folding for many languages.
- **Avoid when:** case or accents carry meaning (codes, some names). Keep a keyword subfield.
- **Elastic:** lowercase, asciifolding, icu_folding filters; a normalizer on keyword fields.
- **Here:** measured (lowercasing is built in).

### 4.2 Stopwords
- **Fixes:** common words ("the", "of", "is") pulling in documents.
- **Use when:** fields with natural prose. Always worth trying.
- **Avoid when:** stopwords carry meaning ("The Who", "to be or not to be") or the field is short codes. Phrase queries need positions kept.
- **Elastic:** stop filter, language analyzers.
- **Here:** measured (a standard list is built in).

### 4.3 Stemming and lemmatization
- **Fixes:** plurals and word forms (running and run, studies and study).
- **Use when:** prose fields. Prefer a light stemmer (light_english, minimal_english).
- **Avoid when:** names, codes, brands. Aggressive stemmers (Porter) merge different meanings ("university" and "universe", "organ" and "organization"). Keep an unstemmed subfield and match both.
- **Elastic:** stemmer filter (light variants), kstem, hunspell, multi-fields.
- **Here:** measured (plural folding per field).

### 4.4 Keyword normalizers
- **Fixes:** exact-match fields that differ only in case or spacing.
- **Elastic:** a normalizer on keyword fields.
- **Here:** cluster.

### 4.5 Pattern replace and word delimiters
- **Fixes:** "9v" and "9 volt", "wi-fi" and "wifi", "iPhone15" and "iphone 15", unit and number spellings.
- **Use when:** a category shows the same thing written several ways. Stakeholders almost always agree these should match.
- **Avoid when:** the pattern also hits unrelated tokens. Test it on the whole collection.
- **Elastic:** pattern_replace char filter or token filter, word_delimiter_graph (catenate, split on numerics).
- **Here:** client code can normalize the query (measured). Index-side normalization needs a cluster.

### 4.6 Shingles and phrase matching
- **Fixes:** BM25 ignores word order. "heart disease" should beat a document with "heart" and "disease" far apart.
- **Use when:** long text fields and multi-word queries.
- **Avoid when:** single-word queries (there is nothing to gain). Shingles grow the index.
- **Elastic:** shingle filter in a subfield, match_phrase with slop, multi_match type phrase, a phrase SHOULD clause.
- **Here:** partly. A whole-query title phrase boost is built in; shingles need a cluster.

### 4.7 N-grams and edge n-grams
- **Fixes:** partial words, prefixes, autocomplete, compound words.
- **Use when:** search-as-you-type, part numbers, languages with compounds.
- **Avoid when:** relevance ranking on prose. N-grams match far too much.
- **Elastic:** edge_ngram and ngram tokenizers, search_as_you_type field, completion suggester, dictionary_decompounder.
- **Here:** cluster.

### 4.8 Phonetic matching
- **Fixes:** names spelled by sound (Smyth and Smith).
- **Use when:** people or place names.
- **Avoid when:** general text. It over-matches.
- **Elastic:** phonetic plugin (double_metaphone, beider_morse).
- **Here:** cluster.

### 4.9 Synonyms
- **Fixes:** fixed equivalents: acronyms (WWII and World War 2), units, house terms.
- **Use when:** a short, stable list, or a curated domain vocabulary (a product gazetteer, a medical thesaurus).
- **Avoid when:** the gap is broad. Then prefer rewriting, enrichment, or vectors. Never build the list from test queries.
- **Cost:** high upkeep. Watch multi-word synonyms and tokenization.
- **Elastic:** synonym_graph at query time, the synonyms API (update without reindexing).
- **Here:** measure the closest stand-in, LLM query rewriting. Real synonyms need a cluster.

---

## 5. Document enrichment (ingest time)

Enrichment adds to the documents what searchers look for but the text does not state. It shifts cost from every
query to one pass at ingest. Priority decides what to enrich: knowing the result tiers you want tells you which
fields to build.

### 5.1 Parsed values (rules and regex)
- **Fixes:** structure hidden in text: clause headings, model numbers, sizes, dates.
- **Use when:** the pattern is regular. Example: a regex that pulled numbered clause headings into their own field lifted "find the X clause" searches by about 70%.
- **Elastic:** ingest pipeline with grok, dissect, script, or set processors.
- **Here:** measured when it fills an empty field from another (known_values).

### 5.2 Entity and attribute extraction
- **Fixes:** a brand, drug, ingredient, or location buried in text, so it can be filtered or boosted exactly.
- **Use when:** queries name entities often.
- **Elastic:** inference processor with an NER model, enrich processor against a lookup index.
- **Here:** measured (the llm method fills a field from the text).

### 5.3 LLM description or summary
- **Fixes:** thin or noisy documents (a sparse product title, a scanned record).
- **Avoid when:** documents are already rich. It adds noise and cost.
- **Elastic:** inference processor with a completion endpoint, or precomputed before indexing.
- **Here:** cluster (or precompute).

### 5.4 Everyday search terms (doc2query)
- **Fixes:** vocabulary gaps on the document side. Technical documents never use the searcher's words ("worm" vs "neurocysticercosis").
- **Use when:** the audience speaks differently from the documents (lay users and medical texts, shoppers and spec sheets).
- **Avoid when:** documents already use the searcher's words. It can add drift, so weight the field below the title.
- **Cost:** one LLM pass per document, cached.
- **Elastic:** a text field filled at ingest, weighted in multi_match.
- **Here:** measured (llm_terms).

### 5.5 Natural-language questions
- **Fixes:** question-shaped queries matching statement-shaped documents.
- **Use when:** FAQ, support, or Q&A search.
- **Elastic:** a questions field, optionally embedded.
- **Here:** cluster.

### 5.6 Classification and categories
- **Fixes:** a broad topic query with no shared words. A category field gives a clean match or filter.
- **Elastic:** inference processor with a classification model, or an LLM at ingest.
- **Here:** measured through the llm method on a category field.

### 5.7 Chunking
- **Fixes:** long documents where the answer is one passage. Embeddings of long text blur.
- **Elastic:** semantic_text chunks automatically; nested passages; chunk_rescorer for rerankers.
- **Here:** cluster.

### 5.8 Signals
- **Fixes:** quality, popularity, freshness, availability.
- **Elastic:** rank_feature fields, a date for decay functions.
- **Here:** cluster.

---

## 6. Query understanding and enrichment (client side, before the engine)

These run in the search API before the query is sent. They are cheap to try because no reindex is needed.

### 6.1 Normalization
- **Fixes:** formats the engine handles badly (phone numbers, units, IDs).
- **Use when:** a standard library exists. Normalizing phone numbers in client code beats analyzers. Normalize the documents the same way.
- **Here:** measured (client code).

### 6.2 Spell correction
- **Fixes:** typos beyond one edit, wrong words that are real words.
- **Elastic:** term and phrase suggesters on the collection's own vocabulary; or an LLM.
- **Here:** measured through client code or LLM rewriting.

### 6.3 LLM query rewriting (query expansion)
- **Fixes:** vocabulary gaps on the query side: brand to generic name (Splenda to sucralose), lay to technical, abbreviation expansion, misspellings.
- **Use when:** searchers and documents use different words, and the documents are too many to enrich.
- **Avoid when:** queries are exact codes or names (expansion adds noise). Keep the searcher's words, and add, never replace.
- **Cost:** one LLM call per new query, with a cache in front. Adds latency on cache misses.
- **Elastic:** done in the search API; the expanded text goes to a match query, as a SHOULD clause with a lower weight than the original.
- **Here:** measured (llm_rewrite).

### 6.4 HyDE (hypothetical document)
- **Fixes:** short or vague queries for vector search. An LLM writes a fake answer, and that text gets embedded.
- **Avoid when:** exact facts matter (the fake answer can mislead).
- **Here:** cluster (a variant of rewriting).

### 6.5 Filter and entity extraction
- **Fixes:** constraints typed as words ("under $50", "in 2019", "for kids").
- **Use when:** the documents have the matching facet fields.
- **Elastic:** a filter clause built in the client; an LLM or rules extract the values.
- **Here:** cluster for filters; client code can strip the words (measured).

### 6.6 Removing query framing
- **Fixes:** "is X good for you", "what is X" matching on the framing words.
- **Here:** measured (client code).

### 6.7 Intent classification and routing
- **Fixes:** query shapes that need different templates (codes want exact match, questions want semantic, one word wants title).
- **Use when:** categories respond differently to the same change, and a change helps one and hurts another.
- **Elastic:** the client picks a template or a search application.
- **Here:** measured (client code returns a route to another strategy).

### 6.8 Dynamic query generation (MUST and SHOULD)
- **Fixes:** all words treated alike. A recognized brand or entity becomes a filter or a MUST; leftover words become SHOULD.
- **Use:** rules, part-of-speech tagging (nouns carry the subject), entity matching against known values, or an LLM.
- **Here:** cluster (client code can reorder or strip words, measured).

### 6.9 Query relaxation and tightening
- **Fixes:** zero results (relax: AND to OR, drop a filter, then suggest it) or floods of results (tighten).
- **Use when:** strict precision matters but empty pages are unacceptable. Running more than one query is fine.
- **Elastic:** msearch, or a second request on zero hits; dis_max tiers.
- **Here:** cluster.

---

## 7. Retrieval

### 7.1 BM25 basics
- A BM25 score comes from term frequency, term rarity, and field length. Word order is ignored.
- Tune by fields and clauses, rarely by k1 or b.

### 7.2 Semantic dense vectors (kNN)
- **Fixes:** different words for the same meaning; paraphrases; natural-language questions.
- **Use when:** queries are descriptive or conversational, and vocabulary varies widely.
- **Avoid when:** queries are exact names, codes, numbers, rare jargon, or negations ("without sugar" sits close to "sugar"). A small general model may not know brand or domain names.
- **Cost:** embedding at ingest, vector index memory (quantization reduces it), query embedding latency.
- **Elastic:** semantic_text with an inference endpoint (simplest; chunks for you), or dense_vector with a kNN retriever (k, num_candidates), int8 or bbq quantization.
- **Settings to choose (each is the user's call, see §14):** which fields are embedded and in what order, the model, k and num_candidates, the fusion method, and the weight.
- **Here:** measured (vector_weight, vector_fields, vector_k, vector_fusion, vector_model; small local models). The experiment tool sweeps each.

### 7.3 Learned sparse (ELSER)
- **Fixes:** vocabulary gaps, with word-level explainability. It expands text into weighted related terms.
- **Use when:** English text where you want semantic recall without dense-vector tuning.
- **Elastic:** semantic_text on ELSER, the sparse_vector query.
- **Here:** cluster. Hybrid vectors are the closest local test.

### 7.4 Hybrid search
- **Fixes:** vectors miss exact terms, and words miss meaning. Hybrid gets both.
- **How to combine:**
  - **RRF** fuses by rank and needs no score tuning. A good default.
  - **Linear with minmax normalization** fuses by weighted score. It is controllable and readable as "words count 60%, meaning 40%".
- **Tuning:** start at 0.3 to 0.5 meaning weight. Judge new results before deciding.
- **Elastic:** rrf retriever, linear retriever.
- **Here:** measured (linear with minmax, or RRF; k is set per strategy).

### 7.5 multi_match types and field strategy
- **best_fields:** the query is mostly in one field (title or body).
- **most_fields:** the same text is analyzed several ways (stemmed and exact subfields).
- **cross_fields or combined_fields:** query words spread across fields (first and last name, brand and product).
- **Elastic:** multi_match, combined_fields.
- **Here:** weights per field are measured (summed, like most_fields).

### 7.6 Tiered search (dis_max)
- **Fixes:** exact matches should beat loose ones in clear tiers.
- **Elastic:** dis_max with tie_breaker, bool SHOULD with constant_score tiers, or msearch.
- **Here:** cluster.

---

## 8. Query DSL controls

### 8.1 Field weights
- The main lever. Keep weights small and readable; no field should overshadow being the right document.
- To test whether a field adds noise, weight it 0 on a copy before any schema change.
- **Here:** measured.

### 8.2 minimum_should_match and operators
- **Fixes:** long queries matching on one common word. Require 2 of 3, or 75% of words.
- **Here:** cluster.

### 8.3 Filters vs scoring
- Hard constraints belong in filter (cached, not scored). Preferences belong in SHOULD.
- **Here:** facet filters are measured in Compare.

### 8.4 Fuzziness
- **Fixes:** one-letter typos.
- **Use when:** words of 5 or more letters, with a fixed prefix (prefix_length 1), on one field.
- **Avoid:** global fuzziness. It breaks short terms and codes.
- **Here:** measured (per field, fuzziness AUTO with prefix_length 1).

### 8.5 Exact match boosts
- **Fixes:** names, codes, and brands should win when typed exactly.
- **Elastic:** a keyword subfield term query in SHOULD, constant_score.
- **Here:** measured (exact-match field adds a flat boost).

---

## 9. Ranking and reranking

### 9.1 Boost philosophy
- Keep scores small and readable: each clause is a share of a 100% grade.
- Prefer additive over multiplicative boosts.
- Boost rarely: a nudge or tiebreaker, not the main signal.
- Decide on purpose whether a document may leapfrog a tier. Strict tiers use filters or sorting, not boosts.

### 9.2 function_score, rank_feature, decay
- **Fixes:** popularity, quality, freshness, distance.
- **Avoid:** letting a signal outrank relevance (a well-reviewed wrong product).
- **Elastic:** rank_feature query (efficient), function_score with field_value_factor and decay (gauss on date or geo), distance_feature.
- **Here:** cluster.

### 9.3 Rescoring
- **Fixes:** an expensive signal applied only to the top N.
- **Elastic:** rescorer retriever (replaces the older query rescore).
- **Here:** cluster.

### 9.4 Query rules (pin and exclude)
- **Fixes:** a must-win result for a known query (a campaign, a legal page), or blocking a bad result.
- **Avoid:** as a substitute for fixing the cause. Rules do not generalize.
- **Elastic:** query rules API, rule retriever.
- **Here:** cluster.

### 9.5 Semantic reranking (cross-encoder)
- **Fixes:** the right document ranks 11 to 50. A cross-encoder reads the query and document together and reorders the top N.
- **Use when:** first-stage recall is good but order is weak, especially for questions and long queries.
- **Cost:** model inference per query on the top N (window size). Keep N small (50 to 100).
- **Elastic:** text_similarity_reranker retriever (Elastic Rerank or a third-party endpoint), chunk_rescorer for long documents.
- **Here:** cluster.

### 9.6 Learning to rank (LTR)
- **Fixes:** many signals that need weighting from data (clicks, judgments).
- **Use when:** you have hundreds or more judged queries or click logs, and stable features.
- **Avoid when:** the judgment list is small. It overfits.
- **Elastic:** LTR with an XGBoost model, rescoring the top N.
- **Here:** cluster.

### 9.7 Diversity and dedup
- **Fixes:** the top 10 filled with near-duplicates.
- **Elastic:** collapse on a field, diversify retriever (MMR; check version status).
- **Here:** cluster.

---

## 10. Search API and experience

- **Dynamic facets:** show facets that fit the returned results. Use significant_terms to find them.
- **Autocomplete and suggestions:** completion suggester, search_as_you_type. Guide searchers to queries that work.
- **Did you mean:** phrase suggester, shown when results are poor.
- **Zero-result handling:** relax the query, suggest a filter to remove, show related queries. Never an empty page.
- **Caching:** cache expensive query enrichment (LLM rewrites, embeddings) by normalized query text.
- **Multiple requests:** msearch for tiers and fallbacks.

---

## 11. Data and schema

- **Let the data decide analysis:** check each field's range of values. A field with two currency codes is a keyword field, not three analyzed copies.
- **Multi-fields:** one source field with stemmed, exact, and shingle subfields, matched together.
- **copy_to:** a combined field for cross-field search when combined_fields is not enough.
- **Nested vs flat:** test metadata kept, query speed, schema complexity, index size, and relevancy.
- **Painless:** only when there is no other way. It is slow.

---

## 12. Evaluation

- **Categorized judgment list:** categories by query shape or intent make failures and trade-offs visible.
- **nDCG@10:** rewards relevant documents near the top. Compares each ranking with the best possible one, so newly found relevant documents can lower other strategies' scores without any change to them.
- **Pooling bias:** only judged documents count. A new retriever (vectors, rewriting) surfaces unjudged documents that count as not relevant until graded. Judge, then compare.
- **Loose labels:** some datasets label by citation or click, not by relevance. If the relevant documents are not about the query, audit it.
- **LLM judge:** consistent and cheap. Keep it blind to strategy names. Give it a short general rubric with examples. Spot-check it against human grades.
- **Overfitting:** never fix the test queries' exact words. Keep a held-out set when tuning many knobs.

---

## 13. Choosing a fix: quick guide

1. Same thing written differently: normalization (§4) or client normalization (§6.1).
2. Same meaning, different words: rewriting (§6.3), then everyday-terms enrichment (§5.4), then hybrid vectors (§7.4). Synonyms only for fixed pairs (§4.9).
3. Right documents found but ranked low: weights (§8.1), phrase (§4.6), then reranking (§9.5).
4. Query shapes need different handling: routing (§6.7).
5. Business order: signals (§9.2), query rules for single cases (§9.4).
6. Not in the collection: say so, audit, and remove it from the test (§2).

---

## 14. Decisions that are the user's call

Most tuning choices have no single right answer. The right value depends on the data, the searchers, and what the
business wants. Melody suggests a value, says why, and lets the user decide in one of three ways:
1. **Accept:** apply the suggestion.
2. **Run an experiment:** try several values on unsaved copies, compare them, then decide (the winner can be saved as a forked strategy).
3. **Reject:** stop.

With auto-accept on, Melody acts on her own suggestion. When the value is uncertain she runs the experiment first. Either way she explains the choice.

For each decision: the default, what it trades off, and how to settle it ("Experiment" is the parameter the experiment tool sweeps).

| Decision | Default | Trade-off | Experiment |
|---|---|---|---|
| Use vectors at all | Off | Recall for paraphrases against precision on names and codes | `vector_weight` 0 vs 0.3 |
| Vector weight (linear fusion) | 0.3 | Higher finds meaning; lower keeps exact matches on top | `vector_weight` 0, 0.2 … 1 |
| Fields to embed | Title, then the other text fields | A small model reads about 250 words; long bodies drown the title's subject. Title-only is sharp but thin. | `vector_fields` title / body / both |
| kNN k (num_candidates 2k) | 50 | Larger k adds weak matches to the blend; smaller k misses some | `vector_k` 20, 50, 100, 200 |
| Fusion | Linear (minmax) | Linear is tunable and readable; RRF needs no tuning and ignores score scales | `vector_fusion` linear vs rrf |
| Embedding model | Search-trained MiniLM | Search-trained models fit short queries; general ones fit sentence-like queries. Neither knows rare names. | `vector_model` |
| Field weights | 1 each | A heavy field can overshadow the right document | `field_weight` on one field |
| Stemming on a field | Off | Matches plurals; may merge different meanings | `stem` off/on |
| Fuzzy on a field | Off | Catches typos; can match the wrong name | `fuzzy` off/on |
| Exact-match boost | Facets only | Rewards exact names and codes; can over-reward short values | `exact` off/on |
| LLM query rewriting | Off | Bridges vocabulary gaps; adds noise and latency, costs per new search | `llm_rewrite` off/on |
| Everyday-terms enrichment | Off | Document-side vocabulary bridge; costs once per document | Preview, then a copy and measure |
| Routing a query shape | None | Lets one shape use other settings; adds client complexity | A copy with the route, measured |
| Moving queries between categories | Keep | Narrower categories show trade-offs; too many makes small, noisy averages | The user decides |
| Rubric wording | General rubric | Kinder grades raise every score; strict grades show more misses | Regrade one category |
| Judge runs | As needed | Accurate scores cost money (about $0.00005 a document) | The user decides |

Reading an experiment:
- **A small lead is noise.** Differences under about 0.01 nDCG@10 on 100 queries can flip with a few grades.
- **Unjudged results bias the result.** A variant that brings in new documents leaves them unjudged, and they count as not relevant. If the winner has many more unjudged results than the current setting, judge it before trusting the order.
- **Look at categories, not only the overall score.** A winner that hurts one category badly may still be the wrong choice; that is the user's call.
- **Change one thing at a time.** Sweep one setting with the others fixed. Then sweep the next setting from the winner.
