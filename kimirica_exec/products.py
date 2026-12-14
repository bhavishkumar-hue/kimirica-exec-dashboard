"""
Product view data.

MRP and units come straight from Executive_Sales_Product (the table Executive_Sales_Master is rolled
up from). Gross is shared out to products so that, per date x channel x category, the products add up
to exactly the gross the rest of the dashboard shows -- the product table's Total equals the category
table's. Each product's share is weighted by its own gross where there's one:

  1. the product table's own gross (Website, EBO, Amazon, Flipkart);
  2. else MRP x the product's discount % in Executive_Weekly_Gross_Product that day (report gross /
     report MRP, the same discount-% rule the channels use);
  3. else MRP x the channel-day's discount for that category.

Channels in config.MONTH_DISCOUNT_PRODUCT_CHANNELS (Zepto: no product-level gross anywhere) skip the
weighting on days with no product-level report: every product gets the channel's discount for that
month. Days that do have one (Zepto's BDPO claim files, Oct/Nov 2026 on) use rule 2 like any channel.

Products whose category is a freebie category, or whose code has no category in the product master,
are left out, exactly as the category table leaves them out.

Products sold under a channel id with no Kimirica code (not in Channel_Wise_Information yet) are kept,
under the name the channel's sale file gives them -- the latest one, where an id was sold under
several names (owner, 11 Dec 2026). Their key is "unmapped:<channel>:<id>" (Website / EBO lines with
no SKU: the title instead of the id). They have no category, like the sales master's "Unmapped" rows.
Their gross is their own (rule 1), else MRP x the channel-day's no-category discount (rule 3), never
scaled: that bucket also holds codes missing from the product master, which aren't in this frame.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

import config

UNMAPPED = "unmapped:"
NO_CATEGORY = "\x00"   # stands in for "no category" while grouping (pandas drops NaN group keys)
KEY = ["date", "channel", "_cat"]


def is_unmapped(codes) -> np.ndarray:
    return np.asarray(pd.Series(codes, dtype="string").str.startswith(UNMAPPED).fillna(False), dtype=bool)


def code_label(code, name=None) -> str:
    """How a product key reads next to a shared name: the Kimirica code; for an unmapped product its
    channel and id ("Tira 1201758"), or just the channel where the id is the name itself (no SKU)."""
    code = str(code)
    if not code.startswith(UNMAPPED):
        return code
    channel, _, sid = code[len(UNMAPPED):].partition(":")
    return channel if sid == name else f"{channel} {sid}"


def _key_unmapped(prod: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    """Rows with no Kimirica code get the key "unmapped:<channel>:<id>"; returns the rows and
    key -> the name of the latest sale-file row for that key (the id itself if it never had one)."""
    none = prod["code"].isna()
    if not none.any():
        return prod, pd.Series(dtype="string")
    u = prod.loc[none]
    # Plain Python strings throughout: pandas' vectorised string joins behave differently across
    # pandas / pyarrow versions (Streamlit Cloud's Arrow strings refused one that worked locally).
    def text(col: str) -> list:
        vals = u[col] if col in u else [None] * len(u)
        return [None if pd.isna(v) or not str(v).strip() else str(v).strip() for v in vals]
    keys = pd.Series([f"{UNMAPPED}{ch}:{sid or '(unknown)'}" for ch, sid in zip(u["channel"], text("source_key"))],
                     index=u.index, dtype="string")
    prod = prod.copy()
    prod.loc[none, "code"] = keys
    latest = (pd.DataFrame({"key": keys, "date": u["date"], "name": pd.Series(text("source_name"), index=u.index,
                                                                              dtype="string")})
                .dropna(subset=["name"]).sort_values("date", kind="stable").groupby("key")["name"].last())
    names = latest.reindex(keys.unique())
    names = pd.Series([k.split(":", 2)[-1] if pd.isna(n) else str(n) for k, n in names.items()],
                      index=names.index, dtype="string")
    return prod, names


def build_product_frame(prod: pd.DataFrame, gross: pd.DataFrame | None, pm: pd.DataFrame,
                        df: pd.DataFrame, is_excluded) -> pd.DataFrame:
    prod, unmapped_names = _key_unmapped(prod)
    p = prod.merge(pm, on="code", how="left")
    unmapped = is_unmapped(p["code"])
    # Amazon reports page views for ASINs that sold nothing: no MRP, units or gross, nothing to show.
    nothing = (p[["mrp_sales", "quantity", "own_gross"]].fillna(0) == 0).all(axis=1)
    p = p[((p["category"].notna() | unmapped) & ~p["category"].map(is_excluded)) & ~(unmapped & nothing)].copy()
    unmapped = is_unmapped(p["code"])
    p.loc[unmapped, "name"] = p.loc[unmapped, "code"].map(unmapped_names)
    p["_cat"] = p["category"].astype(object).where(p["category"].notna(), NO_CATEGORY)

    # Rule 2: the product's discount % in the weekly reports that day.
    if gross is not None and not gross.empty:
        g = gross.assign(ratio=gross["report_gross"] / gross["report_mrp"].where(gross["report_mrp"] > 0))
        g = g[np.isfinite(g["ratio"]) & (g["ratio"] >= 0)][["date", "channel", "code", "ratio"]]
        p = p.merge(g, on=["date", "channel", "code"], how="left")
    else:
        p["ratio"] = np.nan
    weight = p["own_gross"].where(p["own_gross"].notna(), p["mrp_sales"] * p["ratio"])

    # Rule 3 and the scaling target: the dashboard's own gross / MRP per date x channel x category
    # (no category -- the master's "Unmapped" rows -- is a group of its own, for unmapped products).
    t = df.assign(_cat=df["category"].astype(object).where(df["category"].notna(), NO_CATEGORY))
    t = t.groupby(KEY, as_index=False).agg(
        G=("gross_sales", lambda x: x.sum(min_count=1)), M=("mrp_sales", lambda x: x.sum(min_count=1)))
    p = p.merge(t, on=KEY, how="left")
    weight = weight.fillna(p["mrp_sales"] * (p["G"] / p["M"].where(p["M"] > 0)))

    sum_w = weight.groupby([p[k] for k in KEY]).transform("sum")
    factor = p["G"] / sum_w.where(sum_w > 0)
    # Unmapped products keep their own weight, unscaled: the master's no-category gross also holds codes
    # missing from the product master (not in this frame), and scaling handed all of it to them.
    factor = factor.mask(is_unmapped(p["code"]))
    p["gross_sales"] = (weight * factor).where(factor.notna(), weight)

    # Zepto-style channels: the channel's discount for the month, the same for every product -- but only
    # on days Executive_Weekly_Gross_Product has nothing for the channel (Zepto before its BDPO claim
    # files). Days with a claim file keep each product's own discount from rule 2 above.
    for ch in config.MONTH_DISCOUNT_PRODUCT_CHANNELS:
        rows = p["channel"] == ch
        if gross is not None and not gross.empty:
            reported = gross.loc[gross["channel"] == ch, "date"].unique()
            rows &= ~p["date"].isin(reported)
        if not rows.any():
            continue
        c = df[df["channel"] == ch]
        month = c["date"].dt.to_period("M")
        m = c.groupby(month).agg(G=("gross_sales", lambda x: x.sum(min_count=1)),
                                 M=("mrp_sales", lambda x: x.sum(min_count=1)))
        keep = m["G"] / m["M"].where(m["M"] > 0)
        p.loc[rows, "gross_sales"] = p.loc[rows, "mrp_sales"] * p.loc[rows, "date"].dt.to_period("M").map(keep)

    p["net_sales"] = p["gross_sales"] / (1 + config.GST_RATE)
    p["name"] = p["name"].fillna(p["code"])
    p["category"] = p["category"].astype(object).where(p["category"].notna(), None)
    return p[["date", "channel", "category", "code", "name", "mrp_sales", "gross_sales", "net_sales",
              "quantity"]].reset_index(drop=True)


def as_sales_frame(pf: pd.DataFrame) -> pd.DataFrame:
    """
    The product frame rolled up to the dashboard's own grain (date x channel x category), so the
    page's top Products filter can run every card, table and chart on just those products. Orders,
    AOP targets and estimates don't exist per product: orders are left empty (AOV falls back to
    ASP) and nothing is flagged as estimated.
    """
    sums = lambda x: x.sum(min_count=1)  # noqa: E731 -- NULL stays NULL
    out = (pf.groupby(["date", "channel", "category"], as_index=False, dropna=False)  # keep unmapped
             .agg(mrp_sales=("mrp_sales", sums), gross_sales=("gross_sales", sums),
                  quantity=("quantity", sums), net_sales=("net_sales", sums)))
    out["orders"] = np.nan
    out["target_sales"] = np.nan
    out["est"] = 0.0
    out["channel"] = out["channel"].astype(object)
    out["category"] = out["category"].astype(object).where(out["category"].notna(), None)
    return out[["date", "channel", "category", "mrp_sales", "gross_sales", "quantity", "orders",
                "target_sales", "est", "net_sales"]]


ATTRIBUTES = ["sub_category", "collection", "sku"]          # the top-bar filters, in this order
_MASTER_ATTRIBUTES = ["sub_category", "collection"]           # from Product_Master_New
# Product_Master_New placeholders that mean "not set" (Sub Group uses None, Collection Name
# 'Not Applicable'): such a product just isn't offered under that filter.
_NOT_SET = {"", "0", "#n/a", "n/a", "na", "none", "nan", "null", "not applicable", "-"}


def product_attributes(pf: pd.DataFrame, pm: pd.DataFrame) -> pd.DataFrame:
    """code -> category, sub category, SKU id (the Kimirica code itself), collection, for the
    products in the frame. Spellings that differ only in case or spaces become the most common one."""
    codes = pd.Index(pf["code"].dropna().unique())
    a = pm.drop_duplicates("code").set_index("code").reindex(codes)[_MASTER_ATTRIBUTES].astype("string")
    a["sku"] = pd.Series(codes, index=codes, dtype="string").mask(is_unmapped(codes))  # no Kimirica code
    a["category"] = pf.groupby("code")["category"].first().reindex(codes).astype("string")
    for col in _MASTER_ATTRIBUTES:
        s = a[col].str.replace(r"\s+", " ", regex=True).str.strip()
        s = s.mask(s.str.lower().isin(_NOT_SET))
        key = s.str.lower()
        common = s.groupby(key).agg(lambda v: v.value_counts().index[0])
        a[col] = key.map(common).astype("string")
    return a


def product_labels(pf: pd.DataFrame) -> dict:
    """code -> name for the Products filter; a name shared by two codes gets its code appended."""
    names = pf.groupby("code")["name"].first().astype(str).str.strip()
    dup = names.duplicated(keep=False)
    names[dup] = [f"{n} ({code_label(c, n)})" for c, n in names[dup].items()]
    return names.sort_values().to_dict()
