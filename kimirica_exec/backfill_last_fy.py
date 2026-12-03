"""
Backfill last financial year's quick-commerce sales from the combined Excel export into
Executive_Sales_Product (product rows) and Executive_Sales_Master (category rows).

    python backfill_last_fy.py "C:\\path\\Combined_Quick_Commerce_Data (3).xlsx"            # dry run
    python backfill_last_fy.py "C:\\path\\Combined_Quick_Commerce_Data (3).xlsx" --write    # write
    python backfill_last_fy.py FILE --channels Blinkit,Zepto --from 2025-04-01 --key path\\to\\key.json

What it does, per channel:
  * Takes the file's rows from --from (default 1 Apr 2025, the start of FY 2025-26; or the file's
    first day for that channel if later) up to the day BEFORE the channel's data starts in the tables
    (CUTOFF below). Nothing on or after the cutoff is touched, so real loaded data is never replaced.
  * The file's `sales` is MRP sales: where the file and the tables overlap (Apr-Sep 2026) Blinkit,
    Zepto, Swiggy and Nykaa match the tables to the rupee, by month and by category.
  * Product rows: date x channel x Kimirica item code -> mrp_sales, quantity_sold. source_product_key
    and product_name are taken from the channel's own existing rows for that item code (so the product
    view groups them with the current listings); items never seen on that channel use the item code
    and the file's product name. gross_sales is NULL, order_ids empty (the file has neither).
  * Category rows: date x channel x Matl. Group -> mrp_sales, quantity_sold; gross and orders NULL.
    Gross for these days is then estimated by the dashboard's usual fallback chain.
  * Re-running is safe: it deletes the channel's rows in [start, cutoff) and inserts them again,
    inside one transaction per table.

Flipkart is NOT included by default: the file's Flipkart figures run 30-57% above the tables' MRP
for the same months (with fewer units), so they're a different measure.

Dry run (no --write) writes nothing: it prints, per channel and month, what would be written and
what the tables hold now for those days (should be nothing).

The dashboard's service account is read-only (Data Viewer + Job User); writing needs a key with
BigQuery Data Editor on the dataset: pass it with --key.

If the daily product build ever rebuilds Executive_Sales_Product from the raw channel tables in full
(it did on 23 Oct 2026), these rows would be dropped and this script needs running again.
"""
from __future__ import annotations

import argparse
import sys
import tomllib
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
from google.cloud import bigquery
from google.oauth2 import service_account

PROJECT = "aerobic-copilot-494105-b6"
DATASET = "Datachannel"
PRODUCT_TABLE = f"{PROJECT}.{DATASET}.Executive_Sales_Product"
MASTER_TABLE = f"{PROJECT}.{DATASET}.Executive_Sales_Master"

# First day each channel has data in the tables (checked 3 Dec 2026). The backfill stops the day before.
# Fixed rather than looked up, so a second run still covers the same days.
CUTOFF = {
    "Blinkit": date(2026, 3, 31),
    "Zepto": date(2026, 2, 6),
    "Flipkart": date(2025, 12, 23),
}
DEFAULT_CHANNELS = ["Blinkit", "Zepto"]
FILE_CHANNEL_NAMES = {"Website_Kimirica": "Website"}  # file name -> dashboard name
SECRETS = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"


def client(key: str | None) -> bigquery.Client:
    if key:
        creds = service_account.Credentials.from_service_account_file(key)
    else:
        s = tomllib.loads(SECRETS.read_text(encoding="utf-8"))
        creds = service_account.Credentials.from_service_account_info(dict(s["gcp_service_account"]))
    return bigquery.Client(project=PROJECT, credentials=creds)


def read_file(path: str, sheet: str) -> pd.DataFrame:
    """Parsed once, then cached next to the Excel file (re-read whenever the Excel changes)."""
    src = Path(path)
    cache = src.with_name(f"{src.stem}.{sheet}.backfill-cache.pkl")
    if cache.exists() and cache.stat().st_mtime > src.stat().st_mtime:
        print(f"Using cached copy of {src.name} [{sheet}]")
        return pd.read_pickle(cache)
    df = _parse(path, sheet)
    df.to_pickle(cache)
    return df


def _parse(path: str, sheet: str) -> pd.DataFrame:
    print(f"Reading {Path(path).name} [{sheet}] (large file, takes a few minutes)...")
    cols = ["channel", "itemcode kimirica", "Date", "NEW SHORT DESCRIPTION", "Matl. Group", "qty_sold", "sales"]
    df = pd.read_excel(path, sheet_name=sheet, usecols=cols)
    df = df.rename(columns={"itemcode kimirica": "itemcode", "NEW SHORT DESCRIPTION": "file_name",
                            "Matl. Group": "category", "qty_sold": "qty", "sales": "mrp"})
    df["channel"] = df["channel"].astype(str).str.strip().replace(FILE_CHANNEL_NAMES)
    df["itemcode"] = df["itemcode"].astype(str).str.strip()
    df["sales_date"] = pd.to_datetime(df["Date"]).dt.date
    df["qty"] = pd.to_numeric(df["qty"], errors="coerce")
    df["mrp"] = pd.to_numeric(df["mrp"], errors="coerce")
    return df.drop(columns="Date")


def windows(df: pd.DataFrame, channels: list[str], start: str) -> dict[str, tuple[date, date]]:
    out = {}
    for ch in channels:
        if ch not in CUTOFF:
            sys.exit(f"No cutoff set for {ch}; add it to CUTOFF first.")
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


def existing_keys(bq: bigquery.Client, channels: list[str]) -> pd.DataFrame:
    """Most-used source_product_key / product_name per channel and item code, from the channel's own rows."""
    sql = f"""
    SELECT channel, itemcode_kimirica AS itemcode,
           ARRAY_AGG(STRUCT(source_product_key, product_name) ORDER BY n DESC LIMIT 1)[OFFSET(0)].*
    FROM (SELECT channel, itemcode_kimirica, source_product_key, product_name, COUNT(*) n
          FROM `{PRODUCT_TABLE}` WHERE channel IN UNNEST(@ch) AND itemcode_kimirica IS NOT NULL
          GROUP BY 1, 2, 3, 4)
    GROUP BY 1, 2"""
    cfg = bigquery.QueryJobConfig(query_parameters=[bigquery.ArrayQueryParameter("ch", "STRING", channels)])
    return bq.query(sql, job_config=cfg).to_dataframe()


def build(df: pd.DataFrame, win: dict[str, tuple[date, date]], keys: pd.DataFrame):
    parts = [df[(df["channel"] == ch) & (df["sales_date"] >= lo) & (df["sales_date"] < hi)]
             for ch, (lo, hi) in win.items()]
    src = pd.concat(parts, ignore_index=True)
    now = datetime.now(timezone.utc)

    prod = (src.groupby(["sales_date", "channel", "itemcode"], as_index=False)
               .agg(mrp_sales=("mrp", "sum"), quantity_sold=("qty", "sum"), file_name=("file_name", "first")))
    prod = prod.merge(keys, on=["channel", "itemcode"], how="left")
    new_items = prod["source_product_key"].isna()
    prod.loc[new_items, "source_product_key"] = prod.loc[new_items, "itemcode"]
    prod.loc[new_items, "product_name"] = prod.loc[new_items, "file_name"]
    n_new, n_items = int(new_items.sum()), prod.loc[new_items, "itemcode"].nunique()
    prod = pd.DataFrame({
        "sales_date": prod["sales_date"], "channel": prod["channel"],
        "source_product_key": prod["source_product_key"].astype(str), "product_name": prod["product_name"],
        "itemcode_kimirica": prod["itemcode"], "mrp_sales": prod["mrp_sales"].astype(float),
        "gross_sales": pd.Series([None] * len(prod), dtype="float64"),
        "quantity_sold": prod["quantity_sold"].astype(float),
        "order_ids": [[] for _ in range(len(prod))], "last_updated": now,
    })

    master = (src.groupby(["sales_date", "channel", "category"], as_index=False)
                 .agg(mrp_sales=("mrp", "sum"), quantity_sold=("qty", "sum")))
    master["mrp_sales"] = master["mrp_sales"].astype(float)
    master["quantity_sold"] = master["quantity_sold"].astype(float)
    master["gross_sales"] = pd.Series([None] * len(master), dtype="float64")
    master["orders"] = pd.Series([None] * len(master), dtype="Int64")
    master["last_updated"] = now
    master = master[["sales_date", "channel", "category", "mrp_sales", "gross_sales",
                     "quantity_sold", "orders", "last_updated"]]
    return prod, master, n_new, n_items


def current(bq: bigquery.Client, table: str, win: dict[str, tuple[date, date]]) -> pd.DataFrame:
    cond = " OR ".join(f"(channel = '{ch}' AND sales_date >= '{lo}' AND sales_date < '{hi}')"
                       for ch, (lo, hi) in win.items())
    sql = f"""SELECT channel, FORMAT_DATE('%Y-%m', sales_date) month, SUM(mrp_sales) mrp_now, COUNT(*) rows_now
              FROM `{table}` WHERE {cond} GROUP BY 1, 2"""
    return bq.query(sql).to_dataframe()


def summary(bq, prod, master, win):
    p = prod.assign(month=pd.to_datetime(prod["sales_date"]).dt.strftime("%Y-%m"))
    s = (p.groupby(["channel", "month"], as_index=False)
          .agg(mrp_to_write=("mrp_sales", "sum"), qty_to_write=("quantity_sold", "sum"), product_rows=("mrp_sales", "size")))
    s = s.merge(current(bq, PRODUCT_TABLE, win), on=["channel", "month"], how="left")
    pd.set_option("display.width", 200)
    print("\nPer month (mrp_now / rows_now = what Executive_Sales_Product already has on those days):")
    print(s.to_string(index=False, float_format=lambda v: f"{v:,.0f}"))
    print(f"\nTotal: {len(prod):,} product rows, {len(master):,} category rows, "
          f"MRP {prod['mrp_sales'].sum():,.0f} (product) = {master['mrp_sales'].sum():,.0f} (category)")


def replace(bq: bigquery.Client, table: str, df: pd.DataFrame, win: dict[str, tuple[date, date]]) -> None:
    schema = bq.get_table(table).schema
    stage = f"{table}__backfill_stage"
    job = bq.load_table_from_dataframe(
        df, stage, job_config=bigquery.LoadJobConfig(schema=schema, write_disposition="WRITE_TRUNCATE"))
    job.result()
    cond = " OR ".join(f"(channel = '{ch}' AND sales_date >= '{lo}' AND sales_date < '{hi}')"
                       for ch, (lo, hi) in win.items())
    cols = ", ".join(f"`{f.name}`" for f in schema)
    bq.query(f"""
        BEGIN TRANSACTION;
        DELETE FROM `{table}` WHERE {cond};
        INSERT INTO `{table}` ({cols}) SELECT {cols} FROM `{stage}`;
        COMMIT TRANSACTION;""").result()
    bq.delete_table(stage, not_found_ok=True)
    print(f"  {table.split('.')[-1]}: wrote {len(df):,} rows")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--sheet", default="Sheet3", help="Sheet3 runs to Sep 2026; Sheet1 stops at May 2026")
    ap.add_argument("--channels", default=",".join(DEFAULT_CHANNELS))
    ap.add_argument("--from", dest="start", default="2025-04-01",
                    help="first day to fill (default 1 Apr 2025); 'all' = from the file's first day")
    ap.add_argument("--key", help="service-account JSON with write access (default: the dashboard's secrets)")
    ap.add_argument("--write", action="store_true", help="actually write; without it nothing is changed")
    a = ap.parse_args()

    channels = [c.strip() for c in a.channels.split(",") if c.strip()]
    df = read_file(a.file, a.sheet)
    print("Windows to fill:")
    win = windows(df, channels, a.start)
    for ch, (lo, hi) in win.items():
        print(f"  {ch}: {lo} to {hi - pd.Timedelta(days=1)} (tables start {hi})")
    if not win:
        return

    bq = client(a.key)
    prod, master, n_new, n_items = build(df, win, existing_keys(bq, list(win)))
    if n_new:
        print(f"{n_items} item codes have no existing rows on their channel; they use the item code as key.")
    summary(bq, prod, master, win)

    if not a.write:
        print("\nDry run: nothing written. Add --write to load.")
        return
    print("\nWriting...")
    replace(bq, PRODUCT_TABLE, prod, win)
    replace(bq, MASTER_TABLE, master, win)
    print("Done. Open the dashboard with ?refresh=1 to see it.")


if __name__ == "__main__":
    main()
