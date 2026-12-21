"""The README must stay in step with the code."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from fileconv import Settings, default_registry

README = (Path(__file__).resolve().parents[1] / "README.md").read_text()


def test_every_converter_option_is_documented():
    names = {o.name for c in default_registry().converters() for o in c.options}
    assert names, "registry exposes no converters/options"
    assert [n for n in sorted(names) if f"`{n}`" not in README] == []


def test_every_setting_has_an_env_var_documented():
    skip = {"work_dir_unused"}
    missing = [f.name for f in dataclasses.fields(Settings) if f.name not in skip and f"FILECONV_{f.name.upper()}" not in README]
    assert missing == []
