"""Discovery and structure extraction on synthetic template trees (no IDTA content)."""

import json
from pathlib import Path

import pytest

from discovery import (
    discover_templates,
    extract_element_structure,
    extract_metadata,
    find_json,
    find_json_v3_0,
    newest_per_template,
    safe_file_name,
)


def element(id_short, model_type="Property", children=None, key="value"):
    e = {"idShort": id_short, "modelType": model_type}
    if children is not None:
        e[key] = children
    return e


def write(published: Path, name: str, version: str, semantic: str, elements=(),
          file="IDTA_{part}_forAASMetamodelV3.0.json", id_short=None):
    """version "1.0" puts the files into the minor folder itself."""
    folder = published / name / Path(*version.split("."))
    folder.mkdir(parents=True, exist_ok=True)
    part = name.split("/")[-1]
    submodel = {"idShort": id_short or part.replace(" ", ""), "modelType": "Submodel",
                "description": [{"language": "en", "text": f"About {part}."}],
                "semanticId": {"type": "ExternalReference",
                               "keys": [{"type": "GlobalReference", "value": semantic}]},
                "submodelElements": list(elements)}
    path = folder / file.format(part=part)
    path.write_text(json.dumps({"submodels": [submodel]}), encoding="utf-8")
    return path


@pytest.fixture
def published(tmp_path):
    root = tmp_path / "published"
    write(root, "Plate", "1.0.0", "https://example.org/idta/plate/1/0")
    write(root, "Plate", "2.0", "https://example.org/idta/plate/2/0")     # M.m.0 beside patches
    write(root, "Plate", "2.0.1", "https://example.org/idta/plate/2/0")
    write(root, "Plate/Extension", "1.0.1", "https://example.org/idta/ext/1/0")  # beside versions
    write(root, "Family/Part 1", "1.0.0", "https://example.org/idta/f1/1/0",
          [element("Wrong")], file="IDTA_Example_{part}.json")
    write(root, "Family/Part 1", "1.0.0", "https://example.org/idta/f1/1/0",
          [element("Right")], file="IDTA_Template_{part}.json")
    write(root, "Family/Part 2", "1.0", "https://example.org/idta/f2/1/0")      # no patch level
    (root / ".github").mkdir()
    return root


def test_every_version_of_every_template_and_family_part(published):
    found = [(t["name"], t["version"]) for t in discover_templates(published)]
    assert found == [("Family/Part 1", "1.0.0"), ("Family/Part 2", "1.0.0"), ("Plate", "1.0.0"),
                     ("Plate", "2.0.0"), ("Plate", "2.0.1"), ("Plate/Extension", "1.0.1")]


def test_the_template_file_wins_over_an_example(published):
    entry = next(t for t in discover_templates(published) if t["name"] == "Family/Part 1")
    assert entry["json_path"].name == "IDTA_Template_Part 1.json"


def test_newest_per_template(published):
    newest = newest_per_template(discover_templates(published))
    assert [(t["name"], t["version"]) for t in newest] == [
        ("Family/Part 1", "1.0.0"), ("Family/Part 2", "1.0.0"), ("Plate", "2.0.1"),
        ("Plate/Extension", "1.0.1")]


def test_find_json_ranking(tmp_path):
    for name in ("IDTA_Example_X.json", "IDTA_Template_X_forAASMetamodelV3.0.json",
                 "IDTA_Template_X_forAASMetamodelV3.1.json", "IDTA_Template_X_without_examplevalues.json"):
        (tmp_path / name).write_text("{}")
    assert find_json(tmp_path).name == "IDTA_Template_X_without_examplevalues.json"


def test_metadata_and_structure(published):
    path = write(published, "Deep", "1.0.0", "https://example.org/idta/deep/1/0", [
        element("Maker", "MultiLanguageProperty", children=[{"language": "en", "text": "x"}]),
        element("Phones", "SubmodelElementList", children=[
            element("", "SubmodelElementCollection", children=[element("Number")])]),
    ])
    assert extract_metadata(path) == {"idShort": "Deep", "semanticId": "https://example.org/idta/deep/1/0",
                                      "description": "About Deep."}
    data = json.loads(path.read_text(encoding="utf-8"))
    maker, phones = extract_element_structure(data["submodels"][0])
    assert "value" not in maker  # language strings are no elements
    assert phones["value"][0]["value"][0]["idShort"] == "Number"


def test_too_deep_is_an_error():
    deep = element("leaf")
    for i in range(25):
        deep = element(f"c{i}", "SubmodelElementCollection", children=[deep])
    with pytest.raises(ValueError, match="deeper"):
        extract_element_structure({"submodelElements": [deep]})


def test_file_names_of_family_parts():
    assert safe_file_name("Family/Part 1", "1.0.0") == "Family_Part 1@1.0.0.json"
    assert safe_file_name("Plate") == "Plate.json"


def test_without_example_values_is_no_example(tmp_path):
    """Names without "template" (battery passport parts): the file without example values wins."""
    for name in ("IDTA 02035-1_DBP-Part-1_Digital Nameplate.json",
                 "IDTA 02035-1_DBP-Part-1_Digital Nameplate_without_examplevalues.json"):
        (tmp_path / name).write_text("{}")
    assert find_json(tmp_path).name.endswith("_without_examplevalues.json")


def test_the_class_generator_gets_a_v3_0_template_not_an_example(tmp_path):
    for name in ("IDTA_Example_X_forAASMetamodelV3.0.json", "IDTA_Template_X_forAASMetamodelV3.0.json",
                 "IDTA_Template_X_forAASMetamodelV3.1.json"):
        (tmp_path / name).write_text("{}")
    assert find_json_v3_0(tmp_path).name == "IDTA_Template_X_forAASMetamodelV3.0.json"
    (tmp_path / "IDTA_Template_X_forAASMetamodelV3.0.json").unlink()
    (tmp_path / "IDTA_Example_X_forAASMetamodelV3.0.json").unlink()
    assert find_json_v3_0(tmp_path) is None  # V3.1 only: no class


def test_a_json_list_is_no_environment(tmp_path):
    path = tmp_path / "x.json"
    path.write_text("[]")
    assert extract_metadata(path) is None


def test_v3_1_label_only(tmp_path):
    from discovery import is_v3_1
    assert is_v3_1(Path("IDTA_X_forAASMetamodelV3.1.json"))
    assert is_v3_1(Path("IDTA_X_Metamodel_V3_1.json"))
    assert not is_v3_1(Path("IDTA_X_V1.3.1.json"))
    assert not is_v3_1(Path("IDTA_X_forAASMetamodelV3.0.json"))
