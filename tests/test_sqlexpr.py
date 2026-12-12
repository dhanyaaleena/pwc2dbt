"""AST -> DuckDB SQL. Text tests pin the shape; evaluated tests check the semantics in DuckDB."""

from datetime import datetime

import pytest

from pwc2dbt.expr import Unsupported, parse
from pwc2dbt.ir import Parameter
from pwc2dbt.sqlexpr import dbt_var, ident, strftime_format, to_sql

duckdb = pytest.importorskip("duckdb")


def sql(text: str, **kw) -> str:
    return to_sql(parse(text), **kw)


# ------------------------------------------------------------ text


@pytest.mark.parametrize(
    "text, expected",
    [
        ("a + b * c", "(a + (b * c))"),
        ("(a + b) * c", "((a + b) * c)"),
        ("NOT x AND y", "((not x) and y)"),
        ("NOT a = b", "((not a) = b)"),  # PowerCenter grouping, kept by the parentheses
        ("a != b OR c ^= d", "((a <> b) or (c <> d))"),
        ("- - a", "(- (- a))"),  # never `--`, which would start a comment
        ("'it''s'", "'it''s'"),
        ("NULL", "null"),
        ("TRUE", "true"),
        ("0.15", "0.15"),
        ("IIF(x > 1, 'a', 'b')", "(case when (x > 1) then 'a' else 'b' end)"),
        ("NOT ISNULL(LOCATION_ID)", "(not (location_id is null))"),
        ("DECODE(x, 1, 'a', 2, 'b', 'z')", "(case x when 1 then 'a' when 2 then 'b' else 'z' end)"),
        ("DECODE(x, 1, 'a')", "(case x when 1 then 'a' else null end)"),
        ("TRUNC(OPENED_AT)", "date_trunc('day', opened_at)"),
        ("TRUNC(d, 'mm')", "date_trunc('month', d)"),
        ("DATE_DIFF(a, b, 'HH24')", "((epoch_us(a) - epoch_us(b)) / 3600000000)"),
        ("TO_CHAR(ORDERED_AT, 'DD-MM-YY')", "strftime(ordered_at, '%d-%m-%y')"),
        ("TO_CHAR(n)", "cast(n as varchar)"),
        ("TO_DATE(s, 'YYYY-MM-DD HH24:MI:SS')", "strptime(s, '%Y-%m-%d %H:%M:%S')"),
        ("SUM(IIF(BAND = 'HIGH', 1, 0))", "sum((case when (band = 'HIGH') then 1 else 0 end))"),
        ("COUNT(*)", "count(*)"),
        ("SUM(x, x > 0)", "(sum(x) filter (where (x > 0)))"),
        ("LTRIM(RTRIM(TYPE))", "ltrim(rtrim(type))"),
        ("a || b", "(case when a is null and b is null then null else concat(a, b) end)"),
    ],
)
def test_sql_text(text, expected):
    assert sql(text) == expected


def test_date_diff_from_sample():
    text = "DATE_DIFF(TRUNC($$RUN_DATE),\r\n TRUNC(LAST_ORDERED_AT), 'DD')"
    assert sql(text, param=lambda name: "run_date") == (
        "((epoch_us(date_trunc('day', run_date)) - epoch_us(date_trunc('day', last_ordered_at))) / 86400000000)"
    )


def test_identifiers():
    assert ident("CUSTOMER_ID") == "customer_id"
    assert ident("ORDER") == '"order"'  # reserved in DuckDB
    assert ident("AMT#1") == '"amt#1"'
    assert sql("ORDER + 1") == '("order" + 1)'
    assert sql("v_X", ref=lambda n: f"<{n}>") == "<v_X>"  # sqlgen hooks variable inlining in here


@pytest.mark.parametrize(
    "fmt, expected",
    [
        ("MM/DD/YYYY HH24:MI:SS", "%m/%d/%Y %H:%M:%S"),
        ("dd-mm-yy", "%d-%m-%y"),
        ("DDD DAY DY MONTH MON", "%j %A %a %B %b"),
        ("HH12:MI AM", "%I:%M %p"),
        ("SS.US", "%S.%f"),
        ('YYYY"Q"MM', "%YQ%m"),
        ('"100%"', "100%%"),
    ],
)
def test_date_formats(fmt, expected):
    assert strftime_format(fmt) == expected


@pytest.mark.parametrize(
    "text, message",
    [
        ("IIF(a, b)", "IIF without an else value"),
        ("DATE_DIFF(a, b, 'MM')", "partial-month"),
        ("DATE_DIFF(a, b, fmt)", "must be a string literal"),
        ("DATE_DIFF(a, b, 'Q')", "format 'Q' is not supported"),
        ("TO_DATE(s)", "session's date format"),
        ("TO_CHAR(d, 'Q')", "date format element"),
        ("TO_CHAR(d, 'SSSSS')", "SSSSS"),
        ("TRUNC(n, 2)", "TRUNC on numbers"),
        ("ERROR('boom')", "function ERROR"),
        ("ABORT('boom')", "function ABORT"),
        ("SUBSTR(s, 1, 2)", "function SUBSTR"),
        ("SUM(*)", r"SUM\(\*\)"),
        ("ISNULL(a, b)", "ISNULL expects 1 arguments, got 2"),
        ("$$RUN_DATE", "no value given for parameter"),
    ],
)
def test_unsupported(text, message):
    with pytest.raises(Unsupported, match=message):
        sql(text)


# ------------------------------------------------------------ warnings


@pytest.mark.parametrize(
    "text, warned",
    [
        ("TO_DATE(s, 'DD-MM-YY')", "YY in 'DD-MM-YY'"),
        ("TO_DATE(s, 'mm/dd/rr')", "RR in 'mm/dd/rr'"),
        ("TO_DATE(TO_CHAR(ORDERED_AT, 'DD-MM-YY'), 'DD-MM-YY')", "YY in 'DD-MM-YY'"),  # from the sample
        ("TO_DATE(s, 'DD-MM-YYYY')", None),
        ("TO_CHAR(d, 'DD-MM-YY')", None),  # formatting: YY and RR both print the last two digits, like %y
        ("TO_CHAR(d, 'RR')", None),
    ],
)
def test_two_digit_year_warning(text, warned):
    found: list[str] = []
    sql(text, warnings=found)
    if warned is None:
        assert found == []
    else:
        assert len(found) == 1 and warned in found[0] and "two-digit year" in found[0]


def test_warnings_are_optional():
    assert sql("TO_DATE(s, 'YY')") == "strptime(s, '%y')"


def test_duckdb_two_digit_year_pivot():
    """Why we warn: DuckDB's %y pivots at 69, unlike PowerCenter's YY (current century) or RR."""
    years = {y: evaluate(f"TO_DATE('01-01-{y}', 'DD-MM-YY')").year for y in ("16", "55", "68", "69", "75")}
    assert years == {"16": 2016, "55": 2055, "68": 2068, "69": 1969, "75": 1975}


# ------------------------------------------------------------ dbt vars


def test_dbt_var():
    run_date = Parameter("$$RUN_DATE", "date/time", "12/31/2025 00:00:00")
    assert dbt_var(run_date) == """cast('{{ var("run_date", "2025-12-31 00:00:00") }}' as timestamp)"""
    assert dbt_var(Parameter("$$REGION", "string", "EMEA")) == """'{{ var("region", "EMEA") }}'"""
    assert dbt_var(Parameter("$$LIMIT", "integer", "5")) == """({{ var("limit", 5) }})"""
    assert dbt_var(Parameter("$$LIMIT", "integer", "")) == """({{ var("limit") }})"""  # required
    with pytest.raises(Unsupported, match="not a number"):
        dbt_var(Parameter("$$LIMIT", "integer", "five"))
    with pytest.raises(Unsupported, match="can't read date default"):
        dbt_var(Parameter("$$D", "date/time", "2025-12-31"))


def test_dbt_var_date_with_nanoseconds():
    """PowerCenter date/time has 9 fractional digits; Python and DuckDB stop at 6."""
    run_date = Parameter("$$RUN_DATE", "date/time", "12/31/2025 08:30:00.123456789")
    assert dbt_var(run_date) == """cast('{{ var("run_date", "2025-12-31 08:30:00.123456") }}' as timestamp)"""


def test_braces_in_string_literals_are_kept_out_of_jinja():
    """dbt reads the model as Jinja: `{#` in a literal would start a Jinja comment."""
    text = sql("'{#' || x || '{{y}}'")
    assert "{#" not in text and "{{" not in text and "{%" not in text
    assert evaluate("'{#' || x || '{{y}}'", [("'a'",)]) == "{#a{{y}}"


# ------------------------------------------------------------ evaluated in DuckDB


def evaluate(text: str, rows: list[tuple] | None = None, columns: str = "x", **kw):
    """Run one converted expression in DuckDB and return the single result.

    `rows` are SQL literal tuples for a VALUES list; omitted means a single row with no columns.
    """
    source = "(select 1)" if rows is None else "(values " + ", ".join(f"({', '.join(r)})" for r in rows) + f") t({columns})"
    (result,) = duckdb.connect().sql(f"select {sql(text, **kw)} from {source}").fetchall()
    return result[0]


@pytest.mark.parametrize("x, expected", [("2", "yes"), ("0", "no"), ("null::int", "no")])
def test_iif_null_condition_takes_else_branch(x, expected):
    assert evaluate("IIF(x > 1, 'yes', 'no')", [(x,)]) == expected


def test_iif_isnull():
    assert evaluate("IIF(ISNULL(x), 0, x)", [("null::int",)]) == 0
    assert evaluate("IIF(ISNULL(x), 0, x)", [("7",)]) == 7
    assert evaluate("IIF(NOT ISNULL(x), 'set', 'unset')", [("null::int",)]) == "unset"


TS = "timestamp '{}'".format


# Examples from the PowerCenter DATE_DIFF reference page: date1 - date2, as a fractional double.
@pytest.mark.parametrize(
    "d1, d2, fmt, expected",
    [
        ("1997-03-29 12:00:00", "1997-01-01 00:00:00", "DD", 87.5),
        ("1997-01-01 00:00:00", "1997-03-29 12:00:00", "DD", -87.5),  # earlier first: negative
        ("1997-06-03 13:13:46", "1996-08-23 16:20:16", "DD", 283.870486111111),
        ("2004-02-19 12:00:00", "2005-02-19 12:00:00", "DD", -366),
        ("1997-03-29 12:00:00", "1997-01-01 00:00:00", "HH", 2100),
        ("1997-06-03 13:13:46", "1996-08-23 16:20:16", "HH24", 6812.89166666667),
        ("2004-02-19 12:00:00", "2005-02-19 12:00:00", "HH12", -8784),
    ],
)
def test_date_diff_matches_powercenter_docs(d1, d2, fmt, expected):
    result = evaluate(f"DATE_DIFF(a, b, '{fmt}')", [(TS(d1), TS(d2))], columns="a, b")
    assert result == pytest.approx(expected)


def test_date_diff_null():
    assert evaluate("DATE_DIFF(a, b, 'DD')", [(TS("2024-01-01"), "null::timestamp")], columns="a, b") is None


def test_date_diff_sample_expression():
    # TRUNC on both sides: whole days, even though last_ordered_at is late in the day
    result = evaluate(
        "DATE_DIFF(TRUNC($$RUN_DATE), TRUNC(LAST_ORDERED_AT), 'DD')",
        [(TS("2025-12-20 23:59:00"),)],
        columns="last_ordered_at",
        param=lambda name: TS("2025-12-31 08:00:00"),
    )
    assert result == 11


def test_trunc_and_date_round_trip():
    row = [(TS("2024-03-05 17:45:12"),)]
    assert evaluate("TRUNC(x)", row) == datetime(2024, 3, 5)
    assert evaluate("TRUNC(x, 'MM')", row) == datetime(2024, 3, 1)
    assert evaluate("TO_CHAR(x, 'DD-MM-YY')", row) == "05-03-24"
    assert evaluate("TO_DATE(TO_CHAR(x, 'DD-MM-YY'), 'DD-MM-YY')", row) == datetime(2024, 3, 5)


def test_concat_ignores_one_null():
    assert evaluate("'alpha' || 'betical'") == "alphabetical"
    assert evaluate("'alpha' || NULL") == "alpha"
    assert evaluate("'alpha' || 2") == "alpha2"
    assert evaluate("x || x", [("null::varchar",)]) is None


def test_arithmetic():
    assert evaluate("7 / 2") == 3.5  # no integer division
    assert evaluate("-2 * 3 + 10 % 4") == -4
    # PowerCenter: (NOT 1) = 2 -> FALSE = 2 -> FALSE. SQL precedence would give NOT (1 = 2) -> TRUE.
    assert evaluate("NOT 1 = 2 AND TRUE") is False
    assert evaluate("NOT (1 = 2) AND TRUE") is True


def test_decode():
    assert evaluate("DECODE(x, 1, 'one', 2, 'two', 'other')", [("2",)]) == "two"
    assert evaluate("DECODE(x, 1, 'one', 2, 'two', 'other')", [("9",)]) == "other"
    assert evaluate("DECODE(x, 1, 'one')", [("9",)]) is None


def test_aggregates():
    rows = [("1", "'HIGH'"), ("-2", "'LOW'"), ("3", "'HIGH'"), ("null", "'HIGH'")]
    assert evaluate("SUM(IIF(band = 'HIGH', 1, 0))", rows, columns="x, band") == 3
    assert evaluate("SUM(x, x > 0)", rows, columns="x, band") == 4
    assert evaluate("COUNT(*)", rows, columns="x, band") == 4
    assert evaluate("COUNT(x)", rows, columns="x, band") == 3


def test_dbt_var_renders_and_runs():
    jinja2 = pytest.importorskip("jinja2")
    run_date = Parameter("$$RUN_DATE", "date/time", "12/31/2025 00:00:00")

    def render(overrides):
        env = jinja2.Environment()
        env.globals["var"] = lambda name, default=None: overrides.get(name, default)
        return lambda name: env.from_string(dbt_var(run_date)).render()

    assert evaluate("TRUNC($$RUN_DATE)", param=render({})) == datetime(2025, 12, 31)
    assert evaluate("TRUNC($$RUN_DATE)", param=render({"run_date": "2026-01-15 10:30:00"})) == datetime(2026, 1, 15)


# ------------------------------------------------------------ every expression in the sample

_PORT_TYPES = {"string": "varchar", "integer": "integer", "decimal": "decimal(18,4)", "double": "double", "date/time": "timestamp"}


def test_every_sample_expression_binds_in_duckdb(sample_repo):
    """Emit every expression in the export and have DuckDB bind it against typed NULL columns.

    That catches type errors (date_trunc on a string, etc.) and references to ports that don't
    exist. ERROR(...) defaults are skipped: the converter ignores them by design.
    """
    con = duckdb.connect()
    checked, failures = 0, []
    for m in sample_repo.mappings:
        for t in m.transformations.values():
            types = {p.name: _PORT_TYPES[p.datatype] for p in t.ports}
            texts = [(p.name, p.expression) for p in t.ports if p.expression]
            texts += [(p.name + " default", p.default_value) for p in t.ports if p.default_value and "ERROR(" not in p.default_value]
            texts += [(f"group {g.name}", g.condition) for g in t.groups if g.condition]
            texts += [(a, t.attributes[a]) for a in ("Filter Condition", "Join Condition") if t.attributes.get(a)]
            for where, text in texts:
                try:
                    expr = sql(
                        text,
                        ref=lambda n: f"cast(null as {types[n]})",
                        param=lambda n: TS("2025-12-31"),  # dbt_var itself is covered above
                    )
                    con.sql(f"select {expr}").fetchall()
                    checked += 1
                except Exception as exc:  # noqa: BLE001 - collect everything, report at once
                    failures.append(f"{m.name}/{t.name}.{where}: {text!r}: {exc}")
    assert not failures, "\n".join(failures)
    assert checked > 400
