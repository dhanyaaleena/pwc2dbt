"""checks: each warning fires on a small export built to trigger it, and stays quiet on a clean one."""

import pytest
from xmlfixture import Export, port

from pwc2dbt.checks import run_checks


def findings(tmp_path, x: Export) -> list[str]:
    repo = x.read(tmp_path)
    return [str(f) for f in run_checks(repo.mappings[0])]


# ------------------------------------------------------------ outer join direction


def joined(join_type: str, checks: list[dict], wires: dict[str, str]) -> Export:
    """MASTERS / DETAILS -> JNR -> SRT (pass-through) -> EXP (the NULL handling under test) -> OUT."""
    x = Export()
    x.source("MASTERS", [("K", "number(p,s)", 9, 0), ("LABEL", "varchar2", 20, 0)])
    x.source("DETAILS", [("K", "number(p,s)", 9, 0), ("LABEL", "varchar2", 20, 0)])
    x.source_qualifier("SQ_MASTERS", "MASTERS")
    x.source_qualifier("SQ_DETAILS", "DETAILS")
    x.transformation(
        "JNR",
        "Joiner",
        [
            port("M_K", "INPUT/OUTPUT/MASTER", "decimal"),
            port("M_LABEL", "INPUT/OUTPUT/MASTER"),
            port("K", "INPUT/OUTPUT", "decimal"),
            port("LABEL", "INPUT/OUTPUT"),
        ],
        {"Join Type": join_type, "Join Condition": "M_K = K"},
    )
    x.connect("SQ_MASTERS", "JNR", {"K": "M_K", "LABEL": "M_LABEL"})
    x.connect("SQ_DETAILS", "JNR", ["K", "LABEL"])
    x.transformation("SRT", "Sorter", [port("M_LABEL"), port("LABEL")])
    x.connect("JNR", "SRT", ["M_LABEL", "LABEL"])
    x.transformation("EXP", "Expression", [port("M_LABEL_IN", "INPUT"), port("LABEL_IN", "INPUT"), *checks])
    x.connect("SRT", "EXP", wires)
    x.target("OUT", [("X", "varchar2", 20, 0)])
    x.connect("EXP", "OUT", {checks[0]["NAME"]: "X"})
    return x


UNKNOWN = "IIF(ISNULL({0}), 'Unknown', {0})"
BOTH = {"M_LABEL": "M_LABEL_IN", "LABEL": "LABEL_IN"}


@pytest.mark.parametrize(
    "join_type, checked, side",
    [
        ("Master Outer Join", "LABEL_IN", "detail"),  # keeps every detail row
        ("Detail Outer Join", "M_LABEL_IN", "master"),
    ],
)
def test_null_handling_on_the_kept_side(tmp_path, join_type, checked, side):
    x = joined(join_type, [port("X", "OUTPUT", expr=UNKNOWN.format(checked))], BOTH)
    other = "master" if side == "detail" else "detail"
    from_port = "LABEL" if side == "detail" else "M_LABEL"
    assert findings(tmp_path, x) == [
        f"WARN [m_test/EXP] handles NULLs in {checked} (from {from_port}), which come from the {side} side of JNR. "
        f"A {join_type} keeps every {side} row, so that join doesn't make them NULL; it is the {other} side that "
        "can be missing. The join may be the wrong way round."
    ]


@pytest.mark.parametrize(
    "join_type, checked",
    [
        ("Master Outer Join", "M_LABEL_IN"),  # the side that can be missing: handling NULLs is right
        ("Detail Outer Join", "LABEL_IN"),
        ("Normal Join", "LABEL_IN"),
        ("Full Outer Join", "LABEL_IN"),
    ],
)
def test_null_handling_where_the_join_can_make_nulls(tmp_path, join_type, checked):
    assert findings(tmp_path, joined(join_type, [port("X", "OUTPUT", expr=UNKNOWN.format(checked))], BOTH)) == []


def test_a_constant_input_default_counts_as_null_handling(tmp_path):
    x = joined("Master Outer Join", [port("X", "OUTPUT", expr="LABEL_IN")], BOTH)
    x.transformation("EXP2", "Expression", [port("X", "INPUT/OUTPUT", default="'none'")])
    x.connect("EXP", "EXP2", ["X"])
    assert findings(tmp_path, x) == [
        "WARN [m_test/EXP2] handles NULLs in X (from LABEL), which come from the detail side of JNR. A Master Outer "
        "Join keeps every detail row, so that join doesn't make them NULL; it is the master side that can be "
        "missing. The join may be the wrong way round."
    ]  # traced back through EXP's output X = LABEL_IN, the sorter and the renaming connector


def test_null_handling_further_up_a_chain_of_outer_joins(tmp_path):
    """Through a later outer join's side that can be missing, back to an earlier join's kept side."""
    x = joined("Master Outer Join", [port("X", "OUTPUT", expr="LABEL_IN")], BOTH)
    x.source("MORE", [("K", "number(p,s)", 9, 0)])
    x.source_qualifier("SQ_MORE", "MORE")
    x.transformation(
        "JNR2",
        "Joiner",
        [port("X", "INPUT/OUTPUT/MASTER"), port("K", "INPUT/OUTPUT", "decimal")],
        {"Join Type": "Master Outer Join", "Join Condition": "X = K"},
    )
    x.connect("EXP", "JNR2", ["X"])
    x.connect("SQ_MORE", "JNR2", ["K"])
    x.transformation("EXP2", "Expression", [port("X_IN", "INPUT"), port("Y", "OUTPUT", expr="ISNULL(X_IN)")])
    x.connect("JNR2", "EXP2", {"X": "X_IN"})
    assert [f.split(" which")[0] for f in findings(tmp_path, x)] == [
        "WARN [m_test/EXP2] handles NULLs in X_IN (from LABEL),"
    ]


# ------------------------------------------------------------ swapped wires


def wired(wires: dict[str, str]) -> Export:
    x = Export()
    x.source("ORDERS", [("ID", "number(p,s)", 9, 0), ("TOTAL", "number(p,s)", 9, 0)])
    x.source_qualifier("SQ_ORDERS", "ORDERS")
    x.transformation(
        "EXP",
        "Expression",
        [
            port("ID", "INPUT/OUTPUT", "decimal"),
            port("TOTAL", "INPUT", "decimal"),
            port("DOLLARS", "OUTPUT", "decimal", expr="TOTAL / 100"),
            port("CENTS", "OUTPUT", "decimal", expr="TOTAL"),
        ],
    )
    x.connect("SQ_ORDERS", "EXP", ["ID", "TOTAL"])
    x.target("OUT", [("ORDER_ID", "number(p,s)", 9, 0), ("DOLLARS", "number(p,s)", 9, 2), ("CENTS", "number(p,s)", 9, 0)])
    x.connect("EXP", "OUT", wires)
    return x


def test_swapped_wires(tmp_path):
    x = wired({"ID": "ORDER_ID", "DOLLARS": "CENTS", "CENTS": "DOLLARS"})
    assert findings(tmp_path, x) == [
        "WARN [m_test/OUT] wires from EXP look swapped: DOLLARS -> CENTS, CENTS -> DOLLARS. "
        "EXP also has output ports with the target names."
    ]  # ID -> ORDER_ID is a plain rename: EXP has no ORDER_ID port


def test_straight_wires_and_renames_are_fine(tmp_path):
    assert findings(tmp_path, wired({"ID": "ORDER_ID", "DOLLARS": "DOLLARS", "CENTS": "CENTS"})) == []


def test_renamed_output_into_a_column_named_like_another_port_is_fine(tmp_path):
    """EXP has TOTAL and a cleaned-up copy, DOLLARS; only the copy goes in as TOTAL."""
    x = Export()
    x.source("ORDERS", [("ID", "number(p,s)", 9, 0), ("TOTAL", "number(p,s)", 9, 0)])
    x.source_qualifier("SQ_ORDERS", "ORDERS")
    x.transformation(
        "EXP",
        "Expression",
        [port("ID", "INPUT/OUTPUT", "decimal"), port("TOTAL", "INPUT/OUTPUT", "decimal"), port("DOLLARS", "OUTPUT", "decimal", expr="TOTAL / 100")],
    )
    x.connect("SQ_ORDERS", "EXP", ["ID", "TOTAL"])
    x.target("OUT", [("ID", "number(p,s)", 9, 0), ("TOTAL", "number(p,s)", 9, 2)])
    x.connect("EXP", "OUT", {"ID": "ID", "DOLLARS": "TOTAL"})
    assert findings(tmp_path, x) == []


# ------------------------------------------------------------ overwritten variables


def variables(ports: list[dict]) -> Export:
    x = Export()
    x.source("EVENTS", [("CUSTOMER_ID", "varchar2", 10, 0), ("DAY", "date", 19, 0)])
    x.source_qualifier("SQ_EVENTS", "EVENTS")
    x.transformation("EXP", "Expression", [port("CUSTOMER_ID", "INPUT/OUTPUT"), port("DAY", "INPUT/OUTPUT", "date/time"), *ports])
    x.connect("SQ_EVENTS", "EXP", ["CUSTOMER_ID", "DAY"])
    x.target("OUT", [("N", "number(p,s)", 9, 0)])
    x.connect("EXP", "OUT", ["N"])
    return x


def test_variable_set_before_it_is_compared(tmp_path):
    x = variables(
        [
            port("v_PREV", "LOCAL VARIABLE", expr="CUSTOMER_ID"),
            port("v_SEQ", "LOCAL VARIABLE", "decimal", expr="IIF(v_PREV = CUSTOMER_ID, v_SEQ + 1, 1)"),
            port("N", "OUTPUT", "decimal", expr="v_SEQ"),
        ]
    )
    assert findings(tmp_path, x) == [
        "WARN [m_test/EXP] v_SEQ compares v_PREV with CUSTOMER_ID, but it was set to that port earlier on the same "
        "row (variables are evaluated in port order), so the comparison is always true, or NULL for a NULL port. "
        "To compare with the previous row, v_SEQ has to come before v_PREV."
    ]


def test_several_variables_set_before_they_are_compared(tmp_path):
    x = variables(
        [
            port("v_PREV_C", "LOCAL VARIABLE", expr="CUSTOMER_ID"),
            port("v_PREV_D", "LOCAL VARIABLE", "date/time", expr="DAY"),
            port("v_FIRST", "LOCAL VARIABLE", "decimal", expr="IIF(DAY = v_PREV_D AND v_PREV_C = CUSTOMER_ID, 0, 1)"),
            port("N", "OUTPUT", "decimal", expr="v_FIRST"),
        ]
    )
    (finding,) = findings(tmp_path, x)
    assert "v_FIRST compares v_PREV_D with DAY, v_PREV_C with CUSTOMER_ID, but each was set" in finding
    assert "the comparisons are always true" in finding


def test_compare_then_remember_is_fine(tmp_path):
    x = variables(
        [
            port("v_SEQ", "LOCAL VARIABLE", "decimal", expr="IIF(v_PREV = CUSTOMER_ID, v_SEQ + 1, 1)"),
            port("v_PREV", "LOCAL VARIABLE", expr="CUSTOMER_ID"),
            port("N", "OUTPUT", "decimal", expr="v_SEQ"),
        ]
    )
    assert findings(tmp_path, x) == []


# ------------------------------------------------------------ the sample export


def test_sample_export(sample_repo):
    found = {(f.mapping, f.instance, f.message.split(" ")[0]) for m in sample_repo.mappings for f in run_checks(m)}
    swapped = {i for _, i, w in found if w == "wires"}
    assert swapped == {"STG_ORDERS", "STG_PRODUCTS", "CUSTOMER_360", "PRODUCT_DAILY_PERFORMANCE"}  # analysis §0
    overwritten = {(m, i) for m, i, w in found if w.startswith("v_")}
    assert overwritten == {
        ("m_FL_JS_MARTS_CORE", "EXP_CUSTOMER_ORDER_NUM"),
        ("m_FL_JS_MARTS_ENRICHED", "EXP_CUSTOMER_ORDER_NUM"),
        ("m_FL_JS_MARTS_ENRICHED", "EXP_MARK_FIRST_CUSTOMER"),
    }
    # 8 of the 9 Master Outer joins; JNR_ADD_LOCATION_INFO's filter checks the side that can be missing
    joins = {
        f.message.split(" side of ")[1].split(".")[0]
        for m in sample_repo.mappings
        for f in run_checks(m)
        if f.message.startswith("handles NULLs")
    }
    assert joins == {
        "JNR_ADD_SUPPLY_COST", "JNR_ITEMS_SUPPLIES", "JNR_ORDERS_ITEMS_AGG", "JNR_CUSTOMERS_ORDERS",
        "JNR_ADD_CUSTOMERS", "JNR_ADD_LOCATIONS", "JNR_ADD_SUPPLIES", "JNR_CUSTOMERS",
    }  # fmt: skip
