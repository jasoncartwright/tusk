"""Reading SQL text the user typed: splitting, classifying, redacting.

This is a lexer, not a parser. It knows enough of PostgreSQL's lexical rules
(quotes, ``E''`` strings, dollar quoting, nested comments, ``BEGIN ATOMIC``
bodies) to split a script into statements the way ``psql`` does, and to tell
what kind of statement each one is from its leading keywords.

Nothing here is a security boundary. The editor sends each statement to the
server on its own with the extended query protocol, which refuses more than
one command per message, so a split in the wrong place produces an error,
never a hidden extra statement. Read-only profiles are enforced by Postgres
(see ``runner.py``). The classification only drives the confirmations the
editor asks for (production servers, DROP, DELETE without WHERE) and the way
results are fetched.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field

from psycopg import sql

# --- Tokens --------------------------------------------------------------------

WORD, QUOTED, STRING, DOLLAR, COMMENT, PARAM, NUMBER, PUNCT, OP, SPACE = (
    "word",
    "quoted",
    "string",
    "dollar",
    "comment",
    "param",
    "number",
    "punct",
    "op",
    "space",
)

_WORD_START = re.compile(r"[A-Za-z_\u0080-\U0010ffff]")
_WORD = re.compile(r"[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_$\u0080-\U0010ffff]*")
_DOLLAR_TAG = re.compile(r"\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_\u0080-\U0010ffff]*)?\$")
_PARAM = re.compile(r"\$[0-9]+")
_NUMBER = re.compile(r"(?:[0-9][0-9_]*(?:\.[0-9_]*)?|\.[0-9][0-9_]*)(?:[eE][+-]?[0-9]+)?")
_SPACE = re.compile(r"\s+")
_OP_CHARS = "+-*/<>=~!@#%^&|`?"
_PUNCT = "(),;[]:."


@dataclass(frozen=True)
class Token:
    kind: str
    text: str
    start: int

    @property
    def end(self) -> int:
        return self.start + len(self.text)

    @property
    def upper(self) -> str:
        return self.text.upper() if self.kind == WORD else ""


def _quoted_end(text: str, pos: int, quote: str, *, backslash: bool = False) -> int:
    """Index just past the closing quote of a literal opened at ``pos``."""
    i = pos + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if backslash and ch == "\\":
            i += 2
            continue
        if ch == quote:
            if i + 1 < n and text[i + 1] == quote:
                i += 2
                continue
            return i + 1
        i += 1
    return n  # unterminated: runs to the end, and Postgres will say so


def _block_comment_end(text: str, pos: int) -> int:
    depth = 0
    i = pos
    n = len(text)
    while i < n:
        if text.startswith("/*", i):
            depth += 1
            i += 2
        elif text.startswith("*/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    return n


def tokenize(text: str) -> list[Token]:
    """Every token in ``text``, whitespace included, in order."""
    tokens: list[Token] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            m = _SPACE.match(text, i)
            end = m.end()
            tokens.append(Token(SPACE, text[i:end], i))
            i = end
            continue
        if text.startswith("--", i):
            end = text.find("\n", i)
            end = n if end == -1 else end
            tokens.append(Token(COMMENT, text[i:end], i))
            i = end
            continue
        if text.startswith("/*", i):
            end = _block_comment_end(text, i)
            tokens.append(Token(COMMENT, text[i:end], i))
            i = end
            continue
        if ch == "'":
            end = _quoted_end(text, i, "'")
            tokens.append(Token(STRING, text[i:end], i))
            i = end
            continue
        if ch == '"':
            end = _quoted_end(text, i, '"')
            tokens.append(Token(QUOTED, text[i:end], i))
            i = end
            continue
        if ch == "$":
            m = _DOLLAR_TAG.match(text, i)
            if m:
                tag = m.group()
                close = text.find(tag, m.end())
                end = n if close == -1 else close + len(tag)
                tokens.append(Token(DOLLAR, text[i:end], i))
                i = end
                continue
            m = _PARAM.match(text, i)
            if m:
                tokens.append(Token(PARAM, m.group(), i))
                i = m.end()
                continue
            tokens.append(Token(OP, ch, i))
            i += 1
            continue
        if _WORD_START.match(ch):
            # String prefixes: E'..' (backslash escapes), B'..', X'..', N'..',
            # U&'..' and U&"..".
            lower = ch.lower()
            nxt = text[i + 1] if i + 1 < n else ""
            if lower in "ebxn" and nxt == "'":
                end = _quoted_end(text, i + 1, "'", backslash=lower == "e")
                tokens.append(Token(STRING, text[i:end], i))
                i = end
                continue
            if lower == "u" and nxt == "&" and i + 2 < n and text[i + 2] in "'\"":
                quote = text[i + 2]
                end = _quoted_end(text, i + 2, quote)
                tokens.append(Token(STRING if quote == "'" else QUOTED, text[i:end], i))
                i = end
                continue
            m = _WORD.match(text, i)
            tokens.append(Token(WORD, m.group(), i))
            i = m.end()
            continue
        if ch.isdigit() or (ch == "." and i + 1 < n and text[i + 1].isdigit()):
            m = _NUMBER.match(text, i)
            end = m.end()
            # 1e or 123abc: let the rest lex as a word, as Postgres does.
            tokens.append(Token(NUMBER, text[i:end], i))
            i = end
            continue
        if ch in _PUNCT:
            if ch == ":" and text.startswith("::", i):
                tokens.append(Token(PUNCT, "::", i))
                i += 2
                continue
            tokens.append(Token(PUNCT, ch, i))
            i += 1
            continue
        if ch in _OP_CHARS:
            j = i
            while j < n and text[j] in _OP_CHARS and not text.startswith(("--", "/*"), j):
                j += 1
            j = max(j, i + 1)
            tokens.append(Token(OP, text[i:j], i))
            i = j
            continue
        tokens.append(Token(OP, ch, i))
        i += 1
    return tokens


# --- Statements ------------------------------------------------------------------

READ_KEYWORDS = {"SELECT", "VALUES", "TABLE", "SHOW"}
# Statements that change no data and need no confirmation.
SESSION_KEYWORDS = {
    "SET",
    "RESET",
    "DISCARD",
    "LISTEN",
    "UNLISTEN",
    "NOTIFY",
    "FETCH",
    "MOVE",
    "CLOSE",
    "DEALLOCATE",
    "DECLARE",
    "SAVEPOINT",
    "RELEASE",
}
DML_KEYWORDS = {"INSERT", "UPDATE", "DELETE", "MERGE"}
ROW_KEYWORDS = {"SELECT", "VALUES", "TABLE"}


@dataclass(frozen=True)
class Statement:
    """One statement of a script, with what the editor needs to know."""

    text: str
    start: int  # offset of ``text`` in the script
    keyword: str = ""  # first keyword, upper case
    is_write: bool = True  # may change data or schema
    txn: str = ""  # "begin", "end" or "" (does it open or close a transaction?)
    cursorable: bool = False  # a plain query that can run through DECLARE CURSOR
    danger: str = ""  # why it needs a confirmation, or ""
    client_copy: bool = False  # COPY to or from the client (not supported)
    words: tuple[str, ...] = field(default=(), repr=False)

    @property
    def end(self) -> int:
        return self.start + len(self.text)

    @property
    def summary(self) -> str:
        """The first line, shortened, for headings and history."""
        line = next((ln.strip() for ln in self.text.splitlines() if ln.strip()), "")
        return line if len(line) <= 120 else line[:119] + "…"


@dataclass(frozen=True)
class _Sig:
    """A significant token (not space or comment) with its paren depth."""

    token: Token
    depth: int

    @property
    def upper(self) -> str:
        return self.token.upper


def _significant(tokens: list[Token]) -> list[_Sig]:
    sigs = []
    depth = 0
    for tok in tokens:
        if tok.kind in (SPACE, COMMENT):
            continue
        if tok.kind == PUNCT and tok.text in "([":
            sigs.append(_Sig(tok, depth))
            depth += 1
            continue
        if tok.kind == PUNCT and tok.text in ")]":
            depth = max(depth - 1, 0)
        sigs.append(_Sig(tok, depth))
    return sigs


def split(text: str) -> list[Statement]:
    """Split a script into statements, skipping empty ones.

    Semicolons end a statement only outside parentheses, and outside the
    ``BEGIN … END`` body of ``CREATE FUNCTION/PROCEDURE … BEGIN ATOMIC``
    (the same heuristic psql uses).
    """
    statements: list[Statement] = []
    current: list[Token] = []
    paren = 0
    begin_depth = 0
    leading: list[str] = []  # first words, for the CREATE FUNCTION check

    def flush():
        nonlocal current, paren, begin_depth, leading
        meaningful = [t for t in current if t.kind not in (SPACE, COMMENT)]
        if meaningful:
            first = next(t for t in current if t.kind != SPACE)
            last = meaningful[-1]
            statements.append(analyse(text[first.start : last.end], first.start))
        current, paren, begin_depth, leading = [], 0, 0, []

    for tok in tokenize(text):
        if tok.kind == PUNCT and tok.text == ";" and paren == 0 and begin_depth == 0:
            flush()
            continue
        current.append(tok)
        if tok.kind == PUNCT and tok.text in "([":
            paren += 1
        elif tok.kind == PUNCT and tok.text in ")]":
            paren = max(paren - 1, 0)
        elif tok.kind == WORD:
            word = tok.upper
            if len(leading) < 4:
                leading.append(word)
            if _is_routine(leading) and paren == 0:
                if word == "BEGIN" or (word == "CASE" and begin_depth >= 1):
                    begin_depth += 1
                elif word == "END" and begin_depth > 0:
                    begin_depth -= 1
    flush()
    return statements


def _is_routine(words: list[str]) -> bool:
    if len(words) >= 2 and words[0] == "CREATE" and words[1] in ("FUNCTION", "PROCEDURE"):
        return True
    return (
        len(words) >= 4
        and words[:3] == ["CREATE", "OR", "REPLACE"]
        and words[3] in ("FUNCTION", "PROCEDURE")
    )


def analyse(text: str, start: int = 0) -> Statement:
    """Classify a single statement."""
    sigs = _significant(tokenize(text))
    info = _classify(sigs)
    words = tuple(s.upper for s in sigs if s.token.kind == WORD)
    return Statement(text=text, start=start, words=words[:8], **info)


def _depth0_words(sigs: list[_Sig]) -> list[str]:
    return [s.upper for s in sigs if s.token.kind == WORD and s.depth == 0]


def _classify(sigs: list[_Sig]) -> dict:
    words = [s for s in sigs if s.token.kind == WORD]
    if not words or sigs[0].token.kind != WORD:
        # "(SELECT 1)" and the like: a query in parentheses.
        if sigs and sigs[0].token.kind == PUNCT and sigs[0].token.text == "(":
            return {"keyword": "SELECT", "is_write": False, "cursorable": True}
        return {"keyword": "", "is_write": True}
    keyword = words[0].upper
    second = words[1].upper if len(words) > 1 else ""
    top = _depth0_words(sigs)

    if keyword in ("BEGIN", "START"):
        return {"keyword": keyword, "is_write": False, "txn": "begin"}
    if keyword in ("COMMIT", "END", "ABORT"):
        if keyword == "COMMIT" and second == "PREPARED":
            return {"keyword": keyword, "is_write": True}
        return {"keyword": keyword, "is_write": False, "txn": "end"}
    if keyword == "ROLLBACK":
        if second == "TO":
            return {"keyword": keyword, "is_write": False}
        if second == "PREPARED":
            return {"keyword": keyword, "is_write": True}
        return {"keyword": keyword, "is_write": False, "txn": "end"}
    if keyword == "PREPARE" and second == "TRANSACTION":
        return {"keyword": keyword, "is_write": True, "txn": "end"}
    if keyword in SESSION_KEYWORDS or keyword == "PREPARE":
        return {"keyword": keyword, "is_write": False}

    if keyword == "EXPLAIN":
        inner, analyze = _explain_inner(sigs)
        if analyze and inner:
            info = _classify(inner)
            return {
                "keyword": keyword,
                "is_write": info["is_write"],
                "danger": info.get("danger", ""),
            }
        return {"keyword": keyword, "is_write": False}

    if keyword == "COPY":
        client = "STDIN" in top or "STDOUT" in top
        return {"keyword": keyword, "is_write": True, "client_copy": client}

    if keyword == "WITH":
        main = next((w for w in top if w in ROW_KEYWORDS | DML_KEYWORDS), "")
        modifies = main in DML_KEYWORDS or _has_modifying_cte(sigs)
        if not modifies:
            into = _select_into(sigs)
            return {"keyword": keyword, "is_write": into, "cursorable": not into}
        info = {"keyword": keyword, "is_write": True}
        if main in ("DELETE", "UPDATE"):
            info["danger"] = _missing_where(sigs, main)
        return info

    if keyword in READ_KEYWORDS:
        if keyword == "SHOW":
            return {"keyword": keyword, "is_write": False}
        into = keyword == "SELECT" and _select_into(sigs)
        return {"keyword": keyword, "is_write": into, "cursorable": not into}

    info = {"keyword": keyword, "is_write": True}
    if keyword == "DROP":
        info["danger"] = "drop"
    elif keyword == "TRUNCATE":
        info["danger"] = "truncate"
    elif keyword in ("DELETE", "UPDATE"):
        info["danger"] = _missing_where(sigs, keyword)
    elif keyword == "ALTER" and "DROP" in top and "COLUMN" in top:
        info["danger"] = "drop"
    return info


def _explain_inner(sigs: list[_Sig]) -> tuple[list[_Sig], bool]:
    """The statement EXPLAIN wraps, and whether ANALYZE would run it."""
    i = 1
    analyze = False
    if i < len(sigs) and sigs[i].token.kind == PUNCT and sigs[i].token.text == "(":
        j = i + 1
        while j < len(sigs) and not (sigs[j].depth == 0 and sigs[j].token.text == ")"):
            j += 1
        options = sigs[i + 1 : j]
        for k, s in enumerate(options):
            if s.upper in ("ANALYZE", "ANALYSE"):
                value = options[k + 1] if k + 1 < len(options) else None
                off = value is not None and value.token.text.upper() in ("FALSE", "OFF", "0")
                analyze = not off
        i = j + 1
    while i < len(sigs) and sigs[i].upper in ("ANALYZE", "ANALYSE", "VERBOSE"):
        if sigs[i].upper in ("ANALYZE", "ANALYSE"):
            analyze = True
        i += 1
    return sigs[i:], analyze


def _has_modifying_cte(sigs: list[_Sig]) -> bool:
    """A data-modifying CTE: ``name AS [NOT MATERIALIZED] (INSERT …``."""
    for prev, cur in itertools.pairwise(sigs):
        if cur.upper in DML_KEYWORDS and prev.token.kind == PUNCT and prev.token.text == "(":
            return True
    return False


def _select_into(sigs: list[_Sig]) -> bool:
    """``SELECT … INTO new_table`` creates a table."""
    return any(s.upper == "INTO" and s.depth == 0 for s in sigs)


def _missing_where(sigs: list[_Sig], verb: str) -> str:
    seen = False
    for s in sigs:
        if s.depth != 0 or s.token.kind != WORD:
            continue
        if not seen:
            seen = s.upper == verb
            continue
        if s.upper == "WHERE":
            return ""
    return "delete_all" if verb == "DELETE" else "update_all"


DANGER_LABELS = {
    "drop": "drops objects or columns",
    "truncate": "empties tables",
    "delete_all": "deletes every row (no WHERE clause)",
    "update_all": "updates every row (no WHERE clause)",
}


# --- Redaction -------------------------------------------------------------------

REDACTED = "'********'"


def redact(text: str) -> str:
    """Hide passwords before a script is kept in history.

    Any string literal straight after the word PASSWORD is replaced, which
    covers ``CREATE/ALTER ROLE … PASSWORD '…'`` (with or without ENCRYPTED)
    and ``OPTIONS (password '…')`` on servers and user mappings.
    """
    out = []
    pos = 0
    prev_word = ""
    for tok in tokenize(text):
        if tok.kind in (SPACE, COMMENT):
            continue
        if tok.kind in (STRING, DOLLAR) and prev_word == "PASSWORD":
            out.append(text[pos : tok.start])
            out.append(REDACTED)
            pos = tok.end
        prev_word = tok.upper
    out.append(text[pos:])
    return "".join(out)


def statement_at(text: str, offset: int) -> Statement | None:
    """The statement under the cursor at ``offset`` (or just before it)."""
    statements = split(text)
    best = None
    for stmt in statements:
        if stmt.start <= offset:
            best = stmt
        if stmt.start <= offset <= stmt.end:
            return stmt
    return best or (statements[0] if statements else None)


def select_all(schema: str, table: str, limit: int = 100) -> str:
    """Starter SQL for "Open in SQL editor": every column of one table.

    Only ever shown in the editor for the user to run; names are quoted with
    ``sql.Identifier``, so any name round-trips safely.
    """
    query = sql.SQL("SELECT *\nFROM {}\nLIMIT {};").format(
        sql.Identifier(schema, table), sql.Literal(int(limit))
    )
    return query.as_string(None)
