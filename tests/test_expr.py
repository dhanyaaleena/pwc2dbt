"""Expression tokenizer/parser tests. ASTs are compared through dump() for readability."""

import re

import pytest

from pwc2dbt.expr import Call, Literal, Param, ParseError, Ref, Star, Unsupported, dump, parse


def p(text: str) -> str:
    return dump(parse(text))


# ------------------------------------------------------------ precedence


@pytest.mark.parametrize(
    "text, tree",
    [
        ("a + b * c", "(+ a (* b c))"),
        ("(a + b) * c", "(* (+ a b) c)"),
        ("a - b - c", "(- (- a b) c)"),  # left-associative
        ("a / b * c", "(* (/ a b) c)"),
        ("a % b + c", "(+ (% a b) c)"),
        ("-a * b", "(* (- a) b)"),
        ("- - a", "(- (- a))"),
        ("NOT x AND y", "(AND (NOT x) y)"),
        ("NOT (x AND y)", "(NOT (AND x y))"),
        ("a OR b AND c", "(OR a (AND b c))"),
        ("a AND b OR c AND d", "(OR (AND a b) (AND c d))"),
        ("a = b AND c < d", "(AND (= a b) (< c d))"),
        ("a < b = c", "(= (< a b) c)"),  # relational binds tighter than equality
        ("a || b = c", "(= (|| a b) c)"),
        ("a + b || c", "(|| (+ a b) c)"),
        # PowerCenter puts NOT with the unary operators, so it binds tighter than '='
        ("NOT a = b", "(= (NOT a) b)"),
    ],
)
def test_precedence(text, tree):
    assert p(text) == tree


@pytest.mark.parametrize("op, canonical", [("<>", "<>"), ("!=", "<>"), ("^=", "<>"), (">=", ">="), ("<=", "<=")])
def test_comparison_operators(op, canonical):
    assert p(f"a {op} b") == f"({canonical} a b)"


def test_keywords_and_function_names_are_case_insensitive():
    assert p("iif(a and not b or c, 1, 0)") == "IIF((OR (AND a (NOT b)) c), 1, 0)"


# ------------------------------------------------------------ literals and atoms


def test_literals():
    assert parse("0.15") == Literal("number", "0.15")
    assert parse("100") == Literal("number", "100")
    assert parse("'it''s'") == Literal("string", "it's")
    assert parse("''") == Literal("string", "")
    assert parse("NULL") == Literal("null", "NULL")
    assert parse("true") == Literal("bool", "TRUE")


def test_refs_and_params():
    assert parse("v_ORDER_SEQUENCE") == Ref("v_ORDER_SEQUENCE")  # names keep their case
    assert parse("$$RUN_DATE") == Param("$$RUN_DATE")
    assert parse("$PMSessionName") == Param("$PMSessionName")


def test_calls():
    assert parse("COUNT(*)") == Call("COUNT", (Star(),))
    assert parse("SYSDATE()") == Call("SYSDATE", ())
    assert p("SUM(IIF(ISNULL(x), 0, x))") == "SUM(IIF(ISNULL(x), 0, x))"
    assert p("TO_DATE(TO_CHAR(ORDERED_AT, 'DD-MM-YY'), 'DD-MM-YY')") == (
        "TO_DATE(TO_CHAR(ORDERED_AT, 'DD-MM-YY'), 'DD-MM-YY')"
    )
    assert p("DATE_DIFF(TRUNC($$RUN_DATE), TRUNC(LAST_ORDERED_AT), 'DD')") == (
        "DATE_DIFF(TRUNC($$RUN_DATE), TRUNC(LAST_ORDERED_AT), 'DD')"
    )
    assert p("IIF(x > 1, a + b, -c)") == "IIF((> x 1), (+ a b), (- c))"


def test_whitespace_and_comments():
    text = "IIF(ISNULL(LAST_ORDERED_AT), \r\n    9999, -- no orders\r\n    x) // trailing"
    assert p(text) == "IIF(ISNULL(LAST_ORDERED_AT), 9999, x)"


# ------------------------------------------------------------ errors


@pytest.mark.parametrize(
    "text, message",
    [
        ("", "empty expression"),
        ("   ", "empty expression"),
        ("a +", "expected an operand"),
        ("(a + b", "expected ')'"),
        ("a + b)", "unexpected token"),
        ("IIF(a, b", "expected ',' or ')'"),
        ("IIF(a,, b)", "expected an operand"),
        ("a b", "unexpected token"),
        ("AND a", "expected an operand"),
        ("'unterminated", "unterminated string"),
        ("a ? b", "unexpected character '?'"),
        (":LKP.lkp_customer(ID)", "unconnected lookup"),
    ],
)
def test_parse_errors(text, message):
    with pytest.raises(ParseError, match=re.escape(message)) as exc:
        parse(text)
    assert isinstance(exc.value, Unsupported)  # callers only need to catch Unsupported


def test_error_points_at_position():
    with pytest.raises(ParseError) as exc:
        parse("IIF(a = 1, 'x' 'y')")
    assert exc.value.pos == 15


# ------------------------------------------------------------ the real export


def _all_expressions(repo):
    """Every expression-bearing string in the export, with where it came from."""
    for m in repo.mappings:
        for t in m.transformations.values():
            where = f"{m.name}/{t.name}"
            for port in t.ports:
                if port.expression:
                    yield f"{where}.{port.name}", port.expression
                if port.default_value:
                    yield f"{where}.{port.name} (default)", port.default_value
            for g in t.groups:
                if g.condition:
                    yield f"{where} group {g.name}", g.condition
            for attr in ("Filter Condition", "Join Condition"):
                if t.attributes.get(attr):
                    yield f"{where} {attr}", t.attributes[attr]


def test_every_expression_in_sample_parses(sample_repo):
    found = list(_all_expressions(sample_repo))
    failures = []
    for where, text in found:
        try:
            parse(text)
        except ParseError as exc:
            failures.append(f"{where}: {exc}")
    assert not failures, "\n".join(failures)
    # sanity: we really looked at the interesting ones
    texts = {t for _, t in found}
    assert len(found) > 500
    assert "SUM(IIF(ORDER_VALUE_BAND = 'HIGH', 1, 0))" in texts
    assert "NOT ISNULL(LOCATION_ID)" in texts


def test_sample_specific_trees(sample_repo):
    core = sample_repo.mapping("m_FL_JS_MARTS_CORE")
    staging = sample_repo.mapping("m_FL_JS_STAGING_FULL")
    region = staging.transformation_of("EXP_LOCATIONS").port("REGION").expression
    assert p(region) == "IIF((>= TAX_RATE 0.15), 'EMEA', IIF((>= TAX_RATE 0.09), 'APAC', 'AMER'))"
    join = core.transformation_of("JNR_ADD_SUPPLY_COST").attributes["Join Condition"]
    assert p(join) == "(= PRODUCT_ID1 PRODUCT_ID)"
    seq = core.transformation_of("EXP_CUSTOMER_ORDER_NUM").port("v_ORDER_SEQUENCE").expression
    assert p(seq) == "IIF((= v_PREV_CUSTOMER_ID CUSTOMER_ID), (+ v_ORDER_SEQUENCE 1), 1)"
