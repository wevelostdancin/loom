"""Tests for the chain manifest loader."""

from __future__ import annotations

import pytest

from loom.chains.loader import load_chain


def test_load_chain_from_yaml_and_mapping(tmp_path) -> None:
    path = tmp_path / "chain.yaml"
    path.write_text(
        "id: ecoli_wgs\ndata_kind: wgs\nsteps:\n  - id: assemble\n    pipeline: bacass\n",
        encoding="utf-8",
    )

    assert load_chain(path).steps[0].pipeline == "bacass"
    assert (
        load_chain({"id": "x", "data_kind": "wgs", "steps": [{"id": "a", "pipeline": "b"}]}).id
        == "x"
    )

    list_yaml = tmp_path / "list.yaml"
    list_yaml.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mapping"):
        load_chain(list_yaml)
