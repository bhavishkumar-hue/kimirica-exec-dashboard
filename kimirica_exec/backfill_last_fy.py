"""
Backfill last financial year's Blinkit and Zepto sales from the combined quick-commerce Excel export
into their source tables and into the dashboard tables built from them.

    python backfill_last_fy.py "C:\\path\\Combined_Quick_Commerce_Data (3).xlsx"            # dry run
    python backfill_last_fy.py "C:\\path\\Combined_Quick_Commerce_Data (3).xlsx" --write --key path\\to\\key.json
    python backfill_last_fy.py FILE --channels Zepto --from 2025-04-01 --only source

Tables written (--only picks a subset: source, product, master; default all):
  source   blinkit_kimirica.sales                 city x item_id x day: qty_sold, mrp (= line total)
           Datachannel.zepto_zepto_sales_dataset  city x sku_number x day: sales_qty_units, mrp (per unit),
                                                  gross_merchandise_value (= mrp x qty); new row_id each row
  product  Datachannel.Executive_Sales_Product    day x channel x item: mrp_sales, quantity_sold
  master   Datachannel.Executive_Sales_Master     day x channel x category (file's Matl. Group)

What it does, per channel:
  * Takes the file's rows from --from (default 1 Apr 2025, the start of FY 2025-26; or the file's first
    day for that channel if later) up to the day BEFORE the channel's data starts (CUTOFF below).
    Nothing on or after the cutoff is touched, so real loaded data is never replaced.
  * The file's `sales` is MRP sales: where the file and the tables overlap (Apr-Sep 2026) Blinkit and
    Zepto match the tables to the rupee, by month and by category.
  * The file's Kimirica item code is turned into the channel's own id (Blinkit item_id, Zepto
    sku_number) with the same item code <-> id pairs Executive_Sales_Product uses (one-to-one for both).
    Item name, category, brand, manufacturer, EAN come from that id's latest row in the source table;
    Blinkit city_id from the city's existing rows (NULL for a city it has never seen).
  * Nothing the file doesn't have is made up: gross / selling price / orders stay NULL.
  * Re-running is safe: each table's rows for the channel in [start, cutoff) are deleted and inserted
    again inside one transaction per table.

Dry run (no --write) changes nothing: it prints, per channel and month, what each table would get
and what it holds now for those days (should be nothing).

The dashboard's service account is read-only (Data Viewer + Job User); writing needs a key with
BigQuery Data Editor on Datachannel and blinkit_kimirica: pass it with --key.
"""
from __future__ import annotations

import argparse
import sys
import tomllib
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
from google.cloud import bigquery
from google.oauth2 import service_account

PROJECT = "aerobic-copilot-494105-b6"
PRODUCT_TABLE = f"{PROJECT}.Datachannel.Executive_Sales_Product"
MASTER_TABLE = f"{PROJECT}.Datachannel.Executive_Sales_Master"
BLINKIT_SOURCE = f"{PROJECT}.blinkit_kimirica.sales"
ZEPTO_SOURCE = f"{PROJECT}.Datachannel.zepto_zepto_sales_dataset"

# First day each channel has data in the tables (checked 3 Dec 2026). The backfill stops the day before.
# Fixed rather than looked up, so a second run still covers the same days.
CUTOFF = {"Blinkit": date(2026, 3, 31), "Zepto": date(2026, 2, 6)}
SECRETS = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"
NUMERIC_TYPES = {"NUMERIC", "BIGNUMERIC", "DECIMAL", "BIGDECIMAL"}
BQ_TYPE = {"INTEGER": "INT64", "FLOAT": "FLOAT64", "BOOLEAN": "BOOL"}


def client(key: str | None) -> bigquery.Client:
    if key:
        creds = service_account.Credentials.from_service_account_file(key)
    else:
        s = tomllib.loads(SECRETS.read_text(encoding="utf-8"))
        creds = service_account.Credentials.from_service_account_info(dict(s["gcp_service_account"]))
    return bigquery.Client(project=PROJECT, credentials=creds)


def query(bq: bigquery.Client, sql: str) -> pd.DataFrame:
    return bq.query(sql).to_dataframe()


# ---------------------------------------------------------------- the file

def read_file(path: str, sheet: str) -> pd.DataFrame:
    """Parsed once, then cached next to the Excel file (re-read whenever the Excel changes)."""
    src = Path(path)
    cache = src.with_name(f"{src.stem}.{sheet}.backfill-cache-v2.pkl")
    if cache.exists() and cache.stat().st_mtime > src.stat().st_mtime:
        print(f"Using cached copy of {src.name} [{sheet}]")
        return pd.read_pickle(cache)
    print(f"Reading {src.name} [{sheet}] (large file, takes a few minutes)...")
    cols = ["city_name", "channel", "itemcode kimirica", "Date", "NEW SHORT DESCRIPTION", "Matl. Group",
            "qty_sold", "sales"]
    df = pd.read_excel(path, sheet_name=sheet, usecols=cols)
    df = df.rename(columns={"city_name": "city", "itemcode kimirica": "itemcode", "NEW SHORT DESCRIPTION": "file_name",
                            "Matl. Group": "category", "qty_sold": "qty", "sales": "mrp"})
    df["city"] = df["city"].astype(str).str.strip()
    df["channel"] = df["channel"].astype(str).str.strip()
    df["itemcode"] = df["itemcode"].astype(str).str.strip()
    df["sales_date"] = pd.to_datetime(df["Date"]).dt.date
    df["qty"] = pd.to_numeric(df["qty"], errors="coerce")
    df["mrp"] = pd.to_numeric(df["mrp"], errors="coerce")
    df = df.drop(columns="Date")
    df.to_pickle(cache)
    return df


def windows(df: pd.DataFrame, channels: list[str], start: str) -> dict[str, tuple[date, date]]:
    out = {}
    for ch in channels:
        if ch not in CUTOFF:
            sys.exit(f"No cutoff or source table set up for {ch}.")
        rows = df[df["channel"] == ch]
        if rows.empty:
            print(f"  {ch}: not in the file, skipped")
            continue
        first = rows["sales_date"].min()
        lo = first if start == "all" else max(first, date.fromisoformat(start))
        hi = CUTOFF[ch]
        if lo >= hi:
            print(f"  {ch}: nothing to fill (file starts {first}, tables start {hi})")
            continue
        out[ch] = (lo, hi)
    return out


# ---------------------------------------------------------------- lookups from BigQuery

def product_keys(bq: bigquery.Client) -> pd.DataFrame:
    """Most-used source_product_key / product_name per channel and item code, from the channel's own rows."""
    return query(bq, f"""
    SELECT channel, itemcode_kimirica AS itemcode,
           ARRAY_AGG(STRUCT(source_product_key, product_name) ORDER BY n DESC LIMIT 1)[OFFSET(0)].*
    FROM (SELECT channel, itemcode_kimirica, source_product_key, product_name, COUNT(*) n
          FROM `{PRODUCT_TABLE}` WHERE channel IN ('Blinkit', 'Zepto') AND itemcode_kimirica IS NOT NULL
          GROUP BY 1, 2, 3, 4)
    GROUP BY 1, 2""")


def blinkit_lookups(bq: bigquery.Client) -> tuple[pd.DataFrame, pd.DataFrame]:
    items = query(bq, f"""
    SELECT CAST(item_id AS STRING) AS source_product_key,
           ARRAY_AGG(STRUCT(item_id, item_name, manufacturer_id, manufacturer_name, category)
                     ORDER BY date DESC LIMIT 1)[OFFSET(0)].*
    FROM `{BLINKIT_SOURCE}` GROUP BY 1""")
    cities = query(bq, f"""
    SELECT LOWER(TRIM(city_name)) AS city_key, APPROX_TOP_COUNT(city_id, 1)[OFFSET(0)].value AS city_id
    FROM `{BLINKIT_SOURCE}` WHERE city_id IS NOT NULL GROUP BY 1""")
    return items, cities


def zepto_lookups(bq: bigquery.Client) -> pd.DataFrame:
    return query(bq, f"""
    SELECT sku_number AS source_product_key,
           ARRAY_AGG(STRUCT(sku_number, sku_name, ean, sku_category, sku_sub_category, brand_name,
                            manufacturer_name, manufacturer_id) ORDER BY date DESC LIMIT 1)[OFFSET(0)].*
    FROM `{ZEPTO_SOURCE}` GROUP BY 1""")


# ---------------------------------------------------------------- building the rows

def in_window(df: pd.DataFrame, win: dict[str, tuple[date, date]], channels=None) -> pd.DataFrame:
    parts = [df[(df["channel"] == ch) & (df["sales_date"] >= lo) & (df["sales_date"] < hi)]
             for ch, (lo, hi) in win.items() if channels is None or ch in channels]
    return pd.concat(parts, ignore_index=True) if parts else df.iloc[0:0]


def with_keys(src: pd.DataFrame, keys: pd.DataFrame) -> pd.DataFrame:
    return src.merge(keys, on=["channel", "itemcode"], how="left")


def build_product(src: pd.DataFrame, keys: pd.DataFrame, now) -> pd.DataFrame:
    p = (src.groupby(["sales_date", "channel", "itemcode"], as_index=False)
            .agg(mrp_sales=("mrp", "sum"), quantity_sold=("qty", "sum"), file_name=("file_name", "first")))
    p = with_keys(p, keys)
    new = p["source_product_key"].isna()
    p.loc[new, "source_product_key"] = p.loc[new, "itemcode"]
    p.loc[new, "product_name"] = p.loc[new, "file_name"]
    if new.any():
        print(f"  product: {p.loc[new, 'itemcode'].nunique()} item codes never seen on their channel; keyed by item code")
    return pd.DataFrame({
        "sales_date": p["sales_date"], "channel": p["channel"],
        "source_product_key": p["source_product_key"].astype(str), "product_name": p["product_name"],
        "itemcode_kimirica": p["itemcode"], "mrp_sales": p["mrp_sales"].astype(float),
        "gross_sales": pd.Series([None] * len(p), dtype="float64"),
        "quantity_sold": p["quantity_sold"].astype(float),
        "order_ids": [[] for _ in range(len(p))], "last_updated": now,
    })


def build_master(src: pd.DataFrame, now) -> pd.DataFrame:
    m = (src.groupby(["sales_date", "channel", "category"], as_index=False)
            .agg(mrp_sales=("mrp", "sum"), quantity_sold=("qty", "sum")))
    return pd.DataFrame({
        "sales_date": m["sales_date"], "channel": m["channel"], "category": m["category"],
        "mrp_sales": m["mrp_sales"].astype(float), "gross_sales": pd.Series([None] * len(m), dtype="float64"),
        "quantity_sold": m["quantity_sold"].astype(float), "orders": pd.Series([None] * len(m), dtype="Int64"),
        "last_updated": now,
    })


def _mapped(src: pd.DataFrame, keys: pd.DataFrame, items: pd.DataFrame, channel: str) -> pd.DataFrame:
    s = (src.groupby(["sales_date", "channel", "itemcode", "city"], as_index=False)
            .agg(qty=("qty", "sum"), mrp=("mrp", "sum")))
    s = with_keys(s, keys).merge(items, on="source_product_key", how="left")
    lost = s["source_product_key"].isna() | s[items.columns[1]].isna()
    if lost.any():
        print(f"  {channel} source: {s.loc[lost, 'itemcode'].nunique()} item codes have no {channel} id; "
              f"{lost.sum()} rows, MRP {s.loc[lost, 'mrp'].sum():,.0f} left out of the source table")
    return s[~lost]


def build_blinkit(src, keys, items, cities) -> pd.DataFrame:
    s = _mapped(src, keys, items, "Blinkit")
    s = s.merge(cities, left_on=s["city"].str.lower(), right_on="city_key", how="left")
    if s["city_id"].isna().any():
        print(f"  Blinkit source: {s.loc[s['city_id'].isna(), 'city'].nunique()} cities not seen before; city_id NULL")
    return pd.DataFrame({
        "item_id": s["item_id"].astype("Int64"), "item_name": s["item_name"],
        "manufacturer_id": s["manufacturer_id"].astype("Int64"), "manufacturer_name": s["manufacturer_name"],
        "city_id": s["city_id"].astype("Int64"), "city_name": s["city"], "category": s["category"],
        "date": pd.to_datetime(s["sales_date"]).dt.strftime("%Y-%m-%d"),
        "qty_sold": s["qty"].astype(float), "mrp": s["mrp"].astype(float),
    })


def build_zepto(src, keys, items, now) -> pd.DataFrame:
    s = _mapped(src, keys, items, "Zepto")
    unit = (s["mrp"] / s["qty"]).where(s["qty"] > 0)
    return pd.DataFrame({
        "row_id": [str(uuid.uuid4()) for _ in range(len(s))], "ts_created": now, "date": s["sales_date"],
        "sku_number": s["sku_number"], "sku_name": s["sku_name"], "ean": s["ean"],
        "sku_category": s["sku_category"], "sku_sub_category": s["sku_sub_category"],
        "brand_name": s["brand_name"], "manufacturer_name": s["manufacturer_name"],
        "manufacturer_id": s["manufacturer_id"], "city": s["city"],
        "sales_qty_units": s["qty"].round().astype("Int64"), "mrp": unit.astype(float),
        "gross_merchandise_value": s["mrp"].round().astype("Int64"),
        "gross_selling_value": pd.Series([None] * len(s), dtype="float64"),
        "selling_price": pd.Series([None] * len(s), dtype="float64"),
    })


# ---------------------------------------------------------------- per-table settings

def date_filter(col: str, win: dict[str, tuple[date, date]], channel_col: str | None, as_text=False) -> str:
    """WHERE clause for the backfill days. Text dates (Blinkit) compare fine as 'YYYY-MM-DD'."""
    def lit(d):
        return f"'{d}'" if as_text else f"DATE '{d}'"
    parts = []
    for ch, (lo, hi) in win.items():
        rng = f"{col} >= {lit(lo)} AND {col} < {lit(hi)}"
        parts.append(f"({channel_col} = '{ch}' AND {rng})" if channel_col else f"({rng})")
    return " OR ".join(parts) if parts else "FALSE"


def tables(win, channels_of) -> list[dict]:
    b = {k: v for k, v in win.items() if k == "Blinkit"}
    z = {k: v for k, v in win.items() if k == "Zepto"}
    out = []
    if b:
        out.append(dict(name="source", table=BLINKIT_SOURCE, where=date_filter("date", b, None, as_text=True),
                        mrp_sql="SUM(mrp)", qty_sql="SUM(qty_sold)", month_sql="SUBSTR(date, 1, 7)",
                        channel="Blinkit", frame="blinkit"))
    if z:
        out.append(dict(name="source", table=ZEPTO_SOURCE, where=date_filter("date", z, None),
                        mrp_sql="SUM(gross_merchandise_value)", qty_sql="SUM(sales_qty_units)",
                        month_sql="FORMAT_DATE('%Y-%m', date)", channel="Zepto", frame="zepto"))
    out.append(dict(name="product", table=PRODUCT_TABLE, where=date_filter("sales_date", win, "channel"),
                    mrp_sql="SUM(mrp_sales)", qty_sql="SUM(quantity_sold)",
                    month_sql="FORMAT_DATE('%Y-%m', sales_date)", channel=None, frame="product"))
    out.append(dict(name="master", table=MASTER_TABLE, where=date_filter("sales_date", win, "channel"),
                    mrp_sql="SUM(mrp_sales)", qty_sql="SUM(quantity_sold)",
                    month_sql="FORMAT_DATE('%Y-%m', sales_date)", channel=None, frame="master"))
    return out


def frame_summary(df: pd.DataFrame, t: dict) -> pd.DataFrame:
    if t["frame"] == "blinkit":
        g = df.assign(channel="Blinkit", month=df["date"].str[:7], m=df["mrp"], q=df["qty_sold"])
    elif t["frame"] == "zepto":
        g = df.assign(channel="Zepto", month=pd.to_datetime(df["date"]).dt.strftime("%Y-%m"),
                      m=df["gross_merchandise_value"].astype(float), q=df["sales_qty_units"].astype(float))
    else:
        g = df.assign(month=pd.to_datetime(df["sales_date"]).dt.strftime("%Y-%m"), m=df["mrp_sales"], q=df["quantity_sold"])
    return g.groupby(["channel", "month"], as_index=False).agg(mrp_to_write=("m", "sum"), qty_to_write=("q", "sum"),
                                                              rows_to_write=("m", "size"))


def table_now(bq: bigquery.Client, t: dict) -> pd.DataFrame:
    ch = f"'{t['channel']}'" if t["channel"] else "channel"
    return query(bq, f"""SELECT {ch} AS channel, {t['month_sql']} AS month, {t['mrp_sql']} AS mrp_now, COUNT(*) AS rows_now
                         FROM `{t['table']}` WHERE {t['where']} GROUP BY 1, 2""")


def replace(bq: bigquery.Client, t: dict, df: pd.DataFrame) -> None:
    """Load df into a staging table next to the target, then delete + insert in one transaction."""
    target = bq.get_table(t["table"])
    stage_schema = [bigquery.SchemaField(f.name, "FLOAT64" if f.field_type in NUMERIC_TYPES else f.field_type, mode=f.mode)
                    for f in target.schema]
    stage = f"{t['table']}__backfill_stage"
    bq.load_table_from_dataframe(df[[f.name for f in target.schema]], stage, job_config=bigquery.LoadJobConfig(
        schema=stage_schema, write_disposition="WRITE_TRUNCATE")).result()
    cols = ", ".join(f"`{f.name}`" for f in target.schema)
    sel = ", ".join(f"CAST(`{f.name}` AS {f.field_type})" if f.field_type in NUMERIC_TYPES else f"`{f.name}`"
                    for f in target.schema)
    try:
        bq.query(f"""
            BEGIN TRANSACTION;
            DELETE FROM `{t['table']}` WHERE {t['where']};
            INSERT INTO `{t['table']}` ({cols}) SELECT {sel} FROM `{stage}`;
            COMMIT TRANSACTION;""", location=target.location).result()
    finally:
        bq.delete_table(stage, not_found_ok=True)
    print(f"  {t['table'].split('.', 1)[1]}: wrote {len(df):,} rows")


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--sheet", default="Sheet3", help="Sheet3 runs to Sep 2026; Sheet1 stops at May 2026")
    ap.add_argument("--channels", default="Blinkit,Zepto")
    ap.add_argument("--from", dest="start", default="2025-04-01",
                    help="first day to fill (default 1 Apr 2025); 'all' = from the file's first day")
    ap.add_argument("--only", default="source,product,master", help="which tables: source, product, master")
    ap.add_argument("--key", help="service-account JSON with write access (default: the dashboard's secrets)")
    ap.add_argument("--write", action="store_true", help="actually write; without it nothing is changed")
    a = ap.parse_args()

    channels = [c.strip() for c in a.channels.split(",") if c.strip()]
    only = {x.strip() for x in a.only.split(",")}
    df = read_file(a.file, a.sheet)
    print("Windows to fill:")
    win = windows(df, channels, a.start)
    for ch, (lo, hi) in win.items():
        print(f"  {ch}: {lo} to {hi - pd.Timedelta(days=1)} (tables start {hi})")
    if not win:
        return

    bq = client(a.key)
    now = datetime.now(timezone.utc)
    src = in_window(df, win)
    keys = product_keys(bq)
    frames = {"product": build_product(src, keys, now), "master": build_master(src, now)}
    if "Blinkit" in win:
        frames["blinkit"] = build_blinkit(in_window(df, win, ["Blinkit"]), keys, *blinkit_lookups(bq))
    if "Zepto" in win:
        frames["zepto"] = build_zepto(in_window(df, win, ["Zepto"]), keys, zepto_lookups(bq), now)

    todo = [t for t in tables(win, channels) if t["name"] in only]
    pd.set_option("display.width", 200)
    for t in todo:
        s = frame_summary(frames[t["frame"]], t).merge(table_now(bq, t), on=["channel", "month"], how="left")
        print(f"\n{t['table'].split('.', 1)[1]}  (mrp_now / rows_now = what it already has on those days)")
        print(s.to_string(index=False, float_format=lambda v: f"{v:,.0f}"))
        print(f"  total MRP {s['mrp_to_write'].sum():,.0f}, units {s['qty_to_write'].sum():,.0f}, "
              f"rows {s['rows_to_write'].sum():,}")

    if not a.write:
        print("\nDry run: nothing written. Add --write to load.")
        return
    print("\nWriting...")
    for t in todo:
        replace(bq, t, frames[t["frame"]])
    print("Done. Open the dashboard with ?refresh=1 to see it.")


if __name__ == "__main__":
    main()
