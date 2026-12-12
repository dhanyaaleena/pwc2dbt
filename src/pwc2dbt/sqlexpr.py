"""PowerCenter expression AST -> DuckDB SQL (design §3).

Every operator node is parenthesised, so the SQL keeps the parser's grouping whatever
SQL's own precedence says (`NOT a = b` becomes `((not a) = b)`).

Semantics checked against the PowerCenter 10.5 Transformation Language Reference:
- IIF(c, a, b): a NULL condition takes the else branch, the same as CASE.
- DATE_DIFF(d1, d2, fmt) is d1 - d2 as a double, fractional (e.g. 87.5 days). Months and
  years use a partial-month algorithm with no DuckDB equivalent, so they are unsupported.
- `||` ignores a NULL operand, and is NULL only when both are.
- DECODE returns the first match, else the default, else NULL.

Known differences, not handled here:
- A one-argument TRUNC is taken to be the date form. Numeric TRUNC fails loudly in DuckDB.
- A one-argument TO_CHAR becomes cast(.. as varchar). For dates the text format differs.
- Division by zero: PowerCenter raises a transformation error and skips the row. DuckDB 2.0
  returns inf for `/` and fails the query for `%`. Every division in the sample export divides
  by 100 or is guarded with IIF(x = 0, 0, ...).
- TO_DATE on non-matching text: PowerCenter skips the row; strptime fails the query.
- Two-digit years in TO_DATE: PowerCenter puts YY in the current century and RR in a 50-year
  window around the current year, both relative to when the session runs. DuckDB's %y maps
  00-68 to 20xx and 69-99 to 19xx. Not matched; it gets a warning. (TO_CHAR is unaffected: YY
  and RR both print the last two digits, the same as %y.)
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime

from pwc2dbt.expr import Binary, Call, Literal, Node, Param, Ref, Star, Unary, Unsupported
from pwc2dbt.ir import Parameter

# DuckDB's reserved keywords (duckdb_keywords() where keyword_category = 'reserved')
_RESERVED = frozenset(
    "all analyse analyze and any array as asc asymmetric both case cast check collate column "
    "constraint create default deferrable desc describe distinct do else end except false fetch "
    "for foreign from group having in initially intersect into lambda lateral leading limit not "
    "null offset on only or order pivot pivot_longer pivot_wider placing primary qualify "
    "references returning select show some summarize symmetric table then to trailing true "
    "union unique unpivot using variadic when where window with".split()
)


def ident(name: str) -> str:
    """A PowerCenter name as a lower-cased DuckDB identifier, quoted only when needed."""
    n = name.lower()
    if re.fullmatch(r"[a-z_][a-z0-9_]*", n) and n not in _RESERVED:
        return n
    return '"' + n.replace('"', '""') + '"'


def quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _string_literal(text: str) -> str:
    """A string literal for the model. dbt reads the model as Jinja, so `{{`, `{%` and `{#` inside a
    literal would be taken as Jinja: each `{` goes in a literal of its own (`'a' || '{' || '#b'`)."""
    if "{" not in text:
        return quote(text)
    return "(" + " || '{' || ".join(quote(piece) for piece in text.split("{")) + ")"


def _no_params(name: str) -> str:
    raise Unsupported(f"no value given for parameter {name}")


def to_sql(
    node: Node,
    *,
    ref: Callable[[str], str] = ident,
    param: Callable[[str], str] = _no_params,
    warnings: list[str] | None = None,
) -> str:
    """DuckDB SQL for an expression AST.

    `ref` renders a port reference (sqlgen uses it to inline variable ports) and
    `param` renders a `$$NAME` (sqlgen passes dbt_var; tests pass a literal).
    Translations that are close but not exact append a message to `warnings`, if given.
    Raises Unsupported for anything without a faithful translation.
    """
    return _Emitter(ref, param, warnings if warnings is not None else []).emit(node)


# ---------------------------------------------------------------- emitter

_AGGREGATES = {"SUM", "AVG", "MIN", "MAX", "COUNT"}
_PLAIN = {"UPPER": (1, 1), "LOWER": (1, 1), "LENGTH": (1, 1), "LTRIM": (1, 2), "RTRIM": (1, 2), "ABS": (1, 1)}

_DAY = ("D", "DD", "DDD", "DY", "DAY")
_HOUR = ("HH", "HH12", "HH24")
_MONTH = ("MM", "MON", "MONTH")
_YEAR = ("Y", "YY", "YYY", "YYYY")
_TRUNC_PARTS = {
    **dict.fromkeys(_YEAR, "year"),
    **dict.fromkeys(_MONTH, "month"),
    **dict.fromkeys(_DAY, "day"),
    **dict.fromkeys(_HOUR, "hour"),
    "MI": "minute",
}
_DIFF_MICROS = {
    **dict.fromkeys(_DAY, 86_400_000_000),
    **dict.fromkeys(_HOUR, 3_600_000_000),
    "MI": 60_000_000,
    "SS": 1_000_000,
    "MS": 1_000,
    "US": 1,
}


class _Emitter:
    def __init__(self, ref: Callable[[str], str], param: Callable[[str], str], warnings: list[str]):
        self.ref, self.param, self.warnings = ref, param, warnings

    def emit(self, node: Node) -> str:
        match node:
            case Literal(kind="string", value=v):
                return _string_literal(v)
            case Literal(kind="number", value=v):
                return v
            case Literal(kind="null"):
                return "null"
            case Literal(kind="bool", value=v):
                return v.lower()
            case Ref(name=n):
                return self.ref(n)
            case Param(name=n):
                return self.param(n)
            case Unary(op="NOT", operand=x):
                return f"(not {self.emit(x)})"
            case Unary(op=op, operand=x):
                return f"({op} {self.emit(x)})"  # the space keeps `- -a` from becoming a `--` comment
            case Binary(op="||", left=lhs, right=rhs):
                a, b = self.emit(lhs), self.emit(rhs)
                return f"(case when {a} is null and {b} is null then null else concat({a}, {b}) end)"
            case Binary(op=op, left=lhs, right=rhs):
                return f"({self.emit(lhs)} {op.lower()} {self.emit(rhs)})"
            case Call():
                return self._call(node)
            case Star():
                raise Unsupported("'*' is only allowed in COUNT(*)")
        raise TypeError(f"not an AST node: {node!r}")

    def _call(self, c: Call) -> str:
        name, args, e = c.name, c.args, self.emit

        if name == "IIF":
            _arity(c, 3, 3, "IIF without an else value: PowerCenter's default for it depends on the port type")
            return f"(case when {e(args[0])} then {e(args[1])} else {e(args[2])} end)"

        if name == "DECODE":
            _arity(c, 3, None)
            pairs, default = args[1:], "null"
            if len(pairs) % 2:
                pairs, default = pairs[:-1], e(pairs[-1])
            whens = " ".join(f"when {e(s)} then {e(r)}" for s, r in zip(pairs[0::2], pairs[1::2]))
            return f"(case {e(args[0])} {whens} else {default} end)"

        if name == "ISNULL":
            _arity(c, 1, 1)
            return f"({e(args[0])} is null)"

        if name == "TRUNC":
            _arity(c, 1, 2)
            if len(args) == 2 and isinstance(args[1], Literal) and args[1].kind == "number":
                raise Unsupported("TRUNC on numbers is not supported")
            part = "day" if len(args) == 1 else _lookup(c, _string_arg(c, 1), _TRUNC_PARTS)
            return f"date_trunc('{part}', {e(args[0])})"

        if name == "DATE_DIFF":
            _arity(c, 3, 3)
            fmt = _string_arg(c, 2)
            if fmt.upper() in _MONTH + _YEAR:
                raise Unsupported(
                    f"DATE_DIFF in {fmt!r}: PowerCenter's partial-month arithmetic has no DuckDB equivalent"
                )
            micros = _lookup(c, fmt, _DIFF_MICROS)
            return f"((epoch_us({e(args[0])}) - epoch_us({e(args[1])})) / {micros})"

        if name == "TO_CHAR":
            _arity(c, 1, 2)
            if len(args) == 1:
                return f"cast({e(args[0])} as varchar)"
            return f"strftime({e(args[0])}, {quote(strftime_format(_string_arg(c, 1)))})"

        if name == "TO_DATE":
            _arity(c, 2, 2, "TO_DATE without a format uses the session's date format, which isn't in the export")
            fmt = _string_arg(c, 1)
            two_digit = [el for el, _ in _scan_format(fmt) if el in ("YY", "RR")]
            if two_digit:
                self.warnings.append(
                    f"TO_DATE with a two-digit year ({two_digit[0]} in {fmt!r}): PowerCenter picks the century "
                    "relative to the year the session runs; DuckDB maps 00-68 to 20xx and 69-99 to 19xx"
                )
            return f"strptime({e(args[0])}, {quote(strftime_format(fmt))})"

        if name in _AGGREGATES:
            _arity(c, 1, 2)  # optional second argument: a filter condition
            if isinstance(args[0], Star) and name != "COUNT":
                raise Unsupported(f"{name}(*) is not valid")
            arg = "*" if isinstance(args[0], Star) else e(args[0])
            sql = f"{name.lower()}({arg})"
            return f"({sql} filter (where {e(args[1])}))" if len(args) == 2 else sql

        if name in _PLAIN:
            _arity(c, *_PLAIN[name])
            return f"{name.lower()}({', '.join(e(a) for a in args)})"

        raise Unsupported(f"function {name} is not supported")


def _arity(c: Call, lo: int, hi: int | None, why: str | None = None) -> None:
    n = len(c.args)
    if n < lo or (hi is not None and n > hi):
        expected = f"{lo}" if lo == hi else f"{lo}+" if hi is None else f"{lo}-{hi}"
        raise Unsupported(why or f"{c.name} expects {expected} arguments, got {n}")


def _string_arg(c: Call, i: int) -> str:
    arg = c.args[i]
    if not (isinstance(arg, Literal) and arg.kind == "string"):
        raise Unsupported(f"{c.name}: argument {i + 1} must be a string literal")
    return arg.value


def _lookup(c: Call, fmt: str, table: dict[str, object]):
    try:
        return table[fmt.upper()]
    except KeyError:
        raise Unsupported(f"{c.name}: format {fmt!r} is not supported") from None


# ---------------------------------------------------------------- date formats

# PowerCenter format elements -> strftime/strptime codes, longest first so DDD wins over DD.
_FORMAT_CODES = sorted(
    {
        "YYYY": "%Y", "YY": "%y", "RR": "%y",
        "MONTH": "%B", "MON": "%b", "MM": "%m",
        "DDD": "%j", "DAY": "%A", "DY": "%a", "DD": "%d",
        "HH24": "%H", "HH12": "%I", "HH": "%I", "MI": "%M", "SS": "%S",
        "MS": "%g", "US": "%f",
        "AM": "%p", "PM": "%p", "A.M.": "%p", "P.M.": "%p",
    }.items(),
    key=lambda kv: -len(kv[0]),
)  # fmt: skip


def strftime_format(fmt: str) -> str:
    """A PowerCenter date format string as a DuckDB strftime/strptime format."""
    return "".join(code for _, code in _scan_format(fmt))


def _scan_format(fmt: str) -> list[tuple[str | None, str]]:
    """Split a format into (PowerCenter element or None for literal text, strftime code)."""
    out: list[tuple[str | None, str]] = []
    i, upper = 0, fmt.upper()
    while i < len(fmt):
        if fmt[i] == '"':  # quoted literal text
            end = fmt.find('"', i + 1)
            if end < 0:
                raise Unsupported(f"unterminated quote in date format {fmt!r}")
            out.append((None, fmt[i + 1 : end].replace("%", "%%")))
            i = end + 1
            continue
        if upper.startswith("SSSSS", i):  # seconds since midnight
            raise Unsupported(f"date format element SSSSS in {fmt!r} is not supported")
        for element, code in _FORMAT_CODES:
            if upper.startswith(element, i):
                out.append((element, code))
                i += len(element)
                break
        else:
            if fmt[i].isalnum():
                raise Unsupported(f"date format element at {fmt[i:]!r} in {fmt!r} is not supported")
            out.append((None, "%%" if fmt[i] == "%" else fmt[i]))
            i += 1
    return out


# ---------------------------------------------------------------- parameters

_NUMERIC_TYPES = {"integer", "small integer", "bigint", "decimal", "double", "real"}
_STRING_TYPES = {"string", "nstring", "text", "ntext"}


def dbt_var(p: Parameter) -> str:
    """`$$NAME` as `{{ var('name', <XML default>) }}`, typed for DuckDB.

    With no default in the XML the var is required: dbt fails if it isn't passed.
    """
    name, dtype = p.name.lstrip("$").lower(), p.datatype.lower()
    if dtype == "date/time":
        default = _iso_datetime(p) if p.default else None
        return f"cast('{_jinja_var(name, default)}' as timestamp)"
    if dtype in _STRING_TYPES:
        return f"'{_jinja_var(name, p.default or None)}'"  # var values aren't escaped
    if dtype in _NUMERIC_TYPES:
        if p.default and not re.fullmatch(r"[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?", p.default):
            raise Unsupported(f"parameter {p.name}: default {p.default!r} is not a number")
        return f"({_jinja_var(name, p.default or None, raw=True)})"
    raise Unsupported(f"parameter {p.name} has unsupported type {p.datatype}")


def _jinja_var(name: str, default: str | None, raw: bool = False) -> str:
    if default is None:
        return f"{{{{ var({json.dumps(name)}) }}}}"
    return f"{{{{ var({json.dumps(name)}, {default if raw else json.dumps(default)}) }}}}"


def _iso_datetime(p: Parameter) -> str:
    """PowerCenter writes date defaults as MM/DD/YYYY HH24:MI:SS[.fraction], with up to 9 fractional
    digits. Python (and DuckDB's timestamp) stop at microseconds, so the rest is cut off."""
    text = p.default.strip()
    if "." in text:
        whole, fraction = text.split(".", 1)
        text = f"{whole}.{fraction[:6]}"
    for fmt in ("%m/%d/%Y %H:%M:%S.%f", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).isoformat(sep=" ")
        except ValueError:
            continue
    raise Unsupported(f"parameter {p.name}: can't read date default {p.default!r}")
