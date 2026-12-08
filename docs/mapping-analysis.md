# Mapping analysis: `FLOWLINE_DEMO_JAFFLESHOP.xml`

Source: [`reference/flowline-pwc-demo/FLOWLINE_DEMO_JAFFLESHOP.xml`](../reference/flowline-pwc-demo/FLOWLINE_DEMO_JAFFLESHOP.xml) (4,701 lines, PowerCenter 10.2 repository export, Oracle).

This document describes what the XML says. Where the XML's literal behaviour and its apparent intent differ, both are given and the difference is listed under [Unclear points and open questions](#9-unclear-points-and-open-questions). Nothing here has been run in PowerCenter. Statements about PowerCenter runtime behaviour come from Informatica's documented semantics. Where I'm not sure of one, I say so.

---

## 0. Summary

- **It is not one mapping.** The export holds 3 mappings, 1 workflow and 16 target tables: RAW → staging (6 tables) → core marts (5) → enriched marts (5). The task brief says "a mapping", so scope needs deciding (see [Q1](#q1-scope)).
- **It is based on the newer [`dbt-labs/jaffle-shop`](https://github.com/dbt-labs/jaffle-shop)**, with stores, products, supplies and items, **not** on [`jaffle_shop_duckdb`](https://github.com/dbt-labs/jaffle_shop_duckdb), which only has customers, orders and payments. The flowline README says this directly. I cloned both into `reference/`. The staging and core layers match `jaffle-shop` closely. The enriched layer (RFM, KPIs) has no jaffle-shop equivalent.
- **The XML contains traps that make the literal output differ from what the names suggest:**
  1. **Every "Master Outer Join" is wired backwards from the apparent intent.** In PowerCenter, "Master Outer" keeps all *detail* rows. Every one here has the "driving" table on the master side. On the jaffle-shop data this drops 483 orders that have no items from `ORDERS`.
  2. **Cross-wired connectors.** Dollars go into `*_CENTS` columns and cents into dollar columns (`STG_ORDERS`, `STG_PRODUCTS`). `CUSTOMER_360`'s three spend columns are rotated. `PRODUCT_DAILY_PERFORMANCE` has `MARGIN_PCT` and `PERISHABLE_SALES_FLAG` swapped.
  3. **The variable-port "previous row" logic is in the wrong port order.** As written, `CUSTOMER_ORDER_NUMBER` becomes a global running counter and `UNIQUE_CUSTOMERS` is always 0.
  4. **Data/rule mismatches.** `IS_PERISHABLE` tests for `'Y'`/`'1'`, but the data holds `True`/`False`. The region rule puts every store in `AMER`. Order-value banding compares a value that (because of trap 2) is in cents against `50`.
- **For the converter, the biggest decision is literal vs intended semantics.** It should probably follow the XML (that is what "derived from the XML" means) and report every place the literal reading looks wrong. That's your call ([Q2](#q2-literal-vs-intended)).
- **Python:** 3.12.5 is installed and works (details in [§10](#10-environment-check)).

---

## 1. What's in the export

`POWERMART → REPOSITORY REPO_Jaffleshop (Oracle) → FOLDER FLOWLINE_DEMO_JAFFLESHOP`

| Kind | Count | Names |
|---|---|---|
| `SOURCE` | 12 | `RAW.RAW_{CUSTOMERS,ORDERS,ITEMS,PRODUCTS,SUPPLIES,STORES}` (DBD `XEPDB1_Oracle_32_RAW`), `STG.STG_{CUSTOMERS,ORDERS,ORDER_ITEMS,PRODUCTS,SUPPLIES,LOCATIONS}` (DBD `XEPDB1_Oracle_32_STG`) |
| `TARGET` | 16 | `STG_*` (6), `CUSTOMERS, ORDERS, ORDER_ITEMS, PRODUCTS, SUPPLIES` (5), `CUSTOMER_360, ORDER_FINANCIALS, ORDER_ITEM_ENRICHED, PRODUCT_DAILY_PERFORMANCE, STORE_DAILY_KPIS` (5) |
| `MAPPING` | 3 | `m_FL_JS_STAGING_FULL` (24 transformations, 165 connectors), `m_FL_JS_MARTS_CORE` (29 / 277), `m_FL_JS_MARTS_ENRICHED` (45 / 624) |
| `SESSION` | 3 | `s_FL_JS_STAGING_FULL` (reusable, folder-level), `s_FL_JS_MARTS_CORE`, `s_FL_JS_MARTS_ENRICHED` (non-reusable, inside the workflow) |
| `WORKFLOW` | 1 | `wf_FL_JAFFLESHOP_DEMO` |
| `CONFIG` | 1 | `default_session_config` |

No reusable transformations, mapplets, shortcuts, lookups, sequence generators, update strategies, normalizers or stored procedures appear. Every transformation is non-reusable and defined inside its mapping.

The `STG_*` tables exist twice: as `TARGET` definitions written by the staging mapping, and as `SOURCE` definitions read by the two mart mappings. Nothing in the XML formally links the two. The link is by name and schema (`Pre SQL` truncates `STG.<name>`, and the sources have `OWNERNAME="STG"`). In dbt these become `ref()`s, and the converter will have to resolve them by name.

### Workflow

```mermaid
flowchart LR
    Start --> s_FL_JS_STAGING_FULL --> s_FL_JS_MARTS_CORE --> s_FL_JS_MARTS_ENRICHED --> cmd_FL_JS_CREATE_RPT_VIEWS
```

- Links have no conditions (`CONDITION=""`), so each session runs after the previous one regardless of outcome.
- `cmd_FL_JS_CREATE_RPT_VIEWS` is a Command task that runs `sqlplus` against an external `Jaffleshop_RPT views.sql`. That file is **not in the export**, so what it creates is unknown. The command line also contains a plaintext DB connection string with a password. That's not a concern for us, but it's worth not copying anywhere.
- `s_FL_JS_MARTS_ENRICHED` points at a parameter file, `Enriched_Data_Mart_Parameter.txt`, which is **not in the export** (see [Q6](#q6-run-date)).

### Session settings that matter

| Setting | Value | Effect |
|---|---|---|
| Target `Pre SQL` | `TRUNCATE TABLE <schema>.<table>` on all 16 targets | Full reload every run → dbt `table` materialisation |
| Treat source rows as | Insert | No update/delete logic |
| Target load type | Bulk | Not relevant for SQL |
| Enable high precision | NO (all 3 sessions) | Decimal ports are processed as Double (see [Q5](#q5-precision)) |
| Stop on errors | 0 | Rows that hit `ERROR()` are skipped, and the session carries on |
| SQ overrides | none: no SQL Query, Source Filter, User Defined Join, Select Distinct or sorted ports, in either the mapping or the session | Every Source Qualifier is a plain `SELECT <cols> FROM <table>` |

---

## 2. PowerCenter concepts needed to read this file

Brief notes on how the XML elements map to behaviour. These are the rules the converter has to implement.

- **`TRANSFORMATION`** is a definition: its ports (`TRANSFORMFIELD`) and settings (`TABLEATTRIBUTE`). **`INSTANCE`** places a source, target or transformation in the mapping. **`CONNECTOR`** wires `FROMINSTANCE.FROMFIELD → TOINSTANCE.TOFIELD`. The data flow is defined only by connectors. Port names don't matter, which is exactly how the cross-wiring traps work.
- **Port types:** `INPUT`, `OUTPUT` (computed from `EXPRESSION`), `INPUT/OUTPUT` (passthrough), `LOCAL VARIABLE` (computed per row, keeps its value across rows). On joiners, `…/MASTER` marks a master-side port.
- **Evaluation order within an Expression:** input ports, then variable ports **top to bottom in port order**, then output ports. A variable port that references another variable *above* it sees that variable's **current-row** value. One that references a variable *below* it, or itself, sees the **previous row's** value. This matters for [§4.3](#43-variable-port-bug).
- **Source Qualifier (SQ)** is the SELECT from its `ASSOCIATED_SOURCE_INSTANCE`. A source used twice gets two instances (`RAW_PRODUCTS`, `RAW_PRODUCTS1`), which are two separate reads.
- **Joiner:** has one *master* and one *detail* input. Join types:

  | PowerCenter | Keeps | SQL |
  |---|---|---|
  | Normal Join | matches only | `detail INNER JOIN master` |
  | **Master Outer Join** | **all detail rows** + matching master | `detail LEFT JOIN master` |
  | Detail Outer Join | all master rows + matching detail | `master LEFT JOIN detail` |
  | Full Outer Join | everything | `FULL OUTER JOIN` |

  The naming is counter-intuitive: "Master Outer" means the *master* side is the outer, optional one. Non-key output ports come from whichever side the port is on, so after an outer join the "other side's" key can be NULL.
- **Router:** one input group and N output groups, each with a filter expression. A row goes to **every** group whose condition is true. `DEFAULT` gets rows that match none. An unconnected group drops its rows.
- **Union** (`Custom Transformation`, module `pmuniontrans`): `UNION ALL`, with no deduplication.
- **Sorter:** `ORDER BY` on the `ISSORTKEY=YES` ports, in port order. With `Distinct=NO` it doesn't change the row set, so it has no meaning in set-based SQL, *except* when a later variable port depends on row order.
- **Aggregator:** `GROUP BY` on the `EXPRESSIONTYPE=GROUPBY` ports. There are no non-key passthrough ports anywhere in this file, so the "last row wins" quirk doesn't come up.
- **Filter:** `WHERE <Filter Condition>`.
- **Port `DEFAULTVALUE`** on outputs is `NULL`, `0`, or `ERROR('…')`. `ERROR` means a row whose expression fails is dropped and logged. Nothing in these expressions should fail on clean data, so I'd treat these as no-ops.
- **`IIF(cond, a, b)`** treats a NULL condition as false, so it returns `b`.

---

## 3. Mapping 1: `m_FL_JS_STAGING_FULL` (RAW → STG)

Six independent pipelines, one per target. Target load order: CUSTOMERS 1, ORDERS 2, LOCATIONS 3, PRODUCTS 4, SUPPLIES 5, ORDER_ITEMS 6. In dbt the order doesn't matter because the pipelines share no data.

```mermaid
flowchart LR
    RAW_CUSTOMERS[("RAW_CUSTOMERS")] --> SQ_RAW_CUSTOMERS["SQ_RAW_CUSTOMERS"] --> STG_CUSTOMERS[/"STG_CUSTOMERS"/]

    RAW_ORDERS[("RAW_ORDERS")] --> SQ_RAW_ORDERS["SQ_RAW_ORDERS"] --> EXP_ORDERS["EXP_ORDERS<br/><i>Expression</i>"] --> SRT_ORDERS["SRT_ORDERS<br/><i>Sorter</i>"] -->|"⚠ cents/dollars swapped"| STG_ORDERS[/"STG_ORDERS"/]

    RAW_STORES[("RAW_STORES")] --> SQ_RAW_STORES["SQ_RAW_STORES"] --> EXP_LOCATIONS["EXP_LOCATIONS<br/><i>Expression</i>"] --> SRT_LOC_BEFORE["SRT_LOC_BEFORE<br/><i>Sorter</i>"] --> RTR_REGION{"RTR_REGION<br/><i>Router</i>"}
    RTR_REGION -->|G_APAC| SRT_APAC["SRT_APAC"] --> EXP_APAC_RENAME_TRANS["EXP_APAC_RENAME_TRANS"] --> UN_REGIONS["UN_REGIONS<br/><i>Union</i>"]
    RTR_REGION -->|G_AMER| SRT_AMER["SRT_AMER"] --> EXP_AMER_RENAME_TRANS["EXP_AMER_RENAME_TRANS"] --> UN_REGIONS
    RTR_REGION -->|G_EMEA| SRT_EMEA["SRT_EMEA"] --> EXP_EMEA_RENAME_TRANS["EXP_EMEA_RENAME_TRANS"] --> UN_REGIONS
    RTR_REGION -.->|"DEFAULT1 (unconnected)"| X(("dropped"))
    UN_REGIONS --> SRT_LOC_AFTER["SRT_LOC_AFTER<br/><i>Sorter</i>"] --> STG_LOCATIONS[/"STG_LOCATIONS"/]

    RAW_PRODUCTS[("RAW_PRODUCTS")] --> SQ_RAW_PRODUCTS["SQ_RAW_PRODUCTS"] --> EXP_PRODUCTS["EXP_PRODUCTS<br/><i>Expression</i>"] -->|"⚠ price/price_cents swapped"| STG_PRODUCTS[/"STG_PRODUCTS"/]

    RAW_SUPPLIES[("RAW_SUPPLIES")] --> SQ_RAW_SUPPLIES["SQ_RAW_SUPPLIES"] -->|detail| JNR_SUPPLIES_PRODUCTS{{"JNR_SUPPLIES_PRODUCTS<br/><i>Normal Join</i>"}}
    RAW_PRODUCTS1[("RAW_PRODUCTS1")] --> SQ_RAW_PRODUCTS1["SQ_RAW_PRODUCTS1"] -->|"master (SKU only)"| JNR_SUPPLIES_PRODUCTS
    JNR_SUPPLIES_PRODUCTS --> EXP_SUPPLIES["EXP_SUPPLIES<br/><i>Expression</i>"] --> STG_SUPPLIES[/"STG_SUPPLIES"/]

    RAW_ITEMS[("RAW_ITEMS")] --> SQ_RAW_ITEMS["SQ_RAW_ITEMS"] --> EXP_ORDER_ITEMS["EXP_ORDER_ITEMS<br/><i>Expression</i>"] --> STG_ORDER_ITEMS[/"STG_ORDER_ITEMS"/]
```

### 3.1 `STG_CUSTOMERS`
`RAW_CUSTOMERS → SQ_RAW_CUSTOMERS → STG_CUSTOMERS`. A pure rename, done on the connector: `ID→CUSTOMER_ID`, `NAME→CUSTOMER_NAME`.

### 3.2 `STG_ORDERS`
`RAW_ORDERS → SQ_RAW_ORDERS → EXP_ORDERS → SRT_ORDERS → STG_ORDERS`

**EXP_ORDERS** (inputs `ID, CUSTOMER, STORE_ID, ORDERED_AT, SUBTOTAL_IN, TAX_PAID_IN, ORDER_TOTAL_IN`, where the `_IN` names are renamed on the connector from the SQ's `SUBTOTAL` etc.):

| Output | Type | Expression |
|---|---|---|
| ORDER_ID | string(100) | `ID` |
| CUSTOMER_ID | string(100) | `CUSTOMER` |
| LOCATION_ID | string(100) | `STORE_ID` |
| ORDERED_AT_DAY | date/time | `TO_DATE(TO_CHAR(ORDERED_AT, 'DD-MM-YY'), 'DD-MM-YY')` (truncates to the day, by way of a 2-digit year) |
| SUBTOTAL | double | `SUBTOTAL_IN/100` |
| TAX_PAID | double | `TAX_PAID_IN/100` |
| ORDER_TOTAL | decimal(12,2) | `ORDER_TOTAL_IN/100` |
| SUBTOTAL_CENTS | double | `SUBTOTAL_IN` |
| TAX_PAID_CENTS | double | `TAX_PAID_IN` |
| ORDER_TOTAL_CENTS | decimal(12,0) | `ORDER_TOTAL_IN` |

**SRT_ORDERS:** sort by `ORDER_ID` ascending. No distinct. No effect on the result.

**⚠ Connector SRT_ORDERS → STG_ORDERS is cross-wired:**

| From (EXP value) | → target column | Target column type |
|---|---|---|
| `SUBTOTAL` (dollars) | `SUBTOTAL_CENTS` | number(15,0) |
| `TAX_PAID` (dollars) | `TAX_PAID_CENTS` | number(15,0) |
| `ORDER_TOTAL` (dollars) | `ORDER_TOTAL_CENTS` | number(12,2) |
| `SUBTOTAL_CENTS` (cents) | `SUBTOTAL` | number(15,0) |
| `TAX_PAID_CENTS` (cents) | `TAX_PAID` | number(15,0) |
| `ORDER_TOTAL_CENTS` (cents) | `ORDER_TOTAL` | number(12,2) |

So in the physical `STG_ORDERS` table, the `*_CENTS` columns hold dollars and the plain columns hold cents. In Oracle, `SUBTOTAL_CENTS`/`TAX_PAID_CENTS` are also scale 0, so dollar values would be rounded to whole dollars. Downstream mappings read these columns *by their names*, so the swap carries through (see [§4.2](#42-orders) and [§5](#5-mapping-3-m_fl_js_marts_enriched-stg--enriched-marts)).

### 3.3 `STG_LOCATIONS`
`RAW_STORES → SQ_RAW_STORES → EXP_LOCATIONS → SRT_LOC_BEFORE → RTR_REGION → {SRT_APAC|SRT_AMER|SRT_EMEA} → EXP_*_RENAME_TRANS → UN_REGIONS → SRT_LOC_AFTER → STG_LOCATIONS`

**EXP_LOCATIONS:**

| Output | Expression |
|---|---|
| LOCATION_ID | `ID` |
| LOCATION_NAME | `NAME` |
| OPENED_DATE | `TRUNC(OPENED_AT)` |
| TAX_RATE | passthrough, decimal(6,4) |
| REGION | `IIF(TAX_RATE >= 0.15,'EMEA', IIF(TAX_RATE >= 0.09,'APAC','AMER'))` |

**RTR_REGION** groups: `G_APAC: REGION = 'APAC'` (the XML has a trailing `\r\n`, which is harmless), `G_AMER: REGION = 'AMER'`, `G_EMEA: REGION = 'EMEA'`, and `DEFAULT1`, which is **unconnected**.

Each branch is sorted by `LOCATION_ID`, renamed back from `*1/*3/*4` to plain names in an Expression, and recombined by `UN_REGIONS` (UNION ALL). `SRT_LOC_AFTER` re-sorts by `LOCATION_ID`.

**Net effect:** the router, sorters, renames and union amount to an identity. REGION is always one of the three values, because the IIF chain ends in `'AMER'`, and a NULL `TAX_RATE` makes both tests false, so it also gives `'AMER'`. That means `DEFAULT1` is always empty and the three groups don't overlap. In SQL this whole branch is `SELECT …, CASE … END AS region FROM raw_stores`.

On the jaffle-shop data every tax rate is between 0.04 and 0.08, so **every location is `AMER`**. REGION has no equivalent in jaffle-shop.

### 3.4 `STG_PRODUCTS`
`RAW_PRODUCTS → SQ_RAW_PRODUCTS → EXP_PRODUCTS → STG_PRODUCTS`

| Output | Expression |
|---|---|
| PRODUCT_ID | `SKU` |
| PRODUCT_NAME | `NAME` |
| PRODUCT_TYPE | `TYPE` |
| PRODUCT_PRICE | `PRICE/100` |
| PRODUCT_PRICE_CENTS | `PRICE` |
| PRODUCT_DESCRIPTION | `DESCRIPTION` |
| IS_FOOD_ITEM | `IIF(UPPER(LTRIM(RTRIM(TYPE))) = 'JAFFLE', 1, 0)` |
| IS_DRINK_ITEM | `IIF(UPPER(LTRIM(RTRIM(TYPE))) = 'BEVERAGE', 1, 0)` |

**⚠ Cross-wired:** `PRODUCT_PRICE` (dollars) goes to the `PRODUCT_PRICE_CENTS` column, which is number(15,0), and `PRODUCT_PRICE_CENTS` (cents) goes to the `PRODUCT_PRICE` column, which is number(12,2). So `STG_PRODUCTS.PRODUCT_PRICE` physically holds cents (e.g. 1100).

### 3.5 `STG_SUPPLIES`
`RAW_SUPPLIES → SQ_RAW_SUPPLIES (detail) ─┐`
`RAW_PRODUCTS1 → SQ_RAW_PRODUCTS1 (master, SKU only) ─┴→ JNR_SUPPLIES_PRODUCTS → EXP_SUPPLIES → STG_SUPPLIES`

**JNR_SUPPLIES_PRODUCTS:** Normal Join, condition `SKU1 = SKU`, case-sensitive. Only `SKU1` comes from the products side, so this is an **existence filter**: it keeps supplies whose SKU is in `RAW_PRODUCTS`. Equivalent to `WHERE sku IN (SELECT sku FROM raw_products)`, or an inner join, since SKU is the products PK. jaffle-shop has no such filter. On the data every supply SKU exists, so no rows are lost.

**EXP_SUPPLIES:**

| Output | Expression | Default |
|---|---|---|
| SUPPLY_ID | `ID` | NULL |
| SUPPLY_NAME | `NAME` | NULL |
| SUPPLY_COST_CENTS | `COST` | ERROR |
| SUPPLY_COST | `COST/100` | 0 |
| IS_PERISHABLE | `IIF(PERISHABLE = 'Y' OR PERISHABLE = '1', 1, 0)` | 0 |
| PRODUCT_ID | `SKU` | NULL |

Not cross-wired. ⚠ The jaffle-shop `raw_supplies.perishable` values are `True`/`False`, so as written, **`IS_PERISHABLE` is 0 for every row**. That holds only if the Oracle `RAW` table stores the CSV strings unchanged, which the XML can't tell us ([Q4](#q4-perishable)).

`supply_id` is **not unique**: 10 IDs repeat across SKUs. jaffle-shop adds a `supply_uuid` surrogate key for this reason.

### 3.6 `STG_ORDER_ITEMS`
`RAW_ITEMS → SQ_RAW_ITEMS → EXP_ORDER_ITEMS → STG_ORDER_ITEMS`: renames only (`ID→ORDER_ITEM_ID`, `ORDER_ID`, `SKU→PRODUCT_ID`).

---

## 4. Mapping 2: `m_FL_JS_MARTS_CORE` (STG → core marts)

Five targets built from **four independent pipelines**. Staging tables are read several times through separate SQ instances (`STG_ORDERS`, `STG_ORDERS1`, `STG_ORDERS2`, and so on). No target reads another target from this mapping. In particular, `CUSTOMERS` reads `STG_ORDERS` directly, not the `ORDERS` mart (jaffle-shop reads the `orders` mart).

```mermaid
flowchart LR
    subgraph P1["PRODUCTS / SUPPLIES (passthrough)"]
        STG_PRODUCTS[("STG_PRODUCTS")] --> SQ_STG_PRODUCTS --> PRODUCTS[/"PRODUCTS"/]
        STG_SUPPLIES[("STG_SUPPLIES")] --> SQ_STG_SUPPLIES --> SUPPLIES[/"SUPPLIES"/]
    end
    subgraph P2["ORDER_ITEMS"]
        STG_ORDER_ITEMS[("STG_ORDER_ITEMS")] --> SQ_STG_ORDER_ITEMS -->|detail| JNR_ORDER_ITEMS_ORDERS{{"JNR_ORDER_ITEMS_ORDERS<br/><i>Normal</i>"}}
        STG_ORDERS[("STG_ORDERS")] --> SQ_STG_ORDERS -->|master| JNR_ORDER_ITEMS_ORDERS
        JNR_ORDER_ITEMS_ORDERS -->|detail| JNR_ADD_PRODUCTS{{"JNR_ADD_PRODUCTS<br/><i>Normal</i>"}}
        STG_PRODUCTS1[("STG_PRODUCTS1")] --> SQ_STG_PRODUCTS1 -->|master| JNR_ADD_PRODUCTS
        JNR_ADD_PRODUCTS -->|master| JNR_ADD_SUPPLY_COST{{"JNR_ADD_SUPPLY_COST<br/><i>Master Outer</i>"}}
        STG_SUPPLIES1[("STG_SUPPLIES1")] --> SQ_STG_SUPPLIES1 --> SRT_SUPPLIES["SRT_SUPPLIES<br/><i>Sorter</i>"] --> AGG_SUPPLIES_BY_PRODUCT[["AGG_SUPPLIES_BY_PRODUCT"]] -->|detail| JNR_ADD_SUPPLY_COST
        JNR_ADD_SUPPLY_COST --> EXP_ORDER_ITEMS_CALC["EXP_ORDER_ITEMS_CALC"] --> ORDER_ITEMS[/"ORDER_ITEMS"/]
    end
    subgraph P3["ORDERS"]
        STG_ORDER_ITEMS1[("STG_ORDER_ITEMS1")] --> SQ_STG_ORDER_ITEMS1 -->|master| JNR_ITEMS_PRODUCTS{{"JNR_ITEMS_PRODUCTS<br/><i>Normal</i>"}}
        STG_PRODUCTS2[("STG_PRODUCTS2")] --> SQ_STG_PRODUCTS2 -->|detail| JNR_ITEMS_PRODUCTS
        JNR_ITEMS_PRODUCTS -->|master| JNR_ITEMS_SUPPLIES{{"JNR_ITEMS_SUPPLIES<br/><i>Master Outer</i>"}}
        STG_SUPPLIES2[("STG_SUPPLIES2")] --> SQ_STG_SUPPLIES2 --> AGG_SUPPLIES_BY_PRODUCT2[["AGG_SUPPLIES_BY_PRODUCT2"]] -->|detail| JNR_ITEMS_SUPPLIES
        JNR_ITEMS_SUPPLIES --> AGG_ITEMS_BY_ORDER[["AGG_ITEMS_BY_ORDER"]] -->|detail| JNR_ORDERS_ITEMS_AGG{{"JNR_ORDERS_ITEMS_AGG<br/><i>Master Outer</i>"}}
        STG_ORDERS1[("STG_ORDERS1")] --> SQ_STG_ORDERS1 -->|master| JNR_ORDERS_ITEMS_AGG
        JNR_ORDERS_ITEMS_AGG --> EXP_ORDERS_CALC["EXP_ORDERS_CALC"] --> SRT_BY_CUSTOMER["SRT_BY_CUSTOMER<br/><i>Sorter</i>"] --> EXP_CUSTOMER_ORDER_NUM["EXP_CUSTOMER_ORDER_NUM"] --> ORDERS[/"ORDERS"/]
    end
    subgraph P4["CUSTOMERS"]
        STG_ORDERS2[("STG_ORDERS2")] --> SQ_STG_ORDERS2 --> AGG_ORDERS_BY_CUSTOMER[["AGG_ORDERS_BY_CUSTOMER"]] -->|detail| JNR_CUSTOMERS_ORDERS{{"JNR_CUSTOMERS_ORDERS<br/><i>Master Outer</i>"}}
        STG_CUSTOMERS[("STG_CUSTOMERS")] --> SQ_STG_CUSTOMERS -->|master| JNR_CUSTOMERS_ORDERS
        JNR_CUSTOMERS_ORDERS --> EXP_CUSTOMER_METRICS["EXP_CUSTOMER_METRICS"] --> CUSTOMERS[/"CUSTOMERS"/]
    end
```

Target load order (irrelevant for dbt): ORDER_ITEMS 1, SUPPLIES 2, PRODUCTS 3, ORDERS 4, CUSTOMERS 5.

### 4.1 `PRODUCTS`, `SUPPLIES`
Straight copies of `STG_PRODUCTS` and `STG_SUPPLIES`, column for column. That matches jaffle-shop's `products.sql`/`supplies.sql` (`select * from stg_…`). They inherit the staging swap, so `PRODUCTS.PRODUCT_PRICE` holds cents.

### 4.2 `ORDER_ITEMS`

| # | Transformation | Settings |
|---|---|---|
| 1 | **JNR_ORDER_ITEMS_ORDERS** | Normal. Detail = `STG_ORDER_ITEMS(ORDER_ITEM_ID, ORDER_ID, PRODUCT_ID)`, master = `STG_ORDERS(ORDER_ID→ORDER_ID1, ORDERED_AT_DAY)`. Condition `ORDER_ID1 = ORDER_ID`. → `items INNER JOIN orders` |
| 2 | **JNR_ADD_PRODUCTS** | Normal. Detail = step 1, master = `STG_PRODUCTS1(PRODUCT_ID→PRODUCT_ID1, PRODUCT_NAME, PRODUCT_TYPE, PRODUCT_PRICE, IS_FOOD_ITEM, IS_DRINK_ITEM)`. Condition `PRODUCT_ID1 = PRODUCT_ID`. → `INNER JOIN products` |
| 3 | **SRT_SUPPLIES** | Sort by `SUPPLY_ID`. No effect. |
| 4 | **AGG_SUPPLIES_BY_PRODUCT** | GROUP BY `PRODUCT_ID`. `SUPPLY_COST_PER_PRODUCT = SUM(SUPPLY_COST)` (decimal 12,2), `HAS_PERISHABLE_SUPPLY = MAX(IS_PERISHABLE)` |
| 5 | **JNR_ADD_SUPPLY_COST** | **Master Outer**. Master = step 2 (its `PRODUCT_ID` arrives as `PRODUCT_ID1`), detail = step 4. Condition `PRODUCT_ID1 = PRODUCT_ID`. **Literal: `supplies_agg LEFT JOIN items_stream`**, and the output `PRODUCT_ID` comes from the supplies side. |
| 6 | **EXP_ORDER_ITEMS_CALC** | `SUPPLY_COST_PER_PRODUCT = IIF(ISNULL(x), 0, x)`, `HAS_PERISHABLE_SUPPLY = IIF(ISNULL(x), 0, x)`; everything else passes through |

Target columns: `ORDER_ITEM_ID, ORDER_ID, PRODUCT_ID, ORDERED_AT_DAY, PRODUCT_NAME, PRODUCT_TYPE, PRODUCT_PRICE, IS_FOOD_ITEM, IS_DRINK_ITEM, SUPPLY_COST_PER_PRODUCT, HAS_PERISHABLE_SUPPLY`.

The NULL→0 handling in step 6 only makes sense if the *supplies* side can be missing, which points to an intended `items LEFT JOIN supplies_agg` (what jaffle-shop does). As wired, the supplies side is never NULL. Instead, items whose product has no supplies are dropped, and products with supplies but no sales would appear as rows with NULL item columns. On the jaffle-shop data every product has supplies and every product sells, so both readings give the same rows.

`SUPPLY_COST` here is genuinely in dollars (`STG_SUPPLIES` was not swapped), while `PRODUCT_PRICE` is in cents.

### 4.3 `ORDERS`

| # | Transformation | Settings |
|---|---|---|
| 1 | **JNR_ITEMS_PRODUCTS** | Normal. Master = `STG_ORDER_ITEMS1(ORDER_ITEM_ID, ORDER_ID, PRODUCT_ID→PRODUCT_ID1)`, detail = `STG_PRODUCTS2(PRODUCT_ID, PRODUCT_PRICE, IS_FOOD_ITEM, IS_DRINK_ITEM)`. `PRODUCT_ID1 = PRODUCT_ID` |
| 2 | **AGG_SUPPLIES_BY_PRODUCT2** | GROUP BY `PRODUCT_ID`. `SUPPLY_COST_PER_PRODUCT = SUM(SUPPLY_COST)` but typed **decimal(10,0)** (differs from §4.2) |
| 3 | **JNR_ITEMS_SUPPLIES** | **Master Outer**. Master = step 1, detail = step 2 (`PRODUCT_ID→PRODUCT_ID1`). `PRODUCT_ID = PRODUCT_ID1`. Literal: `supplies_agg2 LEFT JOIN items_products` |
| 4 | **AGG_ITEMS_BY_ORDER** | GROUP BY `ORDER_ID`: `ITEMS_COUNT = COUNT(*)`, `ORDER_ITEMS_SUBTOTAL = SUM(PRODUCT_PRICE)`, `ORDER_COST = SUM(IIF(ISNULL(SUPPLY_COST_PER_PRODUCT), 0, SUPPLY_COST_PER_PRODUCT))`, `HAS_FOOD_ITEMS = MAX(IS_FOOD_ITEM)`, `HAS_DRINK_ITEMS = MAX(IS_DRINK_ITEM)`. Money outputs typed decimal(12,0). |
| 5 | **JNR_ORDERS_ITEMS_AGG** | **Master Outer**. Master = `STG_ORDERS1` (all 10 columns, `ORDER_ID→ORDER_ID1`), detail = step 4. `ORDER_ID1 = ORDER_ID`. **Literal: `items_agg LEFT JOIN orders`, so orders with no items are dropped.** |
| 6 | **EXP_ORDERS_CALC** | `SUBTOTAL_RECAL = SUBTOTAL_CENTS/100`, `TAX_PAID_RECAL = TAX_PAID_CENTS/100`, `ORDER_TOTAL_RECAL = ORDER_TOTAL_CENTS/100`. `ORDER_ITEMS_SUBTOTAL_CL`, `ORDER_COST_CL`, `HAS_FOOD_ITEMS_CL`, `HAS_DRINK_ITEMS_CL` = `IIF(ISNULL(x), 0, x)`. `ITEMS_COUNT` arrives but goes nowhere (it's not in the target). |
| 7 | **SRT_BY_CUSTOMER** | Keys in port order: `CUSTOMER_ID, ORDERED_AT_DAY, ORDER_ID` (asc). **Case Sensitive = NO, Null Treated Low = YES.** |
| 8 | **EXP_CUSTOMER_ORDER_NUM** | Variable ports (in this order): `v_PREV_CUSTOMER_ID = CUSTOMER_ID`, `v_ORDER_SEQUENCE = IIF(v_PREV_CUSTOMER_ID = CUSTOMER_ID, v_ORDER_SEQUENCE + 1, 1)`. Output: `CUSTOMER_ORDER_NUMBER = v_ORDER_SEQUENCE` |

Target: `ORDER_ID, CUSTOMER_ID, LOCATION_ID, ORDERED_AT_DAY, SUBTOTAL, TAX_PAID, ORDER_TOTAL` (from the `_RECAL` ports), plus `ORDER_ITEMS_SUBTOTAL, ORDER_COST, HAS_FOOD_ITEMS, HAS_DRINK_ITEMS` (from `_CL`) and `CUSTOMER_ORDER_NUMBER`.

<a id="43-variable-port-bug"></a>**⚠ Variable port order.** `v_PREV_CUSTOMER_ID` sits *above* `v_ORDER_SEQUENCE`, so it is already set to the current row's `CUSTOMER_ID` when the comparison runs. The comparison is therefore always true (except for a NULL customer), and the sequence never resets. **Literal result:** `ROW_NUMBER() OVER (ORDER BY customer_id, ordered_at_day, order_id)`, a single counter across all customers. **Intended result** (and jaffle-shop's): `ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY …)`. The correct PowerCenter pattern would put the `v_ORDER_SEQUENCE` port above `v_PREV_CUSTOMER_ID`.

**⚠ Units.** `SUBTOTAL_CENTS` in `STG_ORDERS` physically holds (rounded) dollars ([§3.2](#32-stg_orders)), so `ORDERS.SUBTOTAL = dollars / 100`. For a $7.00 order that gives 0.07. Likewise, `ORDERS.ORDER_TOTAL` = 7.42/100 → 0.07 after number(12,2). `ORDER_ITEMS_SUBTOTAL` sums `PRODUCT_PRICE`, which is physically cents. These literal values are clearly not meaningful.

**⚠ Join direction.** jaffle-shop does `orders LEFT JOIN order_items_summary`. Here it is the reverse. On the jaffle-shop data **483 of 61,948 orders have no items**, and they would be missing from `ORDERS` as written.

### 4.4 `CUSTOMERS`

| # | Transformation | Settings |
|---|---|---|
| 1 | **AGG_ORDERS_BY_CUSTOMER** | Reads `STG_ORDERS2` directly. GROUP BY `CUSTOMER_ID`: `LIFETIME_ORDERS = COUNT(ORDER_ID)`, `FIRST_ORDER_DATE = MIN(ORDERED_AT_DAY)`, `LAST_ORDER_DATE = MAX(ORDERED_AT_DAY)`, `LIFETIME_SPEND = SUM(ORDER_TOTAL)`, `LIFETIME_SPEND_PRETAX = SUM(SUBTOTAL)`, `LIFETIME_TAX_PAID = SUM(TAX_PAID)` |
| 2 | **JNR_CUSTOMERS_ORDERS** | **Master Outer**. Master = `STG_CUSTOMERS(CUSTOMER_ID, CUSTOMER_NAME)`, detail = step 1 (`CUSTOMER_ID→CUSTOMER_ID1`). `CUSTOMER_ID = CUSTOMER_ID1`. Literal: `orders_agg LEFT JOIN customers`. The output `CUSTOMER_ID` comes from the *customers* side, so it would be NULL for orders whose customer is unknown. |
| 3 | **EXP_CUSTOMER_METRICS** | `*_CL = IIF(ISNULL(x), 0, x)` for orders/spend/pretax/tax. `CUSTOMER_TYPE = IIF(IIF(ISNULL(LIFETIME_ORDERS), 0, LIFETIME_ORDERS) > 1, 'returning', 'new')` |

Target: `CUSTOMER_ID, CUSTOMER_NAME, LIFETIME_ORDERS, FIRST_ORDER_DATE, LAST_ORDER_DATE, LIFETIME_SPEND, LIFETIME_SPEND_PRETAX, LIFETIME_TAX_PAID, CUSTOMER_TYPE`.

The sums use `STG_ORDERS.ORDER_TOTAL/SUBTOTAL/TAX_PAID`, which physically hold **cents**, so `LIFETIME_SPEND` comes out in cents. Intent again looks like `customers LEFT JOIN orders_agg` (jaffle-shop's version). On the data every customer has at least one order, so the rows are the same either way.

---

## 5. Mapping 3: `m_FL_JS_MARTS_ENRICHED` (STG → enriched marts)

One long chain with branches. All five targets descend from a single item-level stream; there are no independent pipelines, as there were in core. One mapping parameter: `$$RUN_DATE` (date/time, default `12/31/2025 00:00:00`).

```mermaid
flowchart LR
    STG_ORDER_ITEMS[("STG_ORDER_ITEMS")] --> SQ_STG_ORDER_ITEMS -->|master| JNR_ITEMS_ORDERS{{"JNR_ITEMS_ORDERS<br/><i>Normal</i>"}}
    STG_ORDERS[("STG_ORDERS")] --> SQ_STG_ORDERS -->|detail| JNR_ITEMS_ORDERS
    JNR_ITEMS_ORDERS -->|master| JNR_ADD_PRODUCTS{{"JNR_ADD_PRODUCTS<br/><i>Normal</i>"}}
    STG_PRODUCTS[("STG_PRODUCTS")] --> SQ_STG_PRODUCTS -->|detail| JNR_ADD_PRODUCTS
    JNR_ADD_PRODUCTS -->|master| JNR_ADD_CUSTOMERS{{"JNR_ADD_CUSTOMERS<br/><i>Master Outer</i>"}}
    STG_CUSTOMERS[("STG_CUSTOMERS")] --> SQ_STG_CUSTOMERS -->|detail| JNR_ADD_CUSTOMERS
    JNR_ADD_CUSTOMERS -->|master| JNR_ADD_LOCATIONS{{"JNR_ADD_LOCATIONS<br/><i>Master Outer</i>"}}
    STG_LOCATIONS[("STG_LOCATIONS")] --> SQ_STG_LOCATIONS -->|detail| JNR_ADD_LOCATIONS
    JNR_ADD_LOCATIONS -->|master| JNR_ADD_SUPPLIES{{"JNR_ADD_SUPPLIES<br/><i>Master Outer</i>"}}
    STG_SUPPLIES[("STG_SUPPLIES")] --> SQ_STG_SUPPLIES --> SRT_SUPPLIES["SRT_SUPPLIES"] --> AGG_SUPPLIES_BY_PRODUCT[["AGG_SUPPLIES_BY_PRODUCT"]] -->|detail| JNR_ADD_SUPPLIES
    JNR_ADD_SUPPLIES --> EXP_ITEM_CALCULATIONS["EXP_ITEM_CALCULATIONS"] --> SRT_ORDER_ID["SRT_ORDER_ID"]
    SRT_ORDER_ID --> ORDER_ITEM_ENRICHED[/"ORDER_ITEM_ENRICHED"/]

    SRT_ORDER_ID --> SRT_BEFORE_AGG_PDP["SRT_BEFORE_AGG_PDP"] --> AGG_BY_PRODUCT_DAY[["AGG_BY_PRODUCT_DAY"]] --> EXP_PRODUCT_METRICS["EXP_PRODUCT_METRICS"] -->|"⚠ 2 cols swapped"| PRODUCT_DAILY_PERFORMANCE[/"PRODUCT_DAILY_PERFORMANCE"/]

    SRT_ORDER_ID --> AGG_ITEMS_BY_ORDER[["AGG_ITEMS_BY_ORDER"]] -->|detail| JNR_ORDERS_ITEMS_AGG{{"JNR_ORDERS_ITEMS_AGG<br/><i>Master Outer</i>"}}
    STG_ORDERS1[("STG_ORDERS1")] --> SQ_STG_ORDERS1 -->|master| JNR_ORDERS_ITEMS_AGG
    JNR_ORDERS_ITEMS_AGG --> EXP_ORDER_FINANCIALS["EXP_ORDER_FINANCIALS"] --> SRT_FOR_CUSTOMER_SEQ["SRT_FOR_CUSTOMER_SEQ"] --> EXP_CUSTOMER_ORDER_NUM["EXP_CUSTOMER_ORDER_NUM"] --> SRT_BEFORE_ROUTER["SRT_BEFORE_ROUTER"] --> RTR_ORDER_VALUE_BAND{"RTR_ORDER_VALUE_BAND"}
    RTR_ORDER_VALUE_BAND -->|HIGH_VALUE| EXP_HIGH_BAND["EXP_HIGH_BAND"] --> UN_ORDER_BANDS["UN_ORDER_BANDS<br/><i>Union</i>"]
    RTR_ORDER_VALUE_BAND -->|STANDARD| EXP_STD_BAND["EXP_STD_BAND"] --> UN_ORDER_BANDS
    RTR_ORDER_VALUE_BAND -.->|"DEFAULT1 (unconnected)"| X(("dropped"))
    UN_ORDER_BANDS --> ORDER_FINANCIALS1[/"ORDER_FINANCIALS"/]

    UN_ORDER_BANDS --> SRT_BEFORE_AGG["SRT_BEFORE_AGG"] --> SRT_FOR_DISTINCT_CUSTOMER["SRT_FOR_DISTINCT_CUSTOMER"] --> EXP_MARK_FIRST_CUSTOMER["EXP_MARK_FIRST_CUSTOMER"] --> AGG_BY_LOCATION_DAY[["AGG_BY_LOCATION_DAY"]] --> EXP_STORE_KPIS["EXP_STORE_KPIS"] -->|master| JNR_ADD_LOCATION_INFO{{"JNR_ADD_LOCATION_INFO<br/><i>Master Outer</i>"}}
    STG_LOCATIONS1[("STG_LOCATIONS1")] --> SQ_STG_LOCATIONS1 -->|detail| JNR_ADD_LOCATION_INFO
    JNR_ADD_LOCATION_INFO --> FIL_LOCS{"FIL_LOCS<br/><i>Filter</i>"} --> STORE_DAILY_KPIS[/"STORE_DAILY_KPIS"/]

    UN_ORDER_BANDS --> AGGTRANS[["AGGTRANS"]] -->|detail| JNR_CUSTOMERS{{"JNR_CUSTOMERS<br/><i>Master Outer</i>"}}
    STG_CUSTOMERS1[("STG_CUSTOMERS1")] --> SQ_STG_CUSTOMERS1 -->|master| JNR_CUSTOMERS
    JNR_CUSTOMERS --> EXP_CUSTOMER_METRICS["EXP_CUSTOMER_METRICS"] --> EXP_RECENCY1["EXP_RECENCY1"] --> EXP_RECENCY2["EXP_RECENCY2"] --> EXP_RFM_SCORES["EXP_RFM_SCORES"] --> EXP_RFM_SEGMENT["EXP_RFM_SEGMENT"] -->|"⚠ 3 cols rotated"| CUSTOMER_360[/"CUSTOMER_360"/]
```

All five targets have load order 1 and `Pre SQL` truncate into `MART.`. The target instance for `ORDER_FINANCIALS` is named `ORDER_FINANCIALS1`, which is cosmetic.

### 5.1 Item stream → `ORDER_ITEM_ENRICHED`

| # | Transformation | Settings |
|---|---|---|
| 1 | **JNR_ITEMS_ORDERS** | Normal. Master = `STG_ORDER_ITEMS(ORDER_ITEM_ID, ORDER_ID, PRODUCT_ID)`, detail = `STG_ORDERS(ORDER_ID→ORDER_ID1, CUSTOMER_ID, LOCATION_ID, ORDERED_AT_DAY)`. `ORDER_ID = ORDER_ID1` |
| 2 | **JNR_ADD_PRODUCTS** | Normal. Master = stream, detail = `STG_PRODUCTS(PRODUCT_ID→PRODUCT_ID1, PRODUCT_NAME, PRODUCT_TYPE, PRODUCT_PRICE, IS_FOOD_ITEM, IS_DRINK_ITEM)`. `PRODUCT_ID = PRODUCT_ID1` |
| 3 | **JNR_ADD_CUSTOMERS** | **Master Outer**. Master = stream, detail = `STG_CUSTOMERS(CUSTOMER_ID→CUSTOMER_ID1, CUSTOMER_NAME)`. `CUSTOMER_ID = CUSTOMER_ID1`. Literal: `customers LEFT JOIN stream` |
| 4 | **JNR_ADD_LOCATIONS** | **Master Outer**. Master = stream, detail = `STG_LOCATIONS(LOCATION_ID→LOCATION_ID1, LOCATION_NAME, TAX_RATE, REGION)`. `LOCATION_ID = LOCATION_ID1`. Literal: `locations LEFT JOIN stream` |
| 5 | **SRT_SUPPLIES** → **AGG_SUPPLIES_BY_PRODUCT** | Sort by `PRODUCT_ID` (case-insensitive, no effect). GROUP BY `PRODUCT_ID`: `SUPPLY_COST_PER_PRODUCT = SUM(SUPPLY_COST)` (12,2), `HAS_PERISHABLE_SUPPLY = MAX(IS_PERISHABLE)` |
| 6 | **JNR_ADD_SUPPLIES** | **Master Outer**. Master = stream, detail = step 5 (`PRODUCT_ID→PRODUCT_ID1`). `PRODUCT_ID = PRODUCT_ID1`. Literal: `supplies_agg LEFT JOIN stream` |
| 7 | **EXP_ITEM_CALCULATIONS** | see below |
| 8 | **SRT_ORDER_ID** | Sort by `ORDER_ID, ORDER_ITEM_ID` (case-insensitive) → target, and feeds §5.2 and §5.3 |

**EXP_ITEM_CALCULATIONS:**

| Port | Kind | Expression |
|---|---|---|
| v_TAX_RATE_CL | var | `IIF(ISNULL(TAX_RATE), 0, TAX_RATE)` |
| v_SUPPLY_COST_CL | var | `IIF(ISNULL(SUPPLY_COST_PER_PRODUCT), 0, SUPPLY_COST_PER_PRODUCT)` |
| v_HAS_PERISHABLE_CL | var | `IIF(ISNULL(HAS_PERISHABLE_SUPPLY_IN), 0, HAS_PERISHABLE_SUPPLY_IN)` |
| v_MARGIN_CALC | var | `IIF(PRODUCT_PRICE = 0, 0, (PRODUCT_PRICE - v_SUPPLY_COST_CL) / PRODUCT_PRICE)` |
| CUSTOMER_NAME | out | `IIF(ISNULL(CUSTOMER_NAME_IN), 'Unknown', CUSTOMER_NAME_IN)` |
| LOCATION_NAME | out | `IIF(ISNULL(LOCATION_NAME_IN), 'Unknown', LOCATION_NAME_IN)` |
| REGION | out | `IIF(ISNULL(REGION_IN), 'Unknown', REGION_IN)` |
| ITEM_REVENUE | out | `PRODUCT_PRICE` |
| ITEM_COGS | out | `v_SUPPLY_COST_CL` |
| ITEM_GROSS_PROFIT | out | `PRODUCT_PRICE - v_SUPPLY_COST_CL` |
| ITEM_GROSS_MARGIN_PCT | out | `v_MARGIN_CALC` |
| ITEM_TAX_ESTIMATE | out | `PRODUCT_PRICE * v_TAX_RATE_CL` |
| ITEM_TOTAL_ESTIMATE | out | `PRODUCT_PRICE + (PRODUCT_PRICE * v_TAX_RATE_CL)` |
| HAS_PERISHABLE_SUPPLY | out | `v_HAS_PERISHABLE_CL` |

These variables reference only ports on the current row (no previous-row logic), so they are plain column expressions in SQL.

**Literal row set of the chain (steps 3, 4, 6).** Each Master Outer keeps unmatched *detail* rows and discards unmatched *master* (stream) rows. Orphan detail rows enter with NULL stream columns, and the *next* join then discards them, because their join key is NULL. So the net effect is: **an item survives only if its customer, location and product-with-supplies all exist** (inner-join behaviour). On top of that, **the last join can add orphan rows, one per supply product with no sales**, with only `SUPPLY_COST_PER_PRODUCT`/`HAS_PERISHABLE_SUPPLY` set. The `'Unknown'` defaults suggest the intent was `stream LEFT JOIN customers/locations/supplies`. On the jaffle-shop data all keys resolve and every product sells, so the item rows come out the same either way.

**Units:** `PRODUCT_PRICE` is physically cents and `SUPPLY_COST_PER_PRODUCT` is dollars, so `ITEM_GROSS_PROFIT` and `ITEM_GROSS_MARGIN_PCT` mix units as written.

### 5.2 `PRODUCT_DAILY_PERFORMANCE`
`SRT_ORDER_ID → SRT_BEFORE_AGG_PDP (sort PRODUCT_ID, ORDERED_AT_DAY) → AGG_BY_PRODUCT_DAY → EXP_PRODUCT_METRICS`

- **AGG_BY_PRODUCT_DAY:** GROUP BY `PRODUCT_ID, PRODUCT_NAME, PRODUCT_TYPE, ORDERED_AT_DAY`. `UNITS_SOLD = COUNT(ORDER_ITEM_ID)`, `REVENUE = SUM(ITEM_REVENUE)`, `COGS = SUM(ITEM_COGS)`, `GROSS_PROFIT = SUM(ITEM_GROSS_PROFIT)`, `PERISHABLE_SALES_FLAG = MAX(HAS_PERISHABLE_SUPPLY)`.
- **EXP_PRODUCT_METRICS:** `MARGIN_PCT = IIF(REVENUE=0, 0, GROSS_PROFIT/REVENUE)`.
- **⚠ Connector swap:** `PERISHABLE_SALES_FLAG → MARGIN_PCT` column and `MARGIN_PCT → PERISHABLE_SALES_FLAG` column. The latter is number(1,0), so the margin gets rounded to 0 or 1.
- `COUNT(ORDER_ITEM_ID)` ignores NULLs, so the orphan supply rows from §5.1 would form a `PRODUCT_ID = NULL` group with `UNITS_SOLD = 0`.

### 5.3 `ORDER_FINANCIALS`

| # | Transformation | Settings |
|---|---|---|
| 1 | **AGG_ITEMS_BY_ORDER** | GROUP BY `ORDER_ID`: `ITEM_LINES = COUNT(ORDER_ITEM_ID)`, `ITEM_REVENUE = SUM(ITEM_REVENUE_IN)`, `ORDER_COGS = SUM(ITEM_COGS)`, `ORDER_GROSS_PROFIT = SUM(ITEM_GROSS_PROFIT)`, `FOOD_ITEM_LINES = SUM(IS_FOOD_ITEM)`, `DRINK_ITEM_LINES = SUM(IS_DRINK_ITEM)` |
| 2 | **JNR_ORDERS_ITEMS_AGG** | **Master Outer**. Master = `STG_ORDERS1(ORDER_ID, CUSTOMER_ID, LOCATION_ID, ORDERED_AT_DAY, SUBTOTAL, TAX_PAID, ORDER_TOTAL)`, detail = step 1 (`ORDER_ID→ORDER_ID1`). Literal: `items_agg LEFT JOIN orders`, so **the 483 item-less orders are dropped**. Output `ORDER_ID` comes from the orders side. |
| 3 | **EXP_ORDER_FINANCIALS** | `ORDER_SUBTOTAL = SUBTOTAL`, `ORDER_TAX_PAID = TAX_PAID`. `v_*_CL = IIF(ISNULL(x_IN), 0, x_IN)` for lines/revenue/cogs/profit/food/drink (`v_DRINK_ITEM_LINES_CL` is typed double, the others decimal). `ORDER_GROSS_MARGIN_PCT = IIF(v_ITEM_REVENUE_CL = 0, 0, v_ORDER_GROSS_PROFIT_CL / v_ITEM_REVENUE_CL)`, `EFFECTIVE_TAX_RATE = IIF(SUBTOTAL = 0, 0, TAX_PAID / SUBTOTAL)`, `FOOD_SHARE_OF_LINES = IIF(v_ITEM_LINES_CL = 0, 0, v_FOOD_ITEM_LINES_CL / v_ITEM_LINES_CL)`, `DRINK_SHARE_OF_LINES` likewise |
| 4 | **SRT_FOR_CUSTOMER_SEQ** | Sort `CUSTOMER_ID, ORDERED_AT_DAY, ORDER_ID` (case-insensitive, nulls high) |
| 5 | **EXP_CUSTOMER_ORDER_NUM** | Same variable-port pattern as [§4.3](#43-variable-port-bug), with the same bug, so it gives a global running counter |
| 6 | **SRT_BEFORE_ROUTER** | Sort by `ORDER_ID`. No effect. |
| 7 | **RTR_ORDER_VALUE_BAND** | `HIGH_VALUE: ORDER_TOTAL >= 50`, `STANDARD: ORDER_TOTAL < 50`, `DEFAULT1` unconnected (it only catches NULL `ORDER_TOTAL`, and those rows are dropped) |
| 8 | **EXP_HIGH_BAND / EXP_STD_BAND** | Add the constant `ORDER_VALUE_BAND = 'HIGH'` / `'STANDARD'` |
| 9 | **UN_ORDER_BANDS** | UNION ALL of the two → target `ORDER_FINANCIALS`, and also feeds §5.4 and §5.5 |

Steps 6–9 are `CASE WHEN order_total >= 50 THEN 'HIGH' WHEN order_total < 50 THEN 'STANDARD' END`, with a `WHERE order_total IS NOT NULL`.

**Units:** `SUBTOTAL/TAX_PAID/ORDER_TOTAL` come from `STG_ORDERS`, so they're physically **cents**. The `>= 50` threshold is therefore 50 cents as written: on the data, 61,465 orders would be HIGH. Read as $50, it's 1,216. `EFFECTIVE_TAX_RATE` is a ratio, so it's unaffected.

### 5.4 `STORE_DAILY_KPIS`

| # | Transformation | Settings |
|---|---|---|
| 1 | **SRT_BEFORE_AGG** → **SRT_FOR_DISTINCT_CUSTOMER** | Sort by `LOCATION_ID, ORDERED_AT_DAY, CUSTOMER_ID, ORDER_ID` (case-insensitive) |
| 2 | **EXP_MARK_FIRST_CUSTOMER** | Variables in order: `v_PREV_LOCATION = LOCATION_ID`, `v_PREV_DAY = ORDERED_AT_DAY`, `v_PREV_CUSTOMER = CUSTOMER_ID`, `v_IS_FIRST_CUSTOMER = IIF(v_PREV_LOCATION = LOCATION_ID AND v_PREV_DAY = ORDERED_AT_DAY AND v_PREV_CUSTOMER = CUSTOMER_ID, 0, 1)`. Output: `IS_FIRST_CUSTOMER` |
| 3 | **AGG_BY_LOCATION_DAY** | GROUP BY `LOCATION_ID, ORDERED_AT_DAY`: `ORDERS_COUNT = COUNT(ORDER_ID)`, `UNIQUE_CUSTOMERS = SUM(IS_FIRST_CUSTOMER)`, `REVENUE_TOTAL = SUM(ORDER_TOTAL)`, `SUBTOTAL_TOTAL = SUM(ORDER_SUBTOTAL)`, `TAX_TOTAL = SUM(ORDER_TAX_PAID)`, `COGS_TOTAL = SUM(ORDER_COGS)`, `GROSS_PROFIT_TOTAL = SUM(ORDER_GROSS_PROFIT)` (typed decimal(12,0)), `HIGH_VALUE_ORDERS = SUM(IIF(ORDER_VALUE_BAND = 'HIGH', 1, 0))` |
| 4 | **EXP_STORE_KPIS** | `GROSS_MARGIN_PCT = IIF(SUBTOTAL_TOTAL = 0, 0, GROSS_PROFIT_TOTAL / SUBTOTAL_TOTAL)` (over *subtotal*, not item revenue), `AVG_ORDER_VALUE = IIF(ORDERS_COUNT = 0, 0, REVENUE_TOTAL / ORDERS_COUNT)`, `HIGH_VALUE_ORDERS_PCT = IIF(ORDERS_COUNT = 0, 0, HIGH_VALUE_ORDERS / ORDERS_COUNT)` |
| 5 | **JNR_ADD_LOCATION_INFO** | **Master Outer**. Master = step 4, detail = `STG_LOCATIONS1(LOCATION_ID→LOCATION_ID1, LOCATION_NAME, REGION)`. Literal: `locations LEFT JOIN kpis`. Output `LOCATION_ID` from the KPI side. |
| 6 | **FIL_LOCS** | `NOT ISNULL(LOCATION_ID)`. This removes the orphan location rows that step 5 adds, so **5 + 6 together are an inner join**: `kpis INNER JOIN locations`. |

**⚠ Same variable-port bug as §4.3.** All three `v_PREV_*` ports are assigned before the comparison, so it's always true and `IS_FIRST_CUSTOMER` is always 0 (1 only if a key is NULL). **Literal: `UNIQUE_CUSTOMERS = 0`.** Intended: `COUNT(DISTINCT customer_id)` per location and day.

### 5.5 `CUSTOMER_360`

| # | Transformation | Settings |
|---|---|---|
| 1 | **AGGTRANS** | From `UN_ORDER_BANDS`. GROUP BY `CUSTOMER_ID`: `COUNT_LIFETIME_ORDERS = COUNT(ORDER_ID)`, `FIRST_ORDERED_AT = MIN(ORDERED_AT_DAY)`, `LAST_ORDERED_AT = MAX(ORDERED_AT_DAY)`, `LIFETIME_SPEND = SUM(ORDER_TOTAL)`, `LIFETIME_SPEND_PRETAX = SUM(ORDER_SUBTOTAL)`, `LIFETIME_TAX_PAID = SUM(ORDER_TAX_PAID)`, `LIFETIME_COGS = SUM(ORDER_COGS)`, `LIFETIME_GROSS_PROFIT = SUM(ORDER_GROSS_PROFIT)`, `HIGH_VALUE_ORDERS = SUM(IIF(ORDER_VALUE_BAND = 'HIGH', 1, 0))` |
| 2 | **JNR_CUSTOMERS** | **Master Outer**. Master = `STG_CUSTOMERS1(CUSTOMER_ID→CUSTOMER_ID1, CUSTOMER_NAME)`, detail = step 1. `CUSTOMER_ID1 = CUSTOMER_ID`. Literal: `orders_agg LEFT JOIN customers`, so customers with no orders never appear. |
| 3 | **EXP_CUSTOMER_METRICS** | `v_*_CL = IIF(ISNULL(x), 0, x)` for orders, spend, pretax, tax, cogs, profit and high-value. `AVG_ORDER_VALUE = IIF(v_ORDERS_CL=0, 0, v_SPEND_CL/v_ORDERS_CL)`, `CUSTOMER_TYPE = IIF(v_ORDERS_CL>1, 'returning', 'new')` |
| 4 | **EXP_RECENCY1** | `RECENCY_DAYS_TEMP = IIF(ISNULL(LAST_ORDERED_AT), 9999, DATE_DIFF(TRUNC($$RUN_DATE), TRUNC(LAST_ORDERED_AT), 'DD'))` |
| 5 | **EXP_RECENCY2** | Recomputes the same expression as `RECENCY_DAYS`. `RECENCY_DAYS_TEMP` is received and ignored, so step 4 is redundant. |
| 6 | **EXP_RFM_SCORES** | `R_SCORE = IIF(RECENCY_DAYS<=30, 3, IIF(RECENCY_DAYS<=90, 2, 1))`, `F_SCORE = IIF(COUNT_LIFETIME_ORDERS>=5, 3, IIF(COUNT_LIFETIME_ORDERS>=2, 2, 1))`, `M_SCORE = IIF(LIFETIME_SPEND>=200, 3, IIF(LIFETIME_SPEND>=50, 2, 1))`, `RFM_SCORE = R*100 + F*10 + M` |
| 7 | **EXP_RFM_SEGMENT** | `RFM_SEGMENT = IIF(COUNT_LIFETIME_ORDERS=0,'PROSPECT', IIF(RFM_SCORE=333,'CHAMPION', IIF(R_SCORE=3 AND F_SCORE>=2 AND M_SCORE>=2,'LOYAL', IIF(R_SCORE=1 AND F_SCORE>=2,'AT_RISK','STANDARD'))))` |

**⚠ Connector rotation into the target:** `LIFETIME_SPEND → LIFETIME_SPEND_PRETAX`, `LIFETIME_SPEND_PRETAX → LIFETIME_TAX_PAID`, `LIFETIME_TAX_PAID → LIFETIME_SPEND`. Note that the RFM scores were computed upstream from the correct `LIFETIME_SPEND`; only the stored columns are rotated.

Other literal effects:
- `'PROSPECT'` can never occur, because the join drops customers with no orders.
- Spend is in cents, so the `M_SCORE` thresholds of 50/200 are cents as written.
- With the default `$$RUN_DATE` of 2025-12-31 and the data ending 2025-08-31, every customer has recency ≥ 122 days, so `R_SCORE = 1` for everyone.
- `COUNT_LIFETIME_ORDERS` excludes the 483 item-less orders (they were dropped in §5.3) and any order with a NULL `ORDER_TOTAL`.

---

## 6. PowerCenter functions → SQL

Everything that appears in an expression, router group, filter or join condition:

| PowerCenter | Where | SQL equivalent | Notes |
|---|---|---|---|
| `IIF(c, a, b)` | all 3 | `CASE WHEN c THEN a ELSE b END` | NULL `c` → `b` in both, so the semantics match |
| `ISNULL(x)` | core, enriched | `x IS NULL` | |
| `NOT`, `AND`, `OR`, `=`, `<`, `<=`, `>=`, `+ - * /` | all 3 | same | `=` on strings is case-sensitive in PowerCenter expressions. Division: PowerCenter returns a fractional result. **Integer ÷ integer truncates in Postgres** (e.g. `FOOD_ITEM_LINES / ITEM_LINES`); Snowflake and DuckDB's `/` return a fractional result, so nothing special is needed for DuckDB. |
| `UPPER`, `LTRIM`, `RTRIM` (1-arg) | staging | `UPPER`, `LTRIM`, `RTRIM` (or `TRIM`) | 1-arg forms trim spaces |
| `TO_CHAR(date, 'DD-MM-YY')` | staging | `strftime`/`to_char` | Only used in a round trip: |
| `TO_DATE(str, 'DD-MM-YY')` | staging | `strptime`/`to_date` | `TO_DATE(TO_CHAR(ts,'DD-MM-YY'),'DD-MM-YY')` ≈ `CAST(ts AS DATE)` / `date_trunc('day', ts)`. The 2-digit year means the century has to be inferred; see [Q7](#q7-yy). Same result for 2024–2025 data. |
| `TRUNC(date)` | staging, enriched | `date_trunc('day', x)` / `CAST(x AS DATE)` | With no format argument, truncates to the day |
| `DATE_DIFF(d1, d2, 'DD')` | enriched | `date_diff('day', d2, d1)` (DuckDB) / `DATEDIFF(day, d2, d1)` | PowerCenter returns d1 − d2. Argument order flips in most SQL dialects. |
| `SUM`, `MIN`, `MAX`, `COUNT(port)` | core, enriched | same | All ignore NULLs |
| `COUNT(*)` | core | `COUNT(*)` | |
| `ERROR('msg')` | all 3 (port default values only) | none needed | Row-level error handling. With clean data, ignore. |
| `$$RUN_DATE` | enriched | dbt `var('run_date', '2025-12-31')` | Mapping parameter. The param file may override the default. |

Non-expression constructs, for completeness:

| PowerCenter | SQL |
|---|---|
| Source Qualifier (no overrides) | `SELECT cols FROM source` / `{{ source() }}` or `{{ ref() }}` |
| Expression (no previous-row variables) | `SELECT` list with computed columns |
| Expression with previous-row variables | Window function (`ROW_NUMBER`, `COUNT(DISTINCT)`, `LAG`) or a literal emulation; see [Q3](#q3-variable-ports) |
| Joiner | `JOIN` (direction per the table in §2) |
| Aggregator | `GROUP BY` |
| Router + per-group Expression + Union | `CASE` column + `WHERE` that drops rows matching no group (if `DEFAULT` unconnected) |
| Union | `UNION ALL` |
| Sorter (Distinct=NO) | nothing, unless feeding row-order logic |
| Filter | `WHERE` |
| Target Pre SQL `TRUNCATE` | `materialized='table'` |

---

## 7. Comparison with jaffle shop

### Which jaffle shop?

| | [`jaffle_shop_duckdb`](../reference/jaffle_shop_duckdb) (the link in the brief) | [`jaffle-shop`](../reference/jaffle-shop) (what the XML reimplements) |
|---|---|---|
| Raw tables | customers (first/last name), orders (user_id, order_date, status), payments | customers (name), orders (subtotal/tax/total cents, store_id, ordered_at), items, products, supplies, stores |
| Marts | `customers`, `orders` (payment pivots) | `customers`, `orders`, `order_items`, `products`, `supplies`, `locations` |
| Overlap with the XML | Column names and logic barely overlap (no payments in the XML, no products in duckdb) | Staging and core match almost one-to-one |

**`jaffle_shop_duckdb` is not a useful correctness reference for this XML.** `jaffle-shop` is. Its seeds (`reference/jaffle-shop/seeds/jaffle-data/`: 935 customers, 61,948 orders, 90,900 items, 10 products, 65 supplies, 6 stores) are presumably what the Oracle `RAW` tables were loaded from, though the XML can't confirm that. The useful part of `jaffle_shop_duckdb` is the *setup*: a self-contained dbt + DuckDB project with seeds, which is a good template for running whatever we generate. Note that `jaffle-shop` itself declares `require-dbt-version: ">=2.0.0"` and depends on `dbt_utils`.

### Model by model (XML vs `jaffle-shop`)

| XML target | jaffle-shop model | Differences |
|---|---|---|
| `STG_CUSTOMERS` | `stg_customers` | Same |
| `STG_ORDERS` | `stg_orders` | Same columns; jaffle-shop calls the day column `ordered_at` (truncated to day) where the XML says `ordered_at_day`. **Cents/dollars columns swapped by the connectors.** jaffle-shop uses `cents_to_dollars()` = `(x/100)::numeric(16,2)`. |
| `STG_LOCATIONS` | `stg_locations` | XML adds `REGION` (derived from tax rate). Same `opened_date` truncation. |
| `STG_PRODUCTS` | `stg_products` | XML adds `PRODUCT_PRICE_CENTS`. Booleans become 1/0 ints. Type match is `UPPER(TRIM(type))` vs jaffle-shop's exact `type = 'jaffle'`. **Price columns swapped.** |
| `STG_SUPPLIES` | `stg_supplies` | XML filters to SKUs present in products; adds `SUPPLY_COST_CENTS`. No `supply_uuid`. `is_perishable` is 1/0 from `'Y'/'1'`, vs jaffle-shop passing the boolean straight through, so it's **all 0 on this data**. |
| `STG_ORDER_ITEMS` | `stg_order_items` | Same |
| `PRODUCTS` | `products` | Same (passthrough) |
| `SUPPLIES` | `supplies` | Same (passthrough) |
| — | `locations` | **No core-mart equivalent in the XML.** `STG_LOCATIONS` is only used by the enriched mapping. |
| `ORDER_ITEMS` | `order_items` | jaffle-shop: items LEFT JOIN orders/products/supplies_agg. XML: inner joins to orders and products, Master Outer to supplies (see §4.2). XML adds `PRODUCT_TYPE` and `HAS_PERISHABLE_SUPPLY`. Column names differ: `SUPPLY_COST_PER_PRODUCT` vs `supply_cost`. |
| `ORDERS` | `orders` | jaffle-shop has `count_food_items`, `count_drink_items`, `count_order_items`, `is_food_order`/`is_drink_order` booleans. XML has only `HAS_FOOD_ITEMS`/`HAS_DRINK_ITEMS` (MAX of 1/0) and computes but discards the item count. jaffle-shop: `orders LEFT JOIN items_summary`; XML: reversed (drops 483 orders). `customer_order_number`: jaffle-shop partitions by customer and orders by `ordered_at`; XML as written is a global counter. XML recomputes subtotal/tax/total from the `_CENTS` columns. |
| `CUSTOMERS` | `customers` | jaffle-shop aggregates the `orders` *mart* and uses `count(distinct order_id)`. XML aggregates `STG_ORDERS` with `COUNT(ORDER_ID)`. Same on this data since order_id is unique. Same `customer_type` rule. jaffle-shop: `customers LEFT JOIN summary`; XML: reversed. Column names differ (`LIFETIME_ORDERS`/`FIRST_ORDER_DATE` vs `count_lifetime_orders`/`first_ordered_at`). |
| `ORDER_ITEM_ENRICHED`, `ORDER_FINANCIALS`, `PRODUCT_DAILY_PERFORMANCE`, `STORE_DAILY_KPIS`, `CUSTOMER_360` | — | **No jaffle-shop equivalent.** Only the XML itself can say what these should contain. |

### What this means for "compare against jaffle shop later"

- Only 11 of the 16 targets have a counterpart, and only in `jaffle-shop`. For the 6 staging and 2 passthrough tables, a row-for-row diff against `jaffle-shop` makes sense once the cents/dollars swap and the boolean→int differences are accounted for.
- For `ORDERS`, `ORDER_ITEMS` and `CUSTOMERS`, the diff will show differences that come *from the XML* (join direction, the order-number bug, column sets). Those are expected differences, not converter bugs, *if* we convert literally.
- For the 5 enriched targets there's nothing external to compare against. The check has to be self-consistency (e.g. `ORDER_FINANCIALS.ITEM_REVENUE` summed equals `ORDER_ITEM_ENRICHED.ITEM_REVENUE` summed) plus hand-verified examples.

---

## 8. Data facts used above

Computed from the `jaffle-shop` seed CSVs, assuming those are what's loaded into `RAW`:

| Fact | Value | Why it matters |
|---|---|---|
| Orders with no items | **483** / 61,948 | Dropped from `ORDERS`/`ORDER_FINANCIALS`/`CUSTOMER_360` counts under the literal join direction |
| Customers with no orders | 0 | Literal and intended `CUSTOMERS` row counts match |
| Products without supplies / never ordered | 0 / 0 | Literal and intended `ORDER_ITEMS` rows match |
| Orders with unknown customer/store; items with unknown order/product | 0 | Inner and outer joins agree on the item stream |
| `perishable` values | `True` ×30, `False` ×35 | `'Y'`/`'1'` test → `IS_PERISHABLE = 0` everywhere |
| Store tax rates | 0.04–0.08 | `REGION = 'AMER'` for all 6 |
| Duplicate `supply_id` | 10 IDs | `supply_id` is not a valid unique key |
| Money values | all whole cents, `subtotal + tax = total` on every row | Rounding only shows up through the column-swap and scale-0 issues |
| Orders per customer per day | never > 1 | Day truncation doesn't create ties in the order-number ordering |
| `ordered_at` range | 2024-09-01 → 2025-08-31 | `$$RUN_DATE` default (2025-12-31) → recency ≥ 122 days → `R_SCORE = 1` for all |
| `order_total` ≥ 5000 cents (≥ $50) | 1,216 orders (vs 61,465 that are ≥ 50 cents) | Size of the HIGH/STANDARD banding difference |

---

## 9. Unclear points and open questions

These are places where the XML alone doesn't settle the answer, or where it says something that looks unintended. I haven't guessed at any of them.

<a id="q1-scope"></a>**Q1. Scope.** The brief says "a mapping" → "a dbt model". The export has 3 mappings feeding 16 targets, chained through the `STG` tables. Options: convert one mapping, convert all three, or treat each *target* as a dbt model (16 models). The last seems most natural in dbt. **Needs a decision.**

<a id="q2-literal-vs-intended"></a>**Q2. Literal vs intended semantics.** The XML contains things that look like planted traps, or genuine bugs: the Master Outer direction (§4.2–4.4, §5.1, §5.3–5.5), the cross-wired connectors (§3.2, §3.4, §5.2, §5.5), and the variable-port order (§4.3, §5.4). A converter that follows the XML exactly will reproduce output that is plainly wrong (e.g. order totals of 0.07). A converter that "fixes" them is no longer derived from the XML. My reading is: convert literally, and emit a warning for each pattern (join whose NULL handling implies the other direction, connector whose source and target names disagree, variable port that reads a later-assigned value), maybe with an opt-in "corrected" mode. **Your call.**

<a id="q3-variable-ports"></a>**Q3. Previous-row variable ports in SQL.** The literal behaviour depends on the upstream Sorter's order (case-insensitive sort, nulls high/low). As written, the two cases reduce to clean SQL: a global `ROW_NUMBER()` over the sorter keys, and a constant 0. In general, though, emulating stateful variable ports in SQL is only possible pattern by pattern. Recognising these specific patterns is feasible; a general solution isn't.

<a id="q4-perishable"></a>**Q4. What's actually in `RAW_SUPPLIES.PERISHABLE`?** It's `varchar2(50)` in Oracle. If the CSV was loaded as-is it holds `True`/`False`, and the `'Y'`/`'1'` test fails for every row. If the loader converted it, it might match. The XML can't tell us.

<a id="q5-precision"></a>**Q5. Decimal ports with scale 0 holding money.** Examples: `AGG_ITEMS_BY_ORDER.ORDER_ITEMS_SUBTOTAL` decimal(12,0), `AGG_SUPPLIES_BY_PRODUCT2` decimal(10,0), `AGG_BY_LOCATION_DAY.GROSS_PROFIT_TOTAL` decimal(12,0), `EXP_ORDERS.ORDER_TOTAL_CENTS` decimal(12,0). High precision is disabled in every session, which as I understand it means PowerCenter processes Decimal ports as Double. I'm **not certain** whether port scale is still enforced (rounding to whole units) in that mode. The target columns are number(12,2) in those cases, *except* the `STG_ORDERS`/`STG_PRODUCTS` columns that receive the swapped values, which are number(15,0). Oracle *would* round those. Suggest: ignore intermediate port scale, apply the target column types as casts in the final SELECT, and flag the scale-0 money ports.

<a id="q6-run-date"></a>**Q6. `$$RUN_DATE`.** The default is `12/31/2025 00:00:00`, but the session points at `Enriched_Data_Mart_Parameter.txt`, which isn't in the export and may override it. Recency, `R_SCORE` and the RFM segment depend on it. Proposal: a dbt `var` that defaults to the XML default.

<a id="q7-yy"></a>**Q7. `TO_DATE(TO_CHAR(ORDERED_AT,'DD-MM-YY'),'DD-MM-YY')`.** It looks like a "truncate to day" idiom, but it goes through a 2-digit year. I believe PowerCenter's `YY` resolves to the current century (unlike `RR`), which makes it equivalent to day truncation for 2000–2099 dates. I haven't verified that. It's irrelevant for 2024–2025 data.

**Q8. Command task and report views.** `cmd_FL_JS_CREATE_RPT_VIEWS` runs an external SQL file that isn't in the export. Assumed out of scope.

**Q9. Output naming and types.** Should dbt models keep the Oracle names (`STG_ORDERS`, `MART.CUSTOMERS`, upper case) or use jaffle-shop-style names? Should 1/0 flags stay integers or become booleans? Literal conversion keeps names and types. Comparing against jaffle-shop will need a mapping layer either way.

**Q10. Target dialect.** The XML targets Oracle. The comparison project is DuckDB. I'm assuming the generated SQL targets DuckDB (division, `date_diff` argument order and `TRUNC` all differ by dialect).

**Smaller observations** (not ambiguous, just worth knowing):
- Redundancies the converter will see but SQL can drop: the sorters, the APAC/AMER/EMEA split-and-union, `EXP_RECENCY1`, `ITEMS_COUNT` in core, `AGG_SUPPLIES_BY_PRODUCT2` duplicating `AGG_SUPPLIES_BY_PRODUCT` (except the scale), and repeated reads of the same staging table.
- `RTR_REGION.G_APAC` has a trailing `\r\n` in its expression. The converter should strip whitespace.
- `HIGH_VALUE_ORDERS` changes type along the way: integer in `AGG_BY_LOCATION_DAY`, decimal(10,4) in `EXP_STORE_KPIS`, number(15,0) in the target. It's harmless.
- The XML is `Windows-1252`-encoded. Parse it as bytes, or with that encoding declared. Python's `ElementTree` handles it from the XML declaration.

---

## 10. Environment check

| Item | Status |
|---|---|
| `python3` | **3.12.5** (python.org framework build at `/Library/Frameworks/Python.framework/Versions/3.12`), first on `PATH`. `/usr/local/bin/python3` and `/usr/bin/python3` also exist. |
| `pip` | 24.2 (for 3.12) |
| `venv` / `ensurepip` | available |
| Already installed globally | `lxml` 5.3.1. No `dbt`, `duckdb` or `pytest`. |
| `uv`, `pyenv` | not installed (`brew` is) |
| Stdlib XML parsing | Works. Everything in this document was produced with `xml.etree.ElementTree` and no extra packages. |

Notes for later:
- `jaffle_shop_duckdb` pins Python **3.13** (`.python-version`, `requires-python = ">=3.13"`) with `dbt-core>=1.12`, `dbt-duckdb>=1.10.1`. Running that project unmodified via `uv` would want 3.13. That doesn't block a converter written in 3.12. `dbt-core` 1.12.8 and `dbt-duckdb` 1.11.1 install and run fine on 3.12 in the project venv.
- `jaffle-shop` requires dbt ≥ 2.0 and `dbt_utils`. That only matters if we try to run it, rather than read its SQL and seeds.
- Suggest a project venv (`python3 -m venv .venv`) rather than installing globally.
