"""Session approval grants: one decision covers a class, not one call.

A grant used to be keyed by the exact arguments of the approved call, so the
operator was asked again for every new download path. The scope is the smallest
honest class, and the hardline floor still runs before the grant.
"""

from __future__ import annotations

from loom.server.runner_service import _grant_scope


def test_a_download_grant_covers_every_file_from_the_same_database() -> None:
    first = _grant_scope("download", {"source": "ncbi", "url": "https://a/1"})
    second = _grant_scope("download", {"source": "ncbi", "url": "https://a/2"})

    assert first == second == "download:source:ncbi"


def test_a_download_grant_does_not_cover_another_database() -> None:
    assert _grant_scope("download", {"source": "ncbi"}) != _grant_scope(
        "download", {"source": "uniprot"}
    )


def test_a_bash_grant_covers_the_workspace_not_one_command() -> None:
    assert _grant_scope("bash", {"command": "ls"}) == _grant_scope(
        "bash", {"command": "samtools stats x.bam"}
    )


def test_a_write_grant_is_scoped_to_the_workspace() -> None:
    assert _grant_scope("write_file", {"path": "a.txt"}) == _grant_scope(
        "edit_file", {"path": "b.txt"}
    )


def test_an_unknown_tool_falls_back_to_its_own_scope() -> None:
    assert _grant_scope("mystery", {}) == "mystery:call"
    assert _grant_scope("mystery", {"x": 1}) == _grant_scope("mystery", {"x": 2})
