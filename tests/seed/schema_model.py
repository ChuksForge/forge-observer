"""
Builds a column model of the database from data/seed/*.sql (CREATE TABLE plus later ALTER TABLE changes), so seed
scripts can be checked against the real schema without a running Postgres.
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass

SEED_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "data", "seed")
_CONSTRAINT_STARTS = ("primary", "unique", "constraint", "foreign", "check", "exclude", "like")


@dataclass
class Column:
    name: str
    type: str
    not_null: bool
    has_default: bool

    @property
    def required(self) -> bool:
        """An INSERT must supply this column."""
        return self.not_null and not self.has_default


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _split_top_level(body: str) -> list[str]:
    parts, depth, cur = [], 0, []
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def _column(defn: str) -> Column | None:
    m = re.match(r'"?([A-Za-z_][\w]*)"?\s+(.+)$', defn, re.S)
    if not m or m.group(1).lower() in _CONSTRAINT_STARTS:
        return None
    name, rest = m.group(1), " ".join(m.group(2).split())
    up = rest.upper()
    type_ = re.split(r"\s+(NOT NULL|NULL|DEFAULT|PRIMARY|REFERENCES|UNIQUE|CHECK|GENERATED)\b", rest, flags=re.I)[0]
    pk = "PRIMARY KEY" in up
    return Column(name, type_.strip(), "NOT NULL" in up or pk, "DEFAULT" in up or "GENERATED" in up or "SERIAL" in up)


def load_schema(seed_dir: str = SEED_DIR) -> dict[str, dict[str, Column]]:
    tables: dict[str, dict[str, Column]] = {}
    files = sorted(glob.glob(os.path.join(seed_dir, "*.sql")),
                   key=lambda p: (0 if os.path.basename(p).startswith("schema") else 1, os.path.basename(p)))
    sql = _strip_comments("\n".join(open(f, encoding="utf-8").read() for f in files))

    for m in re.finditer(r"CREATE TABLE(?: IF NOT EXISTS)?\s+(\w+)\s*\((.*?)\n\)\s*;", sql, re.S | re.I):
        cols = {}
        for part in _split_top_level(m.group(2)):
            c = _column(part)
            if c:
                cols[c.name] = c
        tables.setdefault(m.group(1), {}).update(cols)

    for m in re.finditer(r"ALTER TABLE\s+(\w+)\s+ADD COLUMN(?: IF NOT EXISTS)?\s+(.*?);", sql, re.S | re.I):
        c = _column(m.group(2))
        if c and m.group(1) in tables:
            tables[m.group(1)][c.name] = c
    for m in re.finditer(r"ALTER TABLE\s+(\w+)\s+ALTER COLUMN\s+(\w+)\s+SET NOT NULL", sql, re.I):
        col = tables.get(m.group(1), {}).get(m.group(2))
        if col:
            col.not_null = True
    for m in re.finditer(r"ALTER TABLE\s+(\w+)\s+ALTER COLUMN\s+(\w+)\s+SET DEFAULT", sql, re.I):
        col = tables.get(m.group(1), {}).get(m.group(2))
        if col:
            col.has_default = True
    return tables


def check_inserts(source: str, schema: dict[str, dict[str, Column]]) -> list[str]:
    """Problems found in `INSERT INTO t (cols) ...` statements inside a Python source file."""
    problems = []
    for m in re.finditer(r"INSERT INTO\s+(\w+)\s*\(([^)]*)\)", source):
        table, cols = m.group(1), [c.strip() for c in m.group(2).split(",") if c.strip()]
        model = schema.get(table)
        if model is None:
            problems.append(f"{table}: table not found in the migrations")
            continue
        for c in cols:
            if c not in model:
                problems.append(f"{table}.{c}: column does not exist")
        for c in model.values():
            if c.required and c.name not in cols:
                problems.append(f"{table}.{c.name}: NOT NULL with no default, but the INSERT does not set it")
    return problems


def load_unique_keys(seed_dir: str = SEED_DIR) -> dict[str, list[frozenset[str]]]:
    """Primary keys, UNIQUE constraints and full (non-partial) unique indexes per table, as sets of column names."""
    files = sorted(glob.glob(os.path.join(seed_dir, "*.sql")))
    sql = _strip_comments("\n".join(open(f, encoding="utf-8").read() for f in files))
    keys: dict[str, list[frozenset[str]]] = {}

    def add(table: str, cols: list[str]) -> None:
        keys.setdefault(table, []).append(frozenset(c.strip().strip('"') for c in cols))

    for m in re.finditer(r"CREATE TABLE(?: IF NOT EXISTS)?\s+(\w+)\s*\((.*?)\n\)\s*;", sql, re.S | re.I):
        table = m.group(1)
        for part in _split_top_level(m.group(2)):
            flat = " ".join(part.split())
            tbl = re.search(r"(?:CONSTRAINT\s+\w+\s+)?(?:PRIMARY KEY|UNIQUE)\s*\(([^)]*)\)", flat, re.I)
            if tbl and re.match(r"(CONSTRAINT|PRIMARY|UNIQUE)", flat, re.I):
                add(table, tbl.group(1).split(","))
                continue
            col = re.match(r'"?(\w+)"?\s', flat)
            if col and re.search(r"\b(PRIMARY KEY|UNIQUE)\b", flat, re.I) and col.group(1).lower() not in _CONSTRAINT_STARTS:
                add(table, [col.group(1)])
    for m in re.finditer(r"ALTER TABLE\s+(\w+)\s+ADD CONSTRAINT\s+\w+\s+(?:PRIMARY KEY|UNIQUE)\s*\(([^)]*)\)", sql, re.I):
        add(m.group(1), m.group(2).split(","))
    for m in re.finditer(r"CREATE UNIQUE INDEX(?: IF NOT EXISTS)?\s+\w+\s+ON\s+(\w+)\s*(?:USING \w+\s*)?\(([^)]*)\)([^;]*);", sql, re.I):
        if "WHERE" not in m.group(3).upper() and re.fullmatch(r"[\w\s,\"]+", m.group(2)):
            add(m.group(1), m.group(2).split(","))
    return keys


def check_conflict_targets(source: str, keys: dict[str, list[frozenset[str]]]) -> list[str]:
    """Every `ON CONFLICT (cols)` must name a primary key or unique key of its table, or Postgres rejects the statement."""
    problems = []
    inserts = list(re.finditer(r"INSERT INTO\s+(\w+)\s*\(", source))
    for n, m in enumerate(inserts):
        block = source[m.start(): inserts[n + 1].start() if n + 1 < len(inserts) else len(source)]
        c = re.search(r"ON CONFLICT\s*\(([^)]*)\)", block)
        if not c:
            continue
        cols = frozenset(x.strip() for x in c.group(1).split(","))
        if cols not in keys.get(m.group(1), []):
            problems.append(f"{m.group(1)}: ON CONFLICT ({', '.join(sorted(cols))}) matches no primary key or unique key")
    return problems
