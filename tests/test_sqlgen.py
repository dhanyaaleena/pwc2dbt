"""sqlgen: small exports built in code, converted, and run in DuckDB."""

import re

import pytest
from seeds import SEEDS, load_sources
from xmlfixture import Export, port

from pwc2dbt.expr import parse
from pwc2dbt.sqlexpr import ident, to_sql
from pwc2dbt.sqlgen import Resolver, Unsupported, dbt_resolver, generate_model

duckdb = pytest.importorskip("duckdb")

# Outside dbt: tables by their plain name, parameters as literals.
PLAIN = Resolver(relation=lambda t: ident(t.name), param=lambda p: "timestamp '2025-12-31 00:00:00'")

CUSTOMERS = [("ID", "number(p,s)", 10, 0), ("NAME", "varchar2", 50, 0), ("BALANCE", "number(p,s)", 12, 2)]
CUSTOMER_ROWS = "select * from (values (1, 'ann', 150.00), (2, 'bob', 20.50), (null, 'cy', null)) t(id, name, balance)"


def run(repo, target: str, tables: dict[str, str]):
    """Generate the model for `target`, run it in DuckDB over `tables` (name -> select), return rows and types."""
    model = generate_model(repo, repo.mappings[0], target, PLAIN)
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
        generate_model(repo, repo.mappings[0], "NAMES", PLAIN)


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
    """The sample's order-sequence pattern. v_PREV is assigned before it's compared, so the
    comparison is always true (kept literally); v_SEQ + 1 needs the previous row: NULL + warning."""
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
        generate_model(repo, repo.mappings[0], "DIM", PLAIN)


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
    dbt_sql = generate_model(repo, repo.mappings[0], "DIM", dbt_resolver(repo)).sql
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
        generate_model(repo, repo.mappings[0], "DIM", PLAIN)


def test_other_transformations_are_unsupported_for_now(tmp_path):
    x = customers_export()
    x.transformation("FIL_RICH", "Filter", [port("ID", "INPUT/OUTPUT", "decimal")], {"Filter Condition": "ID > 1"})
    x.connect("SQ_CUSTOMERS", "FIL_RICH", ["ID"])
    x.target("DIM", [("ID", "number(p,s)", 10, 0)])
    x.connect("FIL_RICH", "DIM", ["ID"])
    repo = x.read(tmp_path)
    with pytest.raises(Unsupported, match="Filter transformation FIL_RICH is not supported yet"):
        generate_model(repo, repo.mappings[0], "DIM", PLAIN)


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
    """The targets that only need SQ + Expression, built in dependency order on the raw seeds."""
    con = seeded

    warnings, counts = {}, {}
    for mapping, target in [
        ("m_FL_JS_STAGING_FULL", "STG_CUSTOMERS"),
        ("m_FL_JS_STAGING_FULL", "STG_ORDER_ITEMS"),
        ("m_FL_JS_STAGING_FULL", "STG_PRODUCTS"),
        ("m_FL_JS_MARTS_CORE", "PRODUCTS"),  # reads the STG_PRODUCTS table built just above
    ]:
        model = generate_model(sample_repo, sample_repo.mapping(mapping), target, PLAIN)
        con.execute(f"create table {model.name} as {model.sql}")
        counts[model.name] = con.sql(f"select count(*) from {model.name}").fetchall()[0][0]
        warnings[model.name] = [str(w) for w in model.warnings]

    assert counts == {"stg_customers": 935, "stg_order_items": 90900, "stg_products": 10, "products": 10}
    assert warnings == {
        "stg_customers": [],
        "stg_order_items": [
            "WARN [m_FL_JS_STAGING_FULL/EXP_ORDER_ITEMS] rows with a NULL ORDER_ID are skipped "
            "(input default ERROR); PowerCenter logs them as errors"
        ],
        "stg_products": [],
        "products": [],
    }
    # The XML wires dollars into PRODUCT_PRICE_CENTS and cents into PRODUCT_PRICE; kept literally.
    price = con.sql("select product_price, product_price_cents, is_food_item from stg_products where product_id = 'JAF-001'")
    assert price.fetchall() == [(1100, 11, 1)]
