"""
Data access layer.

Load strategy (fast by design):
  * freshness query -> cached 10 min, latest date per channel in the sales table
  * sales history   -> cached 12 h, [start of last FY, latest - RECENT_DAYS]
  * sales recent    -> cached 10 min, (latest - RECENT_DAYS, month end]
  * weekly gross    -> cached 1 h, whole window (weekly refreshes can restate history)
  * ad spends       -> cached 1 h, whole window
Weekly gross is merged and estimated once per data version (estimates.py).
"""
from __future__ import annotations

import calendar
import hashlib
import datetime as dt
import re
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

import config
import queries
from aop_plan import hardcoded_aop
import estimates
import products
from estimates import fill_gross

# Part of combine()'s cache key: st.cache_data only hashes combine's own code, so a change to the
# gross rules in estimates.py / products.py / config.py kept serving the old cached result after a deploy.
_LOGIC_HASH = hashlib.sha1(b"".join(open(m.__file__, "rb").read()
                                    for m in (estimates, products, config))).hexdigest()[:10]

IST = ZoneInfo(config.TIMEZONE)

# Speed (Nov 2026): the big frames (sales history, product rows, and what's built from them) are
# cached with st.cache_resource, which hands every rerun the same object instead of a fresh copy --
# st.cache_data deep-copied ~90 MB on every click and kept up to 4 versions, which made every filter
# change slow and pushed Streamlit Cloud towards its memory limit (restarts = the page "glitching").
# Nothing may modify these frames in place; pandas 3's copy-on-write keeps derived frames separate.
# Each fetch also returns a fingerprint of what it read, so the built frames are only rebuilt when the
# data actually changed, not every time a cache expires.
if int(pd.__version__.split(".")[0]) < 3:   # pandas 3 always works this way; 2.x needs it switched on
    pd.set_option("mode.copy_on_write", True)
PRODUCT_RECENT_DAYS = 35  # product rows re-read every TTL_SIDE_TABLES; older ones every TTL_HISTORY


def _fp(df: pd.DataFrame | None) -> str:
    if df is None:
        return "-"
    return f"{len(df)}:{int(pd.util.hash_pandas_object(df, index=False).sum()) & 0xFFFFFFFFFFFF:x}"


NUMERIC =["mrp_sales", "gross_sales", "quantity", "orders", "target_sales"]


@dataclass
class DashboardData:
    df: pd.DataFrame                     # date x channel x category, measures may be NaN, est flag
    ads: pd.DataFrame | None             # date x channel (channel may be None), ad_spend
    targets: pd.DataFrame | None         # date x channel, daily AOP target and achieved revenue
    aop: pd.DataFrame | None             # month x channel, monthly AOP plan
    website_ebo_orders: pd.DataFrame | None  # date x channel (Website/EBO only), authoritative orders
    channel_last_date: dict[str, dt.date]
    est_meta: dict
    max_date: dt.date
    min_date: dt.date
    table_modified: dt.datetime | None
    fetched_at: dt.datetime
    source: str                          # "bigquery" | "demo"
    notes: list[str] = field(default_factory=list)
    products: pd.DataFrame | None = None  # date x channel x product (see products.py); None = view hidden
    product_attrs: pd.DataFrame | None = None  # code -> category, sub category(s), collection
    channel_first_date: dict[str, dt.date] = field(default_factory=dict)  # earliest day with MRP
    version: str = ""  # changes only when the loaded data changes (fingerprints); keys the page's caches

    @property
    def has_category(self) -> bool:
        return self.df["category"].notna().any()

    @property
    def ads_by_channel(self) -> bool:
        return self.ads is not None and self.ads["channel"].isin(config.CHANNELS).any()


# --------------------------------------------------------------------------- #
# BigQuery plumbing
# --------------------------------------------------------------------------- #
@st.cache_resource(show_spinner=False)
def get_client():
    from google.cloud import bigquery

    credentials = None
    try:
        if "gcp_service_account" in st.secrets:
            from google.oauth2 import service_account

            credentials = service_account.Credentials.from_service_account_info(
                dict(st.secrets["gcp_service_account"]),
                scopes=["https://www.googleapis.com/auth/bigquery"],
            )
    except Exception:
        credentials = None  # fall back to GOOGLE_APPLICATION_CREDENTIALS / ADC

    return bigquery.Client(
        project=config.GCP_PROJECT or None,
        credentials=credentials,
        location=config.BQ_LOCATION or None,
    )


def _run(sql: str, params: dict[str, tuple[str, object]]) -> pd.DataFrame:
    from google.cloud import bigquery

    qp = []
    for name, (typ, value) in params.items():
        if isinstance(value, (list, tuple)):
            qp.append(bigquery.ArrayQueryParameter(name, typ, list(value)))
        else:
            qp.append(bigquery.ScalarQueryParameter(name, typ, value))
    job_config = bigquery.QueryJobConfig(query_parameters=qp, use_query_cache=True)
    return get_client().query(sql, job_config=job_config).result().to_dataframe(create_bqstorage_client=False)


def _dates(start: dt.date, end: dt.date) -> dict:
    return {"start": ("DATE", start), "end": ("DATE", end)}


_EXCLUDED = {re.sub(r"[^a-z]", "", c.lower()) for c in config.EXCLUDED_CATEGORIES}


def is_excluded_category(value) -> bool:
    return value is not None and re.sub(r"[^a-z]", "", str(value).lower()) in _EXCLUDED


def canonical_channel(name: str) -> str:
    """Apply CHANNEL_ALIASES ignoring case, so 'Website_Kimirica' and 'website_kimirica' both match."""
    aliases = {k.lower(): v for k, v in config.CHANNEL_ALIASES.items()}
    return aliases.get(name.lower(), name)


def _prep_common(df: pd.DataFrame, numeric: list[str]) -> pd.DataFrame:
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    df["channel"] = df["channel"].astype(object).where(df["channel"].notna(), None)
    named = df["channel"].notna()
    df.loc[named, "channel"] = df.loc[named, "channel"].astype(str).str.strip().map(canonical_channel)
    if "category" in df:
        df["category"] = df["category"].astype(object).where(df["category"].notna(), None)
        # "Unmapped" is a source-side placeholder for "couldn't be categorised", not a real
        # category (see notebook: COALESCE(pm.`Matl Group`, 'Unmapped')) -- treat it as no
        # category everywhere, same as a genuine NULL, so it never falsely fails to match a real
        # category elsewhere (e.g. the weekly-gross join in estimates._from_weekly).
        unmapped = df["category"].astype(str).str.strip().str.casefold() == "unmapped"
        df.loc[unmapped, "category"] = None
        df = df[~df["category"].map(is_excluded_category)]
    for col in numeric:
        if col not in df:
            df[col] = float("nan")
        # nullable ints -> float64 with NaN; NULL is preserved, never zero-filled
        df[col] = pd.to_numeric(df[col], errors="coerce").astype("float64")
    return df


def _net_to_gross(df, col):
    """config.GROSS_IS_NET_FROM: that channel's figure in `col` is net of GST, so add the GST back."""
    for ch, start in config.GROSS_IS_NET_FROM.items():
        rows = (df["channel"] == ch) & (df["date"] >= pd.Timestamp(start))
        df.loc[rows, col] = df.loc[rows, col] * (1 + config.GST_RATE)
    return df


def _prepare_sales(df):
    return _net_to_gross(_prep_common(df, NUMERIC), "gross_sales")


def _prepare_weekly(df):
    return _net_to_gross(_prep_common(df, ["gross_sales", "mrp_sales"]), "gross_sales")


def _prepare_ads(df):
    return _prep_common(df, ["ad_spend"])


def _prepare_targets(df):
    return _prep_common(df, ["target_sales", "achieved_sales"])


def _prepare_orders(df):
    return _prep_common(df, ["orders"])


def _prepare_products(df, numeric):
    df = _prep_common(df, numeric)
    df["code"] = df["code"].astype("string").str.strip().replace("", pd.NA)
    return df


_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}


def parse_aop_month(fy: str, month: str):
    """
    Turn a financial year ('2026-27', 'FY26-27', '2026-2027') and a month label
    ('Apr', 'April', 'Apr-26', 'Apr 2026', '2026-04', '04') into the first day of that month.
    """
    m = str(month or "").strip()
    iso = re.match(r"^(\d{4})[-/](\d{1,2})", m)
    if iso:
        return pd.Timestamp(int(iso.group(1)), int(iso.group(2)), 1)
    name = re.sub(r"[^a-z]", "", m.lower())[:3]
    num = _MONTHS.get(name) or (int(m) if m.isdigit() and 1 <= int(m) <= 12 else None)
    if num is None:
        return pd.NaT
    explicit = re.findall(r"\d{2,4}", m)
    if explicit and name:
        y = int(explicit[-1])
        return pd.Timestamp(y + 2000 if y < 100 else y, num, 1)
    digits = re.findall(r"\d+", str(fy or ""))
    if not digits:
        return pd.NaT
    start = int(digits[0])
    start = start + 2000 if start < 100 else start
    return pd.Timestamp(start if num >= config.YEAR_START_MONTH else start + 1, num, 1)


def _prepare_aop(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    pairs = {(f, m): parse_aop_month(f, m) for f, m in df[["fy", "month"]].drop_duplicates().itertuples(index=False)}
    df["date"] = [pairs[(f, m)] for f, m in zip(df["fy"], df["month"])]
    unparsed = df[df["date"].isna()]
    if len(unparsed):
        st.warning("Some AOP months couldn't be read: "
                   + ", ".join(sorted({f"{f} {m}" for f, m in zip(unparsed["fy"], unparsed["month"])}))[:300])
    df["fy_start"] = [fy_start_year(f) for f in df["fy"]]
    df = _prep_common(df[df["date"].notna()], ["aop"])
    return df.groupby(["fy_start", "date", "channel"], as_index=False)["aop"].sum(min_count=1)


def fy_start_year(fy) -> int | None:
    """'2026-27', 'FY26-27', '2026-2027' -> 2026."""
    digits = re.findall(r"\d+", str(fy or ""))
    if not digits:
        return None
    y = int(digits[0])
    return y + 2000 if y < 100 else y


@st.cache_data(ttl=config.TTL_HISTORY, show_spinner=False)
def fetch_columns() -> dict[str, set]:
    tables = [t for t in (config.BQ_TABLE, config.BQ_WEEKLY_TABLE, config.BQ_AD_TABLE,
                          config.BQ_AD_HISTORY_TABLE, config.BQ_TARGET_TABLE, config.BQ_AOP_TABLE) if t]
    df = _run(queries.columns_sql(), {"tables": ("STRING", [t.split(".")[-1] for t in tables])})
    out: dict[str, set] = {}
    for table, group in df.groupby("table_name"):
        out[str(table)] = set(group["column_name"].astype(str))
    return out


def apply_schema() -> list[str]:
    """Switch off optional columns and tables that don't exist. Returns notes for the UI."""
    try:
        present = fetch_columns()
    except Exception as exc:
        return [f"Could not read the table schema ({exc}); using the configured column names as-is."]

    notes: list[str] = []
    main = present.get(config.BQ_TABLE.split(".")[-1], set())
    if not main:
        raise RuntimeError(f"Table {config.table_fqn()} was not found, or the service account can't see it.")
    required = {"date": config.COL_DATE, "channel": config.COL_CHANNEL,
                "MRP sales": config.COL_MRP, "gross sales": config.COL_GROSS, "quantity": config.COL_QTY}
    missing = {k: v for k, v in required.items() if v not in main}
    if missing:
        raise RuntimeError("Missing columns in " + config.table_fqn() + ": "
                           + ", ".join(f"{v} ({k})" for k, v in missing.items()))
    for attr, label in (("COL_CATEGORY", "category"), ("COL_ORDERS", "orders"), ("COL_TARGET", "AOP target")):
        name = getattr(config, attr)
        if name and name not in main:
            setattr(config, attr, "")
            notes.append(f"No {label} column ({name}) in {config.BQ_TABLE}; that part of the dashboard is hidden.")

    for attr, cols, label in (
        ("BQ_WEEKLY_TABLE", {"W_COL_DATE", "W_COL_CHANNEL", "W_COL_GROSS"}, "weekly gross"),
        ("BQ_AD_TABLE", {"AD_COL_DATE", "AD_COL_SPEND"}, "ad spends"),
        ("BQ_TARGET_TABLE", {"T_COL_DATE", "T_COL_CHANNEL", "T_COL_TARGET"}, "daily AOP targets"),
        ("BQ_AOP_TABLE", {"A_COL_FY", "A_COL_MONTH", "A_COL_CHANNEL", "A_COL_REVENUE"}, "monthly AOP"),
    ):
        table = getattr(config, attr)
        if not table:
            continue
        found = present.get(table.split(".")[-1], set())
        if not found:
            setattr(config, attr, "")
            notes.append(f"Table {table} was not found; {label} is switched off.")
            continue
        for col_attr in sorted(cols):
            if getattr(config, col_attr) not in found:
                setattr(config, attr, "")
                notes.append(f"{table} has no {getattr(config, col_attr)} column; {label} is switched off.")
                break
    for col_attr, table_attr in (("W_COL_CATEGORY", "BQ_WEEKLY_TABLE"), ("W_COL_MRP", "BQ_WEEKLY_TABLE"),
                                 ("AD_COL_CHANNEL", "BQ_AD_TABLE"),
                                 ("T_COL_ACHIEVED", "BQ_TARGET_TABLE")):
        table = getattr(config, table_attr)
        name = getattr(config, col_attr)
        if table and name and name not in present.get(table.split(".")[-1], set()):
            setattr(config, col_attr, "")
    # Older ad spends are optional: without the table (or the main spends table) they're simply not added.
    # Checked on every load, not switched off for good, so the table is picked up once it exists.
    global _AD_HISTORY_ON
    found = present.get(config.BQ_AD_HISTORY_TABLE.split(".")[-1], set()) if config.BQ_AD_HISTORY_TABLE else set()
    needed = {config.AD_COL_DATE, config.AD_COL_SPEND, config.AD_COL_CHANNEL} - {""}
    _AD_HISTORY_ON = bool(config.BQ_AD_TABLE and found and needed <= found)
    return notes


_AD_HISTORY_ON = False


def ad_history_on() -> bool:
    """True once apply_schema() has found BQ_AD_HISTORY_TABLE with the ad spend columns."""
    return _AD_HISTORY_ON


@st.cache_data(ttl=config.TTL_RECENT, show_spinner=False)
def fetch_freshness() -> tuple[pd.DataFrame, dt.datetime | None]:
    meta = _run(queries.freshness_sql(), {})
    for col in ("last_date", "first_date"):
        meta[col] = pd.to_datetime(meta[col]).dt.date
    modified = None
    try:
        modified = get_client().get_table(config.table_fqn()).modified
    except Exception:
        pass
    return meta, modified


@st.cache_resource(ttl=config.TTL_HISTORY, show_spinner=False, max_entries=2)
def fetch_history(start: dt.date, end: dt.date) -> tuple[pd.DataFrame, str]:
    df = _prepare_sales(_run(queries.summary_sql(), _dates(start, end)))
    return df, _fp(df)


@st.cache_resource(ttl=config.TTL_RECENT, show_spinner=False, max_entries=2)
def fetch_recent(start: dt.date, end: dt.date) -> tuple[pd.DataFrame, dt.datetime, str]:
    df = _prepare_sales(_run(queries.summary_sql(), _dates(start, end)))
    return df, dt.datetime.now(IST), _fp(df)


@st.cache_data(ttl=config.TTL_SIDE_TABLES, show_spinner=False)
def fetch_weekly(start: dt.date, end: dt.date) -> pd.DataFrame:
    return _prepare_weekly(_run(queries.weekly_sql(), _dates(start, end)))


@st.cache_data(ttl=config.TTL_SIDE_TABLES, show_spinner=False)
def fetch_ads(start: dt.date, end: dt.date) -> pd.DataFrame:
    return _prepare_ads(_run(queries.ads_sql(), _dates(start, end)))


@st.cache_data(ttl=config.TTL_SIDE_TABLES, show_spinner=False)
def fetch_older_ads(start: dt.date, end: dt.date) -> pd.DataFrame:
    return _prepare_ads(_run(queries.ads_sql(config.BQ_AD_HISTORY_TABLE), _dates(start, end)))


def add_older_ads(ads: pd.DataFrame, older: pd.DataFrame | None) -> pd.DataFrame:
    """Older spends fill only the channel-months the daily spends table has no spend for, so a month
    that's already there is never replaced or counted twice."""
    if older is None or older.empty:
        return ads
    def month(df):
        return df["date"].dt.to_period("M")
    spent = ads[ads["ad_spend"].notna()]
    have = set(zip(spent["channel"].fillna(""), month(spent)))
    keep = pd.Series([(ch, m) not in have for ch, m in zip(older["channel"].fillna(""), month(older))],
                     index=older.index, dtype=bool)
    return pd.concat([ads, older[keep]], ignore_index=True)


@st.cache_data(ttl=config.TTL_SIDE_TABLES, show_spinner=False)
def fetch_targets(start: dt.date, end: dt.date) -> pd.DataFrame:
    return _prepare_targets(_run(queries.targets_sql(), _dates(start, end)))


@st.cache_data(ttl=config.TTL_SIDE_TABLES, show_spinner=False)
def fetch_aop_raw() -> pd.DataFrame:
    return _run(queries.aop_sql(), {})


@st.cache_data(ttl=config.TTL_SIDE_TABLES, show_spinner=False)
def fetch_website_ebo_orders(start: dt.date, end: dt.date) -> pd.DataFrame:
    return _prepare_orders(_run(queries.orders_sql(), _dates(start, end)))


def _read_product_sales(start: dt.date, end: dt.date) -> tuple[pd.DataFrame, str]:
    df = _net_to_gross(_prepare_products(_run(queries.product_sales_sql(), _dates(start, end)),
                                         ["mrp_sales", "own_gross", "quantity"]), "own_gross")
    return df, _fp(df)


def _read_product_gross(start: dt.date, end: dt.date) -> tuple[pd.DataFrame, str]:
    df = _net_to_gross(_prepare_products(_run(queries.product_gross_sql(), _dates(start, end)),
                                         ["report_mrp", "report_gross"]), "report_gross")
    return df, _fp(df)


# Product rows split like sales: the old days (the bulk, ~45 s to download) twice a day, the last
# PRODUCT_RECENT_DAYS every 15 minutes. One query over all of it used to re-run every 15 minutes.
@st.cache_resource(ttl=config.TTL_HISTORY, show_spinner=False, max_entries=2)
def fetch_product_sales_history(start: dt.date, end: dt.date) -> tuple[pd.DataFrame, str]:
    return _read_product_sales(start, end)


@st.cache_resource(ttl=config.TTL_SIDE_TABLES, show_spinner=False, max_entries=2)
def fetch_product_sales(start: dt.date, end: dt.date) -> tuple[pd.DataFrame, str]:
    return _read_product_sales(start, end)


@st.cache_resource(ttl=config.TTL_HISTORY, show_spinner=False, max_entries=2)
def fetch_product_gross_history(start: dt.date, end: dt.date) -> tuple[pd.DataFrame, str]:
    return _read_product_gross(start, end)


@st.cache_resource(ttl=config.TTL_SIDE_TABLES, show_spinner=False, max_entries=2)
def fetch_product_gross(start: dt.date, end: dt.date) -> tuple[pd.DataFrame, str]:
    return _read_product_gross(start, end)


@st.cache_data(ttl=config.TTL_SIDE_TABLES, show_spinner=False)
def fetch_product_master() -> pd.DataFrame:
    pm = _run(queries.product_master_sql(), {})
    pm["code"] = pm["code"].astype("string")
    return pm


@st.cache_resource(show_spinner=False, max_entries=1)
def combine_products(version: str, _prod: list, _gross: list | None,
                     _pm: pd.DataFrame, _df: pd.DataFrame) -> pd.DataFrame:
    # Only runs when the version (the inputs' fingerprints) changes. Inputs are shared cached objects,
    # so the build gets its own frames to work on.
    prod = pd.concat(_prod, ignore_index=True)
    gross = pd.concat(_gross, ignore_index=True) if _gross else None
    return products.build_product_frame(prod, gross, _pm.copy(), _df.copy(), is_excluded_category)


@st.cache_resource(show_spinner=False, max_entries=1)
def product_attributes(version: str, _pf: pd.DataFrame, _pm: pd.DataFrame) -> pd.DataFrame:
    return products.product_attributes(_pf.copy(deep=False), _pm.copy())


def load_products(version: str, df: pd.DataFrame, start: dt.date, end: dt.date, notes: list[str]):
    """(product frame, product attributes), or (None, None) -- view and product filters hidden --
    if the product tables can't be read."""
    if not config.BQ_PRODUCT_TABLE:
        return None, None
    cut = max(start, end - dt.timedelta(days=PRODUCT_RECENT_DAYS))
    split = cut > start
    try:
        parts = ([fetch_product_sales_history(start, cut)] if split else []) + \
                [fetch_product_sales(cut + dt.timedelta(days=1) if split else start, end)]
        pm = fetch_product_master()
    except Exception as exc:
        notes.append(f"Product table could not be read ({exc}); the product view is hidden.")
        return None, None
    gparts = None
    if config.BQ_GROSS_PRODUCT_TABLE:
        try:
            gparts = ([fetch_product_gross_history(start, cut)] if split else []) + \
                     [fetch_product_gross(cut + dt.timedelta(days=1) if split else start, end)]
        except Exception as exc:
            notes.append(f"Weekly gross product table could not be read ({exc}); product gross uses "
                         "each channel's daily discount.")
    v = "|".join([version, _fp(pm)] + [fp for _, fp in parts] + [fp for _, fp in (gparts or [])])
    pf = combine_products(v, [p for p, _ in parts], [g for g, _ in gparts] if gparts else None, pm, df)
    return pf, product_attributes(v, pf, pm)


@st.cache_resource(show_spinner=False, max_entries=1)
def combine(version: str, _sales: list, _weekly: pd.DataFrame | None, max_date: dt.date):
    """Fill gross (weekly table, then estimates) and derive net sales. Cached per data version (the
    inputs' fingerprints): rebuilt only when the data changed."""
    df, meta = fill_gross(pd.concat(_sales, ignore_index=True),
                          None if _weekly is None else _weekly.copy(), max_date=max_date)
    df["net_sales"] = df["gross_sales"] / (1 + config.GST_RATE)
    return df, meta


def _month_end(d: dt.date) -> dt.date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #
def load_dashboard_data() -> DashboardData:
    if config.DEMO_MODE or not config.bq_configured():
        return _load_demo()

    notes = apply_schema()
    meta, modified = fetch_freshness()
    if meta.empty:
        raise RuntimeError(f"No sales found in {config.table_fqn()}. Check the table and column mapping.")
    channels = meta["channel"].astype(str).str.strip().map(canonical_channel)
    last_dates = dict(zip(channels, meta["last_date"]))
    first_dates = meta.groupby(channels.to_numpy())["first_date"].min().to_dict()
    max_date = max(last_dates.values())
    hist_start = config.history_start(min(meta["first_date"]), max_date)
    cutoff = max_date - dt.timedelta(days=config.RECENT_DAYS)
    year_end = config.year_start(max_date).replace(year=config.year_start(max_date).year + 1) - dt.timedelta(days=1)
    load_to = max(_month_end(max_date), year_end)

    history, hist_fp = fetch_history(hist_start, cutoff)
    recent, fetched_at, recent_fp = fetch_recent(cutoff + dt.timedelta(days=1), load_to)

    weekly = None
    if config.BQ_WEEKLY_TABLE:
        try:
            weekly = fetch_weekly(hist_start, load_to)
        except Exception as exc:
            notes.append(f"Weekly gross table could not be read ({exc}); using the main table's gross.")
    ads = None
    if config.BQ_AD_TABLE:
        try:
            ads = fetch_ads(hist_start, load_to)
        except Exception as exc:
            notes.append(f"Ad spends table could not be read ({exc}).")
    if ads is not None and ad_history_on():
        try:
            ads = add_older_ads(ads, fetch_older_ads(hist_start, load_to))
        except Exception as exc:
            notes.append(f"Older ad spends table could not be read ({exc}).")
    targets = None
    if config.BQ_TARGET_TABLE:
        try:
            targets = fetch_targets(hist_start, load_to)
        except Exception as exc:
            notes.append(f"AOP target table could not be read ({exc}).")
    # Hardcoded FY26-27 plan (see aop_plan.py) instead of BigQuery's AOP_targets table, which
    # only has a combined "Amazon" row and no Tata Cliq_Others. Swap back once that table has
    # the same channel-level detail: aop = _prepare_aop(fetch_aop_raw()).
    aop = hardcoded_aop()

    website_ebo_orders = None
    if config.BQ_ORDERS_TABLE:
        try:
            website_ebo_orders = fetch_website_ebo_orders(hist_start, load_to)
        except Exception as exc:
            notes.append(f"Website/EBO order table could not be read ({exc}); "
                         "using Executive_Sales_Master's own orders instead.")

    version = f"bq|{_LOGIC_HASH}|{max_date}|{hist_fp}|{recent_fp}|{_fp(weekly)}"
    df, est_meta = combine(version, [history, recent], weekly, max_date)

    product_frame, product_attrs = load_products(version, df, hist_start, load_to, notes)

    return DashboardData(
        df=df, ads=ads, targets=targets, aop=aop, website_ebo_orders=website_ebo_orders,
        channel_last_date=last_dates, est_meta=est_meta,
        max_date=max_date, min_date=hist_start,
        table_modified=modified.astimezone(IST) if modified else None,
        fetched_at=fetched_at, source="bigquery", notes=notes, products=product_frame,
        product_attrs=product_attrs, channel_first_date=first_dates,
        version=f"{version}|{_fp(ads)}|{_fp(targets)}|{_fp(website_ebo_orders)}",
    )


def _load_demo() -> DashboardData:
    from demo_data import generate_demo_frame

    now = dt.datetime.now(IST)
    sales, weekly, ads, targets, aop, last_dates = generate_demo_frame(now.date())
    if not config.BQ_AD_TABLE:
        ads = None
    if not config.BQ_TARGET_TABLE:
        targets = None
    sales, weekly = _prepare_sales(sales), _prepare_weekly(weekly)
    ads = _prepare_ads(ads) if ads is not None else None
    targets = _prepare_targets(targets) if targets is not None else None
    aop = _prepare_aop(aop) if (aop is not None and config.BQ_AOP_TABLE) else None
    max_date = max(last_dates.values())
    df, est_meta = combine(f"demo|{max_date}", [sales], weekly, max_date)
    return DashboardData(
        df=df, ads=ads, targets=targets, aop=aop, website_ebo_orders=None,
        channel_last_date=last_dates, est_meta=est_meta,
        max_date=max_date, min_date=df["date"].min().date(),
        table_modified=now.replace(hour=7, minute=45, second=0, microsecond=0),
        fetched_at=now, source="demo", version=f"demo|{max_date}",
    )


def clear_caches() -> None:
    for fn in (fetch_columns, fetch_freshness, fetch_recent, fetch_history, fetch_weekly, fetch_ads,
               fetch_targets, fetch_aop_raw, fetch_website_ebo_orders, combine,
               fetch_product_sales, fetch_product_gross, fetch_product_master, combine_products,
               product_attributes, fetch_product_sales_history, fetch_product_gross_history):
        fn.clear()
