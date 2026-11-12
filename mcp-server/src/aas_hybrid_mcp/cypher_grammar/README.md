# Cypher grammar (vendored)

ANTLR4 grammar used by the read validator (`cypher_validator.py`) to check
Cypher sent to `query_aas_graph` on the expression tree instead of on the text.

## Source

- Upstream: [antlr/grammars-v4 `cypher/`](https://github.com/antlr/grammars-v4/tree/master/cypher),
  commit `85e2dd1779ce556111ef98ead5d62a9858e95599` (2026-10-21)
- Licence: BSD (header of each `.g4` file, Copyright (c) 2022 Boris Zhguchev), compatible with
  the MIT licence of this repository
- Not used: Neo4j's own Cypher 5 grammar (GPLv3), and the openCypher M23 grammar
  (equal coverage, but explicit whitespace rules make the tree awkward to walk)

## Patches

Every change is marked `// PATCH(aas-hybrid-mcp #22)` in the `.g4` files.

| Patch | Why |
|---|---|
| `=~` token, as a `stringExpPrefix` like `CONTAINS` | missing upstream; one of the operators the validator must see |
| `!=` as an alias of `<>` | Neo4j accepts it |
| keywords as variable / alias names (`as`, `desc`, `asc`, `is`, `all`, ...) | largest single gap in recorded agent queries |
| label expressions `:A\|B`, `:A&B`, `:!A`, `:%` | Neo4j 5 syntax |
| `WHERE` inside a node pattern | Neo4j 5 syntax |
| `CALL { }` / `CALL (x) { }`, `COUNT { }`, `COLLECT { }`, `EXISTS { MATCH ... }` | Neo4j 5 subqueries |
| legacy `exists(<pattern>)` | still sent by agents |
| map projection `n {.a, b: expr, .*}` | Neo4j syntax |
| `$limit` / `$skip` (keyword names as parameters) | otherwise the query falls back to the regex check |
| `reduce(acc = init, x IN list \| expr)` | same |
| `p = shortestPath(...)` / `allShortestPaths(...)` in `MATCH` | same |
| `EXPLAIN` / `PROFILE` / `CYPHER 5 ...` prefix | same |
| `ORDER BY ... NULLS FIRST/LAST` | same |

`COLLECT { }`, `reduce`, `shortestPath`, the query prefixes and `NULLS` use semantic predicates
written in Python (these words are not keyword tokens),
so the grammar only generates for the Python target.

## Coverage

Measured on 364,929 recorded `query_aas_graph` calls (seven runtime models, skill-study runs).
Of the 276,780 calls that Neo4j executed, the upstream grammar fails to parse 2,681 (0.97 %),
the patched grammar 143 (0.052 %).
On 20,000 queries that parsed before, the patches change no tree except for the added
`subqueryBody` node under `EXISTS { }`. Parse time: median 2.3 ms, p99 16 ms.

## Regenerate

```bash
./generate.sh   # needs Java 11+; downloads the ANTLR tool jar on first run
```

The tool version (4.13.2) must match the pinned `antlr4-python3-runtime` in `pyproject.toml`.
