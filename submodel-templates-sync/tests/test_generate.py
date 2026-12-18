"""generate_classes: a generated module that is not valid Python is dropped with a warning."""

import json
import logging
import sys
import types

import pytest


def _fake_codegen(monkeypatch, content):
    class FakeCodegen:
        def generate_from(self, input_file, output_file):
            with open(output_file, "w", encoding="utf-8") as f:
                f.write(content)

    module = types.ModuleType("aas_submodel_to_py.generator")
    module.SubmodelCodegen = FakeCodegen
    monkeypatch.setitem(sys.modules, "aas_submodel_to_py.generator", module)


def _template(tmp_path):
    json_path = tmp_path / "plate.json"
    json_path.write_text(json.dumps({"submodels": []}), encoding="utf-8")
    return [{"name": "Plate", "path": tmp_path, "json_path": json_path}]


BROKEN = {
    "unbalanced bracket": "class Plate:\n    x = isinstance(i, Tuple[str)\n",
    "duplicate argument": "class Plate:\n    def __init__(self, a, a):\n        pass\n",
}


@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("content", BROKEN.values(), ids=BROKEN.keys())
def test_a_module_that_does_not_parse_is_dropped(main, tmp_path, monkeypatch, caplog, custom,
                                                  content):
    _fake_codegen(monkeypatch, content)
    monkeypatch.setattr(main, "find_json_v3_0", lambda path: path / "plate.json")
    generate = main.generate_custom_classes if custom else main.generate_classes
    with caplog.at_level(logging.WARNING):
        assert generate(_template(tmp_path)) == 0
    generated = main.TEMPLATES_OUTPUT_DIR / "generated"
    assert not (generated / "Plate.py").exists()
    assert not (generated / "manifest.json").exists() or "Plate" not in json.loads(
        (generated / "manifest.json").read_text(encoding="utf-8"))
    assert "Plate" in caplog.text and "not valid Python" in caplog.text


def test_a_valid_module_is_kept(main, tmp_path, monkeypatch):
    _fake_codegen(monkeypatch, "class Plate:\n    pass\n")
    monkeypatch.setattr(main, "find_json_v3_0", lambda path: path / "plate.json")
    assert main.generate_classes(_template(tmp_path)) == 1
    assert (main.TEMPLATES_OUTPUT_DIR / "generated" / "Plate.py").is_file()


def test_the_generator_writes_valid_python_for_a_multi_line_description(main, tmp_path):
    """aas-submodel-to-py 0.1.1 wrote r'...' strings with a raw line break (IDTA 02031 etc.)."""
    pytest.importorskip("aas_submodel_to_py")
    template = {
        "assetAdministrationShells": [],
        "submodels": [{
            "modelType": "Submodel", "kind": "Template", "idShort": "Plate",
            "id": "https://example.org/sm/plate",
            "semanticId": {"type": "ExternalReference",
                           "keys": [{"type": "GlobalReference", "value": "https://example.org/plate/1/0"}]},
            "submodelElements": [{
                "modelType": "Property", "idShort": "Rating", "valueType": "xs:string",
                "description": [{"language": "en", "text": "First line.\nSecond line, it's quoted."}],
                "semanticId": {"type": "ExternalReference",
                               "keys": [{"type": "GlobalReference", "value": "https://example.org/rating"}]},
            }],
        }],
        "conceptDescriptions": [],
    }
    json_path = tmp_path / "plate.json"
    json_path.write_text(json.dumps(template), encoding="utf-8")
    templates = [{"name": "Plate", "path": tmp_path, "json_path": json_path}]
    assert main.generate_custom_classes(templates) == 1
    source = (main.TEMPLATES_OUTPUT_DIR / "generated" / "Plate.py").read_text(encoding="utf-8")
    compile(source, "Plate.py", "exec")
