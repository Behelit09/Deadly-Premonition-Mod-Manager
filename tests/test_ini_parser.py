"""Unit tests for comment-preserving INI parser/writer and ZachFix schema."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from dpmm.core.ini_parser import (
    IniDocument,
    load_ini,
    load_zachfix_schema,
    lookup_schema_field,
    save_ini,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_parse_preserves_comments_blank_lines_spacing_and_inline_comments() -> None:
    raw = (
        "; ZachFix config header\n"
        "\n"
        "[Display]\n"
        "; Render height in px\n"
        "Height=720\n"
        "Width = 1280 ; keep aspect\n"
        "\n"
        "[Framerate]\n"
        "VSync = 1 ; keep frame pacing smooth\n"
    )
    doc = IniDocument.parse(raw)
    assert doc.sections() == ["Display", "Framerate"]
    assert doc.get("display", "height") == "720"
    assert doc.get("Display", "Width") == "1280"
    assert doc.get_comment("Display", "Height") == "Render height in px"
    assert doc.get_comment("Framerate", "VSync") == "keep frame pacing smooth"

    doc.set("Display", "Height", "1080")
    doc.set("Framerate", "VSync", "0")
    out = doc.to_string()
    assert out == (
        "; ZachFix config header\n"
        "\n"
        "[Display]\n"
        "; Render height in px\n"
        "Height=1080\n"
        "Width = 1280 ; keep aspect\n"
        "\n"
        "[Framerate]\n"
        "VSync = 0 ; keep frame pacing smooth\n"
    )


def test_set_appends_new_key_and_new_section() -> None:
    raw = "[Existing]\nA = 1\n\n[Second]\nB = 2\n"
    doc = IniDocument.parse(raw)
    doc.set("Existing", "NewKey", "42")
    doc.set("BrandNew", "Flag", "true")

    out = doc.to_string()
    assert "[Existing]\nA = 1\nNewKey = 42\n\n[Second]\nB = 2\n" in out
    reparsed = IniDocument.parse(out)
    assert reparsed.get("Existing", "NewKey") == "42"
    assert reparsed.get("BrandNew", "Flag") == "true"


def test_bom_crlf_values_with_equals_and_semicolon() -> None:
    raw = "\ufeff[FirstSection]\r\n; Café resolution — résumé\r\nFormat = A=B=C\r\nList = A;B ; trailing\r\n"
    doc = IniDocument.parse(raw)
    assert doc.sections() == ["FirstSection"]
    assert doc.get("FirstSection", "Format") == "A=B=C"
    assert doc.get("FirstSection", "List") == "A;B"
    assert doc.get_comment("FirstSection", "List") == "trailing"

    doc.set("FirstSection", "Format", "X=Y")
    out = doc.to_string()
    assert "\r\n" in out
    assert "\n\n\n" not in out


def test_empty_and_comment_only_documents() -> None:
    empty = IniDocument.parse("")
    assert empty.sections() == []
    assert empty.to_string() == ""
    assert empty.get("Missing", "Key", "fallback") == "fallback"

    comments = "; line 1\n; line 2\n"
    cdoc = IniDocument.parse(comments)
    assert cdoc.sections() == []
    assert cdoc.to_string() == comments
    cdoc.set("Added", "Key", "Value")
    assert IniDocument.parse(cdoc.to_string()).get("Added", "Key") == "Value"


def test_duplicate_keys_deterministic_update() -> None:
    raw = "[DupSection]\nMode = first\nMode = second\n"
    doc = IniDocument.parse(raw)
    assert doc.get("DupSection", "Mode") == "second"
    doc.set("DupSection", "Mode", "third")
    reparsed = IniDocument.parse(doc.to_string())
    assert reparsed.get("DupSection", "Mode") == "third"


def test_save_ini_atomic_preserves_original_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ini_path = tmp_path / "ZachFix.ini"
    ini_path.write_text("[Display]\nWidth = 1280\n", encoding="utf-8")

    doc = load_ini(ini_path)
    doc.set("Display", "Width", "1920")

    def _fail_replace(src: str | Path, dst: str | Path) -> None:
        raise OSError("Simulated replace failure")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(OSError, match="Simulated"):
        save_ini(ini_path, doc)

    assert ini_path.read_text(encoding="utf-8") == "[Display]\nWidth = 1280\n"
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".tmp_ini_")]
    assert leftovers == []


def test_load_zachfix_schema_21_sections_and_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_zachfix_schema(tmp_path / "missing.json")

    schema = load_zachfix_schema(REPO_ROOT / "assets" / "zachfix_schema.json")
    expected_sections = {
        "Display",
        "Rendering",
        "Framerate",
        "Shadows",
        "Textures",
        "AntiAliasing",
        "AmbientOcclusion",
        "DepthOfField",
        "Reflections",
        "HUD",
        "Audio",
        "Input",
        "Controller",
        "Camera",
        "Lighting",
        "Rain",
        "Driving",
        "CrashFixes",
        "Window",
        "Logging",
        "Misc",
    }
    assert set(schema["sections"].keys()) == expected_sections

    for sec_name, sec_body in schema["sections"].items():
        keys = sec_body["keys"]
        assert keys, f"Section {sec_name} has no keys"
        for key_name, meta in keys.items():
            assert meta.get("tooltip"), f"{sec_name}.{key_name} missing tooltip"
            if meta.get("type") in ("enum", "bool"):
                assert len(meta.get("choices", [])) >= 2

    field = lookup_schema_field(schema, "display", "displaymode")
    assert field is not None
    assert "Borderless" in field["choices"]


def test_hash_prefixed_value_preserved_on_roundtrip() -> None:
    raw = "[Colors]\nTint = #FF0000\nAccent = #00FF88 ; neon green\n"
    doc = IniDocument.parse(raw)
    assert doc.get("Colors", "Tint") == "#FF0000"
    assert doc.get("Colors", "Accent") == "#00FF88"
    assert doc.get_comment("Colors", "Accent") == "neon green"
    assert doc.to_string() == raw
    reparsed = IniDocument.parse(doc.to_string())
    assert reparsed.get("Colors", "Tint") == "#FF0000"


def test_set_empty_value_with_inline_comment_preserves_space_and_roundtrips() -> None:
    raw = "[Sec]\nKey = ; note\nKeepEmpty = ; stay empty\n"
    doc = IniDocument.parse(raw)
    assert doc.get("Sec", "Key") == ""
    assert doc.get_comment("Sec", "Key") == "note"

    doc.set("Sec", "Key", "123")
    doc.set("Sec", "KeepEmpty", "")
    assert doc.to_string() == "[Sec]\nKey = 123 ; note\nKeepEmpty = ; stay empty\n"

    reparsed = IniDocument.parse(doc.to_string())
    assert reparsed.get("Sec", "Key") == "123"
    assert reparsed.get_comment("Sec", "Key") == "note"

    reparsed.set("Sec", "Key", "456")
    assert reparsed.to_string() == "[Sec]\nKey = 456 ; note\nKeepEmpty = ; stay empty\n"
