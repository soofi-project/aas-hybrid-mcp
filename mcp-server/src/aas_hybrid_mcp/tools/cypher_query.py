"""MCP tool for querying the AAS Neo4j knowledge graph."""

import json as _json
import logging
import re

from fastmcp import FastMCP

from aas_hybrid_mcp import cypher_validator, neo4j_client
from aas_hybrid_mcp.tool_descriptions import load as load_description

log = logging.getLogger(__name__)

MAX_ROWS = 1000

# Same text in both docs modes: the rejection stays local to this tool (what
# was rejected, why, the allowed form); the rule-specific reason is in each
# violation's hint.
_FORBIDDEN_HINT = (
    "The query was not run. Rewrite the parts listed in violations as their hints "
    "describe, then retry."
)


_EXPLAIN = "EXPLAIN "
_POSITION_RE = re.compile(r"\(line (\d+), column (\d+) \(offset: (\d+)\)\)")


def _without_explain(message: str) -> str:
    """Neo4j's error text as it reads for the query without the EXPLAIN prefix.

    Removes the prefix from the echoed query, shifts column (line 1 only) and
    offset back, and moves the caret line left by the same amount.
    """
    n = len(_EXPLAIN)

    def position(m: re.Match) -> str:
        line, col, off = (int(g) for g in m.groups())
        col = col - n if line == 1 else col
        return f"(line {line}, column {max(col, 1)} (offset: {max(off - n, 0)}))"

    message = _POSITION_RE.sub(position, message)
    if f'"{_EXPLAIN}' not in message:
        # Neo4j quotes only the failing line; it carries the prefix only on line 1.
        return message
    message = message.replace(f'"{_EXPLAIN}', '"', 1)
    lines = message.split("\n")
    for i, line in enumerate(lines):
        if line.strip().startswith("^") and line.startswith(" " * n):
            lines[i] = line[n:]
            break
    return "\n".join(lines)


async def _syntax_error(cypher: str, params: dict | None) -> str | None:
    """Neo4j's error for *cypher*, or None if Neo4j accepts it (EXPLAIN, no run).

    Used when the validator cannot parse a query: an invalid query then gets
    Neo4j's syntax error as before instead of an "unverified" rejection.
    """
    try:
        await neo4j_client.read_query_with_notices(f"{_EXPLAIN}{cypher}", params)
    except Exception as e:
        return _without_explain(str(e))
    return None

# IDTA semanticIds are published in two forms — with and without a trailing
# ``/Submodel`` segment. The official spec AASX files (and therefore our
# template JSONs) carry the suffix; live AAS instances in this graph were
# imported without it. The Cypher tool transparently strips the suffix from
# any string literal or parameter value, so agent queries work regardless of
# which form they pass.
_SUBMODEL_SUFFIX = "/Submodel"
_LITERAL_RE = re.compile(
    r'("(?:[^"\\]|\\.)*?/Submodel"|\'(?:[^\'\\]|\\.)*?/Submodel\')'
)


def _violations(violations) -> list[dict]:
    """Serialize validator violations."""
    return [{"rule": v.rule, "hint": v.hint, "match": v.match} for v in violations]


# (kind from neo4j_client.unknown_names, warning rule, whether to list the
# known names via the neo4j_client function of the same name, hint). Property
# keys get a weaker hint and no known list: a key can be unknown just because
# no node has carried it yet.
_UNKNOWN_NAME_KINDS = (
    (
        "relationship_types",
        "unknown_relationship_type",
        True,
        "These relationship types do not exist in the database, so the "
        "pattern cannot match. Check the spelling and use only existing types.",
    ),
    (
        "labels",
        "unknown_label",
        True,
        "These labels do not exist in the database, so the pattern cannot "
        "match. Check the spelling and use only existing labels.",
    ),
    (
        "property_keys",
        "unknown_property_key",
        False,
        "No node or relationship in the database carries these property keys. "
        "Check the spelling; if the key is optional, an empty result may be correct.",
    ),
)


async def _unknown_names_warnings(unknown: dict[str, list[str]]) -> list[dict]:
    """Warnings for relationship types, labels and property keys the graph lacks."""
    warnings = []
    for kind, rule, list_known, hint in _UNKNOWN_NAME_KINDS:
        if kind not in unknown:
            continue
        warning = {"rule": rule, "unknown": unknown[kind], "hint": hint}
        if list_known:
            try:
                known = await getattr(neo4j_client, kind)()
            except Exception:
                log.warning("Could not list known %s", kind, exc_info=True)
                known = []
            if known:
                warning[f"known_{kind}"] = known
        warnings.append(warning)
    return warnings


# Property the Kafka plugin uses as the MERGE key of every GraphNode. It is a
# fixed id for updates, an implementation detail that carries no information
# about the asset. It stays in the results (filtering is trivially bypassed,
# e.g. via keys(n) or toJson(n)); the agent gets a warning instead.
_INTERNAL_KEY = "internalGraphAnchorId"
_INTERNAL_KEY_HINT = (
    f"The result contains {_INTERNAL_KEY}. It is an internal import hash used "
    "by the graph writer, not an AAS identifier. Do not use it for lookups "
    "or in answers; identify things by id, idShort path, semanticId or "
    "globalAssetId."
)


def _internal_key_warnings(rows: list) -> list[dict]:
    """One warning if the (already truncated) rows mention the internal key."""
    if _INTERNAL_KEY not in _json.dumps(rows, default=str):
        return []
    return [
        {
            "rule": "internal_property",
            "keys": [_INTERNAL_KEY],
            "hint": _INTERNAL_KEY_HINT,
        }
    ]


def _strip_suffix_in_cypher(cypher: str) -> tuple[str, list[str]]:
    """Drop ``/Submodel`` from quoted string literals inside the query.

    Returns the rewritten Cypher and a list of literals that were normalized,
    for audit in the response.
    """
    rewrites: list[str] = []

    def repl(m: re.Match) -> str:
        lit = m.group(1)
        quote = lit[0]
        inner = lit[1:-1]
        stripped = inner[: -len(_SUBMODEL_SUFFIX)]
        rewrites.append(inner)
        return f"{quote}{stripped}{quote}"

    return _LITERAL_RE.sub(repl, cypher), rewrites


def _strip_suffix_in_params(params: dict | None) -> tuple[dict | None, list[str]]:
    """Same normalization for parameter dict values."""
    if not isinstance(params, dict):
        return params, []
    rewrites: list[str] = []
    out: dict = {}
    for k, v in params.items():
        if isinstance(v, str) and v.endswith(_SUBMODEL_SUFFIX):
            out[k] = v[: -len(_SUBMODEL_SUFFIX)]
            rewrites.append(f"{k}={v}")
        elif isinstance(v, list):
            new_list = []
            for item in v:
                if isinstance(item, str) and item.endswith(_SUBMODEL_SUFFIX):
                    new_list.append(item[: -len(_SUBMODEL_SUFFIX)])
                    rewrites.append(f"{k}[]={item}")
                else:
                    new_list.append(item)
            out[k] = new_list
        else:
            out[k] = v
    return out, rewrites


def register(mcp: FastMCP) -> None:
    """Register Neo4j query tool on the MCP server."""

    @mcp.tool(description=load_description("query_aas_graph"))
    async def query_aas_graph(
        cypher: str,
        params: dict | str | None = None,
    ) -> dict:
        """Execute a read-only Cypher query against the AAS knowledge graph.

        ``params`` is conceptually a dict; ``str`` is accepted only as a
        tolerance for clients that pass a JSON-encoded string instead of an
        object — it gets parsed back to a dict here.

        Any IDTA semanticId of the form ``.../Submodel`` is transparently
        normalized to its suffix-less form (the form actually present in the
        graph). This applies to both string literals inside the Cypher and
        to values in ``params``. Normalizations are reported in the response
        under ``normalized`` for transparency.
        """
        if isinstance(params, str):
            try:
                params = _json.loads(params)
            except Exception:
                params = None

        cypher, cypher_rewrites = _strip_suffix_in_cypher(cypher)
        params, param_rewrites = _strip_suffix_in_params(params)

        vr = cypher_validator.validate(cypher)
        if not vr.allowed and all(
            v.rule == cypher_validator.UNVERIFIED_RULE for v in vr.violations
        ):
            error = await _syntax_error(cypher, params)
            if error is not None:
                return {"error": error}
        if not vr.allowed:
            return {
                "error": "forbidden_pattern",
                "violations": _violations(vr.violations),
                "hint": _FORBIDDEN_HINT,
            }

        try:
            rows, notices = await neo4j_client.read_query_with_notices(
                cypher, params
            )
        except Exception as e:
            return {"error": str(e)}

        truncated = len(rows) > MAX_ROWS
        result: dict = {
            "rows": rows[:MAX_ROWS],
            "total": len(rows),
            "truncated": truncated,
        }
        if cypher_rewrites or param_rewrites:
            result["normalized"] = {
                "note": "Stripped trailing /Submodel suffix to match graph data.",
                "cypher_literals": cypher_rewrites,
                "params": param_rewrites,
            }
        warnings = _violations(vr.violations)
        warnings.extend(_internal_key_warnings(result["rows"]))
        warnings.extend(await _unknown_names_warnings(notices["unknown_names"]))
        warnings.extend(
            {"rule": "neo4j_notification", **n} for n in notices["notifications"]
        )
        if warnings:
            result["_warnings"] = warnings
        return result
