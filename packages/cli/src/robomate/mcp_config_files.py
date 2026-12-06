"""Read and patch MCP settings without reserializing unrelated configuration."""

from __future__ import annotations

import codecs
import json
import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit.exceptions import TOMLKitError

type Settings = dict[str, Any]

_JSON_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/')
_TRAILING_COMMA = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])')
_WHITESPACE = re.compile(r"[ \t\r\n]*")
_DECODER = json.JSONDecoder()


def _blank_comments(text: str) -> str:
    return _JSON_TOKEN.sub(
        lambda token: re.sub(r"[^\r\n]", " ", token[0]) if token[0].startswith("/") else token[0],
        text,
    )


def _blank_trailing_commas(text: str) -> str:
    return _TRAILING_COMMA.sub(lambda token: " " if token[0] == "," else token[0], text)


def _unique_object(pairs: list[tuple[str, Any]]) -> Settings:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON object key")
    return obj


def jsonc_object(text: str) -> Settings:
    value = json.loads(
        _blank_trailing_commas(_blank_comments(text)), object_pairs_hook=_unique_object
    )
    if not isinstance(value, dict):
        raise ValueError("configuration must be an object")
    return value


@dataclass(frozen=True)
class _Member:
    key_start: int
    value_start: int
    end: int
    comma: int | None


def _members(no_comments: str, clean: str, start: int) -> dict[str, _Member]:
    """Find the immediate members of an already validated JSON object."""
    fields = {}
    pos = _WHITESPACE.match(clean, start + 1)
    assert pos is not None
    offset = pos.end()
    while clean[offset] != "}":
        key, key_end = _DECODER.raw_decode(clean, offset)
        colon = clean.index(":", key_end)
        pos = _WHITESPACE.match(clean, colon + 1)
        assert pos is not None
        value_start = pos.end()
        _, value_end = _DECODER.raw_decode(clean, value_start)
        pos = _WHITESPACE.match(clean, value_end)
        assert pos is not None
        end = pos.end()
        comma = no_comments.find(",", value_end, end + 1)
        fields[key] = _Member(offset, value_start, value_end, comma if comma != -1 else None)
        pos = _WHITESPACE.match(clean, end + 1 if clean[end] == "," else end)
        assert pos is not None
        offset = pos.end()
    return fields


def newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _indent(text: str, offset: int) -> str:
    prefix = text[text.rfind("\n", 0, offset) + 1 : offset]
    return prefix if not prefix.strip() else ""


def _edit_json(text: str, keys: tuple[str, ...], value: Any, *, remove: bool) -> str:
    no_comments = _blank_comments(text)
    clean = _blank_trailing_commas(no_comments)
    start = clean.index("{")
    for part in keys[:-1]:
        start = _members(no_comments, clean, start)[part].value_start
    fields = _members(no_comments, clean, start)
    key = keys[-1]
    member = fields.get(key)

    if remove:
        assert member is not None
        comma = member.comma
        if comma is not None:
            return text[: member.key_start] + text[member.end : comma] + text[comma + 1 :]
        previous = list(fields).index(key) - 1
        if previous >= 0:
            comma = list(fields.values())[previous].comma
            assert comma is not None
            return text[:comma] + text[comma + 1 : member.key_start] + text[member.end :]
        return text[: member.key_start] + text[member.end :]

    linebreak = newline(text)
    members = list(fields.values())
    indent = _indent(text, members[0].key_start) if members else _indent(text, start) + "  "
    indent = indent or "  "
    if member is not None:
        serialized = json.dumps(value, ensure_ascii=True, indent=2)
        serialized = serialized.replace("\n", linebreak + _indent(text, member.key_start))
        return text[: member.value_start] + serialized + text[member.end :]
    serialized = json.dumps(value, ensure_ascii=True, indent=2).replace("\n", linebreak + indent)
    addition = linebreak + indent + json.dumps(key) + ": " + serialized
    # Insert before existing trivia so comments still describe their original keys.
    remaining = text[start + 1 :]
    separator = "," if members else ""
    if not remaining.startswith(("\n", "\r\n")):
        separator += linebreak + _indent(text, start)
    return text[: start + 1] + addition + separator + remaining


def _changes(
    old: Settings, new: Settings, keys: tuple[str, ...] = ()
) -> list[tuple[tuple[str, ...], Any, bool]]:
    edits = [(keys + (key,), None, True) for key in old if key not in new]
    for key, value in new.items():
        path = keys + (key,)
        if isinstance(old.get(key), dict) and isinstance(value, dict):
            edits.extend(_changes(old[key], value, path))
        elif key not in old or type(old[key]) is not type(value) or old[key] != value:
            edits.append((path, value, False))
    return edits


def _toml_edit(text: str, edits: list[tuple[tuple[str, ...], Any, bool]]) -> str:
    try:
        doc = tomlkit.parse(text)
        for keys, value, remove in edits:
            target: Any = doc
            for key in keys[:-1]:
                target = target[key]
            if remove:
                del target[keys[-1]]
            else:
                target[keys[-1]] = value
    except (TOMLKitError, TypeError) as exc:
        raise ValueError(f"cannot safely update TOML: {exc}") from exc
    rendered = doc.as_string()
    # TOML Kit keeps the original line endings and uses LF for new lines.
    # Match a uniform CRLF file, but leave mixed endings where they were.
    if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
        return rendered.replace("\r\n", "\n").replace("\n", "\r\n")
    return rendered


@dataclass(frozen=True)
class Snapshot:
    path: Path
    original: bytes | None

    @classmethod
    def read(cls, path: Path) -> Snapshot:
        try:
            return cls(path, path.read_bytes())
        except FileNotFoundError:
            return cls(path, None)

    def text(self, fallback: str = "") -> str:
        return fallback if self.original is None else self.original.decode("utf-8-sig")

    def encode(self, text: str) -> bytes:
        bom = codecs.BOM_UTF8 if (self.original or b"").startswith(codecs.BOM_UTF8) else b""
        return bom + text.encode("utf-8")

    def config(self) -> Settings:
        if self.path.suffix == ".toml":
            return tomllib.loads(self.text())
        return jsonc_object(self.text("{}"))

    def update(self, desired: Settings) -> bytes:
        old = self.config()
        edits = _changes(old, desired)
        if not edits and self.original is not None:
            return self.original
        if self.path.suffix == ".toml":
            text = _toml_edit(self.text(), edits)
            actual = tomllib.loads(text)
        else:
            text = self.text("{}\n")
            for keys, value, remove in edits:
                text = _edit_json(text, keys, value, remove=remove)
            actual = jsonc_object(text)
        # A preservation bug must leave the original file alone.
        if actual != desired:
            raise ValueError(f"could not validate the proposed update to {self.path}")
        return self.encode(text)


def _atomic_write(path: Path, content: bytes, mode: int | None, *, shareable: bool = False) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".mcp-stage-") as directory:
        staged = Path(directory) / path.name
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        fd = os.open(staged, flags, 0o666 if shareable else 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        if mode is not None:
            staged.chmod(mode)
        os.replace(staged, path)


def apply_updates(
    updates: Sequence[tuple[Snapshot, bytes | None]],
    backup_root: Path,
    *,
    shareable: set[Path],
    backup_prefix: str = "install-",
) -> list[Path]:
    """Back up changed originals once, then replace or remove files and roll back on failure."""
    changed = [(snapshot, content) for snapshot, content in updates if snapshot.original != content]
    backups: list[Path] = []
    written: list[tuple[Snapshot, bytes | None, int | None]] = []
    try:
        for snapshot, content in changed:
            path = snapshot.path
            if Snapshot.read(path).original != snapshot.original:
                raise ValueError(
                    f"{path} changed during update; retry with the current configuration"
                )
            mode = None
            if snapshot.original is not None:
                mode = stat.S_IMODE(path.stat().st_mode)
                backup_root.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    dir=backup_root, prefix=backup_prefix, suffix=f"-{path.name}", delete=False
                ) as stream:
                    stream.write(snapshot.original)
                    backups.append(Path(stream.name))
            if content is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write(path, content, mode, shareable=path in shareable and mode is None)
            written.append((snapshot, content, mode))
    except (OSError, ValueError) as exc:
        failures = []
        for snapshot, content, mode in reversed(written):
            path = snapshot.path
            try:
                if Snapshot.read(path).original != content:
                    raise ValueError(f"{path} changed again")
                if snapshot.original is None:
                    path.unlink()
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    _atomic_write(path, snapshot.original, mode)
            except (OSError, ValueError) as rollback_error:
                failures.append(str(rollback_error))
        if failures:
            locations = ", ".join(map(str, backups))
            raise ValueError(
                f"{exc}; rollback incomplete ({'; '.join(failures)}); backups: {locations}"
            ) from exc
        raise
    return backups
