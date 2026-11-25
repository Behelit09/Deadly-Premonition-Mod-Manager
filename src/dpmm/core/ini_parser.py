"""Comment- and format-preserving INI parser, atomic writer, and ZachFix schema loader."""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SECTION_RE = re.compile(r"^(\s*)\[([^\[\]]+)\](.*)$")
_KV_RE = re.compile(r"^(\s*)([^=]+?)(\s*=\s*)(.*)$")
_INLINE_COMMENT_RE = re.compile(r"(\s+[;#].*)$")


@dataclass
class _BlankOrCommentLine:
    raw: str
    eol: str


@dataclass
class _SectionLine:
    indent: str
    name: str
    suffix: str
    eol: str

    @property
    def raw(self) -> str:
        return f"{self.indent}[{self.name}]{self.suffix}"


@dataclass
class _KeyValueLine:
    section: str
    indent: str
    key: str
    eq_sep: str
    value: str
    inline_suffix: str
    eol: str

    @property
    def raw(self) -> str:
        return f"{self.indent}{self.key}{self.eq_sep}{self.value}{self.inline_suffix}"


_IniLine = _BlankOrCommentLine | _SectionLine | _KeyValueLine


def _split_line_eol(line_with_eol: str) -> tuple[str, str]:
    if line_with_eol.endswith("\r\n"):
        return line_with_eol[:-2], "\r\n"
    if line_with_eol.endswith("\n"):
        return line_with_eol[:-1], "\n"
    if line_with_eol.endswith("\r"):
        return line_with_eol[:-1], "\r"
    return line_with_eol, ""


def _strip_comment_marker(text: str) -> str:
    cleaned = text.strip()
    while cleaned.startswith((";", "#")):
        cleaned = cleaned[1:].lstrip()
    return cleaned


class IniDocument:
    """In-memory INI document preserving comments, blank lines, spacing, and EOL style."""

    def __init__(self, lines: list[_IniLine] | None = None, default_eol: str = "\n") -> None:
        self._lines: list[_IniLine] = lines if lines is not None else []
        self._default_eol: str = default_eol

    @classmethod
    def parse(cls, text: str) -> IniDocument:
        if text.startswith("\ufeff"):
            text = text[1:]

        default_eol = "\r\n" if "\r\n" in text else "\n"
        parsed: list[_IniLine] = []
        current_section = ""

        for raw_with_eol in text.splitlines(keepends=True):
            line, eol = _split_line_eol(raw_with_eol)
            stripped = line.strip()

            if not stripped or stripped.startswith((";", "#")):
                parsed.append(_BlankOrCommentLine(raw=line, eol=eol))
                continue

            sec_match = _SECTION_RE.match(line)
            if sec_match:
                indent, sec_name, suffix = sec_match.groups()
                sec_name_clean = sec_name.strip()
                current_section = sec_name_clean
                parsed.append(
                    _SectionLine(
                        indent=indent,
                        name=sec_name_clean,
                        suffix=suffix,
                        eol=eol,
                    )
                )
                continue

            kv_match = _KV_RE.match(line)
            if kv_match:
                indent, key_raw, eq_sep, rest = kv_match.groups()
                key_clean = key_raw.strip()
                if rest.lstrip().startswith(";"):
                    # Value is empty; rest is a ';' comment (preserve leading whitespace before ;)
                    val = ""
                    inline_suffix = rest
                else:
                    inline_match = _INLINE_COMMENT_RE.search(rest)
                    if inline_match:
                        val = rest[: inline_match.start()].rstrip()
                        inline_suffix = inline_match.group(1)
                    else:
                        trimmed = rest.rstrip()
                        inline_suffix = rest[len(trimmed) :]
                        val = trimmed
                parsed.append(
                    _KeyValueLine(
                        section=current_section,
                        indent=indent,
                        key=key_clean,
                        eq_sep=eq_sep,
                        value=val,
                        inline_suffix=inline_suffix,
                        eol=eol,
                    )
                )
                continue

            parsed.append(_BlankOrCommentLine(raw=line, eol=eol))

        return cls(lines=parsed, default_eol=default_eol)

    def sections(self) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for item in self._lines:
            if isinstance(item, _SectionLine):
                cf = item.name.casefold()
                if cf not in seen:
                    seen.add(cf)
                    result.append(item.name)
        return result

    def keys(self, section: str) -> list[str]:
        return [k for k, _ in self.items(section)]

    def items(self, section: str) -> list[tuple[str, str]]:
        sec_cf = section.casefold()
        ordered_keys: list[str] = []
        values_by_cf: dict[str, tuple[str, str]] = {}
        for item in self._lines:
            if isinstance(item, _KeyValueLine) and item.section.casefold() == sec_cf:
                k_cf = item.key.casefold()
                if k_cf not in values_by_cf:
                    ordered_keys.append(k_cf)
                values_by_cf[k_cf] = (item.key, item.value)
        return [values_by_cf[k_cf] for k_cf in ordered_keys]

    def get(self, section: str, key: str, default: str | None = None) -> str | None:
        sec_cf = section.casefold()
        key_cf = key.casefold()
        found: str | None = None
        matched = False
        for item in self._lines:
            if (
                isinstance(item, _KeyValueLine)
                and item.section.casefold() == sec_cf
                and item.key.casefold() == key_cf
            ):
                found = item.value
                matched = True
        return found if matched else default

    def get_comment(self, section: str, key: str) -> str | None:
        sec_cf = section.casefold()
        key_cf = key.casefold()
        target_idx: int | None = None
        for idx, item in enumerate(self._lines):
            if (
                isinstance(item, _KeyValueLine)
                and item.section.casefold() == sec_cf
                and item.key.casefold() == key_cf
            ):
                target_idx = idx
        if target_idx is None:
            return None

        preceding: list[str] = []
        pos = target_idx - 1
        while pos >= 0:
            prev = self._lines[pos]
            if isinstance(prev, _BlankOrCommentLine):
                stripped = prev.raw.strip()
                if not stripped:
                    break
                if stripped.startswith((";", "#")):
                    text = _strip_comment_marker(stripped)
                    if text:
                        preceding.append(text)
                    pos -= 1
                    continue
            break
        preceding.reverse()

        kv = self._lines[target_idx]
        assert isinstance(kv, _KeyValueLine)
        inline = _strip_comment_marker(kv.inline_suffix) if kv.inline_suffix.strip() else ""
        if inline:
            preceding.append(inline)

        if not preceding:
            return None
        return "\n".join(preceding)

    def set(self, section: str, key: str, value: str | int | float | bool) -> None:
        val_str = str(value)
        sec_cf = section.casefold()
        key_cf = key.casefold()

        matched_indices = [
            idx
            for idx, item in enumerate(self._lines)
            if isinstance(item, _KeyValueLine)
            and item.section.casefold() == sec_cf
            and item.key.casefold() == key_cf
        ]
        if matched_indices:
            for idx in matched_indices:
                kv = self._lines[idx]
                assert isinstance(kv, _KeyValueLine)
                if (
                    val_str
                    and kv.inline_suffix
                    and not kv.inline_suffix[0].isspace()
                    and kv.inline_suffix.lstrip().startswith((";", "#"))
                ):
                    kv.inline_suffix = f" {kv.inline_suffix}"
                kv.value = val_str
            return

        # Find section header and insertion point right after last key in that section
        sec_header_idx: int | None = None
        insert_idx: int | None = None
        in_target = False
        canonical_section_name = section

        for idx, item in enumerate(self._lines):
            if isinstance(item, _SectionLine):
                if in_target:
                    break
                if item.name.casefold() == sec_cf:
                    in_target = True
                    sec_header_idx = idx
                    insert_idx = idx + 1
                    canonical_section_name = item.name
            elif in_target and isinstance(item, _KeyValueLine):
                insert_idx = idx + 1

        if sec_header_idx is not None and insert_idx is not None:
            prev_line = self._lines[insert_idx - 1]
            if not prev_line.eol:
                prev_line.eol = self._default_eol
            new_kv = _KeyValueLine(
                section=canonical_section_name,
                indent="",
                key=key,
                eq_sep=" = ",
                value=val_str,
                inline_suffix="",
                eol=self._default_eol,
            )
            self._lines.insert(insert_idx, new_kv)
            return

        # Append brand new section at end
        if self._lines:
            last = self._lines[-1]
            if not last.eol:
                last.eol = self._default_eol
            if not (isinstance(last, _BlankOrCommentLine) and not last.raw.strip()):
                self._lines.append(_BlankOrCommentLine(raw="", eol=self._default_eol))

        self._lines.append(
            _SectionLine(indent="", name=section, suffix="", eol=self._default_eol)
        )
        self._lines.append(
            _KeyValueLine(
                section=section,
                indent="",
                key=key,
                eq_sep=" = ",
                value=val_str,
                inline_suffix="",
                eol=self._default_eol,
            )
        )

    def to_string(self) -> str:
        return "".join(f"{item.raw}{item.eol}" for item in self._lines)


def load_ini(path: Path) -> IniDocument:
    target = Path(path)
    raw = target.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    return IniDocument.parse(text)


def save_ini(path: Path, doc: IniDocument) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=target.parent,
            prefix=".tmp_ini_",
            suffix=".ini",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(doc.to_string())
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def load_zachfix_schema(path: Path) -> dict[str, Any]:
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"ZachFix schema file not found: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"ZachFix schema must be a JSON object: {target}")
    return data


def lookup_schema_field(
    schema: dict[str, Any],
    section: str,
    key: str,
) -> dict[str, Any] | None:
    sections_obj = schema.get("sections", schema)
    if not isinstance(sections_obj, dict):
        return None
    sec_cf = section.casefold()
    key_cf = key.casefold()
    for sec_name, sec_data in sections_obj.items():
        if str(sec_name).casefold() != sec_cf or not isinstance(sec_data, dict):
            continue
        keys_obj = sec_data.get("keys", sec_data)
        if not isinstance(keys_obj, dict):
            return None
        for k_name, k_meta in keys_obj.items():
            if str(k_name).casefold() == key_cf and isinstance(k_meta, dict):
                return k_meta
    return None
