"""
Map unmapped channel item ids to Kimirica item codes (Old Material Code), for approval.

    python map_products.py suggest path\\to\\unmapped.csv     # writes unmapped_products_for_approval.xlsx next to it
    python map_products.py apply path\\to\\unmapped_products_for_approval.xlsx               # dry run
    python map_products.py apply path\\to\\unmapped_products_for_approval.xlsx --write --gcloud  # writes

The CSV needs channel and source_product_key, e.g.
    SELECT DISTINCT channel, source_product_key FROM Datachannel.Executive_Sales_Product
    WHERE itemcode_kimirica IS NULL

suggest (read-only) writes one workbook, two sheets:
  With title  One row per item id and product title found in its channel's sale rows (the same sale tables
              Executive_Sales_Product_build_v3 reads), with the Product_Master_New product whose name matches
              that title best: Old Material Code, product master name, MRP, match %.
  No title    Item ids whose sale rows carry no product title (Amazon's never do): type the code yourself.
  Units and sales are since --since (default 1 Jan 2026). Put Y in Approve, correcting the code if needed.
  Left out (counted on screen): ids Channel_Wise_Information already maps to a product-master code (only days
  built before that mapping are blank), and Website / EBO lines, which use the Shopify SKU itself as the code.

apply (dry run unless --write)
  Takes the rows marked Y on both sheets and adds (platform, item_id, title, code, MRP) to
      Datachannel.Channel_Wise_Information      (MRP stored as text there)
      shopify_kimirica.Channel_Wise_MRP         (MRP as a number)
  An existing row with a blank code gets the code; an existing row with a code is left alone and reported;
  otherwise a row is inserted. MRP = Product_Master_New MRP. Both tables are copied to
  <table>_backup_<timestamp> first. Writing needs your own login (--gcloud, or --adc after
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
SECRETS = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"
OUT_NAME = "unmapped_products_for_approval.xlsx"

# Channel -> Channel_Wise_Information platform, as Executive_Sales_Product_build_v3 joins them.
PLATFORM = {"Amazon-SC": "Amazon & Rk World", "Amazon-VC": "Amazon & Rk World",
            "Amazon-UAE": "Amazon & Rk World", "Flipkart": "Flipkart", "Zepto": "Zepto",
            "Blinkit": "Blinkit", "Swiggy": "Swiggy", "Nykaa": "Nykaa", "Myntra": "Myntra", "Tira": "Tira"}

# Owner, 11 Dec 2026: Tira-only virtual combos with no Kimirica product behind them. Never map them
# (240130051354 is also reused by Tira for other products); suggest leaves them out.
NEVER_MAP = {("Tira", "240130051353"), ("Tira", "240130051354")}

# Channel -> its sale table in Executive_Sales_Product_build_v3: (table, id column, date, units, sales, title)
SALES = {
    "Amazon-SC": ("asc_sales_by_sku", "childasin", "DATE(a.date)", "a.salesbyasin_unitsordered",
                  "SAFE_CAST(a.salesbyasin_orderedproductsales_amount AS FLOAT64)", None),
    "Amazon-VC": ("vc_sales_by_asin", "asin", "DATE(a.startdate)", "a.orderedunits",
                  "SAFE_CAST(a.orderedrevenue_amount AS FLOAT64)", None),
    "Amazon-UAE": ("asc_uae_asc", "childasin", "SAFE_CAST(a.date AS DATE)", "a.salesbyasin_unitsordered",
                   "SAFE_CAST(a.salesbyasin_orderedproductsales_amount AS FLOAT64) * 25", None),
    "Zepto": ("zepto_zepto_sales_dataset", "sku_number", "SAFE_CAST(a.date AS DATE)", "a.sales_qty_units",
              "SAFE_CAST(a.gross_merchandise_value AS FLOAT64)", "a.sku_name"),
    "Nykaa": ("Nykaa_Master_File", "item_id", "SAFE_CAST(a.date AS DATE)", "a.qty_sold",
              "SAFE_CAST(a.mrp AS FLOAT64)", "a.item_name"),
    "Myntra": ("Myntra_Master_File_Native", "item_id", "SAFE_CAST(a.date AS DATE)", "a.qty_sold",
               "SAFE_CAST(a.mrp AS FLOAT64)", "a.item_name"),
    "Tira": ("Tira_Master_File_Native", "item_id", "SAFE_CAST(a.date AS DATE)", "a.qty_sold",
             "SAFE_CAST(a.mrp AS FLOAT64)", "a.item_name"),
}

# Workbook columns (apply reads CHANNEL, ITEM, TITLE, CODE, APPROVE)
CHANNEL, ITEM, TITLE = "Channel", "Item ID", "Product title (sale rows)"
UNITS, SALES_RS, LAST = "Units", "Sales ₹", "Last sale"
CODE, PM_NAME, MRP, MATCH = "Old Material Code", "Product master name", "MRP", "Match %"
APPROVE, LINK = "Approve (Y/N)", "Amazon page"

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
    elif args.gcloud:
        import shutil
        import subprocess
        from google.oauth2.credentials import Credentials
        gcloud = shutil.which("gcloud") or sys.exit("gcloud isn't on PATH.")
        token = subprocess.run([gcloud, "auth", "print-access-token"], capture_output=True, text=True).stdout.strip()
        if not token:
            sys.exit("`gcloud auth print-access-token` gave nothing: run `gcloud auth login` first.")
        creds = Credentials(token)
    elif args.adc:
        import google.auth
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/bigquery",
                                               "https://www.googleapis.com/auth/cloud-platform"])
    elif write:
        sys.exit("Writing needs --gcloud (your gcloud login), --adc (after `gcloud auth application-default "
                 "login`) or --key with write access: the dashboard's service account is read-only.")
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


def sale_rows(bq, channel: str, keys: list[str], since: date) -> pd.DataFrame:
    """Every title each id was sold under (all dates), with units and sales since `since`."""
    table, key, d, units, sales, title = SALES[channel]
    return run(bq, f"""
SELECT k, title,
       SUM(IF(d >= @since, ABS(SAFE_CAST(u AS FLOAT64)), 0)) AS units,
       SUM(IF(d >= @since, ABS(v), 0)) AS sales,
       MAX(d) AS last_sale
FROM (SELECT {clean('a.' + key)} AS k, {d} AS d, {clean(title) if title else 'CAST(NULL AS STRING)'} AS title,
             {units} AS u, {sales} AS v
      FROM `{D}.{table}` a)
WHERE k IN UNNEST(@keys)
GROUP BY k, title""", keys=keys, since=since)


def product_master(bq) -> pd.DataFrame:
    return run(bq, f"""
SELECT {clean('`Old Material Code`')} AS code,
       ANY_VALUE(`NEW SHORT DESCRIPTION`) AS pm_name, ANY_VALUE(`Long Description`) AS pm_long,
       ANY_VALUE(`Collection Name`) AS collection, ANY_VALUE(SAFE_CAST(MRP AS FLOAT64)) AS pm_mrp
FROM `{D}.Product_Master_New`
WHERE {clean('`Old Material Code`')} IS NOT NULL
GROUP BY 1""")


def cwi_rows(bq) -> pd.DataFrame:
    return run(bq, f"""
SELECT platform, {clean('item_id')} AS k, {clean('itemcode_kimirica')} AS code,
       item_name_quick_commerce AS name
FROM `{CWI}`""")


# --------------------------------------------------------------------------- title matching

STOP = {"kimirica", "with", "for", "the", "and", "of", "in", "a", "an", "by", "all", "type", "types", "pos"}
UNIT = re.compile(r"(\d+(?:\.\d+)?)\s*(ml|gms|gm|g|kg|ltr|l|pcs|pc|pieces)\b")
UNIT_NAME = {"gm": "g", "gms": "g", "ltr": "l", "pc": "pcs", "pieces": "pcs"}
SIZE = re.compile(r"^\d+(?:\.\d+)?(ml|g|kg|l)$")


def tokens(s) -> list[str]:
    s = str(s or "").lower().replace("&", " and ")
    s = UNIT.sub(lambda m: m.group(1) + UNIT_NAME.get(m.group(2), m.group(2)), s)
    return [t for t in re.findall(r"[a-z0-9.]+", s) if t not in STOP and t != "."]


class Matcher:
    """Weighted word overlap: rare words (collection, fragrance) count more than common ones (set, gift,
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

    def best(self, name: str) -> tuple[str | None, int | None]:
        q = self._fix(tokens(name))
        if not q:
            return None, None
        w = lambda ts: sum(self.weight.get(t, 1.5) for t in ts)  # noqa: E731 -- unseen words count as rare
        q_sizes = {t for t in q if SIZE.match(t)}
        best_code, best = None, 0.0
        for code, c in self.variants:
            inter = q & c
            if not inter:
                continue
            s = 0.5 * w(inter) / w(q) + 0.5 * w(inter) / w(q | c)
            c_sizes = {t for t in c if SIZE.match(t)}
            if q_sizes and c_sizes and not q_sizes & c_sizes:
                s -= 0.15
            if s > best:
                best_code, best = code, s
        return (best_code, round(100 * best)) if best_code else (None, None)


# --------------------------------------------------------------------------- suggest

def suggest(args) -> None:
    bq = client(args)
    since = date.fromisoformat(args.since)
    csv = pd.read_csv(args.file, dtype=str, encoding="utf-8-sig")
    csv.columns = [c.strip().lower() for c in csv.columns]
    csv["key"] = csv["source_product_key"].map(clean_py)
    wanted = csv.dropna(subset=["key"]).drop_duplicates(["channel", "key"])[["channel", "key"]]

    never = [(c, k) in NEVER_MAP for c, k in zip(wanted["channel"], wanted["key"])]
    n_never = sum(never)
    wanted = wanted[[not n for n in never]]
    skipped = wanted[~wanted["channel"].isin(SALES)]
    wanted = wanted[wanted["channel"].isin(SALES)]
    pm = product_master(bq)
    pm_codes = set(pm["code"])
    cwi = cwi_rows(bq)
    mapped = cwi[cwi["code"].isin(pm_codes)][["platform", "k"]].drop_duplicates()
    wanted["platform"] = wanted["channel"].map(PLATFORM)
    wanted = wanted.merge(mapped.assign(mapped=True), left_on=["platform", "key"], right_on=["platform", "k"],
                          how="left").drop(columns="k")
    already = wanted[wanted["mapped"].eq(True)]
    wanted = wanted[~wanted["mapped"].eq(True)]

    matcher = Matcher(pd.concat([
        pm[["code", "pm_name"]].rename(columns={"pm_name": "text"}),
        pm[["code", "pm_long"]].rename(columns={"pm_long": "text"}),
        pm.assign(text=pm["collection"].fillna("") + " " + pm["pm_name"].fillna(""))[["code", "text"]],
        cwi.loc[cwi["code"].isin(pm_codes), ["code", "name"]].rename(columns={"name": "text"}),
    ]).dropna())
    pm_by_code = pm.set_index("code")

    with_title, no_title = [], []
    for channel, grp in wanted.groupby("channel"):
        rows = sale_rows(bq, channel, sorted(grp["key"]), since)
        for key in grp["key"]:
            r = rows[rows["k"] == key].sort_values("units", ascending=False)
            titled = r[r["title"].notna()]
            if len(titled):
                for t in titled.itertuples():
                    code, score = matcher.best(t.title)
                    with_title.append({
                        CHANNEL: channel, ITEM: key, TITLE: t.title, UNITS: t.units, SALES_RS: t.sales,
                        LAST: t.last_sale, CODE: code,
                        PM_NAME: pm_by_code.loc[code, "pm_name"] if code else None,
                        MRP: pm_by_code.loc[code, "pm_mrp"] if code else None, MATCH: score, APPROVE: None})
            else:
                no_title.append({
                    CHANNEL: channel, ITEM: key, UNITS: r["units"].sum(), SALES_RS: r["sales"].sum(),
                    LAST: r["last_sale"].max() if len(r) else None, CODE: None, APPROVE: None,
                    LINK: (f"https://www.amazon.{'ae' if channel == 'Amazon-UAE' else 'in'}/dp/{key}"
                           if channel.startswith("Amazon") else None)})

    label = f"since {since:%d %b %Y}" if (since.month, since.day) != (1, 1) else str(since.year)
    rename = {UNITS: f"{UNITS} {label}", SALES_RS: f"{SALES_RS} {label}"}
    sheets = {
        "With title": pd.DataFrame(with_title, columns=[CHANNEL, ITEM, TITLE, UNITS, SALES_RS, LAST, CODE,
                                                        PM_NAME, MRP, MATCH, APPROVE]),
        "No title": pd.DataFrame(no_title, columns=[CHANNEL, ITEM, UNITS, SALES_RS, LAST, LINK, CODE, APPROVE]),
    }
    sheets = {n: d.sort_values([SALES_RS, ITEM], ascending=[False, True]).rename(columns=rename)
              for n, d in sheets.items()}
    out = Path(args.out) if args.out else Path(args.file).with_name(OUT_NAME)
    write_workbook(out, sheets)
    print(f"With title {len(with_title)} rows ({len({(r[CHANNEL], r[ITEM]) for r in with_title})} ids), "
          f"no title {len(no_title)} -> {out}")
    shop = skipped["channel"].isin(["Website", "EBO(Stores)"])
    print(f"Left out: {len(already)} already mapped in Channel_Wise_Information"
          + (f"; {n_never} never to be mapped (NEVER_MAP)" if n_never else "")
          + (f"; Website / EBO lines (their code is the Shopify SKU, so blank-SKU lines can't be mapped here)"
             if shop.any() else "")
          + (f"; {', '.join(sorted(skipped.loc[~shop, 'channel'].unique()))} (no sale table set up here)"
             if (~shop).any() else ""))


def write_workbook(path: Path, sheets: dict[str, pd.DataFrame]) -> None:
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    yellow = PatternFill("solid", start_color="FFF2CC")
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes = "C2"
            ws.auto_filter.ref = ws.dimensions
            heads = {c.value: c.column_letter for c in ws[1]}
            for cell in ws[1]:
                cell.font = Font(bold=True)
            for col in ws.columns:
                width = max(len(str(c.value or "")) for c in col[:300])
                ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 70)
            for head, letter in heads.items():
                fmt = ("#,##0" if head.startswith((UNITS, SALES_RS)) or head == MRP else
                       "dd mmm yyyy" if head == LAST else None)
                for c in ws[letter][1:]:
                    if fmt:
                        c.number_format = fmt
                    if head in (CODE, APPROVE):
                        c.fill = yellow
            if ws.max_row > 1:
                dv = DataValidation(type="list", formula1='"Y,N"', allow_blank=True)
                ws.add_data_validation(dv)
                dv.add(f"{heads[APPROVE]}2:{heads[APPROVE]}{ws.max_row}")


# --------------------------------------------------------------------------- apply

def approved_rows(bq, path: str) -> pd.DataFrame:
    sheets = pd.read_excel(path, sheet_name=None, dtype=str)
    df = pd.concat([d for d in sheets.values() if APPROVE in d.columns], ignore_index=True)
    df = df[df[APPROVE].fillna("").str.strip().str.upper().isin({"Y", "YES"})].copy()
    if df.empty:
        sys.exit(f"No rows marked Y in the {APPROVE} column.")
    df["platform"] = df[CHANNEL].map(PLATFORM)
    df["item_id"] = df[ITEM].map(clean_py)
    df["code"] = df[CODE].map(clean_py)
    if df["code"].isna().any():
        sys.exit("Rows marked Y without an Old Material Code: " + ", ".join(df.loc[df["code"].isna(), ITEM]))
    pm = product_master(bq).set_index("code")
    unknown = sorted(set(df["code"]) - set(pm.index))
    if unknown:
        sys.exit("Not in Product_Master_New (check the code): " + ", ".join(unknown))
    clash = df.groupby(["platform", "item_id"])["code"].nunique()
    if clash.gt(1).any():
        sys.exit("The same item id is approved with two different codes: "
                 + ", ".join(i for _, i in clash[clash.gt(1)].index))
    df = df.drop_duplicates(["platform", "item_id"])
    titles = df[TITLE].map(clean_py) if TITLE in df else pd.Series(None, index=df.index, dtype=object)
    df["mrp"] = df["code"].map(pm["pm_mrp"])
    df["name"] = titles.fillna(df["code"].map(pm["pm_name"]))
    df["channel"] = df[CHANNEL]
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
    print(f"{len(df)} approved item ids")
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
        print("\nDry run: nothing written. Add --write (with --gcloud, --adc or --key) to write.")
    else:
        print("\nExecutive_Sales_Product picks these up on the days its next build covers; older blank days "
              "need a rebuild of those dates.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("suggest", help="build the approval workbook from a CSV of unmapped ids")
    s.add_argument("file")
    s.add_argument("--since", default="2026-01-01", help="units and sales from this day")
    s.add_argument("--out", help=f"workbook path (default: {OUT_NAME} next to the CSV)")
    a = sub.add_parser("apply", help="write the rows marked Y in the approval workbook")
    a.add_argument("file")
    a.add_argument("--write", action="store_true", help="actually write; without it nothing is changed")
    for p in (s, a):
        p.add_argument("--key", help="service-account JSON (default: the dashboard's read-only secrets)")
        p.add_argument("--gcloud", action="store_true", help="use your gcloud login (what `gcloud auth login` set)")
        p.add_argument("--adc", action="store_true", help="use your gcloud application-default login")
    args = ap.parse_args()
    suggest(args) if args.cmd == "suggest" else apply(args)


if __name__ == "__main__":
    main()
