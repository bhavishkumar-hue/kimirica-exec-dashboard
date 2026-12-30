"""
Kimirica Lifestyle — Executive Sales Dashboard
Run:  python -m streamlit run app.py
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import time

import pandas as pd
import streamlit as st

st.set_page_config(
    page_title="Kimirica Lifestyle | Executive Sales",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="collapsed",
)

import config  # noqa: E402
import metrics as M  # noqa: E402
import products as PR  # noqa: E402
from aop_plan import projected_aop  # noqa: E402
from bigquery import clear_caches, load_dashboard_data  # noqa: E402
from components import charts, insights, kpi_cards, tables  # noqa: E402
from components import theme as T  # noqa: E402

T.inject_css()


# Stay signed in (owner, Nov 2026: the app kept going back to the password page after some idle time).
# The login lived only in st.session_state, which is lost whenever the browser's connection to the app
# drops (idle tab, laptop sleep, Cloud reconnect). A signed cookie now remembers it for AUTH_DAYS per
# browser. It holds no password: an expiry and an HMAC keyed by the password, so changing
# APP_PASSWORD in secrets signs everyone out.
AUTH_COOKIE, AUTH_DAYS = "k_auth", 30


def _auth_sig(expiry: int) -> str:
    return hmac.new(config.APP_PASSWORD.encode(), f"kimirica-dash|{expiry}".encode(), hashlib.sha256).hexdigest()


def _cookie_ok() -> bool:
    try:
        raw = st.context.cookies.get(AUTH_COOKIE) or ""
        expiry, sig = raw.split(".", 1)
        return int(expiry) > time.time() and hmac.compare_digest(sig, _auth_sig(int(expiry)))
    except Exception:
        return False


def _set_auth_cookie(slot) -> None:
    expiry = int(time.time()) + AUTH_DAYS * 86400
    value = f"{expiry}.{_auth_sig(expiry)}"
    with slot:   # hidden (theme.py); the script only needs to run once
        st.html(f"""<script>document.cookie = "{AUTH_COOKIE}={value}; max-age={AUTH_DAYS * 86400}; path=/; "
                + "SameSite=Lax" + (location.protocol === "https:" ? "; Secure" : "");</script>""",
                unsafe_allow_javascript=True)


def require_access() -> None:
    """Sharing has to stay "public" at the Streamlit Cloud level, or the scheduled keep-alive ping
    (a plain HTTP request with no Google login) never gets past Streamlit's own viewer-list gate to
    reach the app at all -- it would keep sleeping regardless of the ping. So the gate lives inside
    the app instead: one shared password, kept in secrets as APP_PASSWORD. Blank means no gate
    (local dev, or before it's set in Streamlit Cloud secrets)."""
    # Both slots are drawn on EVERY run, used or not. Streamlit matches elements between runs by
    # position: when only the login run had them, every element after them moved by one on the next
    # run, so the first filter change after logging in rebuilt the whole page (owner: "choosing the
    # first filter still causes a glitch").
    gate = st.empty()
    cookie_slot = st.container(key="k_authcookie")
    if not config.APP_PASSWORD or st.session_state.get("authed"):
        return
    if _cookie_ok():
        st.session_state["authed"] = True
        return
    # st.rerun() looked like the obvious way to move on after a correct password, but it aborts
    # the CURRENT run before its updates take effect -- Streamlit then shows this whole screen,
    # dimmed, as the "last complete run" until the NEXT run finishes end to end, which for this
    # app means the entire BigQuery load (confirmed live: the form stayed on screen the whole time,
    # under the "Loading sales data" spinner). Clearing the gate and falling through to `return`
    # instead lets the SAME run continue straight into the rest of app.py -- no second run, no
    # stale screen to show while one loads.
    with gate.container():
        T.header()
        _, mid, _ = st.columns([1, 1.1, 1])
        with mid:
            with st.form("login"):
                pw = st.text_input("Password", type="password", label_visibility="collapsed",
                                   placeholder="Password")
                submitted = st.form_submit_button("Enter", use_container_width=True)
            if submitted and hmac.compare_digest(pw.encode(), config.APP_PASSWORD.encode()):
                st.session_state["authed"] = True
            elif submitted:
                st.error("Wrong password.")
    if not st.session_state.get("authed"):
        st.stop()
    gate.empty()
    _set_auth_cookie(cookie_slot)


require_access()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def seg(options: list[str], default: str, key: str) -> str:
    value = st.segmented_control(key, options, default=default, key=key, label_visibility="collapsed")
    return value or default


@st.cache_data(show_spinner=False, max_entries=8)   # each entry is a copy of the sales frame
def cached_category(version: str, channels: tuple, categories: tuple, _df: pd.DataFrame) -> pd.DataFrame:
    return M.prepare_category_frame(M.filter_frame(_df, list(channels), list(categories)))


@st.cache_data(show_spinner=False, max_entries=8)
def cached_product_labels(version: str, _pf: pd.DataFrame) -> dict:
    return PR.product_labels(_pf)


@st.cache_data(show_spinner=False, max_entries=4)
def cached_product_sales(version: str, codes: tuple, _pf: pd.DataFrame) -> pd.DataFrame:
    """The page's data for just the products picked in the top filter (see products.as_sales_frame)."""
    return PR.as_sales_frame(_pf[_pf["code"].isin(codes)])


def filtered_products(channels: list, categories: list, codes: tuple, pf: pd.DataFrame) -> pd.DataFrame:
    """Not cached: the product frame is ~35 MB, and caching a filtered copy per filter combination
    (up to 32) pushed the app past Streamlit Cloud's memory limit -- the app restarted and the open
    page stopped responding until it was refreshed. Filtering takes a few milliseconds."""
    pf = M.filter_frame(pf, channels, categories)
    return pf[pf["code"].isin(codes)] if codes else pf


@st.cache_data(show_spinner=False, max_entries=8)   # each entry is a copy of the sales frame
def cached_channel_daily(version: str, channels: tuple, categories: tuple, _df: pd.DataFrame,
                         _orders_override: pd.DataFrame | None = None) -> pd.DataFrame:
    return M.channel_daily(M.filter_frame(_df, list(channels), list(categories)), list(categories),
                           orders_override=_orders_override)


@st.cache_data(show_spinner=False, max_entries=400)
def _memo(name: str, state: str, _call):
    return _call()


def memo(name: str, state: str, call):
    """A section's result, remembered per page state (data version + filters + period, see STATE).
    Every widget click reruns the whole script; without this each one rebuilt every table and chart
    (~4 s locally, more on Streamlit Cloud) even when only "Full values" or a product search changed.
    Results are small (tables of a few hundred rows), so hundreds of entries cost little memory."""
    return _memo(name, state, call)


def export_button(slot, data: bytes, name: str, key: str) -> None:
    """A small CSV download in a panel header: the whole table, Total row included."""
    slot.download_button("CSV", data=data, file_name=f"kimirica_{name}_{P.cur_start:%Y%m%d}_{P.as_of:%Y%m%d}.csv",
                         mime="text/csv", key=key, icon=":material/download:", help="Download this table as CSV")


def panel_header(title: str, subtitle: str | None = None, ratio=(3, 2)):
    left, right = st.columns(ratio, vertical_alignment="bottom")
    with left:
        T.section(title, subtitle)
    return right


def empty(msg: str) -> None:
    st.markdown(f'<div class="empty">{T.esc(msg)}</div>', unsafe_allow_html=True)


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #
if st.query_params.get("refresh"):
    clear_caches()
    st.cache_data.clear()
    del st.query_params["refresh"]

spin_slot = st.empty()   # drawn every run (see require_access): keeps element positions identical
try:
    # The spinner only on a session's first load (and after Refresh): on a filter change the data is
    # already cached, and a spinner flashing in at the top pushed the whole page down for a moment.
    if st.session_state.get("data_loaded"):
        data = load_dashboard_data()
    else:
        with spin_slot.container(), st.spinner("Loading sales data"):
            data = load_dashboard_data()
        spin_slot.empty()
        st.session_state["data_loaded"] = True
except Exception as exc:  # actionable message instead of a stack trace
    st.error(
        "Sales data could not be loaded from BigQuery.\n\n"
        f"**Reason:** {exc}\n\n"
        "Check the service-account secret, the `GCP_PROJECT` / `BQ_DATASET` / `BQ_TABLE` settings, "
        "and that the account has BigQuery Data Viewer and Job User roles."
    )
    st.stop()

if data.df.empty:
    st.warning("The summary table returned no rows for the loaded window.")
    st.stop()

version = data.version or f"{data.source}|{data.max_date}|{data.fetched_at.isoformat()}"

# --------------------------------------------------------------------------- #
# Header and filters
# --------------------------------------------------------------------------- #
# Drawn directly, not into an st.empty() filled after the filters: on every rerun that placeholder
# was emptied first, so the whole page jumped up by the header's height (81px, measured) until the
# filters had run and it was refilled -- the "page moves when a filter is picked" glitch.
T.header()
if config.SECRETS_ERROR:
    st.error("**`.streamlit/secrets.toml` couldn't be read, so BigQuery isn't connected and these "
             f"numbers are not real.**\n\n{config.SECRETS_ERROR}\n\nEvery line must be "
             '`key = "value"` (TOML), not `key: "value",` (JSON).', icon="🚨")
elif data.source == "demo":
    st.error("**These numbers are not real.** BigQuery isn't connected, so the dashboard is "
             "showing synthetic demo data. Check `.streamlit/secrets.toml`.", icon="🚨")

channel_options = [c for c in config.CHANNELS if c in set(data.df["channel"])]
channel_options += sorted(set(data.df["channel"]) - set(channel_options))
category_options = sorted(data.df["category"].dropna().unique()) if data.has_category else []
first_month = pd.Timestamp(data.min_date).replace(day=1)
last_day = pd.Timestamp(data.max_date)
months = list(pd.date_range(first_month, last_day.replace(day=1), freq="MS"))[::-1]
fys = sorted({pd.Timestamp(config.year_start(m.date())) for m in months}, reverse=True)


def _month_label(m: pd.Timestamp) -> str:
    return m.strftime("%b %Y") + (" (to date)" if m == months[0] and last_day < M._month_end(m) else "")


def _fy_label(f: pd.Timestamp) -> str:
    end = f + pd.DateOffset(years=1) - pd.Timedelta(days=1)
    label = f"FY{f.year % 100:02d}-{(f.year + 1) % 100:02d}" if config.YEAR_START_MONTH != 1 else str(f.year)
    return label + (" (to date)" if last_day < end else "")


with st.container(key="filters"):
    # Row 1 -- the period: Date, the month / FY / date range, Compare with, and the compare dates
    # (only when Compare is Custom; the slot is always there so picking Custom doesn't reflow the bar).
    # Row 2 -- the scope: Channels, Categories, Products, equal widths. On a narrow laptop either row
    # wraps instead of squeezing (theme.py).
    f1, f2, f3, f4 = st.columns([2.2, 1.9, 2.8, 2.1], vertical_alignment="bottom")
    with f1:
        mode = st.segmented_control("Date", list(M.MODES), default="Month", key="view_mode") or "Month"
    with f2:
        if mode == "Month":
            month = st.selectbox("Month", months, format_func=_month_label, key="sel_month")
            start_ts, end_ts = month, min(M._month_end(month), last_day)
        elif mode == "Financial year":
            fy = st.selectbox("Financial year", fys, format_func=_fy_label, key="sel_fy")
            start_ts, end_ts = fy, min(fy + pd.DateOffset(years=1) - pd.Timedelta(days=1), last_day)
        else:
            default = st.session_state.get("custom_valid",
                                           (max(data.min_date, data.max_date - dt.timedelta(days=89)), data.max_date))
            picked = st.date_input("Date range", value=default, min_value=data.min_date, max_value=data.max_date,
                                   format="DD/MM/YYYY", key="custom_dates")
            if isinstance(picked, (tuple, list)) and len(picked) == 2:
                st.session_state["custom_valid"] = (picked[0], picked[1])
            start_ts, end_ts = (pd.Timestamp(d) for d in st.session_state.get("custom_valid", default))
    with f3:
        compare = st.segmented_control("Compare with", list(M.COMPARES), default="Previous period",
                                       key="compare") or "Previous period"
    cmp_start_custom = cmp_end_custom = None
    with f4:
        if compare == "Custom":
            # Pre-fill with whatever "Previous period" compares against (all of August for September,
            # not the 30 days before it), and key the widget and the remembered pick by the selected
            # period: Streamlit keeps a keyed widget's value across reruns, so one fixed key left the
            # last period's comparison dates in place after the month was changed.
            prev = M.build_periods(start_ts, end_ts, data.channel_last_date, mode=mode, compare="Previous period")
            period_key = f"{start_ts.date()}_{end_ts.date()}"
            remembered = f"cmp_custom_valid_{period_key}"
            cmp_default = st.session_state.get(remembered, (
                min(max(prev.cmp_start.date(), data.min_date), data.max_date),
                min(max(prev.cmp_end.date(), data.min_date), data.max_date),
            ))
            cmp_picked = st.date_input("Compare with dates", value=cmp_default, min_value=data.min_date,
                                       max_value=data.max_date, format="DD/MM/YYYY",
                                       key=f"cmp_custom_dates_{period_key}")
            if isinstance(cmp_picked, (tuple, list)) and len(cmp_picked) == 2:
                st.session_state[remembered] = (cmp_picked[0], cmp_picked[1])
            cmp_start_custom, cmp_end_custom = st.session_state.get(remembered, cmp_default)

    has_products = data.products is not None and not data.products.empty
    attrs = data.product_attrs if has_products else None
    scope_cols = st.columns(3 if has_products else 2, vertical_alignment="bottom")
    with scope_cols[0]:
        sel_channels = st.multiselect("Channels", channel_options, placeholder="All channels", key="channels")
    with scope_cols[1]:
        if category_options:
            sel_categories = st.multiselect("Categories", category_options, placeholder="All categories",
                                            key="categories")
        else:
            sel_categories = []
    # Sub category / SKU ID / collection (Product_Master_New) and products: the whole page then
    # runs on just the matching products. Each list only offers what fits the other picks.
    sel_attrs, sel_products, attr_codes = {}, [], None
    if has_products:
        row3 = st.columns(3, vertical_alignment="bottom")
        slots = {"sub_category": scope_cols[2], "collection": row3[0], "sku": row3[1]}
        labels = {"sub_category": ("Sub category", "All sub categories"),
                  "sku": ("SKU ID", "All SKUs"),
                  "collection": ("Collection", "All collections")}
        if attrs is not None:
            pool = attrs[attrs["category"].isin(sel_categories)] if sel_categories else attrs
            picked = {col: st.session_state.get(col, []) for col in PR.ATTRIBUTES}
            for col in PR.ATTRIBUTES:
                others = pool
                for o in PR.ATTRIBUTES:
                    if o != col and picked[o]:
                        others = others[others[o].isin(picked[o])]
                options = sorted(set(others[col].dropna()) | set(picked[col]))
                with slots[col]:
                    sel_attrs[col] = st.multiselect(labels[col][0], options, placeholder=labels[col][1], key=col)
            if any(sel_attrs.values()):
                match = pool
                for col, vals in sel_attrs.items():
                    if vals:
                        match = match[match[col].isin(vals)]
                attr_codes = set(match.index)
        product_names = cached_product_labels(version, data.products)
        offered = product_names
        if attr_codes is not None or (sel_categories and attrs is not None):
            keep = attr_codes if attr_codes is not None else set(pool.index)
            keep = keep | set(st.session_state.get("products", []))
            offered = {k: v for k, v in product_names.items() if k in keep}
        with row3[2]:
            sel_products = st.multiselect("Product name", list(offered), format_func=product_names.get,
                                          placeholder="All products", key="products")

scope = sel_channels or channel_options
# Products (or a sub category / collection) picked at the top: every section below runs on just those
# products' rows. AOP, ad spends and orders aren't split by product, so they drop out meanwhile.
by_product = bool(sel_products) or attr_codes is not None
if sel_products and attr_codes is not None:
    codes = tuple(sorted(set(sel_products) & attr_codes))
else:
    codes = tuple(sorted(sel_products or attr_codes or ()))
if by_product and not codes:
    empty("No products match these filters.")
    st.stop()
vkey = version + (f"|p:{','.join(codes)}" if by_product else "")
base_df = cached_product_sales(version, codes, data.products) if by_product else data.df
P = M.build_periods(start_ts, end_ts, data.channel_last_date, mode=mode, compare=compare,
                    cmp_start=cmp_start_custom, cmp_end=cmp_end_custom)
# Pacing, highlights and needs attention always describe the current month to date, whatever dates are picked
PT = M.build_periods(last_day.replace(day=1), last_day, data.channel_last_date)
# Everything the sections below compute depends only on these; memo() keys on them.
SCOPE = f"{vkey}|{sel_channels}|{sel_categories}"
STATE = f"{SCOPE}|{P!r}"
STATE_TODAY = f"{SCOPE}|{PT!r}"
cd_raw = memo("cd_raw", SCOPE, lambda: M.attach_targets(
    cached_channel_daily(vkey, tuple(sel_channels), tuple(sel_categories), base_df,
                         None if by_product else data.website_ebo_orders),
    None if by_product else data.targets, sel_channels, sel_categories,
))
cd = M.add_lag(cd_raw, P)
cd_today = M.add_lag(cd_raw, PT)
ads, _ = M.prepare_ads(data.ads, sel_channels)
if sel_categories or by_product:
    ads = None  # ad spends aren't split by category or product
scope_channels = sel_channels  # empty = every channel, including any only present in the AOP tables
aop = None if (sel_categories or by_product) else data.aop  # the AOP plan isn't split by category or product
aop_proj = None if aop is None else projected_aop()
snap = memo("snap", STATE, lambda: M.kpi_snapshot(cd, ads, P, aop, scope_channels))
tbl = memo("tbl", STATE, lambda: M.channel_table(cd, P, "channel", aop, scope_channels, ads, aop_proj))
snap_today = memo("snap_today", STATE_TODAY,
                  lambda: M.kpi_snapshot(cd_today, ads, PT, aop, scope_channels, aop_proj))
tbl_today = memo("tbl_today", STATE_TODAY, lambda: M.channel_table(cd_today, PT, "channel", aop, scope_channels))
in_scope = sorted(set(cd["channel"]))

with st.container(key="filters_caption"):
    T.note(f"{P.period_label}, compared with {P.cmp_period_label}.")

for n in data.notes:
    st.warning(n)

# --------------------------------------------------------------------------- #
# 1. Headline KPIs and pacing
# --------------------------------------------------------------------------- #
T.note(kpi_cards.PRE_CANCEL_NOTE)
kpi_cards.render_kpis(snap, P, ads_available=ads is not None,
                      ads_note="Not split by product" if by_product else "Not connected")
notes_line = [kpi_cards.AOV_NOTE]
if by_product:
    notes_line.append("AOP and ad spends aren't split by product, so they're hidden while a product, "
                      "sub category or collection is selected.")
if "Amazon-UAE" in in_scope:
    notes_line.append(kpi_cards.UAE_DISCOUNT_NOTE)
T.note(" ".join(notes_line))
kpi_cards.render_pacing(snap_today, PT)

# --------------------------------------------------------------------------- #
# 2. Channel performance
# --------------------------------------------------------------------------- #
with st.container(key="panel_channels"):
    ctrl = panel_header("Channel performance")
    with ctrl:
        c1, c2, c3 = st.columns([1.6, 1, 0.55], vertical_alignment="center")
        with c1:
            view = seg(["Channels", "Channel groups"], "Channels", "tbl_view")
        with c2:
            raw = st.toggle("Full values", key="raw_values")
        dl_channels = c3  # the column itself, not st.empty(): an empty() slot is cleared at the start of
                          # every rerun, so the header row lost the button and shrank 8px for a moment
    key_col = "channel" if view == "Channels" else "group"
    view_tbl = tbl if key_col == "channel" else memo(
        "tbl_group", STATE, lambda: M.channel_table(cd, P, "group", aop, scope_channels, ads, aop_proj))
    if view_tbl.empty:
        empty("No sales for this selection.")
    else:
        tables.channel_table(view_tbl, key_col, raw, P.cmp_short)  # AOP ach. is vs AOP to date: 100% = on pace
        export_button(dl_channels, memo("csv_ch", f"{STATE}|{key_col}", lambda: tables.channel_csv(view_tbl, key_col, P.cmp_short)),
                      "channels" if key_col == "channel" else "channel_groups", "dl_channels")

# --------------------------------------------------------------------------- #
# 3. Category performance
# --------------------------------------------------------------------------- #
if data.has_category:
    ct = memo("ct", STATE, lambda: M.category_table(
        M.add_lag(cached_category(vkey, tuple(sel_channels), tuple(sel_categories), base_df), P), P))
    with st.container(key="panel_category"):
        ctrl = panel_header("Category performance")
        with ctrl:
            c_raw, c_dl = st.columns([1, 0.55], vertical_alignment="center")
            with c_raw:
                raw_cat = st.toggle("Full values", key="raw_cat")
        if ct.empty:
            empty("No category sales for this selection.")
        else:
            tables.category_table(ct, raw_cat, P.cmp_short)
            export_button(c_dl, memo("csv_cat", STATE, lambda: tables.category_csv(ct, P.cmp_short)), "categories", "dl_categories")
            charts.category_chart(ct, P)

# --------------------------------------------------------------------------- #
# 3b. Product performance
# --------------------------------------------------------------------------- #
if data.products is not None and not data.products.empty:
    def _product_frame(cats: list) -> pd.DataFrame:
        # Only the dates the table looks at (the period and its comparison), before anything else:
        # the product frame holds every day since history start (~380k rows).
        pf = filtered_products(sel_channels, sel_categories, codes, data.products)
        pf = M.between(pf, min(P.cur_start, P.cmp_start), max(P.as_of, P.cmp_end))
        if cats:
            pf = M.filter_frame(pf, [], cats)
        return M.add_lag(pf, P)

    # Sub category performance (Product_Master_New's Sub Group): the product table's columns, one row
    # per sub category within each category; same top filters, scrolls in a shorter box.
    if attrs is not None:
        with st.container(key="panel_subcategory"):
            ctrl = panel_header("Sub category performance")
            with ctrl:
                s_raw, s_dl = st.columns([1, 0.55], vertical_alignment="center")
                with s_raw:
                    raw_sub = st.toggle("Full values", key="raw_sub")
            sct = memo("sct", f"{STATE}|{codes}", lambda: M.subcategory_table(
                _product_frame([]), attrs["sub_category"], P))
            if sct.empty:
                empty("No sub category sales for this selection.")
            else:
                tables.subcategory_table(sct, raw_sub, P.cmp_short)
                export_button(s_dl, memo("csv_sub", f"{STATE}|{codes}", lambda: tables.subcategory_csv(sct, P.cmp_short)),
                              "sub_categories", "dl_subcategories")

    with st.container(key="panel_product"):
        # Search and the table's own category filter sit in the header row with the other controls,
        # so the table keeps the same gap under its title as the channel and category tables.
        ctrl = panel_header("Product performance", ratio=(1, 3))
        with ctrl:
            c_cat, c_search, c_raw, c_dl = st.columns([1.5, 1.5, 0.9, 0.7], vertical_alignment="center")
            with c_cat:
                # Only this table: everything else on the page keeps the top filters. Picks that no
                # longer fit the top filters stay offered so the widget doesn't error.
                in_scope_cats = memo("prod_cat_opts", f"{SCOPE}|{codes}", lambda: sorted(set(
                    filtered_products(sel_channels, sel_categories, codes, data.products)["category"].dropna())))
                cat_opts = sorted(set(in_scope_cats) | set(st.session_state.get("prod_cats", [])))
                prod_cats = st.multiselect("Product categories", cat_opts, key="prod_cats",
                                           placeholder="All categories", label_visibility="collapsed")
            with c_search:
                term = st.text_input("Search products", key="prod_search", placeholder="Search products",
                                     label_visibility="collapsed", icon=":material/search:").strip()
            with c_raw:
                raw_prod = st.toggle("Full values", key="raw_prod")
        pt = memo("pt", f"{STATE}|{codes}|{prod_cats}", lambda: M.product_table(_product_frame(prod_cats), P))
        if pt.empty:
            empty("No product sales for this selection.")
        else:
            # Name or Kimirica code, any case; the Total row and CSV then cover the matches only.
            shown = pt[pt["Product"].str.contains(term, case=False, regex=False)
                       | pt["code"].astype(str).str.contains(term, case=False, regex=False)] if term else pt
            if shown.empty:
                empty(f"No products match “{term}”.")
            else:
                tables.product_table(shown, raw_prod, P.cmp_short)
                export_button(c_dl, memo("csv_prod", f"{STATE}|{codes}|{prod_cats}|{term}", lambda: tables.product_csv(shown, P.cmp_short)),
                              "products", "dl_products")

# --------------------------------------------------------------------------- #
# 4. Growth drivers and target vs actual
# --------------------------------------------------------------------------- #
has_targets = cd["target_sales"].notna().any() or (aop is not None and not aop.empty)
target_mode = st.session_state.get("target_mode") or "Period"
tf = memo("tf", f"{STATE}|{target_mode}", lambda: M.target_frame(cd, P, target_mode, aop, scope_channels)) \
    if has_targets else None
n_rows = max(int(view_tbl["Δ vs LMTD"].notna().sum()), 0 if tf is None else len(tf))
pair_height = max(300, 32 * n_rows + 70)

d_col, t_col = st.columns([1, 1], gap="medium") if has_targets else (st.container(), None)
with d_col, st.container(key="panel_drivers"):
    T.section(f"What moved {M.metric_lc(config.GROWTH_METRIC)} {P.cmp_label}")
    charts.growth_drivers_chart(view_tbl, key_col, height=pair_height if has_targets else None)
if t_col is not None:
    with t_col, st.container(key="panel_target"):
        ctrl = panel_header("AOP vs actual", ratio=(2, 1))
        with ctrl:
            seg(["Period", "Day"], "Period", "target_mode")
        if tf.empty or tf["target"].sum() == 0:
            empty(f"No AOP loaded for {'this day' if target_mode == 'Day' else 'this period'}.")
        else:
            charts.target_chart(tf, height=pair_height, to_date=target_mode == "Period")

# --------------------------------------------------------------------------- #
# 5. Monthly trend
# --------------------------------------------------------------------------- #
with st.container(key="panel_monthly"):
    ctrl = panel_header("Monthly trend")
    with ctrl:
        trend_labels = [M.METRIC_LABELS[k] for k in ("mrp_sales", "gross_sales", "net_sales")]
        m_label = seg(trend_labels, M.METRIC_LABELS[config.GROWTH_METRIC], "monthly_metric")
    m_metric = {v: k for k, v in M.METRIC_LABELS.items()}[m_label]
    mt = memo("mt", STATE, lambda: M.monthly_trend(cd, ads, P))
    if mt["mrp"].notna().any():
        charts.monthly_trend_chart(mt, m_metric)
    else:
        empty("No monthly sales for this selection.")

# --------------------------------------------------------------------------- #
# 5b. Daily trend (the selected period, day by day, against the comparison period)
# --------------------------------------------------------------------------- #
with st.container(key="panel_daily"):
    ctrl = panel_header("Daily trend")
    with ctrl:
        d_label = seg(trend_labels, M.METRIC_LABELS[config.GROWTH_METRIC], "daily_metric")
    d_metric = {v: k for k, v in M.METRIC_LABELS.items()}[d_label]
    dtr = memo("dtr", STATE, lambda: M.daily_trend(cd, P))
    if not dtr.empty and dtr["mrp"].notna().any():
        charts.daily_trend_chart(dtr, d_metric, P.cmp_short)
    else:
        empty("No daily sales for this selection.")

# --------------------------------------------------------------------------- #
# 6. Highlights
# --------------------------------------------------------------------------- #
with st.container(key="panel_highlights"):
    T.section("Highlights")
    insights.highlights(memo("insights", STATE_TODAY, lambda: M.insights(cd_today, PT, snap_today, tbl_today)))

# Earliest day with sales data per channel (the channels in the filter, oldest first).
firsts = sorted(((d, ch) for ch, d in data.channel_first_date.items() if ch in scope and d is not None))
if firsts:
    with st.container(key="data_from"):
        # non-breaking space / hyphen so a channel and its date never split across lines
        T.note("Data available from: " + " · ".join(
            f"{ch} {M.fmt_date(d, True)}".replace(" ", " ").replace("-", "‑") for d, ch in firsts))

# --------------------------------------------------------------------------- #
# Refresh
# --------------------------------------------------------------------------- #
def _refresh_data() -> None:
    # on_click runs before the rerun the click triggers, so that one rerun already loads fresh data.
    # Clearing inline and then calling st.rerun() meant two reruns, the second aborting the first.
    clear_caches()
    st.cache_data.clear()
    st.toast("Refreshing data…")


with st.container(key="refresh_fab"):
    _, rcol = st.columns([5, 1])
    with rcol:
        st.button("Refresh", key="refresh_btn", use_container_width=True, on_click=_refresh_data)

# --------------------------------------------------------------------------- #
# Sidebar: definitions only
# --------------------------------------------------------------------------- #
with st.sidebar:
    st.markdown("#### Definitions")
    st.markdown(
        f"""
- **MRP sales** includes freebies. Growth is measured on MRP sales.
- **Gross sales** excludes freebies. **Net sales** = gross ÷ {1 + config.GST_RATE:.2f}.
- **MTD** is the 1st to the selected date; **LMTD** the same days of last month.
- **AOP** targets are on MRP sales.
- **AOV** uses orders where the sales table has them; elsewhere units count as orders, so AOV equals ASP.
- **Gross sales** come from the sales table, then the weekly gross table, then daily MRP less the channel's last {config.EST_LOOKBACK_DAYS} days' discount, then {config.DEFAULT_DISCOUNT:.0%} if a channel has no history.
- **Amazon-VC** uses its latest loaded date for MTD and every comparison.
- A dash (—) means the metric isn't tracked.
        """
    )
    src = config.table_fqn() if data.source == "bigquery" else "Synthetic demo data"
    st.caption(f"Source: {src}")
    st.caption(f"Loaded: {M.fmt_date(data.min_date, True)} to {M.fmt_date(data.max_date, True)}")
