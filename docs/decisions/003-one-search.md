---
title: "Decision 003: One search over memory, chats and documents"
date: "2026-12-29"
status: "implemented"
---

# Decision 003: One search over memory, chats and documents

## Before

`search_memory` was a waterfall of an exact line scan, a merge tree, FTS5,
TF-IDF and optional embeddings, and a linear scan for chats. On the memory of a
real person it found 1 of 12 files among the first five and took seconds,
because the project configuration was read some 13,000 times per search.

## Decision

One module, `find.py`, one SQLite file per plane. Files are cut at their
headings, each part keeps the file name and headings as its title. A question
runs over word beginnings and letter triples, the ranks are fused. The calling
model passes `terms`, further wordings, and each is a question of its own.

The merge tree, TF-IDF, embeddings and their switches are gone.

## Measured

Real memory of one person and one workspace, right file among the first five:

| | question only | with terms |
| --- | --- | --- |
| 12 questions, terms by hand | 3 | 12 |
| 16 new questions, terms by a small model that saw only the tool description | 8 | 13 |

About 100 ms per search including the check for changed files. On 5,000 made-up
files (`scripts/retrieval_bench.py`) recall went from 0.60 to 1.00 and the
median from 289 to 60 ms.

## Consequences

- Without `terms` a question in other words than the file still fails. Tools
  must ask the model for them.
- `AGENTS_MEMORY_MTREE` and `AGENTS_MEMORY_EMBED_*` have no effect any more.
- Old `.index/fts.mtree.sqlite` and `.index/embeddings.sqlite` can be deleted.
