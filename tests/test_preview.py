"""File previews for the viewers: table, VCF, FASTA, structure, text (spec §B)."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

import loom.server.preview as preview_module
from loom.core.config import LoomConfig
from loom.server.preview import preview_file
from loom.server.uploads import UploadError, upload_dir


@pytest.fixture()
def config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> LoomConfig:
    monkeypatch.delenv("LOOM_UPLOAD_ROOT", raising=False)
    monkeypatch.delenv("LOOM_UPLOAD_MAX_MB", raising=False)
    return LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        upload_root=str(tmp_path / "uploads"),
        upload_max_mb=1,
    )


def _write(config: LoomConfig, name: str, payload: bytes | str) -> Path:
    path = upload_dir(config, "s1") / name
    path.write_bytes(payload.encode() if isinstance(payload, str) else payload)
    return path


def test_table_parses_quoted_cells(config: LoomConfig) -> None:
    _write(config, "people.csv", 'name,note\n"Smith, J.","he said ""hi"""\nplain,ok\n')

    payload = preview_file(config, session_id="s1", name="people.csv")

    assert payload["kind"] == "table"
    assert payload["name"] == "people.csv"
    assert payload["truncated"] is False
    assert payload["table"]["columns"] == ["name", "note"]
    assert payload["table"]["rows"] == [["Smith, J.", 'he said "hi"'], ["plain", "ok"]]


def test_table_caps_rows_cells_and_columns(config: LoomConfig) -> None:
    header = ",".join(f"c{index}" for index in range(60))
    rows = "".join(f"{index},{'x' * 250}\n" for index in range(250))
    _write(config, "big.csv", header + "\n" + rows)

    payload = preview_file(config, session_id="s1", name="big.csv")

    assert len(payload["table"]["columns"]) == preview_module.TABLE_COLUMNS
    assert len(payload["table"]["rows"]) == preview_module.TABLE_ROWS
    assert len(payload["table"]["rows"][0][1]) == preview_module.CELL_CHARS
    assert payload["truncated"] is True


def test_table_limit_caps_rows(config: LoomConfig) -> None:
    _write(config, "small.csv", "id\n" + "".join(f"{index}\n" for index in range(10)))

    payload = preview_file(config, session_id="s1", name="small.csv", limit=3)

    assert len(payload["table"]["rows"]) == 3
    assert payload["truncated"] is True


def test_vcf_meta_columns_and_rows(config: LoomConfig) -> None:
    _write(
        config,
        "calls.vcf",
        "##fileformat=VCFv4.2\n"
        '##INFO=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tT\t50\tPASS\tDP=10\n"
        "chr1\t20\t.\tC\tG\t60\tPASS\tDP=20\n",
    )

    payload = preview_file(config, session_id="s1", name="calls.vcf")

    assert payload["kind"] == "vcf"
    assert payload["vcf"]["meta"] == [
        "##fileformat=VCFv4.2",
        '##INFO=<ID=DP,Number=1,Type=Integer,Description="Depth">',
    ]
    assert payload["vcf"]["columns"] == [
        "CHROM",
        "POS",
        "ID",
        "REF",
        "ALT",
        "QUAL",
        "FILTER",
        "INFO",
    ]
    assert payload["vcf"]["rows"] == [
        ["chr1", "10", ".", "A", "T", "50", "PASS", "DP=10"],
        ["chr1", "20", ".", "C", "G", "60", "PASS", "DP=20"],
    ]
    assert payload["truncated"] is False


def test_fasta_records_and_caps(config: LoomConfig) -> None:
    _write(config, "genome.fasta", ">seq1 first record\nACGT\nACGT\n>seq2 second\nTTTT\n")

    payload = preview_file(config, session_id="s1", name="genome.fasta")

    assert payload["kind"] == "fasta"
    assert payload["fasta"]["records"] == [
        {"id": "seq1", "description": "first record", "length": 8, "sequence_head": "ACGTACGT"},
        {"id": "seq2", "description": "second", "length": 4, "sequence_head": "TTTT"},
    ]
    assert payload["truncated"] is False

    many = "".join(f">seq{index}\nACGT\n" for index in range(25))
    _write(config, "many.fasta", many)
    capped = preview_file(config, session_id="s1", name="many.fasta")
    assert len(capped["fasta"]["records"]) == preview_module.FASTA_RECORDS
    assert capped["truncated"] is True


def _atom(
    serial: int,
    atom: str,
    resname: str,
    chain: str,
    resseq: int,
    x: float,
    y: float,
    z: float,
    record: str = "ATOM",
) -> str:
    return (
        f"{record:<6}{serial:>5} {atom:>4} {resname:>3} {chain}{resseq:>4}    "
        f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00"
    )


def test_pdb_structure_projection(config: LoomConfig) -> None:
    pdb = (
        "\n".join(
            [
                "HEADER    TEST PROTEIN",
                _atom(1, "N", "ALA", "A", 1, 11.104, 6.134, -6.504),
                _atom(2, "CA", "ALA", "A", 1, 12.560, 5.867, -5.250),
                _atom(3, "N", "GLY", "B", 1, 20.000, 1.000, 2.000),
                "END",
            ]
        )
        + "\n"
    )
    _write(config, "model.pdb", pdb)

    payload = preview_file(config, session_id="s1", name="model.pdb")

    structure = payload["structure"]
    assert payload["kind"] == "structure"
    assert structure["format"] == "pdb"
    assert structure["atoms"] == 3
    assert structure["residues"] == 2
    assert structure["chains"] == ["A", "B"]
    assert structure["sequence"] == "AG"
    assert len(structure["points"]) == 3
    for point in structure["points"]:
        assert len(point) == 3
        assert all(-1.0 <= value <= 1.0 for value in point)
    assert payload["truncated"] is False


def test_mmcif_structure(config: LoomConfig) -> None:
    mmcif = (
        "data_test\n"
        "loop_\n"
        "_atom_site.group_PDB\n"
        "_atom_site.id\n"
        "_atom_site.type_symbol\n"
        "_atom_site.label_atom_id\n"
        "_atom_site.label_comp_id\n"
        "_atom_site.label_asym_id\n"
        "_atom_site.label_seq_id\n"
        "_atom_site.Cartn_x\n"
        "_atom_site.Cartn_y\n"
        "_atom_site.Cartn_z\n"
        "ATOM 1 N N ALA A 1 11.104 6.134 -6.504\n"
        "ATOM 2 C CA ALA A 1 12.560 5.867 -5.250\n"
        "ATOM 3 N N GLY B 1 20.000 1.000 2.000\n"
        "#\n"
    )
    _write(config, "model.cif", mmcif)

    payload = preview_file(config, session_id="s1", name="model.cif")

    structure = payload["structure"]
    assert structure["format"] == "mmcif"
    assert structure["atoms"] == 3
    assert structure["residues"] == 2
    assert structure["chains"] == ["A", "B"]
    assert structure["sequence"] == "AG"
    assert len(structure["points"]) == 3


def test_structure_points_are_capped(config: LoomConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preview_module, "STRUCTURE_POINTS", 2)
    pdb = (
        "\n".join(
            [
                _atom(1, "N", "ALA", "A", 1, 1.0, 2.0, 3.0),
                _atom(2, "CA", "ALA", "A", 1, 4.0, 5.0, 6.0),
                _atom(3, "N", "GLY", "B", 1, 7.0, 8.0, 9.0),
            ]
        )
        + "\n"
    )
    _write(config, "many.pdb", pdb)

    payload = preview_file(config, session_id="s1", name="many.pdb")

    assert payload["structure"]["atoms"] == 3
    assert len(payload["structure"]["points"]) == 2
    assert payload["truncated"] is True


def test_gzip_and_zip_are_binary(config: LoomConfig) -> None:
    _write(config, "table.csv.gz", gzip.compress(b"a,b\n1,2\n"))
    payload = preview_file(config, session_id="s1", name="table.csv.gz")
    assert payload["kind"] == "binary"
    assert "gzip" in payload["note"]
    assert payload["truncated"] is False

    _write(config, "bundle.zip", b"PK\x03\x04" + b"\x00" * 16)
    zipped = preview_file(config, session_id="s1", name="bundle.zip")
    assert zipped["kind"] == "binary"
    assert "zip" in zipped["note"]


def test_binary_file_note(config: LoomConfig) -> None:
    _write(config, "blob.bin", b"\x00\x01\x02\x03")

    payload = preview_file(config, session_id="s1", name="blob.bin")

    assert payload["kind"] == "binary"
    assert payload["note"] == "binary file; no text preview"


def test_binary_magic_wins_over_extension(config: LoomConfig) -> None:
    _write(config, "fake.csv", b"\x00\x01\x02\x03")

    payload = preview_file(config, session_id="s1", name="fake.csv")

    assert payload["kind"] == "binary"


def test_text_is_capped(config: LoomConfig) -> None:
    _write(config, "notes.txt", b"line\n" * 10000)

    payload = preview_file(config, session_id="s1", name="notes.txt")

    assert payload["kind"] == "text"
    assert len(payload["text"]["content"]) == preview_module.TEXT_BYTES
    assert payload["truncated"] is True

    _write(config, "short.txt", "hello\n")
    short = preview_file(config, session_id="s1", name="short.txt")
    assert short["text"]["content"] == "hello\n"
    assert short["truncated"] is False


def test_empty_file_is_empty_text(config: LoomConfig) -> None:
    _write(config, "empty.txt", b"")

    payload = preview_file(config, session_id="s1", name="empty.txt")

    assert payload["kind"] == "text"
    assert payload["text"]["content"] == ""
    assert payload["truncated"] is False


def test_unknown_file_is_404(config: LoomConfig) -> None:
    with pytest.raises(UploadError) as excinfo:
        preview_file(config, session_id="s1", name="nope.csv")

    assert excinfo.value.status == 404


@pytest.mark.parametrize("name", ["../secret.csv", "/etc/passwd", "nested/file.csv", "..", ""])
def test_bad_names_are_422(config: LoomConfig, name: str) -> None:
    with pytest.raises(UploadError) as excinfo:
        preview_file(config, session_id="s1", name=name)

    assert excinfo.value.status == 422
