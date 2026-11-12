"""Unit tests for cypher_validator — pure regex, no Neo4j needed."""

import pytest
from aas_hybrid_mcp.cypher_validator import validate


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _forbidden(cypher: str, mode: str = "strict") -> bool:
    """Return True if the query is blocked in the given mode."""
    vr = validate(cypher, mode=mode)
    return not vr.allowed or bool(vr.violations)


def _violations(cypher: str, mode: str = "warn") -> list[str]:
    return [v.rule for v in validate(cypher, mode=mode).violations]


# ---------------------------------------------------------------------------
# Positive cases — must be caught
# ---------------------------------------------------------------------------

class TestForbiddenPatterns:
    def test_toLower_idShort_contains(self):
        q = "WHERE toLower(aas.idShort) CONTAINS 'mir100'"
        assert _forbidden(q)

    def test_toLower_id_contains(self):
        q = "WHERE toLower(aas.id) CONTAINS 'mir100'"
        assert _forbidden(q)

    def test_toLower_with_alias(self):
        q = "WHERE toLower(a.idShort) CONTAINS 'agv'"
        assert _forbidden(q)

    def test_direct_idShort_contains(self):
        q = "WHERE aas.idShort CONTAINS 'MiR'"
        assert _forbidden(q)

    def test_direct_idShort_regex(self):
        q = "WHERE aas.idShort =~ '.*mir.*'"
        assert _forbidden(q)

    def test_direct_idShort_contains_on_property(self):
        # From Run 3 trace: p.idShort CONTAINS 'speed'
        q = "WHERE toLower(p.idShort) CONTAINS 'speed'"
        assert _forbidden(q)

    def test_direct_id_contains(self):
        q = "WHERE aas.id CONTAINS 'mir100'"
        assert _forbidden(q)

    def test_direct_id_regex(self):
        q = "WHERE sm.id =~ '.*techdata.*'"
        assert _forbidden(q)

    def test_assetType_contains(self):
        q = "WHERE a.assetType CONTAINS 'AGV'"
        assert _forbidden(q)

    def test_assetType_equals(self):
        # assetType = 'X' is also forbidden (often null)
        q = "WHERE a.assetType = 'Type'"
        assert _forbidden(q)

    def test_assetType_regex(self):
        q = "WHERE a.assetType =~ '.*Robot.*'"
        assert _forbidden(q)

    def test_multi_violation_single_query(self):
        # Exactly the query from the traces
        q = (
            "MATCH (aas:AssetAdministrationShell)-[:MANAGES_ASSET]->(a:Asset)\n"
            "WHERE toLower(aas.idShort) CONTAINS 'mir100'\n"
            "   OR toLower(a.idShort) CONTAINS 'mir100'\n"
            "   OR toLower(aas.id) CONTAINS 'mir100'\n"
            "RETURN aas.idShort"
        )
        vr = validate(q, mode="strict")
        assert not vr.allowed
        assert len(vr.violations) >= 3


# ---------------------------------------------------------------------------
# Negative cases — must NOT be caught
# ---------------------------------------------------------------------------

class TestAllowedPatterns:
    def test_exact_idShort_equals(self):
        q = "WHERE aas.idShort = 'MiR100_Type'"
        assert not _forbidden(q)

    def test_exact_id_equals(self):
        q = "WHERE aas.id = 'urn:aas:mir100:001'"
        assert not _forbidden(q)

    def test_property_idShort_equals(self):
        q = "WHERE p.idShort = 'SpeedMaxWithMaxLoadAsSpecified'"
        assert not _forbidden(q)

    def test_idShort_in_list(self):
        q = "WHERE p.idShort IN ['SpeedMaxWithMaxLoadAsSpecified', 'SpeedMaxEmptyAsSpecified']"
        assert not _forbidden(q)

    def test_recipe_c_case1(self):
        # The correct pattern from recipes.md Recipe C
        q = (
            "MATCH (aas:AssetAdministrationShell {idShort: $idShort})\n"
            "      -[:HAS_SUBMODEL]->(sm:Submodel)\n"
            "      -[:HAS_SEMANTIC_ID]->(sc:SemanticConcept {id: $templateSemanticId})\n"
            "MATCH (sm)-[:HAS_ELEMENT*]->(p:Property)\n"
            "WHERE p.idShort IN $propertyIdShorts\n"
            "RETURN aas.idShort, p.idShort, p.value, p.valueType"
        )
        assert not _forbidden(q)

    def test_semanticId_id_equals(self):
        # sc.id = '...' is a standard pattern — must not be blocked
        q = "MATCH (sm)-[:HAS_SEMANTIC_ID]->(sc:SemanticConcept {id: 'https://admin-shell.io/...'})"
        assert not _forbidden(q)

    def test_semanticId_id_equals_label_free(self):
        # The form the schema guidance teaches: target matched by id alone
        for q in (
            "MATCH (sm:Submodel)-[:HAS_SEMANTIC_ID]->({id: $templateSemanticId}) RETURN sm.id",
            "MATCH (el:SubmodelElement)-[:HAS_SEMANTIC_ID]->(sc {id: $semanticId}) RETURN el.idShort",
            "MATCH (sm:Submodel)-[:HAS_SEMANTIC_ID]->(sc) WHERE sc.id IS NOT NULL RETURN DISTINCT sc.id",
        ):
            assert not _forbidden(q), q

    def test_return_idShort(self):
        # RETURN clause mentioning idShort must not be flagged
        q = "RETURN aas.idShort, p.value"
        assert not _forbidden(q)


# ---------------------------------------------------------------------------
# Mode behaviour
# ---------------------------------------------------------------------------

class TestModes:
    _FORBIDDEN_QUERY = "WHERE toLower(aas.idShort) CONTAINS 'mir100'"
    _CLEAN_QUERY = "WHERE aas.idShort = 'MiR100_Type'"

    def test_off_passes_everything(self):
        vr = validate(self._FORBIDDEN_QUERY, mode="off")
        assert vr.allowed is True
        assert vr.violations == []

    def test_warn_allowed_but_has_violations(self):
        vr = validate(self._FORBIDDEN_QUERY, mode="warn")
        assert vr.allowed is True
        assert len(vr.violations) > 0

    def test_strict_blocks_forbidden(self):
        vr = validate(self._FORBIDDEN_QUERY, mode="strict")
        assert vr.allowed is False
        assert len(vr.violations) > 0

    def test_strict_passes_clean(self):
        vr = validate(self._CLEAN_QUERY, mode="strict")
        assert vr.allowed is True
        assert vr.violations == []

    def test_violation_fields_present(self):
        vr = validate(self._FORBIDDEN_QUERY, mode="warn")
        v = vr.violations[0]
        assert v.rule
        assert v.hint
        assert v.match


# ---------------------------------------------------------------------------
# Tree check (issue #22) — full queries, checked on the parse tree
# ---------------------------------------------------------------------------

_BLOCKED = [
    # (query, expected rule)
    ("MATCH (h) WHERE h.idShort CONTAINS 'Hall' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE toString(h.idShort) CONTAINS 'Hall' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE toLower(h.idShort) CONTAINS 'hall' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE toUpper(h.idShort) CONTAINS 'HALL' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE trim(h.idShort) CONTAINS 'Hall' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE coalesce(h.idShort, '') CONTAINS 'Hall' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE toLower(trim(h.idShort)) CONTAINS 'hall' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE h.idShort =~ '.*Hall.*' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE toLower(h.idShort) =~ '.*hall.*' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE h.idShort STARTS WITH 'Hall' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE h.idShort ENDS WITH '_Type' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WHERE h['idShort'] CONTAINS 'Hall' RETURN h", "idShort_contains_or_regex"),
    ("MATCH (h) WITH h.idShort AS s WHERE s CONTAINS 'Hall' RETURN s", "idShort_contains_or_regex"),
    ("MATCH (h) WITH h.idShort AS s WHERE s =~ 'Hall.*' RETURN s", "idShort_contains_or_regex"),
    ("MATCH (h) WITH collect(h.idShort) AS ns WHERE any(n IN ns WHERE n CONTAINS 'Hall') RETURN ns",
     "idShort_contains_or_regex"),
    ("MATCH (h) WHERE 'Hall3' CONTAINS h.idShort RETURN h", "idShort_contains_or_regex"),
    ("MATCH (a) WHERE EXISTS { MATCH (a)-[:HAS_SUBMODEL]->(s) WHERE s.idShort CONTAINS 'Tech' } RETURN a",
     "idShort_contains_or_regex"),
    ("MATCH (s:Submodel) WHERE s.id CONTAINS 'nameplate' RETURN s", "id_contains_or_regex"),
    ("MATCH (s:Submodel) WHERE toString(s.id) CONTAINS 'ur3e:type' RETURN s", "id_contains_or_regex"),
    ("MATCH (s:Submodel) WHERE s.id STARTS WITH 'urn:submodel:ur3e' RETURN s", "id_contains_or_regex"),
    ("MATCH (h) WHERE toLower(h.idShort) = 'hall3' RETURN h", "idShort_transformed_compare"),
    ("MATCH (h) WHERE toLower(h.idShort) IN ['hall3'] RETURN h", "idShort_transformed_compare"),
    ("MATCH (h) WHERE substring(h.idShort, 0, 4) = 'Hall' RETURN h", "idShort_transformed_compare"),
    ("MATCH (h) WHERE split(h.idShort, '_')[0] = 'Hall' RETURN h", "idShort_transformed_compare"),
    ("MATCH (h) WHERE h.idShort < 'Hallz' RETURN h", "idShort_transformed_compare"),
    ("MATCH (h) WITH toLower(h.idShort) AS s WHERE s = 'hall3' RETURN s", "idShort_transformed_compare"),
    ("MATCH (a) WHERE a.assetType = 'Robot' RETURN a", "assetType_match"),
    ("MATCH (a) WHERE toLower(a.assetType) CONTAINS 'robot' RETURN a", "assetType_match"),
    ("MATCH (a) WHERE a.assetType IN ['Robot'] RETURN a", "assetType_match"),
]

_ALLOWED = [
    "MATCH (h) WHERE h.idShort = 'Hall3' RETURN h",
    "MATCH (h) WHERE h.idShort <> 'Hall3' RETURN h",
    "MATCH (h) WHERE h.idShort IN ['Hall3', 'Hall4'] RETURN h",
    "MATCH (h) WHERE h.idShort IN $names RETURN h",
    "MATCH (h) WHERE h.idShort = $name RETURN h",
    "MATCH (h {idShort: 'Hall3'}) RETURN h",
    "MATCH (h) WHERE toString(h.idShort) = 'Hall3' RETURN h",
    "MATCH (a), (b) WHERE a.idShort = b.idShort RETURN a",
    "MATCH (h) WHERE h.idShort IS NOT NULL RETURN toLower(h.idShort) AS s ORDER BY h.idShort",
    "MATCH (h) UNWIND collect(h.idShort) AS n WITH n WHERE n = 'Hall3' RETURN n",
    "MATCH (sm)-[:HAS_SEMANTIC_ID]->(sc) WHERE sc.id = 'https://admin-shell.io/x' RETURN sm",
    "MATCH (p:Property) WHERE p.value CONTAINS '2024' RETURN p",
    "MATCH (a) WHERE a.assetType IS NULL RETURN a",
    # text in literals and comments is not code (the regex flagged these)
    "MATCH (a) WHERE a.name = 'a.idShort CONTAINS x' RETURN a",
    "MATCH (a) // a.idShort CONTAINS 'x'\nRETURN a",
    # assignment is not a lookup
    "MATCH (e) WHERE e.idShort = 'ArcheType' MERGE (a:Asset {globalAssetId: 'x'}) SET a.assetType = e.value",
]


class TestTreeCheck:
    @pytest.mark.parametrize("cypher,rule", _BLOCKED)
    def test_blocked(self, cypher, rule):
        vr = validate(cypher, mode="strict")
        assert vr.checked_by == "parser"
        assert not vr.allowed
        assert rule in [v.rule for v in vr.violations]

    @pytest.mark.parametrize("cypher", _ALLOWED)
    def test_allowed(self, cypher):
        vr = validate(cypher, mode="strict")
        assert vr.checked_by == "parser"
        assert vr.allowed, vr.violations

    def test_match_shows_the_predicate(self):
        vr = validate("MATCH (h) WHERE toString(h.idShort) CONTAINS 'Hall' RETURN h", mode="warn")
        assert vr.violations[0].match == "toString(h.idShort) CONTAINS 'Hall'"

    def test_hint_names_the_allowed_form(self):
        vr = validate("MATCH (h) WHERE h.idShort CONTAINS 'Hall' RETURN h", mode="warn")
        hint = vr.violations[0].hint
        assert "= or IN" in hint
        assert "cypher.md" not in hint


class TestRegexFallback:
    def test_unparsable_query_uses_regex(self):
        # SHOW is not in the grammar; the regex rules still apply
        vr = validate("SHOW x WHERE n.idShort CONTAINS 'a'", mode="strict")
        assert vr.checked_by == "regex"
        assert not vr.allowed

    def test_fallback_covers_starts_with(self):
        vr = validate("WHERE n.idShort STARTS WITH 'Hall'", mode="strict")
        assert vr.checked_by == "regex"
        assert not vr.allowed


# ---------------------------------------------------------------------------
# Review findings (#22): no fallback bypass, conditions, CASE, no false positives
# ---------------------------------------------------------------------------

_BLOCKED_REVIEW = [
    "MATCH (n) WHERE toString(n.idShort) CONTAINS 'r' RETURN n SKIP $skip LIMIT $limit",
    "MATCH p = shortestPath((a)-[*]->(b)) WITH b, b.idShort AS s WHERE s CONTAINS 'R' RETURN b",
    "MATCH (n) WHERE reduce(acc = '', x IN [n.idShort] | acc + x) CONTAINS 'R' RETURN n",
    "PROFILE MATCH (n) WHERE toString(n.idShort) CONTAINS 'R' RETURN n",
    "MATCH (n) WHERE toString(n.idShort) CONTAINS 'R' RETURN n ORDER BY n.idShort NULLS LAST",
    "MATCH (n) WHERE apoc.text.fuzzyMatch(n.idShort, 'Robot') RETURN n",
    "MATCH (n) WHERE NOT isEmpty(split(n.idShort, 'Robot')[1]) RETURN n",
    "MATCH (n) WHERE size(split(n.idShort, 'Robot')) > 1 RETURN n",
    "MATCH (n) WHERE CASE toLower(n.idShort) WHEN 'robot' THEN true END RETURN n",
    "MATCH (n:Asset WHERE apoc.text.fuzzyMatch(n.idShort, 'R')) RETURN n",
    "MATCH (n) WHERE any(s IN [(n)-->(m) | m.idShort] WHERE s CONTAINS 'R') RETURN n",
    # a rebinding replaces the old value, in both directions
    "MATCH (n) WITH n.value AS s WHERE s CONTAINS 'a' WITH n.idShort AS s WHERE s CONTAINS 'x' RETURN s",
]

_ALLOWED_REVIEW = [
    "MATCH (sm)-->(e) WITH sm, [x IN collect(e.idShort) | x] AS names "
    "MATCH (sm)-->(p) WHERE any(x IN p.tags WHERE x CONTAINS 'kg') RETURN names",
    "MATCH (e) WITH e.idShort AS name, e MATCH (e)-->(c) WITH c.value AS name "
    "WHERE name CONTAINS 'kg' RETURN name",
    "MATCH (n) WITH n, count(n.idShort) AS c WHERE c > 1 RETURN n",
    "MATCH (n)-->(e) WITH n, collect(e.idShort) AS names WHERE size(names) > 2 RETURN n",
    "MATCH (n) WHERE size([(n)-->(m) | m.idShort]) > 0 RETURN n",
    "MATCH (n) WHERE exists(n.idShort) RETURN n",
]


class TestReviewFindings:
    @pytest.mark.parametrize("cypher", _BLOCKED_REVIEW)
    def test_blocked(self, cypher):
        vr = validate(cypher, mode="strict")
        assert vr.checked_by == "parser"
        assert not vr.allowed

    @pytest.mark.parametrize("cypher", _ALLOWED_REVIEW)
    def test_allowed(self, cypher):
        vr = validate(cypher, mode="strict")
        assert vr.checked_by == "parser"
        assert vr.allowed, vr.violations

    def test_regex_fallback_sees_wrappers_and_missing_whitespace(self):
        for q in ("SHOW x WHERE toUpper(n.idShort) CONTAINS 'A'", "SHOW x WHERE n.idShort=~'.*A.*'"):
            vr = validate(q, mode="strict")
            assert vr.checked_by == "regex"
            assert "idShort_contains_or_regex" in [v.rule for v in vr.violations], q

    def test_unparsable_suspicious_query_is_unverified(self):
        # IS :: is not in the grammar; the regex cannot follow the alias
        q = "MATCH (n) WITH n, n.idShort AS s WHERE n.x IS :: STRING AND s CONTAINS 'R' RETURN n"
        vr = validate(q, mode="strict")
        assert vr.checked_by == "regex"
        assert [v.rule for v in vr.violations] == ["unverified_query"]

    def test_unparsable_harmless_query_passes(self):
        vr = validate("MATCH (n) WHERE n.x IS :: STRING RETURN n.idShort", mode="strict")
        assert vr.checked_by == "regex"
        assert vr.allowed


class TestToolUnverified:
    """query_aas_graph lets Neo4j check the syntax before rejecting as unverified."""

    _Q = "MATCH (n) WITH n, n.idShort AS s WHERE n.x IS :: STRING AND s CONTAINS 'R' RETURN n"

    def _call(self, monkeypatch, fake_read):
        import asyncio

        from fastmcp import FastMCP

        from aas_hybrid_mcp import neo4j_client
        from aas_hybrid_mcp.tools import cypher_query

        monkeypatch.setenv("STRICT_READ_VALIDATION", "strict")
        monkeypatch.setattr(neo4j_client, "read_query_with_notices", fake_read)
        mcp = FastMCP("t")
        cypher_query.register(mcp)

        async def call():
            tool = await mcp.get_tool("query_aas_graph")
            return await tool.fn(cypher=self._Q)

        return asyncio.run(call())

    def test_neo4j_syntax_error_is_passed_on(self, monkeypatch):
        calls = []

        async def fake_read(cypher, params=None):
            calls.append(cypher)
            raise RuntimeError("Invalid input 'IS'")

        result = self._call(monkeypatch, fake_read)
        assert result == {"error": "Invalid input 'IS'"}
        assert calls == [f"EXPLAIN {self._Q}"]

    def test_valid_but_unparsable_is_rejected(self, monkeypatch):
        calls = []

        async def fake_read(cypher, params=None):
            calls.append(cypher)
            return [], {"unknown_names": {}, "notifications": []}

        result = self._call(monkeypatch, fake_read)
        assert result["error"] == "forbidden_pattern"
        assert [v["rule"] for v in result["violations"]] == ["unverified_query"]
        assert calls == [f"EXPLAIN {self._Q}"]  # the query itself never ran


class TestUnverifiedMessages:
    def test_match_shows_where_the_parser_stopped(self):
        q = "MATCH (n) WITH n, n.idShort AS s WHERE n.x IS :: STRING AND s CONTAINS 'R' RETURN n"
        v = validate(q, mode="strict").violations[0]
        assert v.rule == "unverified_query"
        assert v.match.startswith("Failed to parse: :: STRING")

    def test_explain_prefix_removed_from_neo4j_error(self):
        from aas_hybrid_mcp.tools.cypher_query import _without_explain

        q = "MATCH (n) RETURN n LIMT 5"
        # format as returned by Neo4j 5.26 (recorded against the live server)
        def err(query, col):
            return (
                "{neo4j_code: Neo.ClientError.Statement.SyntaxError} {message: Invalid input "
                f"'LIMT': expected 'LIMIT' (line 1, column {col} (offset: {col - 1}))\n"
                f'"{query}"\n' + " " * col + "^} {gql_status: 50N42}"
            )

        assert _without_explain(err(f"EXPLAIN {q}", 28)) == err(q, 20)

    def test_explain_prefix_only_shifts_column_on_line_one(self):
        from aas_hybrid_mcp.tools.cypher_query import _without_explain

        msg = "(line 2, column 5 (offset: 30))"
        assert _without_explain(msg) == "(line 2, column 5 (offset: 22))"

    def test_error_on_later_line_keeps_the_caret(self):
        from aas_hybrid_mcp.tools.cypher_query import _without_explain

        # Neo4j quotes only the failing line, which has no EXPLAIN prefix
        msg = '(line 4, column 18 (offset: 107))\n"RETURN n.idShort LIMT 5"\n' + " " * 17 + "^}"
        assert _without_explain(msg) == msg.replace("offset: 107", "offset: 99")
