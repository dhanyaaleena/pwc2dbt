# Review checks

I didn't take the agent's analysis on trust, so I checked its main claims against the XML and the jaffle-shop seed data. Several checks turned up problems, and I passed those back to the agent in my prompts. Each check below can be run as-is from the repo root, after `./scripts/fetch_reference.sh` and installing the dev extras (`.venv/bin/pip install -e '.[dev]'`).

| # | Check | Result | What it led to |
|---|---|---|---|
| 1 | Join sides, swapped wires, variable port order in the XML | all match the analysis | trusted `mapping-analysis.md` as the basis for the design |
| 2 | Data facts used in the analysis | all match | same |
| 3 | Port default values by port type | 2 `ERROR` defaults on input/output ports | input-side defaults become a `NOT NULL` filter |
| 4 | DuckDB's two-digit year pivot | 00–68 → 20xx, 69–99 → 19xx | warning on `YY`/`RR` formats |
| 5 | DuckDB's double → integer rounding | half to even; 9 orders differ from Oracle | `round()` before casting into integer columns |
| 6 | Seed column types | `perishable` sniffed as BOOLEAN, and `true = 'Y'` is true | seeds loaded with the XML's source types |
| 7 | One order traced by hand through `STG_ORDERS` | expected values written down before the model existed | hand check for the staging model |
| 8 | A second agent reviewing the whole repo | 7 errors in the finished converter: 3 bugs, 4 minor | each fixed, with a test |

## 1. The XML says what the analysis says

The analysis makes three claims that everything else depends on: which side of each joiner is master, which connectors are cross-wired, and the order of the "previous row" variable ports. This prints all three straight from the XML.

```bash
.venv/bin/python -I - <<'EOF'
import xml.etree.ElementTree as ET
root = ET.parse("reference/flowline-pwc-demo/FLOWLINE_DEMO_JAFFLESHOP.xml").getroot()
maps = {m.get("NAME"): m for m in root.iter("MAPPING")}

print("joiners: type, master ports")
for mname, m in maps.items():
    for t in m.iter("TRANSFORMATION"):
        if t.get("TYPE") == "Joiner":
            jtype = next(a.get("VALUE") for a in t.iter("TABLEATTRIBUTE") if a.get("NAME") == "Join Type")
            master = [f.get("NAME") for f in t.iter("TRANSFORMFIELD") if "MASTER" in f.get("PORTTYPE", "")]
            print(f"  {mname:24} {t.get('NAME'):24} {jtype:18} {master}")

print("connectors whose port names differ, into the suspect targets")
for mname, target in [("m_FL_JS_STAGING_FULL", "STG_ORDERS"), ("m_FL_JS_STAGING_FULL", "STG_PRODUCTS"),
                      ("m_FL_JS_MARTS_ENRICHED", "CUSTOMER_360"), ("m_FL_JS_MARTS_ENRICHED", "PRODUCT_DAILY_PERFORMANCE")]:
    for c in maps[mname].iter("CONNECTOR"):
        if c.get("TOINSTANCE") == target and c.get("FROMFIELD") != c.get("TOFIELD"):
            print(f"  {target:26} {c.get('FROMFIELD')} -> {c.get('TOFIELD')}")

print("variable ports, in XML order")
for t in root.iter("TRANSFORMATION"):
    if t.get("NAME") in ("EXP_CUSTOMER_ORDER_NUM", "EXP_MARK_FIRST_CUSTOMER"):
        for f in t.iter("TRANSFORMFIELD"):
            if f.get("PORTTYPE") == "LOCAL VARIABLE":
                print(f"  {t.get('NAME'):24} {f.get('NAME'):20} = {f.get('EXPRESSION')}")
EOF
```

All 16 joiners match the analysis. The cents and dollars columns are swapped in `STG_ORDERS` and `STG_PRODUCTS`, the three spend columns are rotated in `CUSTOMER_360`, and two columns are swapped in `PRODUCT_DAILY_PERFORMANCE`. In both counters, `v_PREV_*` is assigned *above* the comparison that reads it.

## 2. The data facts in the analysis

```bash
.venv/bin/python -I - <<'EOF'
import duckdb
seeds = "reference/jaffle-shop/seeds/jaffle-data"
q = lambda sql: duckdb.sql(sql).fetchall()
print("orders without items:", q(f"""select count(*) from read_csv('{seeds}/raw_orders.csv') o
    where o.id not in (select order_id from read_csv('{seeds}/raw_items.csv'))"""))
print("perishable values:   ", q(f"select perishable::varchar, count(*) from read_csv('{seeds}/raw_supplies.csv', all_varchar=true) group by 1"))
print("store tax rates:     ", q(f"select min(tax_rate), max(tax_rate) from read_csv('{seeds}/raw_stores.csv')"))
print("orders >= $50:       ", q(f"select count(*) from read_csv('{seeds}/raw_orders.csv') where order_total >= 5000"))
EOF
```

| Fact | Value | Why it matters |
|---|---|---|
| Orders with no items | 483 of 61,948 | the backwards Master Outer joins drop them from `ORDERS` |
| `perishable` values | `True` / `False` | the XML tests for `'Y'`/`'1'`, so `IS_PERISHABLE` is always 0 |
| Store tax rates | 0.04 to 0.08 | the region rule's thresholds are 0.09 and 0.15, so every store is `AMER` |
| Orders ≥ $50 | 1,216 | the value band compares cents against 50, so almost every order is "HIGH" |

## 3. Port default values, by port type

The agent planned to ignore all 129 `ERROR(...)` defaults. A default means different things on different kinds of port, so I split them up first.

```bash
.venv/bin/python -I - <<'EOF'
import xml.etree.ElementTree as ET
from collections import Counter
root = ET.parse("reference/flowline-pwc-demo/FLOWLINE_DEMO_JAFFLESHOP.xml").getroot()
counts = Counter()
for t in root.iter("TRANSFORMATION"):
    for f in t.iter("TRANSFORMFIELD"):
        d = f.get("DEFAULTVALUE") or ""
        kind = "ERROR" if d.startswith("ERROR") else (d or "<blank>")
        counts[(f.get("PORTTYPE"), kind)] += 1
        if f.get("PORTTYPE") == "INPUT/OUTPUT" and d:
            print("  input/output with a default:", t.get("NAME"), f.get("NAME"), d)
for key, n in sorted(counts.items()):
    print(f"  {key[0]:22} {key[1]:10} {n}")
EOF
```

127 `ERROR` defaults are on output ports. Those apply only when the port's own expression fails, so ignoring them is fine. The other two are on input/output ports, `EXP_LOCATIONS.TAX_RATE` and `EXP_ORDER_ITEMS.ORDER_ID`. On the input side, a default handles a NULL input, so `ERROR` there means the row is skipped. The agent confirmed this in the Informatica docs, and the converter now turns it into a `NOT NULL` filter on that step's input. The same script also gives the count of input/output ports with a blank default (580), which I used to check a number the agent quoted (586).

## 4. DuckDB's two-digit year pivot

The converter turns both `YY` and `RR` into strftime's `%y`. This shows how DuckDB reads `%y`:

```bash
.venv/bin/python -I -c "import duckdb; print(duckdb.sql(\"select strptime('01-01-55','%d-%m-%y'), strptime('01-01-68','%d-%m-%y'), strptime('01-01-69','%d-%m-%y'), strptime('01-01-75','%d-%m-%y')\").fetchall())"
```

DuckDB reads 55 and 68 as 2055 and 2068, and 69 and 75 as 1969 and 1975. PowerCenter's `RR` splits at 50, and its `YY` uses the current century, so neither matches DuckDB. This XML only formats 2024–25 dates this way, so the output is right here, but older dates could be wrong by a century. The converter now warns whenever a `TO_DATE` format has a two-digit year.

## 5. Rounding into integer columns

The converter casts scale-0 target columns to `integer`/`bigint`. Oracle's `NUMBER(p,0)` rounds half away from zero. This checks what DuckDB does, and how many rows it affects once the swapped wires send dollar values into those columns:

```bash
.venv/bin/python -I - <<'EOF'
import duckdb
print("double -> bigint:", duckdb.sql("select cast(4.5::double as bigint), cast(5.5::double as bigint), round(4.5::double)").fetchall())
print("tax_paid rows that differ:", duckdb.sql("""
    select count(*) from read_csv('reference/jaffle-shop/seeds/jaffle-data/raw_orders.csv')
    where cast(tax_paid / 100 as bigint) <> round(tax_paid / 100)""").fetchall())
EOF
```

A double-to-bigint cast in DuckDB rounds half to even (4.5 → 4), while `round()` goes half away from zero (4.5 → 5). `STG_ORDERS.TAX_PAID_CENTS` is `number(15,0)` and receives `TAX_PAID / 100`, so 9 orders came out different from what Oracle would store. The fix applies `round()` before casting into integer columns.

## 6. Seed column types

```bash
.venv/bin/python -I - <<'EOF'
import duckdb
print(duckdb.sql("describe select * from read_csv('reference/jaffle-shop/seeds/jaffle-data/raw_supplies.csv')").fetchall()[3])
print("true = 'Y':", duckdb.sql("select true = 'Y'").fetchall())
EOF
```

With auto-detected types, `perishable` loads as `BOOLEAN`, and DuckDB treats `true = 'Y'` as true. So the XML's `PERISHABLE = 'Y'` test would mark the perishable supplies as 1 and hide the trap from check 2. In the XML the source column is `varchar2(50)`, so the seeds are now loaded with the types from the XML's `SOURCE` definitions.

## 7. One order traced by hand

Before the `STG_ORDERS` model existed, I worked out what one row should contain. The order is `9bed808a…`, with raw values `subtotal 700, tax_paid 42, order_total 742`, all in cents.

1. `EXP_ORDERS` computes `SUBTOTAL = 700/100 = 7.00`, `TAX_PAID = 0.42`, `ORDER_TOTAL = 7.42`, and passes the cents through unchanged as `*_CENTS` = 700 / 42 / 742.
2. The connectors into `STG_ORDERS` cross the wires: each dollar port goes to a `*_CENTS` column, and each cents port goes to a plain column (check 1).
3. Then the target column types apply:

| Column | Type | Receives | Stored |
|---|---|---|---|
| `subtotal` | number(15,0) | 700 | 700 |
| `tax_paid` | number(15,0) | 42 | 42 |
| `order_total` | number(12,2) | 742 | 742.00 |
| `subtotal_cents` | number(15,0) | 7.00 | 7 |
| `tax_paid_cents` | number(15,0) | 0.42 | 0 |
| `order_total_cents` | number(12,2) | 7.42 | 7.42 |

The swap sends 0.42 into a column with no decimal places, so the tax disappears from `tax_paid_cents`. This one row tests the expressions, the wiring and the casts together.

## 8. A second agent reviews the finished converter

Once the converter was done, I had a separate agent review the whole repo. It hadn't written any of the code, and it had to reproduce every finding before reporting it. I re-ran the three bugs myself. All seven are errors the building agent made. None of them shows up on the sample export, which is why the tests and the jaffle-shop comparison didn't catch them.

| # | Error | Effect |
|---|---|---|
| 1 | A constant default on a joiner input port was applied after the outer join | an unmatched row got the default in the missing side's columns, instead of NULL |
| 2 | Two instances of one target in a mapping (e.g. two router groups into the same table) were treated as bad input | no project written, exit 1 |
| 3 | Names in `sources.yml` and `dbt_project.yml` were written unquoted, and an empty `OWNERNAME` (normal for flat files) was used as the schema | a column named `NO` reads as `False` and an empty owner as `null`, so `dbt parse` fails for the whole project while the converter exits 0 |
| 4 | The swapped-wires check flagged a plain rename like `o_NAME -> NAME` whenever the step also has a `NAME` port | a false warning |
| 5 | A `{` in a string literal or a warning went into the model as is | dbt's Jinja reads `{#`, `{{` or `{%` and breaks the SQL |
| 6 | `convert` left models from an earlier run in `--out` | dbt builds stale models that aren't in the report |
| 7 | A date parameter default with more than 6 fractional digits couldn't be read | every model using it became a stub |

Each fix came with a test that fails on the code from before the fix and passes after it:

```bash
.venv/bin/pytest -k "outer_join_adds or fills_a_null_input or two_instances or quoted_and_a_source or renamed_output or braces or rerun_removes or nanoseconds"
```
