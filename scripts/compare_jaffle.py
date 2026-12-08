"""Compare our staging + core models with jaffle-shop's, on the same seeds, and write the differences.

    .venv/bin/python scripts/compare_jaffle.py [--work out/compare] [--doc docs/jaffle-comparison.md]

1. Converts the sample XML with pwc2dbt, loads the jaffle-shop seeds (typed from the XML) and runs it.
2. Runs a copy of reference/jaffle-shop on the same CSVs, with its own seed loading. The copy is
   trimmed to run on dbt-core 1.x without packages: no .yml besides the sources (they hold
   dbt_utils tests and v2 metadata), and `dbt_utils.generate_surrogate_key` (only used for
   `supply_uuid`, which we don't compare) replaced by an md5.
3. Joins each pair of models on its key and counts, per column, the rows whose values differ.
   Every difference must have an explanation in CAUSES below; the doc lists any that don't.

Needs dbt-duckdb (`pip install -e '.[validate]'`) and reference/ (scripts/fetch_reference.sh).
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
XML = ROOT / "reference" / "flowline-pwc-demo" / "FLOWLINE_DEMO_JAFFLESHOP.xml"
JAFFLE = ROOT / "reference" / "jaffle-shop"
SEEDS = JAFFLE / "seeds" / "jaffle-data"
DBT = Path(sys.executable).with_name("dbt")


# ---------------------------------------------------------------- what to compare


@dataclass
class Pair:
    model: str  # same name on both sides
    key: list[str]  # jaffle-shop's key column names; ours are mapped through `columns`
    columns: dict[str, str]  # our column -> jaffle-shop's column


_STG_PRODUCTS = {
    "product_id": "product_id",
    "product_name": "product_name",
    "product_type": "product_type",
    "product_description": "product_description",
    "product_price": "product_price",
    "is_food_item": "is_food_item",
    "is_drink_item": "is_drink_item",
}
_STG_SUPPLIES = {
    "supply_id": "supply_id",
    "product_id": "product_id",
    "supply_name": "supply_name",
    "supply_cost": "supply_cost",
    "is_perishable": "is_perishable_supply",
}

PAIRS = [
    Pair("stg_customers", ["customer_id"], {"customer_id": "customer_id", "customer_name": "customer_name"}),
    Pair(
        "stg_locations",
        ["location_id"],
        {"location_id": "location_id", "location_name": "location_name", "tax_rate": "tax_rate", "opened_date": "opened_date"},
    ),
    Pair("stg_order_items", ["order_item_id"], {"order_item_id": "order_item_id", "order_id": "order_id", "product_id": "product_id"}),
    Pair(
        "stg_orders",
        ["order_id"],
        {
            "order_id": "order_id",
            "customer_id": "customer_id",
            "location_id": "location_id",
            "ordered_at_day": "ordered_at",
            "subtotal_cents": "subtotal_cents",
            "tax_paid_cents": "tax_paid_cents",
            "order_total_cents": "order_total_cents",
            "subtotal": "subtotal",
            "tax_paid": "tax_paid",
            "order_total": "order_total",
        },
    ),
    Pair("stg_products", ["product_id"], _STG_PRODUCTS),
    Pair("stg_supplies", ["supply_id", "product_id"], _STG_SUPPLIES),
    Pair("products", ["product_id"], _STG_PRODUCTS),
    Pair("supplies", ["supply_id", "product_id"], _STG_SUPPLIES),
    Pair(
        "order_items",
        ["order_item_id"],
        {
            "order_item_id": "order_item_id",
            "order_id": "order_id",
            "product_id": "product_id",
            "ordered_at_day": "ordered_at",
            "product_name": "product_name",
            "product_price": "product_price",
            "is_food_item": "is_food_item",
            "is_drink_item": "is_drink_item",
            "supply_cost_per_product": "supply_cost",
        },
    ),
    Pair(
        "orders",
        ["order_id"],
        {
            "order_id": "order_id",
            "customer_id": "customer_id",
            "location_id": "location_id",
            "ordered_at_day": "ordered_at",
            "subtotal": "subtotal",
            "tax_paid": "tax_paid",
            "order_total": "order_total",
            "order_items_subtotal": "order_items_subtotal",
            "order_cost": "order_cost",
            "has_food_items": "is_food_order",
            "has_drink_items": "is_drink_order",
            "customer_order_number": "customer_order_number",
        },
    ),
    Pair(
        "customers",
        ["customer_id"],
        {
            "customer_id": "customer_id",
            "customer_name": "customer_name",
            "lifetime_orders": "count_lifetime_orders",
            "first_order_date": "first_ordered_at",
            "last_order_date": "last_ordered_at",
            "lifetime_spend_pretax": "lifetime_spend_pretax",
            "lifetime_tax_paid": "lifetime_tax_paid",
            "lifetime_spend": "lifetime_spend",
            "customer_type": "customer_type",
        },
    ),
]

# What in the XML causes each difference: (model, our column) for values, (model, "rows") for rows,
# (model, "columns") for columns only one side has.
_ORDERS_SWAP = (
    "The connectors `SRT_ORDERS -> STG_ORDERS` are cross-wired (mapping `m_FL_JS_STAGING_FULL`): the dollar ports "
    "`SUBTOTAL`, `TAX_PAID`, `ORDER_TOTAL` (`SUBTOTAL_IN/100` etc. in `EXP_ORDERS`) go into the `*_CENTS` columns, "
    "and the `*_CENTS` ports (cents) into the plain columns. "
)
_UNCHANGED_ORDERS = "The orders that don't differ are the 483 with no items, whose totals are all 0."
_PRODUCTS_SWAP = (
    "The connectors `EXP_PRODUCTS -> STG_PRODUCTS` are cross-wired: `PRODUCT_PRICE_CENTS` (`PRICE`, cents) goes into "
    "the `PRODUCT_PRICE` column and `PRODUCT_PRICE` (`PRICE/100`) into `PRODUCT_PRICE_CENTS`, so `product_price` holds cents."
)
_PERISHABLE = (
    "`EXP_SUPPLIES.IS_PERISHABLE = IIF(PERISHABLE = 'Y' OR PERISHABLE = '1', 1, 0)`, but `PERISHABLE` (varchar2 in the "
    "XML `SOURCE`) holds `True`/`False`, so it is 0 on every row. jaffle-shop's seed reads the column as a boolean; "
    "the rows that differ are the 30 `True` supplies."
)
_SUPPLY_COLUMNS = (
    "The XML's target keeps `SUPPLY_COST_CENTS` (`COST`) next to `SUPPLY_COST` (`COST/100`), and has no surrogate key. "
    "jaffle-shop adds `supply_uuid` because `supply_id` isn't unique (it repeats across SKUs), so the two are "
    "compared on `supply_id` + `product_id`."
)
_PRODUCT_COLUMNS = "The XML's target keeps `PRODUCT_PRICE_CENTS` (`EXP_PRODUCTS`: `PRICE`) next to the price; jaffle-shop only has the dollar price."
_CORE_COPY = " `m_FL_JS_MARTS_CORE` copies the staging table column by column, so this carries over."
_CUSTOMER_SUMS = (
    "`AGG_ORDERS_BY_CUSTOMER.{port} = SUM({column})` sums `STG_ORDERS.{column}`, which holds cents because of the "
    "cross-wired `SRT_ORDERS -> STG_ORDERS` connectors, so this is 100 times jaffle-shop's dollar amount."
)

CAUSES: dict[tuple[str, str], str] = {
    ("stg_locations", "columns"): (
        "The XML's `STG_LOCATIONS` has a `REGION` column: `EXP_LOCATIONS.REGION = IIF(TAX_RATE >= 0.15, 'EMEA', "
        "IIF(TAX_RATE >= 0.09, 'APAC', 'AMER'))`, routed through `RTR_REGION` and recombined by `UN_REGIONS`. "
        "jaffle-shop has no region. Every tax rate in the data is below 0.09, so every location is `AMER`."
    ),
    **dict.fromkeys(
        [("stg_orders", "subtotal_cents"), ("stg_orders", "tax_paid_cents"), ("stg_orders", "order_total_cents")],
        _ORDERS_SWAP + "So the `*_cents` columns hold dollars, and `subtotal_cents` / `tax_paid_cents` are number(15,0), "
        "which rounds them to whole dollars (0.20 becomes 0). " + _UNCHANGED_ORDERS,
    ),
    **dict.fromkeys(
        [("stg_orders", "subtotal"), ("stg_orders", "tax_paid"), ("stg_orders", "order_total")],
        _ORDERS_SWAP + "So the plain columns hold cents. " + _UNCHANGED_ORDERS,
    ),
    ("stg_products", "columns"): _PRODUCT_COLUMNS,
    ("stg_products", "product_price"): _PRODUCTS_SWAP,
    ("products", "columns"): _PRODUCT_COLUMNS + _CORE_COPY,
    ("products", "product_price"): _PRODUCTS_SWAP + _CORE_COPY,
    ("stg_supplies", "columns"): _SUPPLY_COLUMNS,
    ("stg_supplies", "is_perishable"): _PERISHABLE,
    ("supplies", "columns"): _SUPPLY_COLUMNS + _CORE_COPY,
    ("supplies", "is_perishable"): _PERISHABLE + _CORE_COPY,
    ("order_items", "columns"): (
        "The XML's `ORDER_ITEMS` target adds `PRODUCT_TYPE` and `HAS_PERISHABLE_SUPPLY` (`MAX(IS_PERISHABLE)` per "
        "product in `AGG_SUPPLIES_BY_PRODUCT`, so 0 everywhere, see `stg_supplies`). jaffle-shop has neither."
    ),
    ("order_items", "product_price"): (
        "`JNR_ADD_PRODUCTS` reads `STG_PRODUCTS.PRODUCT_PRICE` by name, and that column holds cents because of the "
        "cross-wired `EXP_PRODUCTS -> STG_PRODUCTS` connectors."
    ),
    ("orders", "columns"): (
        "The XML's `ORDERS` target has no `*_cents` columns and no item counts. `AGG_ITEMS_BY_ORDER` computes "
        "`ITEMS_COUNT = COUNT(*)`, but nothing wires it to the target, and food/drink come as `HAS_FOOD_ITEMS` / "
        "`HAS_DRINK_ITEMS` (`MAX` of the 1/0 flags, which match jaffle-shop's `is_food_order` / `is_drink_order`) "
        "rather than counts."
    ),
    ("orders", "rows"): (
        "`JNR_ORDERS_ITEMS_AGG` is a Master Outer join with `STG_ORDERS` on the master side. Master Outer keeps every "
        "detail row (the per-order item summary from `AGG_ITEMS_BY_ORDER`) and drops unmatched master rows, so as "
        "written it is `items_summary LEFT JOIN orders`, and orders with no items disappear. jaffle-shop does "
        "`orders LEFT JOIN order_items_summary`. The missing orders are the 483 with no items."
    ),
    ("orders", "subtotal"): (
        "`EXP_ORDERS_CALC.SUBTOTAL_RECAL = SUBTOTAL_CENTS / 100`, but `STG_ORDERS.SUBTOTAL_CENTS` holds whole dollars "
        "(cross-wired staging), so this is dollars / 100: 5 becomes 0.05."
    ),
    ("orders", "tax_paid"): (
        "`EXP_ORDERS_CALC.TAX_PAID_RECAL = TAX_PAID_CENTS / 100`, but `STG_ORDERS.TAX_PAID_CENTS` holds dollars already "
        "rounded to whole dollars (cross-wired staging), so 0.20 became 0 and then 0.00."
    ),
    ("orders", "order_total"): (
        "`EXP_ORDERS_CALC.ORDER_TOTAL_RECAL = ORDER_TOTAL_CENTS / 100`, but `STG_ORDERS.ORDER_TOTAL_CENTS` holds dollars "
        "(cross-wired staging), so 5.20 becomes 0.052, stored as 0.05 in number(12,2)."
    ),
    ("orders", "order_items_subtotal"): (
        "`AGG_ITEMS_BY_ORDER.ORDER_ITEMS_SUBTOTAL = SUM(PRODUCT_PRICE)` sums `STG_PRODUCTS.PRODUCT_PRICE`, which holds "
        "cents because of the cross-wired `EXP_PRODUCTS -> STG_PRODUCTS` connectors."
    ),
    ("orders", "customer_order_number"): (
        "`EXP_CUSTOMER_ORDER_NUM` sets `v_PREV_CUSTOMER_ID = CUSTOMER_ID` before `v_ORDER_SEQUENCE = "
        "IIF(v_PREV_CUSTOMER_ID = CUSTOMER_ID, v_ORDER_SEQUENCE + 1, 1)` compares them (variables are evaluated in "
        "port order), so the counter never resets. It is one count over all orders, in `SRT_BY_CUSTOMER` order "
        "(customer, day, order id). jaffle-shop numbers each customer's orders from 1. The 190 that agree are the "
        "orders of the customer who sorts first, where the two counts coincide."
    ),
    ("customers", "lifetime_spend_pretax"): _CUSTOMER_SUMS.format(port="LIFETIME_SPEND_PRETAX", column="SUBTOTAL"),
    ("customers", "lifetime_tax_paid"): _CUSTOMER_SUMS.format(port="LIFETIME_TAX_PAID", column="TAX_PAID"),
    ("customers", "lifetime_spend"): _CUSTOMER_SUMS.format(port="LIFETIME_SPEND", column="ORDER_TOTAL"),
}


# ---------------------------------------------------------------- running both projects


def run(cmd: list[str], cwd: Path) -> None:
    print("+", " ".join(cmd), f"(in {cwd})", flush=True)
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        print(result.stdout[-4000:], result.stderr[-4000:], sep="\n")
        raise SystemExit(f"failed: {' '.join(cmd)}")


def build_ours(work: Path) -> Path:
    out = work / "pwc"
    if out.exists():
        shutil.rmtree(out)
    code = subprocess.run([sys.executable, "-m", "pwc2dbt.cli", "convert", str(XML), "--out", str(out)], capture_output=True).returncode
    if code != 0:
        raise SystemExit(f"pwc2dbt convert exited {code}")
    for csv in SEEDS.glob("raw_*.csv"):
        shutil.copy(csv, out / "seeds")
    run([str(DBT), "seed", "--profiles-dir", "."], out)  # source() isn't linked to seeds: load them first
    run([str(DBT), "run", "--profiles-dir", "."], out)
    return next(out.glob("*.duckdb"))


def build_jaffle(work: Path) -> Path:
    out = work / "jaffle"
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(JAFFLE, out, ignore=shutil.ignore_patterns(".git", "target", "dbt_packages", "logs", "*.duckdb"))
    project = (out / "dbt_project.yml").read_text()
    project = re.sub(r"(?m)^require-dbt-version:.*\n", "", project)
    project = re.sub(r"(?m)^dbt-cloud:\n(  .*\n)+", "", project)
    (out / "dbt_project.yml").write_text(project)
    for name in ("packages.yml", "package-lock.yml"):
        (out / name).unlink(missing_ok=True)
    for path in ("analyses", "data-tests"):
        shutil.rmtree(out / path, ignore_errors=True)
    for yml in (out / "models").rglob("*.yml"):
        if yml.name != "__sources.yml":
            yml.unlink()
    supplies = out / "models" / "staging" / "stg_supplies.sql"
    supplies.write_text(
        supplies.read_text().replace("{{ dbt_utils.generate_surrogate_key(['id', 'sku']) }}", "md5(cast(id as varchar) || '-' || cast(sku as varchar))")
    )
    (out / "profiles.yml").write_text("default:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: jaffle.duckdb\n")
    run([str(DBT), "seed", "--profiles-dir", ".", "--vars", "{load_source_data: true}"], out)
    models = [p.model for p in PAIRS]
    run([str(DBT), "run", "--profiles-dir", ".", "--select", *models], out)
    return out / "jaffle.duckdb"


# ---------------------------------------------------------------- comparing


@dataclass
class Difference:
    model: str
    what: str  # "rows", "columns" or our column name
    detail: str  # counts and an example

    @property
    def cause(self) -> str | None:
        return CAUSES.get((self.model, self.what))


def compare(ours_db: Path, jaffle_db: Path) -> tuple[list[Difference], dict[str, tuple[int, int]], dict[str, list[str]]]:
    con = duckdb.connect(str(ours_db), read_only=True)
    con.execute(f"attach '{jaffle_db}' as jaffle (read_only)")
    diffs: list[Difference] = []
    counts: dict[str, tuple[int, int]] = {}
    same: dict[str, list[str]] = {}  # model -> our columns whose values all match
    for p in PAIRS:
        same[p.model] = []
        ours, theirs = f"main.{p.model}", f"jaffle.main.{p.model}"
        ours_cols = [r[0] for r in con.sql(f"describe {ours}").fetchall()]
        their_types = dict((r[0], r[1]) for r in con.sql(f"describe {theirs}").fetchall())
        counts[p.model] = (con.sql(f"select count(*) from {ours}").fetchall()[0][0], con.sql(f"select count(*) from {theirs}").fetchall()[0][0])

        only_ours = [c for c in ours_cols if c not in p.columns]
        only_theirs = [c for c in their_types if c not in p.columns.values()]
        if only_ours or only_theirs:
            diffs.append(Difference(p.model, "columns", f"only ours: {', '.join(only_ours) or '-'}; only jaffle-shop: {', '.join(only_theirs) or '-'}"))

        our_key = {v: k for k, v in p.columns.items()}
        on = " and ".join(f"o.{our_key[k]} = j.{k}" for k in p.key)
        joined = f"{ours} o full join {theirs} j on {on}"
        rows = _compare_rows(con, p, our_key, joined)
        if rows:
            diffs.append(rows)

        for mine, theirs_col in p.columns.items():
            diff = None
            if theirs_col not in p.key:
                diff = _compare_column(con, p, our_key, joined, mine, theirs_col, their_types[theirs_col])
            if diff:
                diffs.append(diff)
            else:
                same[p.model].append(mine)
    return diffs, counts, same


def _compare_rows(con, p: Pair, our_key: dict[str, str], joined: str) -> Difference | None:
    """Keys found on only one side."""
    ours_k, theirs_k = f"o.{our_key[p.key[0]]}", f"j.{p.key[0]}"
    missing = con.sql(f"select count(*) filter (where {theirs_k} is null), count(*) filter (where {ours_k} is null) from {joined}").fetchall()[0]
    if not any(missing):
        return None
    example = con.sql(
        f"select coalesce({ours_k}, {theirs_k}), {ours_k} is null from {joined} "
        f"where {ours_k} is null or {theirs_k} is null order by 1 limit 1"  # stable example
    ).fetchall()[0]
    side = "jaffle-shop only" if example[1] else "ours only"
    return Difference(p.model, "rows", f"{missing[0]:,} rows only in ours, {missing[1]:,} only in jaffle-shop (e.g. {p.key[0]} {example[0]}, {side})")


def _compare_column(con, p: Pair, our_key: dict[str, str], joined: str, mine: str, theirs_col: str, their_type: str) -> Difference | None:
    """Values that differ on rows matched by key. Booleans are compared as 1/0."""
    j = f"j.{theirs_col}"
    if their_type == "BOOLEAN":
        j = f"cast({j} as integer)"
    where = f"o.{mine} is distinct from {j}"
    both = " and ".join(f"o.{our_key[k]} is not null and j.{k} is not null" for k in p.key)
    n = con.sql(f"select count(*) from {joined} where {both} and {where}").fetchall()[0][0]
    if not n:
        return None
    order = ", ".join(f"j.{k}" for k in p.key)  # the whole key, so the example is the same on every run
    key, a, b = con.sql(f"select j.{p.key[0]}, o.{mine}, {j} from {joined} where {both} and {where} order by {order} limit 1").fetchall()[0]
    total = con.sql(f"select count(*) from {joined} where {both}").fetchall()[0][0]
    return Difference(p.model, mine, f"{n:,} of {total:,} rows differ (e.g. {p.key[0]} {key}: ours {_fmt(a)}, jaffle-shop {_fmt(b)})")


def _fmt(v) -> str:
    return "NULL" if v is None else f"`{v}`"


# ---------------------------------------------------------------- the doc


def write_doc(path: Path, diffs: list[Difference], counts: dict[str, tuple[int, int]], same: dict[str, list[str]]) -> None:
    lines = [
        "# Our staging + core models vs jaffle-shop",
        "",
        "Generated by `scripts/compare_jaffle.py`. Both projects run on the same jaffle-shop seed CSVs: ours",
        "typed from the XML `SOURCE` definitions, jaffle-shop's sniffed by `dbt seed` as it normally is. Each",
        "pair of models is joined on its key; a column differs where the values on matched rows differ",
        "(booleans compared as 1/0; a column with another name on jaffle-shop's side shows that name in brackets).",
        "Our side follows the XML literally, so every difference below traces back to something in the XML; the",
        "explanations live in the script's `CAUSES`, and a difference without one is flagged.",
        "",
        "| model | rows (ours) | rows (jaffle-shop) | differences |",
        "|---|---|---|---|",
    ]
    for p in PAIRS:
        n = sum(1 for d in diffs if d.model == p.model)
        lines.append(f"| `{p.model}` | {counts[p.model][0]:,} | {counts[p.model][1]:,} | {n or 'none'} |")
    for p in PAIRS:
        mine = [d for d in diffs if d.model == p.model]
        lines += ["", f"## `{p.model}`", ""]
        matching = ", ".join(f"`{c}`" if c == p.columns[c] else f"`{c}` (`{p.columns[c]}`)" for c in same[p.model])
        lines.append(f"Same values: {matching}.")
        groups: dict[str, list[Difference]] = {}  # differences with the same cause, explained once
        for d in mine:
            groups.setdefault(d.cause or "**Not explained yet.**", []).append(d)
        for cause, ds in groups.items():
            lines.append("")
            for d in ds:
                what = {"rows": "Rows", "columns": "Columns"}.get(d.what, f"`{d.what}`")
                lines.append(f"- **{what}**: {d.detail}.")
            lines += ["", f"  **Why:** {cause}"]
    unexplained = [d for d in diffs if not d.cause]
    if unexplained:
        lines += ["", f"**{len(unexplained)} differences have no explanation yet.**"]
    path.write_text("\n".join(lines) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work", type=Path, default=ROOT / "out" / "compare")
    parser.add_argument("--doc", type=Path, default=ROOT / "docs" / "jaffle-comparison.md")
    args = parser.parse_args()
    if not XML.exists() or not SEEDS.is_dir():
        raise SystemExit("reference/ is missing: run scripts/fetch_reference.sh")
    args.work.mkdir(parents=True, exist_ok=True)
    diffs, counts, same = compare(build_ours(args.work), build_jaffle(args.work))
    write_doc(args.doc, diffs, counts, same)
    unexplained = sum(1 for d in diffs if not d.cause)
    print(f"{len(diffs)} differences, {unexplained} unexplained; wrote {args.doc}")
    return 1 if unexplained else 0


if __name__ == "__main__":
    sys.exit(main())
