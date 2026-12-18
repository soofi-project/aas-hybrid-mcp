**Call early in your plan (once per session)** — results are cached, don't plan repeated calls. Returns all published IDTA templates with name, version, semanticId, description. `graphSemanticIds` shows which IDs actually exist in the graph — use it to spot mismatches between your AASX files and the IDTA reference. Use `semanticId` verbatim for Cypher queries.

Return the index of all published IDTA submodel templates, one item per
template (name, idShort, description of the newest version) with its
`versions`: groups of version numbers that share one `semanticId`, each with
`graphSemanticIds`, the matching IDs currently present in the graph. Template
families are listed by part (`"Digital Battery Passport/1_Digital Nameplate"`).
