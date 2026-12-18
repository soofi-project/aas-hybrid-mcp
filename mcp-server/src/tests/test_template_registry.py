"""The conformance registry maps a semanticId to the class of the newest template version."""

import json

from aas_hybrid_mcp import template_validator as tv


def test_newest_version_only_and_the_stand_alone_template_wins(tmp_path, monkeypatch):
    index = [
        {"name": "Carbon Footprint", "version": "0.9.0", "semanticId": "https://example.org/cf/0/9"},
        {"name": "Carbon Footprint", "version": "1.0.0", "semanticId": "https://example.org/cf/1/0"},
        {"name": "Battery/3_Carbon Footprint", "version": "1.0.0", "semanticId": "https://example.org/cf/1/0"},
    ]
    (tmp_path / "index.json").write_text(json.dumps(index), encoding="utf-8")
    generated = tmp_path / "generated"
    generated.mkdir()
    for name in ("Carbon Footprint", "Battery_3_Carbon Footprint"):
        (generated / f"{name}.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(tv, "TEMPLATES_DIR", tmp_path)
    monkeypatch.setattr(tv, "_GENERATED_DIR", generated)
    monkeypatch.setattr(tv, "_load_generated_module", lambda path: path.stem)
    monkeypatch.setattr(tv, "_find_submodel_class", lambda module: type(module, (), {}))
    registry = tv._build_registry()
    assert {sid: cls.__name__ for sid, cls in registry.items()} == {
        "https://example.org/cf/1/0": "Carbon Footprint"}


def test_the_manifest_binds_a_class_to_its_own_semantic_id(tmp_path, monkeypatch):
    """A custom template replaced the newest version in the index: the class of that version
    must not be bound to the id of an older version."""
    index = [{"name": "Plate", "version": "1.0.0", "semanticId": "https://example.org/p/1/0"}]
    (tmp_path / "index.json").write_text(json.dumps(index), encoding="utf-8")
    generated = tmp_path / "generated"
    generated.mkdir()
    (generated / "Plate.py").write_text("", encoding="utf-8")
    (generated / "manifest.json").write_text(json.dumps({"Plate": "https://example.org/p/2/0"}),
                                             encoding="utf-8")
    monkeypatch.setattr(tv, "TEMPLATES_DIR", tmp_path)
    monkeypatch.setattr(tv, "_GENERATED_DIR", generated)
    monkeypatch.setattr(tv, "_load_generated_module", lambda path: path.stem)
    monkeypatch.setattr(tv, "_find_submodel_class", lambda module: type(module, (), {}))
    assert tv._build_registry() == {}
