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
