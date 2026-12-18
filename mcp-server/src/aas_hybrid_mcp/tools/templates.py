"""MCP tools: IDTA submodel template index and per-template structure."""

import json
import logging
import os
import re
from pathlib import Path

from fastmcp import FastMCP

from aas_hybrid_mcp import neo4j_client
from aas_hybrid_mcp.tool_descriptions import load as load_description

log = logging.getLogger(__name__)

TEMPLATES_DIR = Path(os.getenv("TEMPLATES_DIR", "/data/templates"))


def _match_template_by_semantic(template_semantic_id: str, graph_id: str) -> bool:
    """Check whether a graph semanticId matches an index semanticId.

    Handles the common mismatches:
    - `/Submodel` suffix difference
    - Trailing segment mismatch (index `/1/0/Submodel` vs graph `/1/0`)
    """
    if template_semantic_id == graph_id:
        return True

    # Strip /Submodel suffix for comparison
    t_bare = re.sub(r"/Submodel$", "", template_semantic_id, flags=re.IGNORECASE)
    g_bare = re.sub(r"/Submodel$", "", graph_id, flags=re.IGNORECASE)
    if t_bare == g_bare:
        return True

    # One is a prefix of the other: split and compare common segments
    t_parts = t_bare.rstrip("/").split("/")
    g_parts = g_bare.rstrip("/").split("/")
    min_len = min(len(t_parts), len(g_parts))

    if min_len > 0 and t_parts[:min_len] == g_parts[:min_len]:
        return True

    return False


async def _discover_graph_semantic_ids() -> list[str]:
    """Fetch all live semanticIds present in the Neo4j graph."""
    try:
        rows = await neo4j_client.read_query(
            "MATCH (sm:Submodel)-[:HAS_SEMANTIC_ID]->(sc)\n"
            "WHERE sc.id IS NOT NULL\n"
            "RETURN DISTINCT sc.id AS graphSemanticId",
            {},
        )
        return [r["graphSemanticId"] for r in rows if r.get("graphSemanticId")]
    except Exception as exc:
        log.warning("Failed to discover graph semanticIds: %s", exc)
        return []


async def _match_graph_ids(index_entries: list[dict], graph_ids: list[str]) -> list[dict]:
    """Merge index entries with live graph semanticIds."""
    graph_set = graph_ids  # preserve order
    matched = []
    for entry in index_entries:
        idx_id = entry.get("semanticId", "")
        if not idx_id:
            matched.append({**entry, "graphSemanticIds": []})
            continue
        found = [gid for gid in graph_set if _match_template_by_semantic(idx_id, gid)]
        matched.append({**entry, "graphSemanticIds": found})
    return matched


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", version or ""))


def _safe_file_name(name: str, version: str | None = None) -> str:
    """Same rule as the template sync (discovery.safe_file_name)."""
    stem = name if version is None else f"{name}@{version}"
    return re.sub(r'[<>:"/\\|?*]', "_", stem) + ".json"


def _group_index(entries: list[dict]) -> list[dict]:
    """One item per template, newest version first; versions that share a semanticId form one
    group, so that every published version is listed without repeating name and description."""
    by_name: dict[str, list[dict]] = {}
    for entry in entries:
        by_name.setdefault(entry.get("name", ""), []).append(entry)
    grouped = []
    for name, versions in by_name.items():
        versions.sort(key=lambda e: _version_key(e.get("version", "")), reverse=True)
        groups: dict[str, dict] = {}
        for entry in versions:
            group = groups.setdefault(entry.get("semanticId", ""), {
                "versions": [], "semanticId": entry.get("semanticId", ""),
                "graphSemanticIds": entry.get("graphSemanticIds", [])})
            group["versions"].append(entry.get("version", ""))
        newest = versions[0]
        grouped.append({"name": name, "idShort": newest.get("idShort", ""),
                        "description": newest.get("description", ""),
                        "versions": list(groups.values())})
    return grouped


def _resolve(index: list[dict], name: str, version: str | None) -> dict | None:
    """The index entry for a template name (exact, case ignored) and an optional version
    (exact or a prefix such as "3.0"); without a version the newest."""
    wanted = name.strip().lower()
    candidates = [e for e in index if e.get("name", "").lower() == wanted]
    if version:
        v = version.strip()
        candidates = [e for e in candidates
                      if e.get("version") == v or e.get("version", "").startswith(v + ".")]
    return max(candidates, key=lambda e: _version_key(e.get("version", "")), default=None)


def register(mcp: FastMCP) -> None:
    """Register IDTA template tools."""

    @mcp.tool(description=load_description("get_templates_index"))
    async def get_templates_index() -> str:
        """Index of all IDTA submodel templates with live graph semanticIds."""
        index_path = TEMPLATES_DIR / "index.json"
        if not index_path.is_file():
            return json.dumps({
                "error": "Template index not available. The submodel-templates-sync container may not have run yet.",
                "templates": [],
            })
        index_entries = json.loads(index_path.read_text(encoding="utf-8"))

        graph_ids = await _discover_graph_semantic_ids()
        if graph_ids:
            index_entries = await _match_graph_ids(index_entries, graph_ids)
        else:
            # Fallback: no graph access, just add empty field so the shape is stable
            for e in index_entries:
                e.setdefault("graphSemanticIds", [])

        return json.dumps(_group_index(index_entries), ensure_ascii=False, separators=(",", ":"))

    @mcp.tool(description=load_description("get_template"))
    def get_template(name: str, version: str | None = None) -> str:
        """Element structure of one version of an IDTA submodel template."""
        index_path = TEMPLATES_DIR / "index.json"
        index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else []
        if not index:
            return json.dumps({"error": "Template index not available."})
        entry = _resolve(index, name, version)
        if entry is None:
            versions = sorted((e.get("version", "") for e in index
                               if e.get("name", "").lower() == name.strip().lower()), key=_version_key)
            if versions:
                return json.dumps({"error": f"Template '{name}' has no version {version}.",
                                   "versions": versions})
            return json.dumps({
                "error": f"Template '{name}' not found.",
                "available": sorted({e.get("name", "") for e in index}),
            })
        # Only names from the index reach the file system, never the caller's string.
        candidates = [_safe_file_name(entry["name"], entry["version"])]
        if entry is _resolve(index, entry["name"], None):
            candidates.append(_safe_file_name(entry["name"]))  # layout of older syncs: newest only
        for file_name in candidates:
            template_path = TEMPLATES_DIR / file_name
            if template_path.is_file():
                return template_path.read_text(encoding="utf-8")
        return json.dumps({"error": f"No structure file for '{entry['name']}' {entry['version']}."})
