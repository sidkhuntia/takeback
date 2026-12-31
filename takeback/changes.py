"""Reads Postgres's own log of what was committed, as its `test_decoding` plugin writes it, into row changes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_TABLE = re.compile(
    r'table (?:"(?:[^"]|"")+"|\w+)\.(?P<table>"(?:[^"]|"")+"|\w+): (?P<op>INSERT|UPDATE|DELETE|TRUNCATE): '
)
_NAME = re.compile(r'\s*(?P<name>"(?:[^"]|"")+"|\w+)\[(?P<type>(?:[^\[\]]|\[\])+)\]:')
_BARE = re.compile(r"\S+")
_UNCHANGED = "unchanged-toast-datum"


@dataclass
class Change:
    """One row, before and after. `old` is empty for a new row, and `new` for a deleted one."""

    table: str
    op: str  # INSERT, UPDATE, DELETE or TRUNCATE
    old: dict[str, str | None] = field(default_factory=dict)
    new: dict[str, str | None] = field(default_factory=dict)

    @property
    def id(self) -> str | None:
        return (self.new or self.old).get("id")

    @property
    def diff(self) -> dict[str, tuple[str | None, str | None]]:
        """The columns that differ, each with what it was and what it is."""
        if self.op != "UPDATE":
            return {}
        return {name: (self.old.get(name), value) for name, value in self.new.items() if self.old.get(name) != value}


def _unquoted(name: str) -> str:
    return name[1:-1].replace('""', '"') if name.startswith('"') else name


def _fields(text: str, at: int) -> tuple[dict[str, str | None], int]:
    """The `name[type]:value` columns from `at` on, up to something that is not one."""
    out: dict[str, str | None] = {}
    while found := _NAME.match(text, at):
        at = found.end()
        if text.startswith("'", at):
            end = at + 1
            while True:  # a quote inside a value is doubled
                end = text.index("'", end)
                if not text.startswith("''", end):
                    break
                end += 2
            value, at = text[at + 1 : end].replace("''", "'"), end + 1
        else:
            bare = _BARE.match(text, at)
            word = bare.group() if bare else ""
            at += len(word)
            if word == _UNCHANGED:
                continue
            value = None if word == "null" else word
        out[_unquoted(found["name"])] = value
    return out, at


def parse(line: str) -> Change | None:
    """One line of the log, or None for one that is not about a row."""
    head = _TABLE.match(line)
    if not head:
        return None
    change = Change(_unquoted(head["table"]), head["op"])
    rest, at = line, head.end()
    if change.op == "UPDATE" and rest.startswith("old-key:", at):
        change.old, at = _fields(rest, at + len("old-key:"))
        at = rest.index("new-tuple:", at) + len("new-tuple:")
    if change.op == "DELETE":
        change.old, _ = _fields(rest, at)
    else:
        change.new, _ = _fields(rest, at)
        for name, value in change.old.items():
            change.new.setdefault(name, value)  # a long value that did not change is left out of the log
    return change


def net(changes: list[Change]) -> list[Change]:
    """What is left of many changes: each row once, from what it was at first to what it is in the end."""
    rows: dict[tuple, Change] = {}
    for n, change in enumerate(changes):
        key = (change.table, change.id if change.id is not None else f"row {n}")
        before = rows.get(key)
        if before is None:
            rows[key] = Change(change.table, change.op, dict(change.old), dict(change.new))
        elif change.op == "DELETE":
            if before.op == "INSERT":
                del rows[key]
            else:
                rows[key] = Change(change.table, "DELETE", before.old, {})
        elif before.op == "DELETE":  # deleted and made again
            rows[key] = Change(change.table, "UPDATE", before.old, dict(change.new))
        else:
            before.new = dict(change.new)
    return [change for change in rows.values() if change.op != "UPDATE" or change.diff]
