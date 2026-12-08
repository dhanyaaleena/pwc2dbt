"""Reader tests: counts and specific details checked against docs/mapping-analysis.md."""

import textwrap

import pytest

from pwc2dbt.ir import Connector, Parameter
from pwc2dbt.reader import ReaderError, read_export

STAGING, CORE, ENRICHED = "m_FL_JS_STAGING_FULL", "m_FL_JS_MARTS_CORE", "m_FL_JS_MARTS_ENRICHED"


# ------------------------------------------------------------ real export


def test_top_level_counts(sample_repo):
    assert len(sample_repo.sources) == 12
    assert len(sample_repo.targets) == 16
    assert sorted(m.name for m in sample_repo.mappings) == sorted([STAGING, CORE, ENRICHED])


@pytest.mark.parametrize(
    "mapping, transformations, instances, connectors",
    [(STAGING, 24, 37, 165), (CORE, 29, 46, 277), (ENRICHED, 45, 59, 624)],
)
def test_mapping_counts(sample_repo, mapping, transformations, instances, connectors):
    m = sample_repo.mapping(mapping)
    assert (len(m.transformations), len(m.instances), len(m.connectors)) == (transformations, instances, connectors)


def test_table_definitions(sample_repo):
    raw_orders = sample_repo.sources[("XEPDB1_Oracle_32_RAW", "RAW_ORDERS")]
    assert (raw_orders.owner, raw_orders.dbd) == ("RAW", "XEPDB1_Oracle_32_RAW")
    total = raw_orders.column("ORDER_TOTAL")
    assert (total.datatype, total.precision, total.scale) == ("number(p,s)", 12, 2)
    assert [c.name for c in sample_repo.targets["STG_CUSTOMERS"].columns] == ["CUSTOMER_ID", "CUSTOMER_NAME"]


def test_joiner_master_ports_and_settings(sample_repo):
    jnr = sample_repo.mapping(CORE).transformation_of("JNR_ADD_SUPPLY_COST")
    assert jnr.type == "Joiner"
    assert jnr.attributes["Join Type"] == "Master Outer Join"
    assert jnr.attributes["Join Condition"] == "PRODUCT_ID1 = PRODUCT_ID"
    assert {p.name for p in jnr.ports if p.is_master} == {
        "ORDER_ITEM_ID", "ORDER_ID", "ORDERED_AT_DAY", "PRODUCT_NAME", "PRODUCT_TYPE",
        "PRODUCT_PRICE", "IS_FOOD_ITEM", "IS_DRINK_ITEM", "PRODUCT_ID1",
    }  # fmt: skip
    # detail side: the supplies aggregate
    assert {p.name for p in jnr.ports if not p.is_master} == {
        "PRODUCT_ID", "SUPPLY_COST_PER_PRODUCT", "HAS_PERISHABLE_SUPPLY",
    }  # fmt: skip
    master_key = jnr.port("PRODUCT_ID1")
    assert master_key.is_input and not master_key.is_output


def test_router_groups_and_ref_fields(sample_repo):
    rtr = sample_repo.mapping(STAGING).transformation_of("RTR_REGION")
    groups = {g.name: g for g in rtr.groups}
    assert [g.name for g in rtr.groups] == ["INPUT", "G_APAC", "G_AMER", "G_EMEA", "DEFAULT1"]  # by ORDER
    assert groups["G_APAC"].condition == "REGION = 'APAC'"  # XML has a trailing \r\n
    assert groups["DEFAULT1"].type == "OUTPUT/DEFAULT" and groups["DEFAULT1"].condition is None
    assert groups["INPUT"].condition is None
    out = rtr.port("LOCATION_ID1")
    assert (out.group, out.ref_field, out.is_output) == ("G_APAC", "LOCATION_ID", True)


def test_union_field_dependencies(sample_repo):
    un = sample_repo.mapping(STAGING).transformation_of("UN_REGIONS")
    assert un.type == "Custom Transformation"
    assert un.attributes["Module Identifier"] == "pmuniontrans"
    assert len(un.field_dependencies) == 15
    assert ("LOCATION_ID3", "LOCATION_ID") in un.field_dependencies


def test_variable_ports_keep_xml_order(sample_repo):
    exp = sample_repo.mapping(CORE).transformation_of("EXP_CUSTOMER_ORDER_NUM")
    variables = [p.name for p in exp.ports if p.is_variable]
    assert variables == ["v_PREV_CUSTOMER_ID", "v_ORDER_SEQUENCE"]  # order matters for the bug
    assert exp.port("v_ORDER_SEQUENCE").expression == "IIF(v_PREV_CUSTOMER_ID = CUSTOMER_ID, v_ORDER_SEQUENCE + 1, 1)"


def test_aggregator_and_sorter_flags(sample_repo):
    core = sample_repo.mapping(CORE)
    agg = core.transformation_of("AGG_ORDERS_BY_CUSTOMER")
    assert [p.name for p in agg.ports if p.is_group_by] == ["CUSTOMER_ID"]
    srt = core.transformation_of("SRT_BY_CUSTOMER")
    assert [p.name for p in srt.ports if p.is_sort_key] == ["CUSTOMER_ID", "ORDERED_AT_DAY", "ORDER_ID"]
    assert (srt.attributes["Case Sensitive"], srt.attributes["Null Treated Low"]) == ("NO", "YES")


def test_instances(sample_repo):
    staging = sample_repo.mapping(STAGING)
    sq = staging.instances["SQ_RAW_ORDERS"]
    assert (sq.kind, sq.associated_source) == ("transformation", "RAW_ORDERS")
    assert staging.instances["RAW_ORDERS"].dbd == "XEPDB1_Oracle_32_RAW"
    assert staging.instances["STG_ORDERS"].attributes["Pre SQL"] == "TRUNCATE TABLE STG.STG_ORDERS"
    # same source read twice -> two instances of one definition
    assert staging.instances["RAW_PRODUCTS1"].ref_name == "RAW_PRODUCTS"
    # target instance name differs from its definition
    fin = sample_repo.mapping(ENRICHED).instances["ORDER_FINANCIALS1"]
    assert (fin.kind, fin.ref_name) == ("target", "ORDER_FINANCIALS")


def test_connectors_kept_literally(sample_repo):
    # the cents/dollars swap into STG_ORDERS must survive as-is
    conns = set(sample_repo.mapping(STAGING).connectors)
    assert Connector("SRT_ORDERS", "SUBTOTAL", "STG_ORDERS", "SUBTOTAL_CENTS") in conns
    assert Connector("SRT_ORDERS", "SUBTOTAL_CENTS", "STG_ORDERS", "SUBTOTAL") in conns


def test_mapping_parameter(sample_repo):
    assert sample_repo.mapping(ENRICHED).parameters == {
        "$$RUN_DATE": Parameter("$$RUN_DATE", "date/time", "12/31/2025 00:00:00")
    }
    assert sample_repo.mapping(CORE).parameters == {}


# ------------------------------------------------------------ small inline exports

MINI = """\
<?xml version="1.0" encoding="Windows-1252"?>
<POWERMART><REPOSITORY NAME="R"><FOLDER NAME="F">
  <SOURCE NAME="SRC" OWNERNAME="RAW" DBDNAME="D"><SOURCEFIELD NAME="ID" DATATYPE="varchar2" PRECISION="10" SCALE="0"/></SOURCE>
  <TARGET NAME="TGT"><TARGETFIELD NAME="ID" DATATYPE="varchar2" PRECISION="10" SCALE="0"/></TARGET>
  <TRANSFORMATION NAME="EXP_SHARED" TYPE="Expression" REUSABLE="YES">
    <TRANSFORMFIELD NAME="ID" PORTTYPE="INPUT/OUTPUT" DATATYPE="string" PRECISION="10" SCALE="0"/>
  </TRANSFORMATION>
  <MAPPING NAME="m">
    <TRANSFORMATION NAME="SQ_SRC" TYPE="Source Qualifier">
      <TRANSFORMFIELD NAME="ID" PORTTYPE="INPUT/OUTPUT" DATATYPE="string" PRECISION="10" SCALE="0"/>
    </TRANSFORMATION>
    <INSTANCE NAME="SRC" TYPE="SOURCE" TRANSFORMATION_NAME="SRC" TRANSFORMATION_TYPE="Source Definition"/>
    <INSTANCE NAME="SQ_SRC" TYPE="TRANSFORMATION" TRANSFORMATION_NAME="SQ_SRC" TRANSFORMATION_TYPE="Source Qualifier">
      <ASSOCIATED_SOURCE_INSTANCE NAME="SRC"/>
    </INSTANCE>
    <INSTANCE NAME="EXP_SHARED" TYPE="TRANSFORMATION" TRANSFORMATION_NAME="EXP_SHARED" TRANSFORMATION_TYPE="Expression" REUSABLE="YES"/>
    <INSTANCE NAME="TGT" TYPE="TARGET" TRANSFORMATION_NAME="TGT" TRANSFORMATION_TYPE="Target Definition"/>
    <CONNECTOR FROMINSTANCE="SRC" FROMFIELD="ID" TOINSTANCE="SQ_SRC" TOFIELD="ID"/>
    <CONNECTOR FROMINSTANCE="SQ_SRC" FROMFIELD="ID" TOINSTANCE="EXP_SHARED" TOFIELD="ID"/>
    <CONNECTOR FROMINSTANCE="EXP_SHARED" FROMFIELD="ID" TOINSTANCE="TGT" TOFIELD="ID"/>
  </MAPPING>
</FOLDER></REPOSITORY></POWERMART>
"""


def _write(tmp_path, text):
    path = tmp_path / "export.xml"
    path.write_text(textwrap.dedent(text), encoding="cp1252")
    return path


def test_reusable_transformation_resolved(tmp_path):
    repo = read_export(_write(tmp_path, MINI))
    t = repo.mapping("m").transformation_of("EXP_SHARED")
    assert t.reusable and t.ports[0].name == "ID"


@pytest.mark.parametrize(
    "broken, message",
    [
        (MINI.replace('TOFIELD="ID"/>\n  </MAPPING>', 'TOFIELD="NOPE"/>\n  </MAPPING>'), "unknown port TGT.NOPE"),
        (MINI.replace('FROMINSTANCE="SRC"', 'FROMINSTANCE="GHOST"'), "unknown instance GHOST"),
        (MINI.replace('TRANSFORMATION_NAME="EXP_SHARED"', 'TRANSFORMATION_NAME="MISSING"'), "unknown transformation MISSING"),
        ("<NOTPOWERMART/>", "expected <POWERMART>"),
        ("<POWERMART><broken", "not valid XML"),
    ],
)
def test_broken_input_raises(tmp_path, broken, message):
    with pytest.raises(ReaderError, match=message):
        read_export(_write(tmp_path, broken))


TWO_DBDS = """\
<POWERMART><REPOSITORY NAME="R"><FOLDER NAME="F">
  <SOURCE NAME="CUSTOMERS" OWNERNAME="CRM" DBDNAME="CRM_DB"><SOURCEFIELD NAME="CRM_ID" DATATYPE="varchar2"/></SOURCE>
  <SOURCE NAME="CUSTOMERS" OWNERNAME="ERP" DBDNAME="ERP_DB"><SOURCEFIELD NAME="ERP_ID" DATATYPE="varchar2"/></SOURCE>
  <MAPPING NAME="m">
    <INSTANCE NAME="CUSTOMERS" TYPE="SOURCE" TRANSFORMATION_NAME="CUSTOMERS" DBDNAME="CRM_DB" TRANSFORMATION_TYPE="Source Definition"/>
    <INSTANCE NAME="CUSTOMERS1" TYPE="SOURCE" TRANSFORMATION_NAME="CUSTOMERS" DBDNAME="ERP_DB" TRANSFORMATION_TYPE="Source Definition"/>
  </MAPPING>
</FOLDER></REPOSITORY></POWERMART>
"""


def test_same_source_name_in_two_dbds(tmp_path):
    repo = read_export(_write(tmp_path, TWO_DBDS))
    assert set(repo.sources) == {("CRM_DB", "CUSTOMERS"), ("ERP_DB", "CUSTOMERS")}
    m = repo.mapping("m")
    crm, erp = (repo.source_for(m.instances[n]) for n in ("CUSTOMERS", "CUSTOMERS1"))
    assert (crm.owner, crm.columns[0].name) == ("CRM", "CRM_ID")
    assert (erp.owner, erp.columns[0].name) == ("ERP", "ERP_ID")


def test_source_name_without_dbd_must_be_unambiguous(tmp_path):
    no_dbd = TWO_DBDS.replace(' DBDNAME="ERP_DB" TRANSFORMATION_TYPE', " TRANSFORMATION_TYPE")
    with pytest.raises(ReaderError, match=r"CUSTOMERS1 .*\(no DBDNAME"):
        read_export(_write(tmp_path, no_dbd))


def test_duplicate_source_in_same_dbd_raises(tmp_path):
    dup = TWO_DBDS.replace('DBDNAME="ERP_DB"><SOURCEFIELD', 'DBDNAME="CRM_DB"><SOURCEFIELD')
    with pytest.raises(ReaderError, match="duplicate source CUSTOMERS in DBD 'CRM_DB'"):
        read_export(_write(tmp_path, dup))
