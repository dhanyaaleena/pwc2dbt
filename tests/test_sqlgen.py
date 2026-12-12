"""sqlgen: small exports built in code, converted, and run in DuckDB."""

import re
from datetime import datetime
from decimal import Decimal

import pytest
from seeds import SEEDS, load_sources
from xmlfixture import Export, port

from pwc2dbt.expr import Unsupported, parse
from pwc2dbt.sqlexpr import ident, to_sql
from pwc2dbt.sqlgen import Resolver, dbt_resolver, generate_model

duckdb = pytest.importorskip("duckdb")

# Outside dbt: tables by their plain name, parameters as literals.
PLAIN = Resolver(relation=lambda t: ident(t.name), param=lambda p: "timestamp '2025-12-31 00:00:00'")

CUSTOMERS = [("ID", "number(p,s)", 10, 0), ("NAME", "varchar2", 50, 0), ("BALANCE", "number(p,s)", 12, 2)]
CUSTOMER_ROWS = "select * from (values (1, 'ann', 150.00), (2, 'bob', 20.50), (null, 'cy', null)) t(id, name, balance)"


def run(repo, target: str, tables: dict[str, str]):
    """Generate the model for `target`, run it in DuckDB over `tables` (name -> select), return rows and types."""
    model = generate_model(repo, repo.mappings[0], [target], PLAIN)
    con = duckdb.connect()
    for name, select in tables.items():
        con.execute(f"create table {name} as {select}")
    rel = con.sql(model.sql)
    return sorted(rel.fetchall(), key=str), dict(zip(rel.columns, map(str, rel.types))), model


def cte(sql: str, name: str) -> str:
    """The body of one CTE in a generated model."""
    return re.search(rf"^{name} as \((.*?)^\)", sql, re.S | re.M).group(1)


def customers_export() -> Export:
    x = Export()
    x.source("CUSTOMERS", CUSTOMERS)
    x.source_qualifier("SQ_CUSTOMERS", "CUSTOMERS")
    return x


# ------------------------------------------------------------ source qualifier + target


def test_source_qualifier_to_target_with_casts(tmp_path):
    x = customers_export()
    x.target(
        "DIM_CUSTOMERS",
        [
            ("CUSTOMER_ID", "number(p,s)", 9, 0),  # up to 9 digits: integer
            ("BIG_ID", "number", 15, 0),  # up to 18: bigint
            ("CUSTOMER_NAME", "varchar2", 50, 0),
            ("BALANCE", "number(p,s)", 12, 2),
            ("LOADED_AT", "date", 19, 0),  # not wired: null of the right type
        ],
    )
    x.connect("SQ_CUSTOMERS", "DIM_CUSTOMERS", {"ID": "CUSTOMER_ID", "NAME": "CUSTOMER_NAME", "BALANCE": "BALANCE"})
    x.connect("SQ_CUSTOMERS", "DIM_CUSTOMERS", {"ID": "BIG_ID"})
    rows, types, model = run(x.read(tmp_path), "DIM_CUSTOMERS", {"customers": CUSTOMER_ROWS})

    assert model.name == "dim_customers"
    assert types == {
        "customer_id": "INTEGER",
        "big_id": "BIGINT",
        "customer_name": "VARCHAR",
        "balance": "DECIMAL(12,2)",
        "loaded_at": "TIMESTAMP",
    }
    assert [r[:3] for r in rows] == [(1, 1, "ann"), (2, 2, "bob"), (None, None, "cy")]
    assert model.warnings == []


def test_dbt_resolver(tmp_path):
    x = customers_export()
    x.source("STG_THINGS", [("ID", "number(p,s)", 10, 0)], owner="STG", instance="STG_THINGS1")
    x.target("STG_THINGS", [("ID", "number(p,s)", 10, 0)])  # also a target in the export: ref()
    repo = x.read(tmp_path)
    relation = dbt_resolver(repo).relation
    assert relation(repo.sources[("DB_RAW", "CUSTOMERS")]) == "{{ source('raw', 'customers') }}"
    assert relation(repo.sources[("DB_RAW", "STG_THINGS")]) == "{{ ref('stg_things') }}"


def test_source_qualifier_distinct_and_overrides(tmp_path):
    x = Export()
    x.source("CUSTOMERS", CUSTOMERS)
    x.source_qualifier("SQ_CUSTOMERS", "CUSTOMERS", {"Select Distinct": "YES"})
    x.target("NAMES", [("NAME", "varchar2", 50, 0)])
    x.connect("SQ_CUSTOMERS", "NAMES", ["NAME"])
    rows, _, model = run(x.read(tmp_path), "NAMES", {"customers": CUSTOMER_ROWS + " union all select 9, 'ann', 1"})
    # distinct over the ports wired onward only (NAME), as PowerCenter's generated query does
    assert "select distinct\n        name\n    from customers" in model.sql
    assert rows == [("ann",), ("bob",), ("cy",)]

    x = Export()
    x.source("CUSTOMERS", CUSTOMERS)
    x.source_qualifier("SQ_CUSTOMERS", "CUSTOMERS", {"Sql Query": "select * from customers where id > 1"})
    x.target("NAMES", [("NAME", "varchar2", 50, 0)])
    x.connect("SQ_CUSTOMERS", "NAMES", ["NAME"])
    repo = x.read(tmp_path)
    with pytest.raises(Unsupported, match="Sql Query on SQ_CUSTOMERS"):
        generate_model(repo, repo.mappings[0], ["NAMES"], PLAIN)


# ------------------------------------------------------------ expression


def test_expression_outputs_and_passthrough(tmp_path):
    x = customers_export()
    x.transformation(
        "EXP_CUSTOMERS",
        "Expression",
        [
            port("ID", "INPUT/OUTPUT", "decimal"),
            port("NAME", "INPUT", "string"),
            port("BALANCE", "INPUT", "decimal"),
            port("NAME_UPPER", "OUTPUT", "string", expr="UPPER(NAME)"),
            port("BAND", "OUTPUT", "string", expr="IIF(BALANCE >= 100, 'HIGH', 'LOW')"),
            port("UNUSED", "OUTPUT", "string", expr="SOUNDEX(NAME)"),  # unsupported, but not wired anywhere
        ],
    )
    x.connect("SQ_CUSTOMERS", "EXP_CUSTOMERS", ["ID", "NAME", "BALANCE"])
    x.target("DIM", [("CUSTOMER_ID", "number(p,s)", 10, 0), ("NAME", "varchar2", 50, 0), ("BAND", "varchar2", 10, 0)])
    x.connect("EXP_CUSTOMERS", "DIM", {"ID": "CUSTOMER_ID", "NAME_UPPER": "NAME", "BAND": "BAND"})
    rows, _, model = run(x.read(tmp_path), "DIM", {"customers": CUSTOMER_ROWS})

    assert rows == [(1, "ANN", "HIGH"), (2, "BOB", "LOW"), (None, "CY", "LOW")]  # NULL balance: else branch
    assert "unused" not in model.sql and "soundex" not in model.sql


def test_wires_are_followed_literally(tmp_path):
    """A swapped wire comes through as is: the converter doesn't second-guess the mapping."""
    x = customers_export()
    x.target("DIM", [("ID", "varchar2", 50, 0), ("NAME", "varchar2", 50, 0)])
    x.connect("SQ_CUSTOMERS", "DIM", {"ID": "NAME", "NAME": "ID"})
    rows, _, _ = run(x.read(tmp_path), "DIM", {"customers": CUSTOMER_ROWS})
    assert ("ann", "1") in rows


def variables_export(ports: list[dict]) -> Export:
    x = Export()
    x.source("EVENTS", [("CUSTOMER_ID", "number(p,s)", 10, 0), ("AMOUNT", "number(p,s)", 10, 0)])
    x.source_qualifier("SQ_EVENTS", "EVENTS")
    x.transformation("EXP_VARS", "Expression", [port("CUSTOMER_ID", "INPUT/OUTPUT", "decimal"), port("AMOUNT", "INPUT", "decimal"), *ports])
    x.connect("SQ_EVENTS", "EXP_VARS", ["CUSTOMER_ID", "AMOUNT"])
    outputs = [p["NAME"] for p in ports if p["PORTTYPE"] == "OUTPUT"]
    x.target("OUT", [("CUSTOMER_ID", "number(p,s)", 10, 0)] + [(o, "number(p,s)", 10, 0) for o in outputs])
    x.connect("EXP_VARS", "OUT", ["CUSTOMER_ID", *outputs])
    return x


EVENT_ROWS = "select * from (values (1, 10), (1, 20), (2, 5)) t(customer_id, amount)"


def test_earlier_variables_are_inlined(tmp_path):
    x = variables_export(
        [
            port("v_DOUBLE", "LOCAL VARIABLE", "decimal", expr="AMOUNT * 2"),
            port("v_PLUS", "LOCAL VARIABLE", "decimal", expr="v_DOUBLE + 1"),
            port("DOUBLE_AMOUNT", "OUTPUT", "decimal", expr="v_DOUBLE"),
            port("PLUS_ONE", "OUTPUT", "decimal", expr="v_PLUS"),
        ]
    )
    rows, _, model = run(x.read(tmp_path), "OUT", {"events": EVENT_ROWS})
    assert rows == [(1, 20, 21), (1, 40, 41), (2, 10, 11)]
    assert "((sq_events.amount * 2) + 1) as plus_one" in model.sql
    assert model.warnings == []


def test_previous_row_variable_is_null_with_warning(tmp_path):
    """The sample's order-sequence pattern, but with no Sorter upstream there's no row order to count
    in. v_PREV is assigned before it's compared, so the comparison is always true (kept literally);
    v_SEQ + 1 needs the previous row: NULL + warning."""
    x = variables_export(
        [
            port("v_PREV", "LOCAL VARIABLE", "decimal", expr="CUSTOMER_ID"),
            port("v_SEQ", "LOCAL VARIABLE", "decimal", expr="IIF(v_PREV = CUSTOMER_ID, v_SEQ + 1, 1)"),
            port("SEQ", "OUTPUT", "decimal", expr="v_SEQ"),
        ]
    )
    rows, _, model = run(x.read(tmp_path), "OUT", {"events": EVENT_ROWS})
    assert rows == [(1, None), (1, None), (2, None)]
    assert "(sq_events.customer_id = sq_events.customer_id)" in model.sql
    assert "null /* TODO(pwc2dbt): previous-row value of v_SEQ */" in model.sql
    assert [w.message for w in model.warnings] == [
        "v_SEQ reads v_SEQ from the previous row; not translated, it is NULL in the SQL"
    ]
    assert str(model.warnings[0]).startswith("WARN [m_test/EXP_VARS] ")


def test_later_variable_is_previous_row(tmp_path):
    x = variables_export(
        [
            port("v_A", "LOCAL VARIABLE", "decimal", expr="v_B"),
            port("v_B", "LOCAL VARIABLE", "decimal", expr="AMOUNT"),
            port("A", "OUTPUT", "decimal", expr="v_A"),
            port("B", "OUTPUT", "decimal", expr="v_B"),  # outputs see the current row's value
        ]
    )
    rows, _, model = run(x.read(tmp_path), "OUT", {"events": EVENT_ROWS})
    assert rows == [(1, None, 10), (1, None, 20), (2, None, 5)]
    assert [w.message for w in model.warnings] == ["v_A reads v_B from the previous row; not translated, it is NULL in the SQL"]


# ------------------------------------------------------------ counters after a sorter

ROWS_TO_COUNT = """select * from (values
    (1, 'b', 1, 'x'), (2, 'A', 1, 'x'), (3, 'a', 0, 'x'), (4, null, 1, null), (5, 'B', 1, 'x'), (6, 'c', null, 'x'), (7, 'C', 1, 'x')
) t(id, key, flag, name)"""


def counter_export(variables: list[dict], sort_keys: dict[str, str], sorter_attrs: dict | None = None, name_default=None) -> Export:
    """SQ -> SRT (sort keys: port -> direction) -> EXP_SEQ (variables, output SEQ = v_SEQ) -> OUT(ID, SEQ)."""
    x = Export()
    x.source("EVENTS", [("ID", "number(p,s)", 10, 0), ("KEY", "varchar2", 10, 0), ("FLAG", "number(p,s)", 1, 0), ("NAME", "varchar2", 10, 0)])
    x.source_qualifier("SQ_EVENTS", "EVENTS")
    ports = [port("ID", "INPUT/OUTPUT", "decimal"), port("KEY"), port("FLAG", "INPUT/OUTPUT", "decimal"), port("NAME")]
    for p in ports:
        if p["NAME"] in sort_keys:
            p["ISSORTKEY"], p["SORTDIRECTION"] = "YES", sort_keys[p["NAME"]]
    x.transformation("SRT", "Sorter", ports, {"Case Sensitive": "YES", "Null Treated Low": "NO", "Distinct": "NO", **(sorter_attrs or {})})
    x.connect("SQ_EVENTS", "SRT", ["ID", "KEY", "FLAG", "NAME"])
    x.transformation(
        "EXP_SEQ",
        "Expression",
        [
            port("ID", "INPUT/OUTPUT", "decimal"),
            port("KEY", "INPUT"),
            port("FLAG", "INPUT", "decimal"),
            port("NAME", "INPUT", default=name_default),
            *variables,
            port("SEQ", "OUTPUT", "decimal", expr="v_SEQ"),
        ],
    )
    x.connect("SRT", "EXP_SEQ", ["ID", "KEY", "FLAG", "NAME"])
    x.target("OUT", [("ID", "number(p,s)", 10, 0), ("SEQ", "number(p,s)", 10, 0)])
    x.connect("EXP_SEQ", "OUT", ["ID", "SEQ"])
    return x


# The sample's pattern: v_PREV is set before the comparison, so it only resets on a NULL key.
SAMPLE_COUNTER = [
    port("v_PREV", "LOCAL VARIABLE", "string", expr="KEY"),
    port("v_SEQ", "LOCAL VARIABLE", "decimal", expr="IIF(v_PREV = KEY, v_SEQ + 1, 1)"),
]


@pytest.mark.parametrize(
    "attrs, direction, order",
    [
        # Case Sensitive = NO: 'A'/'a' sort together (ties by byte order); Null Treated Low: NULL first
        ({"Case Sensitive": "NO", "Null Treated Low": "YES"}, "ASCENDING", [4, 2, 3, 5, 1, 7, 6]),
        # case-sensitive, byte order: upper case first; nulls high: NULL last
        ({"Case Sensitive": "YES", "Null Treated Low": "NO"}, "ASCENDING", [2, 5, 7, 3, 1, 6, 4]),
        # descending with nulls low: NULL is the lowest value, so last
        ({"Case Sensitive": "YES", "Null Treated Low": "YES"}, "DESCENDING", [6, 1, 3, 7, 5, 2, 4]),
        ({"Case Sensitive": "NO", "Null Treated Low": "NO"}, "DESCENDING", [4, 6, 7, 1, 5, 3, 2]),
    ],
)
def test_counter_follows_the_sorter_order(tmp_path, attrs, direction, order):
    rows, _, model = run(counter_export(SAMPLE_COUNTER, {"KEY": direction}, attrs).read(tmp_path), "OUT", {"events": ROWS_TO_COUNT})
    # Counts up in sort order and starts again at 1 after the NULL key (NULL = NULL is not TRUE).
    expected, seq = {}, 0
    for id_ in order:
        seq = 1 if id_ == 4 else seq + 1
        expected[id_] = seq
    assert dict(rows) == expected
    assert model.warnings == []


def test_counter_resets_where_the_condition_is_not_true(tmp_path):
    variables = [port("v_SEQ", "LOCAL VARIABLE", "decimal", expr="IIF(FLAG = 1, v_SEQ + 1, 1)")]
    x = counter_export(variables, {"ID": "ASCENDING"}, name_default="ERROR('Transformation Error')")
    rows, _, model = run(x.read(tmp_path), "OUT", {"events": ROWS_TO_COUNT})
    assert rows == [
        (1, 1),  # first row: the variable starts at 0, so 0 + 1
        (2, 2),
        (3, 1),  # FLAG 0: reset
        # 4 has a NULL NAME (input default ERROR): skipped before it is counted
        (5, 2),
        (6, 1),  # FLAG NULL: the IIF condition is not TRUE, so reset
        (7, 2),
    ]
    groups = cte(model.sql, "exp_seq__groups")
    assert "where srt.name is not null" in groups  # the filter sits before the window
    assert "row_number() over (partition by exp_seq__groups.pwc2dbt_grp_v_seq order by exp_seq__groups.pwc2dbt_seq) as seq" in model.sql
    assert [w.message for w in model.warnings] == [
        "rows with a NULL NAME are skipped (input default ERROR); PowerCenter logs them as errors"
    ]  # once, although the inputs are read twice


def test_counter_whose_condition_reads_the_previous_row_is_not_recognised(tmp_path):
    """The correct PowerCenter pattern (compare first, then remember) is not the one we recognise."""
    variables = [
        port("v_SEQ", "LOCAL VARIABLE", "decimal", expr="IIF(v_PREV = KEY, v_SEQ + 1, 1)"),
        port("v_PREV", "LOCAL VARIABLE", "string", expr="KEY"),
    ]
    rows, _, model = run(counter_export(variables, {"KEY": "ASCENDING"}).read(tmp_path), "OUT", {"events": ROWS_TO_COUNT})
    assert {seq for _, seq in rows} == {1}  # NULL = KEY is not TRUE, so the IIF always gives 1
    assert "__groups" not in model.sql
    assert [w.message for w in model.warnings] == [
        "v_SEQ reads v_PREV from the previous row; not translated, it is NULL in the SQL",
        "v_SEQ reads v_SEQ from the previous row; not translated, it is NULL in the SQL",
    ]


def test_counter_after_a_distinct_sorter_is_unsupported(tmp_path):
    x = counter_export(SAMPLE_COUNTER, {"KEY": "ASCENDING"}, {"Distinct": "YES"})
    repo = x.read(tmp_path)
    with pytest.raises(Unsupported, match="a counter after the distinct sorter SRT"):
        generate_model(repo, repo.mappings[0], ["OUT"], PLAIN)


def test_integer_targets_round_half_away_from_zero(tmp_path):
    """Oracle NUMBER(p,0) rounds 4.5 to 5; DuckDB's cast from double would give 4 (half to even)."""
    x = Export()
    x.source("ORDERS", [("ID", "number(p,s)", 9, 0), ("TAX_CENTS", "number", 15, 0)])
    x.source_qualifier("SQ_ORDERS", "ORDERS")
    x.transformation(
        "EXP_ORDERS",
        "Expression",
        [
            port("ID", "INPUT/OUTPUT", "integer"),
            port("TAX_CENTS", "INPUT", "decimal"),
            port("TAX_DOLLARS", "OUTPUT", "decimal", expr="TAX_CENTS / 100"),  # a double in DuckDB
        ],
    )
    x.connect("SQ_ORDERS", "EXP_ORDERS", ["ID", "TAX_CENTS"])
    x.target("OUT", [("ID", "number(p,s)", 9, 0), ("TAX", "number", 15, 0), ("TAX_EXACT", "number(p,s)", 12, 2)])
    x.connect("EXP_ORDERS", "OUT", {"ID": "ID", "TAX_DOLLARS": "TAX"})
    x.connect("EXP_ORDERS", "OUT", {"TAX_DOLLARS": "TAX_EXACT"})
    orders = "select * from (values (1, 450), (2, 550), (3, -450), (4, 250), (5, 449)) t(id, tax_cents)"
    rows, types, model = run(x.read(tmp_path), "OUT", {"orders": orders})

    assert [(r[0], r[1]) for r in rows] == [(1, 5), (2, 6), (3, -5), (4, 3), (5, 4)]
    assert types["tax"] == "BIGINT"
    assert "cast(round(exp_orders.tax_dollars) as bigint) as tax" in model.sql
    assert "cast(exp_orders.id as integer) as id" in model.sql  # integer port: plain cast
    assert "cast(exp_orders.tax_dollars as decimal(12,2)) as tax_exact" in model.sql  # double -> decimal already rounds half away from zero


def two_instances_export() -> Export:
    """Rich customers into DIM, every customer into DIM1: two instances of the target table DIM."""
    x = customers_export()
    ports = [port("ID", "INPUT/OUTPUT", "decimal"), port("NAME"), port("BALANCE", "INPUT/OUTPUT", "decimal")]
    x.transformation("FIL_RICH", "Filter", ports, {"Filter Condition": "BALANCE > 100"})
    x.connect("SQ_CUSTOMERS", "FIL_RICH", ["ID", "NAME", "BALANCE"])
    x.target("DIM", [("ID", "number(p,s)", 9, 0), ("NAME", "varchar2", 50, 0)])
    x.connect("FIL_RICH", "DIM", ["ID", "NAME"])
    x.target_instance("DIM", "DIM1")
    x.connect("SQ_CUSTOMERS", "DIM1", ["ID", "NAME"])
    return x


def test_two_instances_of_one_target_load_both_sets_of_rows(tmp_path):
    repo = two_instances_export().read(tmp_path)
    model = generate_model(repo, repo.mappings[0], ["DIM", "DIM1"], PLAIN)
    con = duckdb.connect()
    con.execute(f"create table customers as {CUSTOMER_ROWS}")
    rows = sorted(con.sql(model.sql).fetchall(), key=str)
    assert rows == [(1, "ann"), (1, "ann"), (2, "bob"), (None, "cy")]
    assert model.name == "dim"
    assert "\nfrom fil_rich\n\nunion all\n\nselect\n" in model.sql


# ------------------------------------------------------------ joiner

JOIN_TABLES = {
    # each side: a match (1), a key only it has (2 / 3), and a NULL key
    "masters": "select * from (values (1, 'm1'), (2, 'm2 only'), (null, 'm null')) t(k, label)",
    "details": "select * from (values (1, 'd1'), (3, 'd3 only'), (null, 'd null')) t(k, label)",
}


def joiner_export(join_type: str = "Normal Join", condition: str = "M_K = K", key_default: str | None = None, attributes=None) -> Export:
    x = Export()
    x.source("MASTERS", [("K", "number(p,s)", 9, 0), ("LABEL", "varchar2", 20, 0)])
    x.source("DETAILS", [("K", "number(p,s)", 9, 0), ("LABEL", "varchar2", 20, 0)])
    x.source_qualifier("SQ_MASTERS", "MASTERS")
    x.source_qualifier("SQ_DETAILS", "DETAILS")
    x.transformation(
        "JNR",
        "Joiner",
        [
            port("M_K", "INPUT/OUTPUT/MASTER", "decimal", default=key_default),
            port("M_LABEL", "INPUT/OUTPUT/MASTER", "string"),
            port("K", "INPUT/OUTPUT", "decimal", default=key_default),
            port("LABEL", "INPUT/OUTPUT", "string"),
        ],
        {"Join Type": join_type, "Join Condition": condition, **(attributes or {})},
    )
    x.connect("SQ_MASTERS", "JNR", {"K": "M_K", "LABEL": "M_LABEL"})
    x.connect("SQ_DETAILS", "JNR", ["K", "LABEL"])
    x.target("OUT", [("MASTER_LABEL", "varchar2", 20, 0), ("DETAIL_LABEL", "varchar2", 20, 0)])
    x.connect("JNR", "OUT", {"M_LABEL": "MASTER_LABEL", "LABEL": "DETAIL_LABEL"})
    return x


@pytest.mark.parametrize(
    "join_type, survivors",
    [
        ("Normal Join", {("m1", "d1")}),
        # Master Outer keeps every DETAIL row; unmatched masters are dropped
        ("Master Outer Join", {("m1", "d1"), (None, "d3 only"), (None, "d null")}),
        # Detail Outer keeps every MASTER row; unmatched details are dropped
        ("Detail Outer Join", {("m1", "d1"), ("m2 only", None), ("m null", None)}),
        ("Full Outer Join", {("m1", "d1"), ("m2 only", None), ("m null", None), (None, "d3 only"), (None, "d null")}),
    ],
)
def test_join_types_keep_the_right_rows(tmp_path, join_type, survivors):
    rows, _, _ = run(joiner_export(join_type).read(tmp_path), "OUT", JOIN_TABLES)
    assert len(rows) == len(survivors)  # no duplicates, and the NULL keys never matched each other
    assert set(rows) == survivors


def test_master_outer_sql_shape(tmp_path):
    _, _, model = run(joiner_export("Master Outer Join").read(tmp_path), "OUT", JOIN_TABLES)
    assert (
        "    from sq_details as detail\n"
        "    left join sq_masters as master\n"
        "        on master.k = detail.k"
    ) in model.sql


def test_constant_default_lets_null_keys_join(tmp_path):
    """The PowerCenter docs' way to join NULL keys: a default value on the key ports."""
    rows, _, _ = run(joiner_export(key_default="0").read(tmp_path), "OUT", JOIN_TABLES)
    assert set(rows) == {("m1", "d1"), ("m null", "d null")}


def test_default_applies_to_inputs_not_to_rows_the_outer_join_adds(tmp_path):
    """A default replaces a NULL input value. A detail row with no master still gets NULL master ports."""
    x = joiner_export("Master Outer Join")
    x.mapping.find("TRANSFORMATION[@NAME='JNR']/TRANSFORMFIELD[@NAME='M_LABEL']").set("DEFAULTVALUE", "'UNKNOWN'")
    rows, _, model = run(x.read(tmp_path), "OUT", JOIN_TABLES)
    assert set(rows) == {("m1", "d1"), (None, "d3 only"), (None, "d null")}
    assert "left join (select sq_masters.k as m_k, coalesce(sq_masters.label, 'UNKNOWN') as m_label from sq_masters) as master" in model.sql


def test_default_on_the_master_side_fills_a_null_input(tmp_path):
    x = joiner_export("Master Outer Join")
    x.mapping.find("TRANSFORMATION[@NAME='JNR']/TRANSFORMFIELD[@NAME='M_LABEL']").set("DEFAULTVALUE", "'UNKNOWN'")
    tables = {**JOIN_TABLES, "masters": "select * from (values (1, null)) t(k, label)"}
    rows, _, _ = run(x.read(tmp_path), "OUT", tables)
    assert ("UNKNOWN", "d1") in rows and (None, "d3 only") in rows


def test_case_insensitive_join_and_several_conditions(tmp_path):
    x = joiner_export(condition="M_LABEL = LABEL AND M_K = K", attributes={"Case Sensitive String Comparison": "NO"})
    tables = {
        "masters": "select * from (values (1, 'Ann'), (2, 'Bob')) t(k, label)",
        "details": "select * from (values (1, 'ANN'), (9, 'bob')) t(k, label)",
    }
    rows, _, model = run(x.read(tmp_path), "OUT", tables)
    assert rows == [("Ann", "ANN")]  # Bob/bob differs on the second condition
    assert "on lower(master.label) = lower(detail.label)\n        and master.k = detail.k" in model.sql


@pytest.mark.parametrize(
    "condition, message",
    [
        ("M_K > K", "must be port = port"),
        ("M_K = K OR M_LABEL = LABEL", "must be port = port"),
        ("M_K = M_LABEL", "compares two master ports"),
        ("M_K = NOPE", "unknown port NOPE"),
    ],
)
def test_unsupported_join_conditions(tmp_path, condition, message):
    repo = joiner_export(condition=condition).read(tmp_path)
    with pytest.raises(Unsupported, match=message):
        generate_model(repo, repo.mappings[0], ["OUT"], PLAIN)


# ------------------------------------------------------------ sorter, router, union

NUM_ROWS = {"nums": "select * from (values (1, 12), (2, 7), (3, 1), (4, null)) t(id, x)"}


def router_union_export(default_connected: bool) -> Export:
    """SQ -> SRT -> RTR (G_BIG: X >= 10, G_MID: X >= 5, DEFAULT1) -> UN -> OUT.

    X = 12 matches both groups, X = 1 matches neither, X = NULL makes both conditions NULL."""
    x = Export()
    x.source("NUMS", [("ID", "number(p,s)", 9, 0), ("X", "number(p,s)", 9, 0)])
    x.source_qualifier("SQ_NUMS", "NUMS")
    x.transformation("SRT_NUMS", "Sorter", [port("ID", "INPUT/OUTPUT", "decimal"), port("X", "INPUT/OUTPUT", "decimal")], {"Distinct": "NO"})
    x.connect("SQ_NUMS", "SRT_NUMS", ["ID", "X"])
    x.transformation(
        "RTR",
        "Router",
        [
            port("ID", "INPUT", "decimal", group="INPUT"),
            port("X", "INPUT", "decimal", group="INPUT"),
            *[
                port(f"{name}{n}", "OUTPUT", "decimal", group=group, ref_field=name)
                for n, group in ((1, "G_BIG"), (2, "G_MID"), (3, "DEFAULT1"))
                for name in ("ID", "X")
            ],
        ],
        groups=[("INPUT", "INPUT", None), ("G_BIG", "OUTPUT", "X >= 10"), ("G_MID", "OUTPUT", "X >= 5\r\n"), ("DEFAULT1", "OUTPUT/DEFAULT", None)],
    )
    x.connect("SRT_NUMS", "RTR", ["ID", "X"])
    branches = ("BIG", "MID", "DEF")
    x.transformation(
        "UN",
        "Custom Transformation",
        [port("ID", "OUTPUT", "decimal", group="OUTPUT"), port("X", "OUTPUT", "decimal", group="OUTPUT")]
        + [port(f"{name}_{b}", "INPUT", "decimal", group=b) for b in branches for name in ("ID", "X")],
        {"Module Identifier": "pmuniontrans"},
        groups=[("OUTPUT", "OUTPUT", None)] + [(b, "INPUT", None) for b in branches],
        dependencies=[(f"{name}_{b}", name) for b in branches for name in ("ID", "X")],
    )
    x.connect("RTR", "UN", {"ID1": "ID_BIG", "X1": "X_BIG", "ID2": "ID_MID", "X2": "X_MID"})
    if default_connected:
        x.connect("RTR", "UN", {"ID3": "ID_DEF", "X3": "X_DEF"})
    x.target("OUT", [("ID", "number(p,s)", 9, 0), ("X", "number(p,s)", 9, 0)])
    x.connect("UN", "OUT", ["ID", "X"])
    return x


def test_row_matching_two_groups_comes_out_twice(tmp_path):
    rows, _, _ = run(router_union_export(default_connected=False).read(tmp_path), "OUT", NUM_ROWS)
    assert rows == [(1, 12), (1, 12), (2, 7)]


def test_unconnected_default_group_drops_rows(tmp_path):
    rows, _, model = run(router_union_export(default_connected=False).read(tmp_path), "OUT", NUM_ROWS)
    ids = [r[0] for r in rows]
    assert 3 not in ids  # matched no group, and the default group goes nowhere
    assert 4 not in ids  # NULL condition: not TRUE for any group, so it goes nowhere either
    assert "rtr__default1" not in model.sql
    assert [str(w) for w in model.warnings] == ["WARN [m_test/RTR] group DEFAULT1 is not connected; its rows are dropped"]


def test_connected_default_group_gets_unmatched_and_null_rows(tmp_path):
    rows, _, model = run(router_union_export(default_connected=True).read(tmp_path), "OUT", NUM_ROWS)
    assert rows == [(1, 12), (1, 12), (2, 7), (3, 1), (4, None)]  # the NULL row goes to default only, once
    assert cte(model.sql, "rtr__g_big").rstrip().endswith("where (srt_nums.x >= 10)")
    assert cte(model.sql, "rtr__default1").rstrip().endswith(
        "where not (coalesce((srt_nums.x >= 10), false) or coalesce((srt_nums.x >= 5), false))"
    )
    assert model.warnings == []


def test_union_maps_inputs_by_field_dependency(tmp_path):
    _, _, model = run(router_union_export(default_connected=True).read(tmp_path), "OUT", NUM_ROWS)
    union = cte(model.sql, "un")
    assert union.count("union all") == 2
    assert "rtr__g_mid.id2 as id,\n        rtr__g_mid.x2 as x\n    from rtr__g_mid" in union


def test_sorter_passes_rows_through_and_distinct_compares_all_ports(tmp_path):
    def export(distinct: str) -> Export:
        x = customers_export()
        x.transformation(
            "SRT",
            "Sorter",
            [port("ID", "INPUT/OUTPUT", "decimal"), port("NAME", "INPUT/OUTPUT", "string"), port("BALANCE", "INPUT/OUTPUT", "decimal")],
            {"Distinct": distinct},
        )
        x.connect("SQ_CUSTOMERS", "SRT", ["ID", "NAME", "BALANCE"])
        x.target("NAMES", [("NAME", "varchar2", 50, 0)])
        x.connect("SRT", "NAMES", ["NAME"])
        return x

    dupes = {"customers": CUSTOMER_ROWS + " union all select 1, 'ann', 150 union all select 9, 'ann', 1"}
    rows, _, _ = run(export("NO").read(tmp_path), "NAMES", dupes)
    assert rows == [("ann",), ("ann",), ("ann",), ("bob",), ("cy",)]
    rows, _, model = run(export("YES").read(tmp_path), "NAMES", dupes)
    assert rows == [("ann",), ("ann",), ("bob",), ("cy",)]  # (1, ann, 150) twice -> once; (9, ann, 1) differs
    assert "select distinct" in cte(model.sql, "srt")


# ------------------------------------------------------------ aggregator

ORDERS = [("ORDER_ID", "varchar2", 36, 0), ("CUSTOMER_ID", "varchar2", 36, 0), ("STATUS", "varchar2", 10, 0), ("AMOUNT", "number(p,s)", 12, 2)]
ORDER_ROWS = """select * from (values
    ('o1', 'c1', 'LOW', 10.50), ('o2', 'c1', 'HIGH', 20.00), ('o3', 'c1', 'HIGH', null),
    ('o4', 'c2', 'LOW', 5.00), ('o6', 'c2', null, 100.00),
    ('o5', null, 'HIGH', 7.00),
    ('o7', 'c3', 'LOW', null)
) t(order_id, customer_id, status, amount)"""


def aggregator_export(ports: list[dict], wired_out: list[str], target_columns: list[tuple]) -> Export:
    x = Export()
    x.source("ORDERS", ORDERS)
    x.source_qualifier("SQ_ORDERS", "ORDERS")
    x.transformation("AGG", "Aggregator", ports, {"Sorted Input": "NO"})
    x.connect("SQ_ORDERS", "AGG", [p["NAME"] for p in ports if p["PORTTYPE"] != "OUTPUT"])  # every input, same name
    x.target("OUT", target_columns)
    x.connect("AGG", "OUT", wired_out)
    return x


def agg_port(name, expr, datatype="decimal", group_by=False):
    p = port(name, "INPUT/OUTPUT" if group_by else "OUTPUT", datatype, expr=expr, default=None if group_by else "ERROR('transformation error')")
    if group_by:
        p["EXPRESSIONTYPE"] = "GROUPBY"
    return p


INPUTS = [
    port("ORDER_ID", "INPUT"),
    port("STATUS", "INPUT", default="ERROR('Transformation Error')"),  # NULL status: row skipped before grouping
    port("AMOUNT", "INPUT", "decimal", precision=12, scale=2),
]


def test_aggregator_groups_and_aggregates(tmp_path):
    x = aggregator_export(
        [
            agg_port("CUSTOMER_ID", "CUSTOMER_ID", "string", group_by=True),
            agg_port("ORDER_COUNT", "COUNT(*)", "integer"),
            agg_port("AMOUNT_COUNT", "COUNT(AMOUNT)", "integer"),
            agg_port("TOTAL", "SUM(AMOUNT)"),
            agg_port("MAX_AMOUNT", "MAX(AMOUNT)"),
            agg_port("HIGH_ORDERS", "SUM(IIF(STATUS = 'HIGH', 1, 0))", "integer"),
            *INPUTS,
        ],
        ["CUSTOMER_ID", "ORDER_COUNT", "AMOUNT_COUNT", "TOTAL", "MAX_AMOUNT", "HIGH_ORDERS"],
        [
            ("CUSTOMER_ID", "varchar2", 36, 0),
            ("ORDER_COUNT", "number(p,s)", 9, 0),
            ("AMOUNT_COUNT", "number(p,s)", 9, 0),
            ("TOTAL", "number(p,s)", 12, 2),
            ("MAX_AMOUNT", "number(p,s)", 12, 2),
            ("HIGH_ORDERS", "number(p,s)", 9, 0),
        ],
    )
    rows, _, model = run(x.read(tmp_path), "OUT", {"orders": ORDER_ROWS})
    assert rows == [
        ("c1", 3, 2, Decimal("30.50"), Decimal("20.00"), 2),  # COUNT(*) counts the NULL amount, COUNT(AMOUNT) doesn't
        ("c2", 1, 1, Decimal("5.00"), Decimal("5.00"), 0),  # o6 (NULL status) is skipped before the aggregate
        ("c3", 1, 0, None, None, 0),  # only NULL amounts: SUM and MAX are NULL
        (None, 1, 1, Decimal("7.00"), Decimal("7.00"), 1),  # NULL keys form one group
    ]
    agg = cte(model.sql, "agg")
    assert agg.rstrip().endswith("where sq_orders.status is not null\n    group by sq_orders.customer_id")
    assert "count(*) as order_count" in agg
    assert [str(w) for w in model.warnings] == [
        "WARN [m_test/AGG] rows with a NULL STATUS are skipped (input default ERROR); PowerCenter logs them as errors"
    ]


def test_aggregator_with_two_group_by_ports(tmp_path):
    x = aggregator_export(
        [
            agg_port("CUSTOMER_ID", "CUSTOMER_ID", "string", group_by=True),
            agg_port("STATUS", "STATUS", "string", group_by=True),
            agg_port("ORDER_COUNT", "COUNT(ORDER_ID)", "integer"),
            port("ORDER_ID", "INPUT"),
            port("AMOUNT", "INPUT", "decimal"),  # wired in, unused: fine
        ],
        ["CUSTOMER_ID", "STATUS", "ORDER_COUNT"],
        [("CUSTOMER_ID", "varchar2", 36, 0), ("STATUS", "varchar2", 10, 0), ("ORDER_COUNT", "number(p,s)", 9, 0)],
    )
    rows, _, model = run(x.read(tmp_path), "OUT", {"orders": ORDER_ROWS})
    assert rows == [
        ("c1", "HIGH", 2), ("c1", "LOW", 1), ("c2", "LOW", 1), ("c2", None, 1), ("c3", "LOW", 1), (None, "HIGH", 1)
    ]  # fmt: skip
    assert "group by sq_orders.customer_id, sq_orders.status" in model.sql


@pytest.mark.parametrize(
    "extra, message",
    [
        # an input/output port that isn't grouped: PowerCenter would return the last row's value
        ([port("STATUS", "INPUT/OUTPUT")], "port STATUS is neither grouped nor aggregated"),
        ([agg_port("X", "AMOUNT + SUM(AMOUNT)")], r"port X is neither grouped nor aggregated \(AMOUNT\)"),
        ([agg_port("X", "SUM(MAX(AMOUNT))")], "nested aggregate in X"),
    ],
)
def test_aggregator_unsupported_ports(tmp_path, extra, message):
    ports = [agg_port("CUSTOMER_ID", "CUSTOMER_ID", "string", group_by=True), port("AMOUNT", "INPUT", "decimal"), *extra]
    x = aggregator_export(ports, ["CUSTOMER_ID", extra[0]["NAME"]], [("CUSTOMER_ID", "varchar2", 36, 0), (extra[0]["NAME"], "varchar2", 36, 0)])
    repo = x.read(tmp_path)
    with pytest.raises(Unsupported, match=message):
        generate_model(repo, repo.mappings[0], ["OUT"], PLAIN)


def test_aggregator_needs_a_group_by_port(tmp_path):
    x = aggregator_export([agg_port("N", "COUNT(*)", "integer"), port("AMOUNT", "INPUT", "decimal")], ["N"], [("N", "number(p,s)", 9, 0)])
    repo = x.read(tmp_path)
    with pytest.raises(Unsupported, match="aggregator AGG has no group-by ports"):
        generate_model(repo, repo.mappings[0], ["OUT"], PLAIN)


def test_aggregate_function_outside_an_aggregator(tmp_path):
    x = customers_export()
    x.transformation("EXP", "Expression", [port("ID", "INPUT/OUTPUT", "decimal"), port("X", "OUTPUT", "decimal", expr="SUM(ID)")])
    x.connect("SQ_CUSTOMERS", "EXP", ["ID"])
    x.target("DIM", [("X", "number(p,s)", 10, 0)])
    x.connect("EXP", "DIM", ["X"])
    repo = x.read(tmp_path)
    with pytest.raises(Unsupported, match="aggregate function SUM outside an Aggregator"):
        generate_model(repo, repo.mappings[0], ["DIM"], PLAIN)


# ------------------------------------------------------------ input defaults


def defaults_export() -> Export:
    x = customers_export()
    x.transformation(
        "EXP_CLEAN",
        "Expression",
        [
            port("ID", "INPUT/OUTPUT", "decimal", default="ERROR('Transformation Error')"),
            port("NAME", "INPUT/OUTPUT", "string", default="NULL"),
            port("BALANCE", "INPUT/OUTPUT", "decimal", default="0"),
        ],
    )
    x.connect("SQ_CUSTOMERS", "EXP_CLEAN", ["ID", "NAME", "BALANCE"])
    x.transformation(
        "EXP_NEXT",
        "Expression",
        [
            port("ID", "INPUT/OUTPUT", "decimal"),
            port("NAME", "INPUT/OUTPUT", "string"),
            port("BALANCE", "INPUT/OUTPUT", "decimal"),
            port("HAS_BALANCE", "OUTPUT", "integer", expr="IIF(BALANCE > 0, 1, 0)"),
        ],
    )
    x.connect("EXP_CLEAN", "EXP_NEXT", ["ID", "NAME", "BALANCE"])
    x.target(
        "DIM",
        [("ID", "number(p,s)", 10, 0), ("NAME", "varchar2", 50, 0), ("BALANCE", "number(p,s)", 12, 2), ("HAS_BALANCE", "number(p,s)", 1, 0)],
    )
    x.connect("EXP_NEXT", "DIM", ["ID", "NAME", "BALANCE", "HAS_BALANCE"])
    return x


def test_error_default_filters_at_that_expressions_input(tmp_path):
    rows, _, model = run(defaults_export().read(tmp_path), "DIM", {"customers": CUSTOMER_ROWS})
    assert rows == [(1, "ann", 150, 1), (2, "bob", 20.5, 1)]  # the NULL-id row is gone
    # the filter sits in EXP_CLEAN, on its input, not later in the model
    assert cte(model.sql, "exp_clean").rstrip().endswith("where sq_customers.id is not null")
    assert "where" not in cte(model.sql, "exp_next")
    assert "where" not in model.sql.split("\n\nselect")[-1]
    assert [str(w) for w in model.warnings] == [
        "WARN [m_test/EXP_CLEAN] rows with a NULL ID are skipped (input default ERROR); PowerCenter logs them as errors"
    ]


def test_constant_default_replaces_null(tmp_path):
    rows, _, model = run(
        defaults_export().read(tmp_path),
        "DIM",
        {"customers": "select * from (values (3, 'dee', null)) t(id, name, balance)"},
    )
    assert rows == [(3, "dee", 0, 0)]  # NULL balance became 0 before EXP_NEXT saw it
    assert "coalesce(sq_customers.balance, 0) as balance" in model.sql


def test_abort_default_is_unsupported(tmp_path):
    x = customers_export()
    x.transformation("EXP", "Expression", [port("ID", "INPUT/OUTPUT", "decimal", default="ABORT('no id')")])
    x.connect("SQ_CUSTOMERS", "EXP", ["ID"])
    x.target("DIM", [("ID", "number(p,s)", 10, 0)])
    x.connect("EXP", "DIM", ["ID"])
    repo = x.read(tmp_path)
    with pytest.raises(Unsupported, match=r"ABORT default on EXP\.ID"):
        generate_model(repo, repo.mappings[0], ["DIM"], PLAIN)


# ------------------------------------------------------------ parameters, unsupported


def test_parameter(tmp_path):
    x = customers_export()
    x.parameter("$$RUN_DATE", "date/time", "12/31/2025 00:00:00")
    x.transformation("EXP", "Expression", [port("ID", "INPUT/OUTPUT", "decimal"), port("RUN_DAY", "OUTPUT", "date/time", expr="TRUNC($$RUN_DATE)")])
    x.connect("SQ_CUSTOMERS", "EXP", ["ID"])
    x.target("DIM", [("ID", "number(p,s)", 10, 0), ("RUN_DAY", "date", 19, 0)])
    x.connect("EXP", "DIM", ["ID", "RUN_DAY"])
    repo = x.read(tmp_path)
    rows, _, _ = run(repo, "DIM", {"customers": CUSTOMER_ROWS})
    assert {r[1].isoformat() for r in rows} == {"2025-12-31T00:00:00"}
    dbt_sql = generate_model(repo, repo.mappings[0], ["DIM"], dbt_resolver(repo)).sql
    assert """date_trunc('day', cast('{{ var("run_date", "2025-12-31 00:00:00") }}' as timestamp)) as run_day""" in dbt_sql
    assert "from {{ source('raw', 'customers') }}" in dbt_sql


@pytest.mark.parametrize(
    "ports, message",
    [
        ([port("ID", "INPUT/OUTPUT", "decimal"), port("X", "OUTPUT", "decimal", expr="NOPE + 1")], "unknown port NOPE"),
        (
            [port("ID", "INPUT/OUTPUT", "decimal"), port("Y", "OUTPUT", "decimal", expr="1"), port("X", "OUTPUT", "decimal", expr="Y + 1")],
            "reads output port Y",
        ),
        ([port("ID", "INPUT/OUTPUT", "decimal"), port("X", "OUTPUT", "decimal", expr="LOOKUP(ID)")], "function LOOKUP"),
    ],
)
def test_bad_expressions(tmp_path, ports, message):
    x = customers_export()
    x.transformation("EXP", "Expression", ports)
    x.connect("SQ_CUSTOMERS", "EXP", ["ID"])
    x.target("DIM", [("ID", "number(p,s)", 10, 0), ("X", "number(p,s)", 10, 0)])
    x.connect("EXP", "DIM", ["ID", "X"])
    repo = x.read(tmp_path)
    with pytest.raises(Unsupported, match=message):
        generate_model(repo, repo.mappings[0], ["DIM"], PLAIN)


def filter_export(condition: str, id_default: str | None = None) -> Export:
    x = customers_export()
    x.transformation(
        "FIL",
        "Filter",
        [port("ID", "INPUT/OUTPUT", "decimal", default=id_default), port("NAME"), port("BALANCE", "INPUT/OUTPUT", "decimal")],
        {"Filter Condition": condition},
    )
    x.connect("SQ_CUSTOMERS", "FIL", ["ID", "NAME", "BALANCE"])
    x.target("DIM", [("ID", "number(p,s)", 10, 0), ("NAME", "varchar2", 50, 0)])
    x.connect("FIL", "DIM", ["ID", "NAME"])
    return x


# rows: (1, ann, 150.00), (2, bob, 20.50), (NULL, cy, NULL), (4, dee, 0)
FILTER_ROWS = CUSTOMER_ROWS.replace("(null, 'cy', null))", "(null, 'cy', null), (4, 'dee', 0))")


@pytest.mark.parametrize(
    "condition, names",
    [
        ("BALANCE > 50", ["ann"]),  # NULL > 50 is NULL: treated as FALSE, so cy is dropped
        ("NOT ISNULL(ID)", ["ann", "bob", "dee"]),  # the sample's FIL_LOCS
        ("BALANCE", ["ann", "bob"]),  # numeric: non-zero is TRUE, 0 and NULL are not
        ("balance - 20.5", ["ann", "dee"]),  # arithmetic too (bob: 0); port names are case-insensitive
        ("", ["ann", "bob", "cy", "dee"]),  # blank: everything passes
        ("1", ["ann", "bob", "cy", "dee"]),
    ],
)
def test_filter_keeps_rows_where_the_condition_is_true(tmp_path, condition, names):
    rows, _, model = run(filter_export(condition).read(tmp_path), "DIM", {"customers": FILTER_ROWS})
    assert sorted(name for _, name in rows) == names
    assert model.warnings == []


def test_filter_sql_and_input_default(tmp_path):
    rows, _, model = run(filter_export("BALANCE", id_default="ERROR('no id')").read(tmp_path), "DIM", {"customers": FILTER_ROWS})
    assert sorted(name for _, name in rows) == ["ann", "bob"]
    assert cte(model.sql, "fil").rstrip().endswith("where sq_customers.id is not null\n      and sq_customers.balance <> 0")


def test_other_transformations_are_unsupported(tmp_path):
    x = customers_export()
    x.transformation("LKP_X", "Lookup Procedure", [port("ID", "INPUT/OUTPUT", "decimal")])
    x.connect("SQ_CUSTOMERS", "LKP_X", ["ID"])
    x.target("DIM", [("ID", "number(p,s)", 10, 0)])
    x.connect("LKP_X", "DIM", ["ID"])
    repo = x.read(tmp_path)
    with pytest.raises(Unsupported, match="Lookup Procedure transformation LKP_X is not supported yet"):
        generate_model(repo, repo.mappings[0], ["DIM"], PLAIN)


# ------------------------------------------------------------ the sample export, on the jaffle-shop seeds

@pytest.fixture
def seeded(sample_repo):
    """DuckDB with the RAW sources loaded from the jaffle-shop seeds, typed from the XML."""
    if not SEEDS.is_dir():
        pytest.skip("jaffle-shop seeds missing; run ./scripts/fetch_reference.sh")
    con = duckdb.connect()
    assert load_sources(con, sample_repo) == [
        "raw_customers", "raw_items", "raw_orders", "raw_products", "raw_stores", "raw_supplies"
    ]  # fmt: skip
    return con


def test_seeds_are_typed_from_the_xml(sample_repo, seeded):
    types = dict(seeded.sql("select column_name, data_type from duckdb_columns() where table_name = 'raw_supplies'").fetchall())
    assert types == {"id": "VARCHAR", "name": "VARCHAR", "cost": "BIGINT", "perishable": "VARCHAR", "sku": "VARCHAR"}

    # The trap from the analysis: PERISHABLE holds 'True'/'False', the XML compares it with 'Y'/'1',
    # so IS_PERISHABLE is always 0. With CSV auto-detection (BOOLEAN), DuckDB's true = 'Y' would make it 1.
    expr = sample_repo.mapping("m_FL_JS_STAGING_FULL").transformation_of("EXP_SUPPLIES").port("IS_PERISHABLE").expression
    is_perishable = to_sql(parse(expr))
    typed = seeded.sql(f"select sum({is_perishable}) from raw_supplies").fetchall()[0][0]
    sniffed = duckdb.sql(f"select sum({is_perishable}) from read_csv('{SEEDS / 'raw_supplies.csv'}')").fetchall()[0][0]
    assert typed == 0
    assert sniffed > 0


def test_sample_models_run_on_seeds(sample_repo, seeded):
    """The targets supported so far, built in dependency order on the raw seeds."""
    con = seeded

    warnings, counts = {}, {}
    for mapping, target in [
        ("m_FL_JS_STAGING_FULL", "STG_CUSTOMERS"),
        ("m_FL_JS_STAGING_FULL", "STG_ORDER_ITEMS"),
        ("m_FL_JS_STAGING_FULL", "STG_PRODUCTS"),
        ("m_FL_JS_STAGING_FULL", "STG_SUPPLIES"),  # Normal join to products on SKU
        ("m_FL_JS_STAGING_FULL", "STG_LOCATIONS"),  # router -> 3 sorters/renames -> union
        ("m_FL_JS_STAGING_FULL", "STG_ORDERS"),  # sorter, swapped wires
        ("m_FL_JS_MARTS_CORE", "PRODUCTS"),  # reads the STG_* tables built just above
        ("m_FL_JS_MARTS_CORE", "SUPPLIES"),
        ("m_FL_JS_MARTS_CORE", "ORDER_ITEMS"),  # 2 joins, supplies aggregated per product, master outer
        ("m_FL_JS_MARTS_CORE", "CUSTOMERS"),  # orders aggregated per customer, master outer
        ("m_FL_JS_MARTS_CORE", "ORDERS"),  # items aggregated per order, master outer, counter after a sorter
        ("m_FL_JS_MARTS_ENRICHED", "STORE_DAILY_KPIS"),  # sorters, variables, aggregator, outer join + filter
    ]:
        model = generate_model(sample_repo, sample_repo.mapping(mapping), [target], PLAIN)
        con.execute(f"create table {model.name} as {model.sql}")
        counts[model.name] = con.sql(f"select count(*) from {model.name}").fetchall()[0][0]
        warnings[model.name] = [str(w) for w in model.warnings]

    raw_supplies = con.sql("select count(*) from raw_supplies").fetchall()[0][0]
    assert raw_supplies == 65
    assert counts == {
        "stg_customers": 935,
        "stg_order_items": 90900,
        "stg_products": 10,
        "stg_supplies": 65,  # every supply's SKU is a product, so the join drops nothing (analysis §3.5)
        "stg_locations": 6,
        "stg_orders": 61948,  # = raw_orders
        "products": 10,
        "supplies": 65,
        # every product has supplies and sells, so the reversed outer join gives the intended rows (analysis §4.2)
        "order_items": 90900,
        "customers": 935,  # every customer has an order (analysis §4.4)
        "orders": 61465,  # items_agg LEFT JOIN orders drops the 483 orders with no items (analysis §4.3)
        "store_daily_kpis": 538,  # one row per location and day with orders
    }
    assert warnings == {
        "stg_customers": [],
        "stg_order_items": [
            "WARN [m_FL_JS_STAGING_FULL/EXP_ORDER_ITEMS] rows with a NULL ORDER_ID are skipped "
            "(input default ERROR); PowerCenter logs them as errors"
        ],
        "stg_products": [],
        "stg_supplies": [],
        "stg_locations": [
            "WARN [m_FL_JS_STAGING_FULL/EXP_LOCATIONS] rows with a NULL TAX_RATE are skipped "
            "(input default ERROR); PowerCenter logs them as errors",
            "WARN [m_FL_JS_STAGING_FULL/RTR_REGION] group DEFAULT1 is not connected; its rows are dropped",
        ],
        "stg_orders": [
            "WARN [m_FL_JS_STAGING_FULL/EXP_ORDERS] TO_DATE with a two-digit year (YY in 'DD-MM-YY'): PowerCenter "
            "picks the century relative to the year the session runs; DuckDB maps 00-68 to 20xx and 69-99 to 19xx"
        ],
        "products": [],
        "supplies": [],
        "order_items": [],
        "customers": [],
        "orders": [],
        "store_daily_kpis": [
            "WARN [m_FL_JS_MARTS_ENRICHED/RTR_ORDER_VALUE_BAND] group DEFAULT1 is not connected; its rows are dropped"
        ],
    }
    # The XML wires dollars into PRODUCT_PRICE_CENTS and cents into PRODUCT_PRICE; kept literally.
    price = con.sql("select product_price, product_price_cents, is_food_item from stg_products where product_id = 'JAF-001'")
    assert price.fetchall() == [(1100, 11, 1)]
    # end to end, the IS_PERISHABLE trap: 'True'/'False' compared with 'Y'/'1'
    assert con.sql("select sum(is_perishable) from stg_supplies").fetchall() == [(0,)]
    # every store's tax rate is under 0.09, so every location is AMER (analysis §3.3)
    assert con.sql("select region, count(*) from stg_locations group by all").fetchall() == [("AMER", 6)]

    # One order traced by hand through EXP_ORDERS, the swapped SRT_ORDERS -> STG_ORDERS wires and
    # the target types. Raw: subtotal 7500, tax_paid 450, order_total 7950.00 (cents), 2024-11-20 13:55.
    order = con.sql(
        "select * exclude (order_id, customer_id, location_id) from stg_orders "
        "where order_id = '3c5c3bc9-30dd-4305-94ca-aaff23fef5c6'"
    )
    assert dict(zip(order.columns, order.fetchall()[0])) == {
        "ordered_at_day": datetime(2024, 11, 20),  # TO_CHAR 'DD-MM-YY' -> '20-11-24' -> TO_DATE -> midnight
        "subtotal_cents": 75,  # SUBTOTAL = 7500/100 dollars, wired into the cents column
        "tax_paid_cents": 5,  # 450/100 = 4.5 into NUMBER(15,0): half away from zero (half-even would be 4)
        "order_total_cents": Decimal("79.50"),
        "subtotal": 7500,  # the *_CENTS values, wired into the plain columns
        "tax_paid": 450,
        "order_total": Decimal("7950.00"),
    }

    # One customer traced by hand from raw_orders: 3 orders, order_total 520 + 520 + 1664 = 2704,
    # subtotal 500 + 500 + 1600, tax_paid 20 + 20 + 64. STG_ORDERS.ORDER_TOTAL holds those cents
    # (swapped wires above), so LIFETIME_SPEND is 2704.00 where jaffle-shop has 27.04.
    customer = con.sql("select * from customers where customer_id = '848bb1e9-3367-4758-8f73-e886fadfadab'")
    assert dict(zip(customer.columns, customer.fetchall()[0])) == {
        "customer_id": "848bb1e9-3367-4758-8f73-e886fadfadab",
        "customer_name": "Tyler Evans",
        "lifetime_orders": 3,
        "first_order_date": datetime(2025, 6, 16),  # ORDERED_AT_DAY: the date at midnight
        "last_order_date": datetime(2025, 6, 20),
        "lifetime_spend": Decimal("2704.00"),
        "lifetime_spend_pretax": Decimal("2600.00"),
        "lifetime_tax_paid": Decimal("104.00"),
        "customer_type": "returning",
    }
    # no order lost on the way: lifetime spend over all customers = raw order_total
    assert con.sql("select sum(lifetime_spend) = (select sum(order_total) from raw_orders) from customers").fetchall() == [(True,)]

    # CUSTOMER_ORDER_NUMBER, the same customer. v_PREV_CUSTOMER_ID is set before the comparison, so the
    # counter never resets: one count over all orders, in SRT_BY_CUSTOMER's order (customer id, day,
    # order id). Worked out in Python from the raw CSVs: 34,002 orders with items belong to customers
    # whose id sorts first, so this customer's 3 orders are 34,003-34,005 (jaffle-shop: 1-3).
    numbers = con.sql(
        "select ordered_at_day, customer_order_number from orders "
        "where customer_id = '848bb1e9-3367-4758-8f73-e886fadfadab' order by ordered_at_day"
    )
    assert numbers.fetchall() == [(datetime(2025, 6, 16), 34003), (datetime(2025, 6, 19), 34004), (datetime(2025, 6, 20), 34005)]
    assert con.sql("select min(customer_order_number), max(customer_order_number), count(distinct customer_order_number) from orders").fetchall() == [
        (1, 61465, 61465)
    ]

    # STORE_DAILY_KPIS: the v_PREV_* variables are set before they're compared, so IS_FIRST_CUSTOMER is
    # always 0 (analysis §5.4). FIL_LOCS (NOT ISNULL(LOCATION_ID)) drops the locations without orders
    # that the reversed outer join adds, so every order is counted exactly once.
    kpis = con.sql("select count(*) filter (where location_id is null), sum(unique_customers), sum(orders_count) from store_daily_kpis")
    assert kpis.fetchall() == [(0, 0, 61465)]
