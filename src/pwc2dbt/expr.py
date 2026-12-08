"""PowerCenter expression language: tokenizer and parser to an AST (design §3).

SQL output comes later; this module only turns expression text into a tree.

Precedence follows Informatica's documented table, loosest last. Note that NOT
sits with the unary operators, so `NOT a = b` is `(NOT a) = b` in PowerCenter,
unlike SQL. The SQL emitter must parenthesise to keep that meaning.

    unary + - NOT
    * / %
    + -
    ||
    < <= > >=
    = <> != ^=
    AND
    OR
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# ---------------------------------------------------------------- errors


class Unsupported(Exception):
    """Something the translator does not handle (design §5)."""


class ParseError(Unsupported):
    """Expression text that doesn't parse."""

    def __init__(self, message: str, text: str, pos: int):
        self.text, self.pos = text, pos
        super().__init__(f"{message} at position {pos}: {_snippet(text, pos)}")


def _snippet(text: str, pos: int) -> str:
    flat = text.replace("\r", " ").replace("\n", " ")
    return f"{flat[max(0, pos - 20):pos]}>>>{flat[pos:pos + 20]}"


# ---------------------------------------------------------------- AST


class Node:
    pass


@dataclass(frozen=True)
class Literal(Node):
    kind: str  # "number" | "string" | "null" | "bool"
    value: str  # number text as written, string contents unescaped, "NULL", "TRUE"/"FALSE"


@dataclass(frozen=True)
class Ref(Node):
    name: str  # port / variable name, as written


@dataclass(frozen=True)
class Param(Node):
    name: str  # mapping parameter or variable, including the $$ prefix


@dataclass(frozen=True)
class Star(Node):
    """The `*` in COUNT(*)."""


@dataclass(frozen=True)
class Call(Node):
    name: str  # upper-cased: PowerCenter function names are case-insensitive
    args: tuple[Node, ...]


@dataclass(frozen=True)
class Unary(Node):
    op: str  # "-" | "+" | "NOT"
    operand: Node


@dataclass(frozen=True)
class Binary(Node):
    op: str  # canonical: != and ^= become <>; AND / OR upper-cased
    left: Node
    right: Node


def children(node: Node) -> tuple[Node, ...]:
    """The nodes directly under `node`, for walking the tree."""
    match node:
        case Call(args=args):
            return args
        case Unary(operand=x):
            return (x,)
        case Binary(left=a, right=b):
            return (a, b)
    return ()


# ---------------------------------------------------------------- tokenizer


@dataclass(frozen=True)
class Token:
    kind: str  # NUMBER STRING IDENT PARAM OP LPAREN RPAREN COMMA EOF
    text: str
    pos: int


_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<comment>(--|//)[^\r\n]*)
  | (?P<NUMBER>(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?)
  | (?P<STRING>'(?:[^']|'')*')
  | (?P<PARAM>\$\$?[A-Za-z_][A-Za-z0-9_]*)
  | (?P<IDENT>[A-Za-z_][A-Za-z0-9_#@]*)
  | (?P<OP><>|!=|\^=|<=|>=|\|\||[-+*/%<>=])
  | (?P<LPAREN>\()
  | (?P<RPAREN>\))
  | (?P<COMMA>,)
    """,
    re.VERBOSE,
)


def tokenize(text: str) -> list[Token]:
    tokens, pos = [], 0
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if m is None:
            if text.startswith(":", pos):  # :LKP.x(...), :SP.x(...), :MCR.x(...)
                raise ParseError("unconnected lookup / stored procedure / macro calls are not supported", text, pos)
            if text.startswith("'", pos):
                raise ParseError("unterminated string", text, pos)
            raise ParseError(f"unexpected character {text[pos]!r}", text, pos)
        kind = m.lastgroup
        if kind not in ("ws", "comment"):
            tokens.append(Token(kind, m.group(), pos))
        pos = m.end()
    tokens.append(Token("EOF", "", pos))
    return tokens


# ---------------------------------------------------------------- parser

# binary operators: precedence (higher binds tighter), all left-associative
_BINARY = {
    "OR": 1,
    "AND": 2,
    "=": 3, "<>": 3, "!=": 3, "^=": 3,
    "<": 4, "<=": 4, ">": 4, ">=": 4,
    "||": 5,
    "+": 6, "-": 6,
    "*": 7, "/": 7, "%": 7,
}  # fmt: skip
_CANONICAL = {"!=": "<>", "^=": "<>"}
_CONSTANTS = {"NULL": Literal("null", "NULL"), "TRUE": Literal("bool", "TRUE"), "FALSE": Literal("bool", "FALSE")}


def parse(text: str) -> Node:
    """Parse one PowerCenter expression into an AST. Raises ParseError on bad input."""
    return _Parser(text).parse()


class _Parser:
    def __init__(self, text: str):
        self.text = text
        self.tokens = tokenize(text)
        self.i = 0

    @property
    def tok(self) -> Token:
        return self.tokens[self.i]

    def _advance(self) -> Token:
        tok = self.tokens[self.i]
        self.i += 1
        return tok

    def _expect(self, kind: str, what: str) -> Token:
        if self.tok.kind != kind:
            self._fail(f"expected {what}")
        return self._advance()

    def _fail(self, message: str):
        found = "end of expression" if self.tok.kind == "EOF" else repr(self.tok.text)
        raise ParseError(f"{message}, found {found}", self.text, self.tok.pos)

    def parse(self) -> Node:
        if self.tok.kind == "EOF":
            self._fail("empty expression")
        node = self._expr(0)
        if self.tok.kind != "EOF":
            self._fail("unexpected token")
        return node

    def _binary_op(self) -> str | None:
        tok = self.tok
        if tok.kind == "OP" and tok.text in _BINARY:
            return tok.text
        if tok.kind == "IDENT" and tok.text.upper() in ("AND", "OR"):
            return tok.text.upper()
        return None

    def _expr(self, min_prec: int) -> Node:
        # precedence climbing: parse a unary operand, then fold in binary operators
        left = self._unary()
        while (op := self._binary_op()) is not None and _BINARY[op] > min_prec:
            self._advance()
            right = self._expr(_BINARY[op])  # left-associative
            left = Binary(_CANONICAL.get(op, op), left, right)
        return left

    def _unary(self) -> Node:
        tok = self.tok
        if tok.kind == "OP" and tok.text in ("-", "+"):
            self._advance()
            return Unary(tok.text, self._unary())
        if tok.kind == "IDENT" and tok.text.upper() == "NOT":
            self._advance()
            return Unary("NOT", self._unary())
        return self._primary()

    def _primary(self) -> Node:
        tok = self.tok
        if tok.kind == "NUMBER":
            self._advance()
            return Literal("number", tok.text)
        if tok.kind == "STRING":
            self._advance()
            return Literal("string", tok.text[1:-1].replace("''", "'"))
        if tok.kind == "PARAM":
            self._advance()
            return Param(tok.text)
        if tok.kind == "LPAREN":
            self._advance()
            node = self._expr(0)
            self._expect("RPAREN", "')'")
            return node
        if tok.kind == "IDENT":
            upper = tok.text.upper()
            if upper in ("AND", "OR"):
                self._fail("expected an operand")
            self._advance()
            if self.tok.kind == "LPAREN":
                return self._call(upper)
            return _CONSTANTS.get(upper, Ref(tok.text))
        self._fail("expected an operand")

    def _call(self, name: str) -> Call:
        self._expect("LPAREN", "'('")
        args: list[Node] = []
        if self.tok.kind == "OP" and self.tok.text == "*":  # COUNT(*)
            self._advance()
            args.append(Star())
        elif self.tok.kind != "RPAREN":
            args.append(self._expr(0))
            while self.tok.kind == "COMMA":
                self._advance()
                args.append(self._expr(0))
        self._expect("RPAREN", "',' or ')'")
        return Call(name, tuple(args))


# ---------------------------------------------------------------- debugging


def dump(node: Node) -> str:
    """Compact s-expression form, e.g. `(+ a (* b c))`. Used in tests and error messages."""
    match node:
        case Literal(kind="string", value=v):
            return "'" + v.replace("'", "''") + "'"
        case Literal(value=v):
            return v
        case Ref(name=n) | Param(name=n):
            return n
        case Star():
            return "*"
        case Call(name=n, args=args):
            return f"{n}({', '.join(dump(a) for a in args)})"
        case Unary(op=op, operand=x):
            return f"({op} {dump(x)})"
        case Binary(op=op, left=lhs, right=rhs):
            return f"({op} {dump(lhs)} {dump(rhs)})"
    raise TypeError(f"not an AST node: {node!r}")
