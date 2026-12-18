"""A generated template class that cannot be imported is reported, not skipped silently."""

import logging
import sys

from aas_hybrid_mcp import template_validator as tv


def test_a_class_that_does_not_parse_is_reported(tmp_path, caplog):
    broken = tmp_path / "Technical_Data.py"
    broken.write_text("x = isinstance(i, Tuple[str)\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=tv.log.name):
        assert tv._load_generated_module(broken) is None
    assert "Technical_Data.py" in caplog.text and "SyntaxError" in caplog.text
    assert "_aas_generated.Technical_Data" not in sys.modules


def test_a_valid_class_loads_without_a_warning(tmp_path, caplog):
    good = tmp_path / "Plate.py"
    good.write_text("VALUE = 1\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=tv.log.name):
        module = tv._load_generated_module(good)
    assert module.VALUE == 1
    assert caplog.text == ""
