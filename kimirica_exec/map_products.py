"""
Map products that Executive_Sales_Product couldn't match to a Kimirica item code.

    python map_products.py suggest path\\to\\unmapped.csv                  # writes <csv>_mapping_review.xlsx
    python map_products.py suggest path\\to\\unmapped.csv --since 2026-01-01
    python map_products.py apply path\\to\\unmapped_mapping_review.xlsx    # dry run: shows what would change
    python map_products.py apply path\\to\\unmapped_mapping_review.xlsx --write --adc

The CSV needs channel and source_product_key (product_name too for Website / EBO), e.g. the result of
    SELECT DISTINCT channel, source_product_key, itemcode_kimirica, product_name
    FROM Datachannel.Executive_Sales_Product WHERE itemcode_kimirica IS NULL

suggest (read-only)
  * Looks each id up in its channel's own sale table, the same tables and id columns as the scheduled
    Executive_Sales_Product_build_v3 notebook: product name, units, value, first and last sale since --since
    (default 1 Jan 2026; ids with no sale since then are looked up over all dates and flagged).
    Amazon's sale tables have no names: the name comes from Amazon_Master_Date_ASIN where it has the ASIN, and
    the seller SKU from Amazon's inventory and ads tables (an exact match when the SKU is a Kimirica item code).
  * One sheet per kind of gap:
      To approve      no usable code in Channel_Wise_Information. Suggested code + 2 alternatives, from the
                      seller SKU, the Amazon ASIN master, or the name matched against Product_Master_New and the
                      names already in Channel_Wise_Information. Put Y in approve and fix itemcode_to_add if needed.
      No sales        the same, for ids that sold nothing since --since (Amazon lists every ASIN with page
                      views): mapping them changes no number.
      Already mapped  Channel_Wise_Information already maps it; only days built before the mapping was added are
                      still blank in Executive_Sales_Product. Those days need rebuilding, not a new row.
      No SKU          Website / EBO lines without a SKU. The build keys them all as '(no sku)', so no
                      Channel_Wise_Information row can map them; they need a SKU in Shopify. sku_elsewhere:
                      SKUs the same title was sold under on other lines.

apply (dry run unless --write)
  Takes the rows marked Y (in "To approve" or "No sales") and adds (platform, item_id, name, code, MRP) to
      Datachannel.Channel_Wise_Information      (MRP stored as text there)
      shopify_kimirica.Channel_Wise_MRP         (MRP as a number)
  An existing row with a blank code gets the code filled in; an existing row with a code is left alone and
  reported; otherwise a row is inserted. MRP = Product_Master_New MRP. Both tables are copied to
  <table>_backup_<timestamp> first. Writing needs your own login (--adc, after
  `gcloud auth application-default login`) or a key with write access (--key): the dashboard's is read-only.
"""
from __future__ import annotations

import argparse
import math
import re
import sys
import tomllib
from collections import Counter
from datetime import date, datetime
from difflib import get_close_matches
from pathlib import Path

import pandas as pd
from google.cloud import bigquery
from google.oauth2 import service_account

PROJECT = "aerobic-copilot-494105-b6"
D = f"{PROJECT}.Datachannel"
CWI = f"{D}.Channel_Wise_Information"
CW_MRP = f"{PROJECT}.shopify_kimirica.Channel_Wise_MRP"
PRODUCT_TABLE = f"{D}.Executive_Sales_Product"
SHOPIFY_ORDERS = f"{PROJECT}.shopify_kimirica.master_orders_flat"
SECRETS = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"
NO_SKU = "(no sku)"
SHEETS = ("To approve", "No sales", "Already mapped", "No SKU")
APPROVABLE = ("To approve", "No sales")

# Channel -> Channel_Wise_Information platform, as Executive_Sales_Product_build_v3 joins them.
PLATFORM = {"Amazon-SC": "Amazon & Rk World", "Amazon-VC": "Amazon & Rk World",
            "Amazon-UAE": "Amazon & Rk World", "Flipkart": "Flipkart", "Zepto": "Zepto",
            "Blinkit": "Blinkit", "Swiggy": "Swiggy", "Nykaa": "Nykaa", "Myntra": "Myntra", "Tira": "Tira"}

# Channel -> its sale table in Executive_Sales_Product_build_v3:
# (table, id column, date, units, value, name column or None, what the value is)
SALES = {
    "Amazon-SC": ("asc_sales_by_sku", "childasin", "DATE(a.date)",
                  "a.salesbyasin_unitsordered", "SAFE_CAST(a.salesbyasin_orderedproductsales_amount AS FLOAT64)",
                  None, "ordered sales"),
    "Amazon-VC": ("vc_sales_by_asin", "asin", "DATE(a.startdate)",
                  "a.orderedunits", "SAFE_CAST(a.orderedrevenue_amount AS FLOAT64)", None, "ordered revenue"),
    "Amazon-UAE": ("asc_uae_asc", "childasin", "SAFE_CAST(a.date AS DATE)",
                   "a.salesbyasin_unitsordered",
                   "SAFE_CAST(a.salesbyasin_orderedproductsales_amount AS FLOAT64) * 25", None, "ordered sales, AED x 25"),
    "Zepto": ("zepto_zepto_sales_dataset", "sku_number", "SAFE_CAST(a.date AS DATE)",
              "a.sales_qty_units", "SAFE_CAST(a.gross_merchandise_value AS FLOAT64)", "a.sku_name", "MRP"),
    "Nykaa": ("Nykaa_Master_File", "item_id", "SAFE_CAST(a.date AS DATE)",
              "a.qty_sold", "SAFE_CAST(a.mrp AS FLOAT64)", "a.item_name", "MRP"),
    "Myntra": ("Myntra_Master_File_Native", "item_id", "SAFE_CAST(a.date AS DATE)",
               "a.qty_sold", "SAFE_CAST(a.mrp AS FLOAT64)", "a.item_name", "MRP"),
    "Tira": ("Tira_Master_File_Native", "item_id", "SAFE_CAST(a.date AS DATE)",
             "a.qty_sold", "SAFE_CAST(a.mrp AS FLOAT64)", "a.item_name", "MRP"),
}
AMAZON = ("Amazon-SC", "Amazon-VC", "Amazon-UAE")
SHOPIFY = ("Website", "EBO(Stores)")

_WS = r"^[\s\x{00A0}\x{200B}\x{FEFF}]+|[\s\x{00A0}\x{200B}\x{FEFF}]+$"


def clean(expr: str) -> str:
    """Same key cleaning as the build notebook: trim spaces/NBSP/zero-width, empty -> NULL."""
    return f"NULLIF(REGEXP_REPLACE(CAST({expr} AS STRING), r'{_WS}', ''), '')"


def clean_py(v) -> str | None:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    s = re.sub(r"^[\s ​﻿]+|[\s ​﻿]+$", "", str(v))
    return s or None


# --------------------------------------------------------------------------- BigQuery

def client(args, write: bool = False) -> bigquery.Client:
    if args.key:
        creds = service_account.Credentials.from_service_account_file(args.key)
    elif args.adc:
        import google.auth
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/bigquery",
                                               "https://www.googleapis.com/auth/cloud-platform"])
    elif write:
        sys.exit("Writing needs --adc (your login; run `gcloud auth application-default login` once) or "
                 "--key with write access: the dashboard's service account is read-only.")
    else:
        s = tomllib.loads(SECRETS.read_text(encoding="utf-8"))
        creds = service_account.Credentials.from_service_account_info(dict(s["gcp_service_account"]))
    return bigquery.Client(project=PROJECT, credentials=creds)


def run(bq: bigquery.Client, sql: str, **params) -> pd.DataFrame:
    qp = []
    for name, value in params.items():
        if isinstance(value, (list, tuple)):
            qp.append(bigquery.ArrayQueryParameter(name, "STRING", list(value)))
        elif isinstance(value, date):
            qp.append(bigquery.ScalarQueryParameter(name, "DATE", value))
        else:
            qp.append(bigquery.ScalarQueryParameter(name, "STRING", value))
    return bq.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=qp)).to_dataframe()


# --------------------------------------------------------------------------- reading the sale tables

def channel_sales(bq, channel: str, keys: list[str], since: date | None) -> pd.DataFrame:
    table, key, d, units, value, name, basis = SALES[channel]
    since_sql = "AND d >= @since" if since else ""
    df = run(bq, f"""
SELECT k, name, MIN(d) AS first_sale, MAX(d) AS last_sale,
       SUM(ABS(SAFE_CAST(u AS FLOAT64))) AS units, SUM(ABS(v)) AS value
FROM (SELECT {clean('a.' + key)} AS k, {d} AS d, {clean(name) if name else 'CAST(NULL AS STRING)'} AS name,
             {units} AS u, {value} AS v
      FROM `{D}.{table}` a)
WHERE k IN UNNEST(@keys) {since_sql}
GROUP BY k, name""", keys=keys, **({"since": since} if since else {}))
    df["value_basis"] = basis
    return df


def shopify_sales(bq, pairs: pd.DataFrame, since: date | None) -> pd.DataFrame:
    """Website / EBO: rows with a SKU by SKU, rows without one by product title."""
    skus = sorted({k for k in pairs["key"] if k != NO_SKU})
    titles = sorted({n for k, n in zip(pairs["key"], pairs["csv_name"]) if k == NO_SKU and n})
    since_sql = "AND DATE(m.order_date) >= @since" if since else ""
    df = run(bq, f"""
SELECT IF(m.is_pos = TRUE, 'EBO(Stores)', 'Website') AS channel,
       COALESCE({clean('m.sku')}, '{NO_SKU}') AS k, m.product_title AS name,
       MIN(DATE(m.order_date)) AS first_sale, MAX(DATE(m.order_date)) AS last_sale,
       SUM(ABS(SAFE_CAST(m.quantity AS FLOAT64))) AS units,
       SUM(ABS(SAFE_CAST(m.line_gross_revenue AS FLOAT64))) AS value
FROM `{SHOPIFY_ORDERS}` m
WHERE (({clean('m.sku')} IN UNNEST(@skus)) OR ({clean('m.sku')} IS NULL AND m.product_title IN UNNEST(@titles)))
  {since_sql}
GROUP BY 1, 2, 3""", skus=skus, titles=titles, **({"since": since} if since else {}))
    df["value_basis"] = "paid (gross)"
    return df


def shopify_title_skus(bq, titles: list[str]) -> pd.DataFrame:
    """SKUs the same product title was sold under on other lines (often the code the no-SKU lines lack)."""
    return run(bq, f"""
SELECT product_title AS name, STRING_AGG(DISTINCT {clean('sku')}, ', ') AS sku_elsewhere
FROM `{SHOPIFY_ORDERS}`
WHERE product_title IN UNNEST(@titles) AND LOWER(IFNULL({clean('sku')}, 'null')) NOT IN ('null', 'none')
GROUP BY 1""", titles=titles)


def amazon_extras(bq, asins: list[str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    names = run(bq, f"""
SELECT {clean('asin')} AS k,
       ARRAY_AGG(product_name IGNORE NULLS ORDER BY date DESC LIMIT 1)[SAFE_OFFSET(0)] AS amazon_name,
       ARRAY_AGG({clean('itemcode_kimirica')} IGNORE NULLS ORDER BY date DESC LIMIT 1)[SAFE_OFFSET(0)] AS amazon_code
FROM `{D}.Amazon_Master_Date_ASIN`
WHERE {clean('asin')} IN UNNEST(@keys)
GROUP BY 1""", keys=asins)
    skus = run(bq, f"""
SELECT k, STRING_AGG(DISTINCT sku, ', ' ORDER BY sku) AS seller_skus FROM (
    SELECT {clean('asin')} AS k, {clean('sku')} AS sku FROM `{D}.Amazon_Fulfilled_Inventory`
    UNION ALL SELECT {clean('asin')}, {clean('sku')} FROM `{D}.asc_tmp_amazon_sellar_central_inventory`
    UNION ALL SELECT {clean('advertisedasin')}, {clean('advertisedsku')} FROM `{D}.aa_sponsored_adv_products`
    UNION ALL SELECT {clean('promotedasin')}, {clean('promotedsku')} FROM `{D}.aa_sponsored_display`)
WHERE k IN UNNEST(@keys) AND sku IS NOT NULL
GROUP BY k""", keys=asins)
    return names, skus


def product_master(bq) -> pd.DataFrame:
    return run(bq, f"""
SELECT {clean('`Old Material Code`')} AS code,
       ANY_VALUE(`NEW SHORT DESCRIPTION`) AS pm_name, ANY_VALUE(`Long Description`) AS pm_long,
       ANY_VALUE(`Collection Name`) AS collection, ANY_VALUE(`Matl Group`) AS matl_group,
       ANY_VALUE(SAFE_CAST(MRP AS FLOAT64)) AS pm_mrp
FROM `{D}.Product_Master_New`
WHERE {clean('`Old Material Code`')} IS NOT NULL
GROUP BY 1""")


def cwi_rows(bq) -> pd.DataFrame:
    return run(bq, f"""
SELECT platform, {clean('item_id')} AS k, {clean('itemcode_kimirica')} AS code,
       item_name_quick_commerce AS name, MRP AS mrp
FROM `{CWI}`""")


# --------------------------------------------------------------------------- name matching

STOP = {"kimirica", "with", "for", "the", "and", "of", "in", "a", "an", "by", "all", "type", "types", "pos"}
UNIT = re.compile(r"(\d+(?:\.\d+)?)\s*(ml|gms|gm|g|kg|ltr|l|pcs|pc|pieces)\b")
UNIT_NAME = {"gm": "g", "gms": "g", "ltr": "l", "pc": "pcs", "pieces": "pcs"}
SIZE = re.compile(r"^\d+(?:\.\d+)?(ml|g|kg|l)$")


def tokens(s) -> list[str]:
    s = str(s or "").lower().replace("&", " and ")
    s = UNIT.sub(lambda m: m.group(1) + UNIT_NAME.get(m.group(2), m.group(2)), s)
    return [t for t in re.findall(r"[a-z0-9.]+", s) if t not in STOP and t != "."]


class Matcher:
    """Weighted token overlap: rare words (collection, fragrance) count more than common ones (set, gift,
    body). Misspelt words are first corrected to the closest word the product names use."""

    def __init__(self, variants: pd.DataFrame):  # columns: code, text
        self.variants = [(c, set(tokens(t))) for c, t in zip(variants["code"], variants["text"]) if tokens(t)]
        df = Counter(t for _, toks in self.variants for t in toks)
        n = len(self.variants)
        self.weight = {t: max(0.2, math.log(n / (1 + c))) for t, c in df.items()}
        self.vocab = list(df)

    def _fix(self, toks: list[str]) -> set[str]:
        out = set()
        for t in toks:
            if t in self.weight or len(t) < 4 or t[0].isdigit():
                out.add(t)
            else:
                close = get_close_matches(t, self.vocab, n=1, cutoff=0.84)
                out.add(close[0] if close else t)
        return out

    def best(self, name: str, n: int = 3) -> list[tuple[str, float]]:
        q = self._fix(tokens(name))
        if not q:
            return []
        w = lambda ts: sum(self.weight.get(t, 1.5) for t in ts)  # noqa: E731 -- unseen words count as rare
        q_sizes = {t for t in q if SIZE.match(t)}
        scores: dict[str, float] = {}
        for code, c in self.variants:
            inter = q & c
            if not inter:
                continue
            s = 0.5 * w(inter) / w(q) + 0.5 * w(inter) / w(q | c)
            c_sizes = {t for t in c if SIZE.match(t)}
            if q_sizes and c_sizes and not q_sizes & c_sizes:
                s -= 0.15
            if s > scores.get(code, 0):
                scores[code] = s
        return sorted(((c, round(100 * s)) for c, s in scores.items()), key=lambda x: -x[1])[:n]


# --------------------------------------------------------------------------- suggest

def read_csv(path: str) -> pd.DataFrame:
    df = pd.read_csv(path, dtype=str, encoding="utf-8-sig")
    df.columns = [c.strip().lower() for c in df.columns]
    if not {"channel", "source_product_key"} <= set(df.columns):
        sys.exit("The CSV needs channel and source_product_key columns.")
    df["key"] = df["source_product_key"].map(clean_py)
    df["csv_name"] = df.get("product_name", pd.Series(index=df.index, dtype=str)).map(clean_py)
    df = df[df["key"].notna()]
    # Website / EBO without a SKU: one row per title; everything else: one row per channel x id
    no_sku = df["key"].eq(NO_SKU)
    return pd.concat([df[~no_sku].drop_duplicates(["channel", "key"]),
                      df[no_sku].drop_duplicates(["channel", "csv_name"])])[["channel", "key", "csv_name"]]


def suggest(args) -> None:
    bq = client(args)
    since = date.fromisoformat(args.since) if args.since else None
    wanted = read_csv(args.file)
    print(f"{len(wanted)} products in {Path(args.file).name}: "
          + ", ".join(f"{c} {n}" for c, n in wanted["channel"].value_counts().items()))

    # Sales and names from each channel's own sale table (since --since; all dates for ids not sold since)
    parts = []
    for channel, grp in wanted.groupby("channel"):
        keys = sorted(grp["key"])
        if channel in SALES:
            got = channel_sales(bq, channel, keys, since)
            missing = sorted(set(keys) - set(got["k"]))
            if since and missing:
                got = pd.concat([got.assign(sold_since=True),
                                 channel_sales(bq, channel, missing, None).assign(sold_since=False)])
            else:
                got["sold_since"] = True
            parts.append(got.assign(channel=channel))
        elif channel not in SHOPIFY:
            print(f"   {channel}: no sale table set up here, using the CSV's names only")
    shop = wanted[wanted["channel"].isin(SHOPIFY)]
    title_skus = pd.DataFrame(columns=["name", "sku_elsewhere"])
    if len(shop):
        got = shopify_sales(bq, shop, since).assign(sold_since=True)
        found = set(zip(got["channel"], got["k"], got["name"])) | set(zip(got["channel"], got["k"], [None] * len(got)))
        missing = shop[[(c, k, n if k == NO_SKU else None) not in found
                        for c, k, n in zip(shop["channel"], shop["key"], shop["csv_name"])]]
        if since and len(missing):
            got = pd.concat([got, shopify_sales(bq, missing, None).assign(sold_since=False)])
        parts.append(got[got["channel"].isin(shop["channel"])])
        titles = sorted(shop.loc[shop["key"] == NO_SKU, "csv_name"].dropna())
        if titles:
            title_skus = shopify_title_skus(bq, titles)
    sales = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(
        columns=["channel", "k", "name", "first_sale", "last_sale", "units", "value", "value_basis", "sold_since"])

    asins = sorted(wanted.loc[wanted["channel"].isin(AMAZON), "key"])
    am_names, am_skus = amazon_extras(bq, asins) if asins else (pd.DataFrame(columns=["k"]),) * 2
    pm = product_master(bq)
    cwi = cwi_rows(bq)
    pm_codes = set(pm["code"])
    pm_by_code = pm.set_index("code")

    # Everything we know a code by: product master names, and every name Channel_Wise_Information uses
    variants = pd.concat([
        pm[["code", "pm_name"]].rename(columns={"pm_name": "text"}),
        pm[["code", "pm_long"]].rename(columns={"pm_long": "text"}),
        pm.assign(text=pm["collection"].fillna("") + " " + pm["pm_name"].fillna(""))[["code", "text"]],
        cwi.loc[cwi["code"].isin(pm_codes), ["code", "name"]].rename(columns={"name": "text"}),
    ]).dropna()
    matcher = Matcher(variants)

    def describe(code) -> str:
        if code not in pm_by_code.index:
            return f"{code} (not in product master)"
        r = pm_by_code.loc[code]
        mrp = "" if pd.isna(r["pm_mrp"]) else f" | MRP {r['pm_mrp']:,.0f}"
        return f"{code} | {r['pm_name']}{mrp}"

    # Days still blank in Executive_Sales_Product, for the "Already mapped" sheet
    stale = run(bq, f"""
SELECT channel, source_product_key AS k,
       MIN(IF(itemcode_kimirica IS NULL, sales_date, NULL)) AS first_blank_day,
       MAX(IF(itemcode_kimirica IS NULL, sales_date, NULL)) AS last_blank_day,
       COUNT(DISTINCT IF(itemcode_kimirica IS NULL, sales_date, NULL)) AS blank_days,
       MIN(IF(itemcode_kimirica IS NOT NULL, sales_date, NULL)) AS first_mapped_day
FROM `{PRODUCT_TABLE}`
WHERE source_product_key IN UNNEST(@keys)
GROUP BY 1, 2""", keys=sorted(set(wanted["key"])))

    approve, mapped, no_sku = [], [], []
    for r in wanted.itertuples(index=False):
        if r.key == NO_SKU:
            s = sales[(sales["channel"] == r.channel) & (sales["k"] == NO_SKU) & (sales["name"] == r.csv_name)]
        else:
            s = sales[(sales["channel"] == r.channel) & (sales["k"] == r.key)]
        s = s.sort_values("units", ascending=False)
        names = [n for n in s["name"].dropna().unique() if n]
        am = am_names[am_names["k"] == r.key] if r.channel in AMAZON else pd.DataFrame()
        am_name = am["amazon_name"].iloc[0] if len(am) else None
        am_code = am["amazon_code"].iloc[0] if len(am) else None
        product_name = (names[0] if names else None) or am_name or r.csv_name
        base = {
            "channel": r.channel, "platform": PLATFORM.get(r.channel, ""), "source_product_key": r.key,
            "product_name": product_name, "other_names": " || ".join(names[1:]) or None,
            "units": s["units"].sum() if len(s) else None, "value": s["value"].sum() if len(s) else None,
            "value_basis": s["value_basis"].iloc[0] if len(s) else None,
            "first_sale": s["first_sale"].min() if len(s) else None,
            "last_sale": s["last_sale"].max() if len(s) else None,
            "sold_since": bool(s["sold_since"].all()) if len(s) else False,
        }

        # Exact signals first: a seller SKU that is a Kimirica code, or the Amazon ASIN master's code
        direct = []
        if r.channel in AMAZON:
            sk = am_skus[am_skus["k"] == r.key]
            base["seller_skus"] = sk["seller_skus"].iloc[0] if len(sk) else None
            for sku in (base["seller_skus"] or "").split(", "):
                if sku.upper() in {c.upper() for c in pm_codes}:
                    direct.append((next(c for c in pm_codes if c.upper() == sku.upper()), "seller SKU"))
            if am_code in pm_codes:
                direct.append((am_code, "Amazon ASIN master"))
        matches = matcher.best(product_name or "", 3) if product_name else []
        ranked = [(c, src, 100) for c, src in dict.fromkeys(direct)] + \
                 [(c, "name", sc) for c, sc in matches if c not in {d for d, _ in direct}]

        if r.key == NO_SKU or r.channel in SHOPIFY:
            ts = title_skus[title_skus["name"] == r.csv_name]
            no_sku.append({**base, "sku_elsewhere": ts["sku_elsewhere"].iloc[0] if len(ts) else None,
                           "closest_product": describe(ranked[0][0]) if ranked and ranked[0][2] >= 50 else None,
                           "score": ranked[0][2] if ranked and ranked[0][2] >= 50 else None})
            continue

        existing = cwi[(cwi["platform"] == base["platform"]) & (cwi["k"] == r.key)]
        good = existing[existing["code"].isin(pm_codes)]
        if len(good):
            st = stale[(stale["channel"] == r.channel) & (stale["k"] == r.key)]
            mapped.append({**base, "mapped_to": describe(good["code"].iloc[0]),
                           **(st.drop(columns=["channel", "k"]).iloc[0].to_dict() if len(st) else {})})
            continue
        if existing.empty:
            status = "not in Channel_Wise_Information"
        elif existing["code"].isna().all():
            status = "in Channel_Wise_Information, code blank"
        else:
            status = f"in Channel_Wise_Information as {', '.join(existing['code'].dropna())} (not in product master)"
        top = ranked[0] if ranked else (None, None, None)
        approve.append({
            **base, "cwi_status": status,
            "suggested_itemcode": top[0], "suggested_product": describe(top[0]) if top[0] else None,
            "suggested_group": pm_by_code.loc[top[0], "matl_group"] if top[0] in pm_by_code.index else None,
            "match": top[1], "score": top[2],
            "alt_2": f"{describe(ranked[1][0])} | {ranked[1][2]}" if len(ranked) > 1 else None,
            "alt_3": f"{describe(ranked[2][0])} | {ranked[2][2]}" if len(ranked) > 2 else None,
            "approve": None, "itemcode_to_add": top[0],
            "link": (f"https://www.amazon.{'ae' if r.channel == 'Amazon-UAE' else 'in'}/dp/{r.key}"
                     if r.channel in AMAZON else None),
        })

    out = Path(args.out) if args.out else Path(args.file).with_name(Path(args.file).stem + "_mapping_review.xlsx")
    # Ids that sold nothing since --since (Amazon lists every ASIN with page views, sold or not) go to their own
    # sheet: mapping them changes no number, but they can still be approved there.
    approve = pd.DataFrame(approve)
    if len(approve):
        sold = approve["sold_since"] & (approve["units"].fillna(0).gt(0) | approve["value"].fillna(0).gt(0))
        approve = approve.sort_values("value", ascending=False, na_position="last")
        no_sales, approve = approve[~sold.loc[approve.index]], approve[sold.loc[approve.index]]
    else:
        no_sales = approve
    print(f"   {len(no_sales)} of the ids to map sold nothing since {since or 'ever'} -> 'No sales' sheet")
    frames = {
        "To approve": approve,
        "No sales": no_sales,
        "Already mapped": pd.DataFrame(mapped).sort_values(["channel", "source_product_key"]) if mapped else pd.DataFrame(),
        "No SKU": pd.DataFrame(no_sku).sort_values(["channel", "units"], ascending=[True, False]) if no_sku else pd.DataFrame(),
    }
    write_workbook(out, frames)
    print(f"To approve {len(approve)}, no sales {len(no_sales)}, already mapped {len(mapped)}, "
          f"no SKU {len(no_sku)} -> {out}")


def write_workbook(path: Path, frames: dict[str, pd.DataFrame]) -> None:
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        for name in SHEETS:
            frames[name].to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes = "D2"
            ws.auto_filter.ref = ws.dimensions
            for cell in ws[1]:
                cell.font = Font(bold=True)
            for col in ws.columns:
                width = max(len(str(c.value or "")) for c in col[:200])
                ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 60)
            if name in APPROVABLE and ws.max_row > 1:
                yellow = PatternFill("solid", start_color="FFF2CC")
                heads = {c.value: c.column_letter for c in ws[1]}
                for col in ("approve", "itemcode_to_add"):
                    for c in ws[heads[col]][1:]:
                        c.fill = yellow
                dv = DataValidation(type="list", formula1='"Y,N"', allow_blank=True)
                ws.add_data_validation(dv)
                dv.add(f"{heads['approve']}2:{heads['approve']}{ws.max_row}")


# --------------------------------------------------------------------------- apply

def approved_rows(bq, path: str) -> pd.DataFrame:
    sheets = pd.read_excel(path, sheet_name=None, dtype=str)
    df = pd.concat([sheets[n] for n in APPROVABLE if n in sheets and "approve" in sheets[n]], ignore_index=True)
    df = df[df["approve"].fillna("").str.strip().str.upper().isin({"Y", "YES"})].copy()
    if df.empty:
        sys.exit("No rows marked Y in the 'To approve' or 'No sales' sheets.")
    df["item_id"] = df["source_product_key"].map(clean_py)
    df["code"] = df["itemcode_to_add"].map(clean_py)
    if df["code"].isna().any():
        sys.exit("Rows marked Y without an itemcode_to_add: "
                 + ", ".join(df.loc[df["code"].isna(), "source_product_key"]))
    pm = product_master(bq).set_index("code")
    unknown = sorted(set(df["code"]) - set(pm.index))
    if unknown:
        sys.exit("Not in Product_Master_New (check the code): " + ", ".join(unknown))
    dupes = df[df.duplicated(["platform", "item_id"], keep=False)]
    if len(dupes) and dupes.groupby(["platform", "item_id"])["code"].nunique().gt(1).any():
        sys.exit("The same id is approved with two different codes: "
                 + ", ".join(dupes["item_id"].unique()))
    df = df.drop_duplicates(["platform", "item_id"])
    df["mrp"] = df["code"].map(pm["pm_mrp"])
    df["name"] = df["product_name"].map(clean_py).fillna(df["code"].map(pm["pm_name"]))
    return df[["channel", "platform", "item_id", "name", "code", "mrp"]].reset_index(drop=True)


def rows_param(df: pd.DataFrame) -> bigquery.ArrayQueryParameter:
    def f(v):
        return None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)
    return bigquery.ArrayQueryParameter("rows", "STRUCT", [
        bigquery.StructQueryParameter(
            None,
            bigquery.ScalarQueryParameter("platform", "STRING", r.platform),
            bigquery.ScalarQueryParameter("item_id", "STRING", r.item_id),
            bigquery.ScalarQueryParameter("name", "STRING", r.name),
            bigquery.ScalarQueryParameter("code", "STRING", r.code),
            bigquery.ScalarQueryParameter("mrp", "FLOAT64", f(r.mrp)),
        ) for r in df.itertuples(index=False)])


# MRP as stored: text in Channel_Wise_Information ('1049'), a number in Channel_Wise_MRP
TARGETS = {
    CWI: ("NULLIF(TRIM(t.MRP), '') IS NULL OR SAFE_CAST(t.MRP AS FLOAT64) = 0",
          "REGEXP_REPLACE(CAST(s.mrp AS STRING), r'\\.0$', '')"),
    CW_MRP: ("t.MRP IS NULL OR t.MRP = 0", "s.mrp"),
}


def plan(bq, table: str, df: pd.DataFrame) -> pd.DataFrame:
    """What MERGE would do per approved row: insert / fill code / leave (already has a code)."""
    sql = f"""
SELECT s.platform, s.item_id, s.code,
       COUNT(t.platform) AS existing_rows,
       STRING_AGG(DISTINCT {clean('t.itemcode_kimirica')}, ', ') AS existing_codes
FROM UNNEST(@rows) s
LEFT JOIN `{table}` t ON t.platform = s.platform AND {clean('t.item_id')} = s.item_id
GROUP BY 1, 2, 3"""
    p = bq.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=[rows_param(df)])).to_dataframe()
    p["action"] = p.apply(lambda r: "insert" if r["existing_rows"] == 0 else
                          "fill code" if pd.isna(r["existing_codes"]) else
                          f"leave: already {r['existing_codes']}", axis=1)
    return p


def merge(bq, table: str, df: pd.DataFrame) -> int:
    mrp_blank, mrp_value = TARGETS[table]
    sql = f"""
MERGE `{table}` t
USING (SELECT * FROM UNNEST(@rows)) s
ON t.platform = s.platform AND {clean('t.item_id')} = s.item_id
WHEN MATCHED AND {clean('t.itemcode_kimirica')} IS NULL THEN UPDATE SET
    itemcode_kimirica = s.code,
    MRP = IF({mrp_blank}, {mrp_value}, t.MRP),
    item_name_quick_commerce = COALESCE({clean('t.item_name_quick_commerce')}, s.name)
WHEN NOT MATCHED THEN
    INSERT (item_id, item_name_quick_commerce, itemcode_kimirica, MRP, platform)
    VALUES (s.item_id, s.name, s.code, {mrp_value}, s.platform)"""
    job = bq.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=[rows_param(df)]))
    job.result()
    return job.num_dml_affected_rows or 0


def apply(args) -> None:
    bq = client(args, write=args.write)
    df = approved_rows(bq, args.file)
    print(f"{len(df)} approved rows")
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    for table in (CWI, CW_MRP):
        p = plan(bq, table, df)
        todo = df.merge(p[~p["action"].str.startswith("leave")][["platform", "item_id"]], on=["platform", "item_id"])
        print(f"\n{table}")
        shown = df.merge(p[["platform", "item_id", "action"]], on=["platform", "item_id"])
        print(shown[["channel", "item_id", "code", "mrp", "action", "name"]].to_string(index=False))
        if not args.write:
            continue
        if todo.empty:
            print("   nothing to write")
            continue
        backup = f"{table}_backup_{stamp}"
        bq.copy_table(table, backup).result()
        print(f"   backed up to {backup}")
        print(f"   {merge(bq, table, todo)} rows written")
    if not args.write:
        print("\nDry run: nothing written. Add --write (with --adc or --key) to write.")
    else:
        print("\nExecutive_Sales_Product picks these up on the days its next build covers; older blank days "
              "need a rebuild of those dates.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("suggest", help="build the review workbook from a CSV of unmapped ids")
    s.add_argument("file")
    s.add_argument("--since", default="2026-01-01", help="sales from this day (blank = all dates)")
    s.add_argument("--out", help="workbook path (default: next to the CSV)")
    a = sub.add_parser("apply", help="write the rows marked Y in the review workbook")
    a.add_argument("file")
    a.add_argument("--write", action="store_true", help="actually write; without it nothing is changed")
    for p in (s, a):
        p.add_argument("--key", help="service-account JSON (default: the dashboard's read-only secrets)")
        p.add_argument("--adc", action="store_true", help="use your gcloud application-default login")
    args = ap.parse_args()
    suggest(args) if args.cmd == "suggest" else apply(args)


if __name__ == "__main__":
    main()
