"""Find the published templates of admin-shell-io/submodel-templates and read their JSON.

Pure file processing, no configuration read at import, so that it can be tested without the
sync's environment.

Layouts of ``published/`` handled:

- ``<Template>/<Major>/<Minor>/[<Patch>/]``: one version per leaf; files directly in a minor
  folder that also has patch folders are version ``M.m.0``.
- Template families, one folder per part: ``<Family>/<Part>/<Major>/...``, named
  ``"<Family>/<Part>"`` (Digital Battery Passport, sensor4.0, Safety Instrumented Functions, ...).
- A folder of its own beside version folders (Hierarchical Structures / Extension based on
  IEC 81346), named the same way.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

CHILD_KEYS = ("submodelElements", "value", "statements")
MAX_DEPTH = 20
EXAMPLE_WORDS = ("example", "sample", "genericform")


def _is_number(path: Path) -> bool:
    return path.is_dir() and path.name.isdigit()


def template_dirs(folder: Path, prefix: str = "", depth: int = 0) -> list[tuple[str, Path]]:
    """(name, directory) of every folder that holds version folders, families as "<a>/<b>"."""
    found = []
    children = sorted(d for d in folder.iterdir()
                      if d.is_dir() and not d.name.startswith(".") and not d.name.isdigit())
    for d in children:
        name = f"{prefix}{d.name}"
        if any(_is_number(c) for c in d.iterdir()):
            found.append((name, d))
        if depth < 2:
            found += template_dirs(d, f"{name}/", depth + 1)
    return found


def version_leaves(template_dir: Path) -> list[tuple[tuple[int, int, int], Path]]:
    """(version, directory) of every published version, oldest first."""
    leaves: dict[tuple[int, int, int], Path] = {}
    for major in sorted(filter(_is_number, template_dir.iterdir())):
        for minor in sorted(filter(_is_number, major.iterdir())):
            m = (int(major.name), int(minor.name))
            for patch in sorted(filter(_is_number, minor.iterdir())):
                leaves[(*m, int(patch.name))] = patch
            if any(minor.glob("*.json")) or not any(filter(_is_number, minor.iterdir())):
                leaves.setdefault((*m, 0), minor)
    return sorted(leaves.items())


def files_of_version(version_dir: Path, pattern: str) -> list[Path]:
    """Files of one version: in its folder, else in sub-folders that are not version folders."""
    direct = sorted(version_dir.glob(pattern))
    if direct:
        return direct
    return sorted(p for p in version_dir.rglob(pattern)
                  if not any(part.isdigit() for part in p.relative_to(version_dir).parts[:-1]))


def _rank(path: Path, newest_metamodel_first: bool = True) -> tuple:
    """Sort key: a template file before an example, without example values before with, then
    by metamodel label, then by name."""
    name = path.name.lower()
    flat = name.replace("_", "")
    plain = name.replace("without_examplevalues", "")
    labels = ("metamodelv3.1" not in flat, "metamodelv3.0" not in flat)
    return (any(w in plain for w in EXAMPLE_WORDS) and "template" not in plain,
            "without_examplevalues" not in name,
            *(labels if newest_metamodel_first else labels[::-1]),
            name)


def find_json(version_dir: Path) -> Path | None:
    """The AAS JSON of a version: a template file before an example, without example values
    before with, metamodel V3.1 before V3.0, then by name."""
    return min(files_of_version(version_dir, "*.json"), key=_rank, default=None)


def is_v3_1(path: Path) -> bool:
    """Labelled as metamodel V3.1 ("forAASMetamodelV3.1", "Metamodel_V3_1", ...)."""
    return re.search(r"metamodel[_ ]?v?3[._]1", path.name, re.IGNORECASE) is not None


def find_json_v3_0(version_dir: Path) -> Path | None:
    """The AAS JSON for the class generator, which reads metamodel V3.0 only: the same ranking
    as find_json among the files not labelled V3.1, V3.0 labels first."""
    jsons = [p for p in files_of_version(version_dir, "*.json") if not is_v3_1(p)]
    return min(jsons, key=lambda p: _rank(p, newest_metamodel_first=False), default=None)


def discover_templates(published_dir: Path) -> list[dict]:
    """Every published version: {name, version, path, json_path}, by name, oldest version first."""
    if not published_dir.is_dir():
        log.warning("Published directory not found: %s", published_dir)
        return []
    results = []
    for name, template_dir in template_dirs(published_dir):
        for version, version_dir in version_leaves(template_dir):
            json_path = find_json(version_dir)
            if json_path is None:
                log.debug("No JSON in %s", version_dir)
                continue
            results.append({"name": name, "version": ".".join(map(str, version)),
                            "path": version_dir, "json_path": json_path})
    log.info("Discovered %d versions of %d IDTA templates", len(results),
             len({r["name"] for r in results}))
    return results


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", version))


def newest_per_template(templates: list[dict]) -> list[dict]:
    """The newest version of each template (the input of classes, PDFs and CDs)."""
    newest: dict[str, dict] = {}
    for tpl in templates:
        current = newest.get(tpl["name"])
        if current is None or version_key(tpl["version"]) > version_key(current["version"]):
            newest[tpl["name"]] = tpl
    return [newest[name] for name in sorted(newest)]


def first_key_value(element: dict) -> str:
    keys = (element.get("semanticId") or {}).get("keys") or []
    return keys[0].get("value", "") if keys else ""


def extract_metadata(json_path: Path) -> dict | None:
    """idShort, semanticId and English description of the first submodel of an AAS JSON."""
    try:
        data = json.loads(json_path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        log.warning("Failed to parse %s: %s", json_path, e)
        return None
    if not isinstance(data, dict):
        log.warning("No AAS environment in %s", json_path)
        return None
    submodels = data.get("submodels") or data.get("assetAdministrationShells") or []
    if not submodels:
        log.warning("No submodels found in %s", json_path)
        return None
    sm = submodels[0]
    description = ""
    desc_list = sm.get("description", [])
    if isinstance(desc_list, list):
        for d in desc_list:
            if isinstance(d, dict) and d.get("language", "").startswith("en"):
                description = d.get("text", "")
                break
        if not description and desc_list and isinstance(desc_list[0], dict):
            description = desc_list[0].get("text", "")
    return {"idShort": sm.get("idShort", ""), "semanticId": first_key_value(sm),
            "description": description}


def extract_element_structure(submodel: dict) -> list[dict]:
    """Element structure of a submodel, keeping the AAS JSON child keys (``value``,
    ``statements``) of nested elements; the top-level ``submodelElements`` key is implied.
    Lists of language strings are values, not children."""

    def walk(elements: list, depth: int) -> list[dict]:
        if depth > MAX_DEPTH:
            raise ValueError(f"template nested deeper than {MAX_DEPTH} levels")
        result = []
        for el in elements:
            model_type = el.get("modelType", "")
            entry: dict = {"modelType": model_type, "idShort": el.get("idShort", "")}
            for key in ("valueType", "valueTypeListElement"):
                if key in el:
                    entry[key] = el[key]
            if model_type == "SubmodelElementList":
                for key in ("typeValueListElement", "orderRelevant"):
                    if key in el:
                        entry[key] = el[key]
            if first_key_value(el):
                entry["semanticId"] = first_key_value(el)
            for key in CHILD_KEYS:
                children = el.get(key)
                if isinstance(children, list) and children and all(
                        isinstance(c, dict) and "modelType" in c for c in children):
                    entry[key] = walk(children, depth + 1)
                    break
            result.append(entry)
        return result

    return walk(submodel.get("submodelElements") or [], 0)


def safe_file_name(name: str, version: str | None = None) -> str:
    """File name of a template's structure file; family names contain "/"."""
    stem = name if version is None else f"{name}@{version}"
    return re.sub(r'[<>:"/\\|?*]', "_", stem) + ".json"
