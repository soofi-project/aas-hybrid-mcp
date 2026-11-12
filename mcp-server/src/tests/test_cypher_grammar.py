"""Unit tests for the vendored Cypher grammar — parse only, no Neo4j needed.

Each patched construct (see cypher_grammar/README.md) has a case taken from
recorded agent queries; the upstream grammar rejects all of them.
"""

import pytest
from aas_hybrid_mcp.cypher_grammar import parse

PARSES = [
    # upstream syntax
    "MATCH (a:AssetAdministrationShell {idShort: 'UR20_001'})-[:HAS_SUBMODEL]->(sm:Submodel) RETURN sm.id",
    "MATCH (a) WHERE a.idShort IN ['Hall3', 'Hall4'] RETURN a.id ORDER BY a.id DESC LIMIT 5",
    "MATCH (a) WHERE a.idShort = $name RETURN a",
    "MATCH (a) WHERE a.idShort STARTS WITH 'Hall' RETURN a",
    "MATCH (a) WITH a.idShort AS s WHERE s CONTAINS 'Hall' RETURN s",
    "UNWIND [1, 2] AS x RETURN x",
    # PATCH: =~
    "MATCH (v) WHERE v.idShort =~ '.*axis.*' RETURN v.value",
    # PATCH: !=
    "MATCH (a) WHERE a.idShort != 'x' RETURN a",
    # PATCH: keywords as variable / alias names
    "MATCH (a)-[:HAS_SUBMODEL]->(sm) RETURN sm.description AS desc",
    "MATCH (a:AssetAdministrationShell)-[:MANAGES_ASSET]->(as:Asset) RETURN as.globalAssetId",
    "MATCH (sm)-[:HAS_ELEMENT]->(asc:SubmodelElementCollection) RETURN asc.id",
    # PATCH: label expressions
    "MATCH (s)-[:HAS_ELEMENT]->(e:SubmodelElementList|SubmodelElementCollection|Property) RETURN e",
    "MATCH (e:Property&SubmodelElement) RETURN e",
    "MATCH (e:!Asset) RETURN e",
    # PATCH: WHERE inside node pattern
    "MATCH (a:Asset WHERE a.assetKind = 'Instance') RETURN a",
    # PATCH: subqueries
    "MATCH (a) WHERE EXISTS { MATCH (a)-[:HAS_SUBMODEL]->(s) WHERE s.kind = 'Instance' } RETURN a",
    "MATCH (a) CALL { WITH a MATCH (a)-[:HAS_SUBMODEL]->(s) RETURN s.id AS sid } RETURN a, sid",
    "MATCH (a) CALL (a) { MATCH (a)-[:HAS_SUBMODEL]->(s) RETURN s } RETURN s",
    "MATCH (a) RETURN COUNT { (a)-[:HAS_SUBMODEL]->() } AS n",
    "MATCH (a) RETURN COLLECT { MATCH (a)-[:HAS_SUBMODEL]->(s) RETURN s.id } AS ids",
    # PATCH: legacy exists(pattern)
    "MATCH (s) WHERE EXISTS((s)-[:HAS_ELEMENT]->(:Capability)) RETURN s",
    # PATCH: map projection
    "MATCH (a) RETURN a {.idShort, .id, n: 1}",
]

REJECTS = [
    "MATCH (a) RETURN",
    "MATCH (a:Asset) LIMIT 5 RETURN a",
    "RETURN a.id short AS x",
]


@pytest.mark.parametrize("cypher", PARSES)
def test_parses(cypher):
    r = parse(cypher)
    assert r.ok, r.error


@pytest.mark.parametrize("cypher", REJECTS)
def test_rejects_invalid(cypher):
    assert not parse(cypher).ok


def test_regex_is_string_predicate():
    """=~ must land in the same node type as CONTAINS so one check covers both."""
    r = parse("MATCH (v) WHERE v.idShort =~ 'a.*' RETURN v")
    assert "(stringExpPrefix =~)" in r.tree.toStringTree(recog=r.parser)


def test_comment_is_not_code():
    """Text in comments and strings is not part of the tree (regex false positive today)."""
    r = parse("MATCH (a) // a.idShort CONTAINS 'x'\nWHERE a.name = 'a.idShort CONTAINS' RETURN a")
    assert r.ok
    assert "stringExpPrefix" not in r.tree.toStringTree(recog=r.parser)
