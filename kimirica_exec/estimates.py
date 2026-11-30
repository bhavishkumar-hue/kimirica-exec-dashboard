"""
Filling in gross sales.

MRP sales are daily and authoritative for every channel. Gross sales are taken in this order:

  1. Sales master, wherever it has a value.
  2. Weekly gross table (day grain, refreshed weekly), for rows the sales master leaves empty.
     For WEEKLY_DISCOUNT_CHANNELS (Swiggy) only the table's daily discount % is used, applied to
     the master's MRP; for the rest its gross is used directly:
     Matched by category where the weekly table has a real one; a channel-level (or "Unmapped")
     weekly figure is spread across that day's category rows by MRP share instead.
  3. This channel's OWN current-month discount (from whichever days this month already have real
     gross from #1/#2), applied to the rest of that same month -- a fresher number than reaching
     back through #4's rolling window, and what a month with only a few days' lag should use.
  4. Estimated: daily MRP x (1 - discount), where the discount is gross / MRP over the
     EST_LOOKBACK_DAYS of actuals before the channel's last actual day, per category when possible.
  5. Estimated with DEFAULT_DISCOUNT (11%, or CHANNEL_DEFAULT_DISCOUNT) when a channel has no
     actuals to learn from at all.

Filled rows carry est = 1. Net sales are derived from gross afterwards.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

import config

EstimateMeta = dict  # channel -> {"last_actual": Timestamp | None, "discount": float, "estimated_days": int}


def _ratio(num: pd.Series, den: pd.Series) -> float:
    d = den.sum()
    return float(num.sum() / d) if d and d > 0 else np.nan


def _default_discount(channel) -> float:
    """A channel's no-history fallback discount: CHANNEL_DEFAULT_DISCOUNT override, else DEFAULT_DISCOUNT."""
    return config.CHANNEL_DEFAULT_DISCOUNT.get(channel, config.DEFAULT_DISCOUNT)


def _clamp_gross(filled: np.ndarray, mrp: np.ndarray) -> np.ndarray:
    """A negative weekly-table figure is bad data -- treat it as not-loaded so the estimate fills it.
    A day whose weekly gross exceeds that day's master MRP is kept: the two tables book some orders
    on different days (Swiggy's 3 Sep 2026 is 1.97 L gross vs 1.50 L MRP), the month still
    reconciles, and dropping the day replaced real gross with an estimate."""
    valid = np.isfinite(filled) & (filled >= 0)
    return np.where(valid, filled, np.nan)


def _fill_zepto_override(df: pd.DataFrame) -> pd.DataFrame:
    """
    TEMPORARY (see config.ZEPTO_DISCOUNT_ABS): Zepto's gross for these months comes from the
    owner's own rupee discount figures, not the weekly table -- discount% = that month's rupee
    discount ÷ Zepto's own MRP for the month, applied to every day's MRP that month. Runs before
    _from_weekly so it wins for Zepto in these months regardless of what the weekly table says.
    """
    if not config.ZEPTO_DISCOUNT_ABS and not config.ZEPTO_DISCOUNT_PCT:
        return df
    rows = df["channel"] == "Zepto"
    if not rows.any():
        return df
    df = df.copy()
    month = df["date"].dt.strftime("%Y-%m")
    mrp_by_month = df.loc[rows].groupby(month[rows])["mrp_sales"].sum(min_count=1)
    rates = {}
    for m, disc_abs in config.ZEPTO_DISCOUNT_ABS.items():
        mrp_total = mrp_by_month.get(m)
        if mrp_total and pd.notna(mrp_total) and mrp_total > 0:
            rates[m] = disc_abs / mrp_total
    rates.update(config.ZEPTO_DISCOUNT_PCT)      # flat % months (October 2026: 8%)
    for m, rate in rates.items():
        target = rows & (month == m)
        df.loc[target, "gross_sales"] = df.loc[target, "mrp_sales"] * (1 - rate)
        df.loc[target, "est"] = 1.0
    return df


def _from_weekly(df: pd.DataFrame, weekly: pd.DataFrame) -> pd.DataFrame:
    """
    Fill empty gross from the weekly table, in two passes:
      1. Match date x channel x category directly, wherever the weekly table actually has that
         category (channels like Blinkit are split by real category throughout).
      2. Whatever's left is a channel-level (or partly-unmapped) weekly figure -- spread it by MRP
         share across that date x channel's still-empty category rows.
    Some channels' weekly rows are only ever tagged "Unmapped" (normalized to NULL category at
    load) even though the sales master itself has real categories for them -- a single all-or-
    nothing category match would then never fire for those rows, silently losing the whole
    channel's weekly gross (this is what was happening to Myntra, and partly to Nykaa/Tira).
    Running both passes handles a channel that's 100% real category, 100% unmapped, or a mix.

    A weekly category that never appears for that channel in the sales master is a different
    naming scheme, not a real category match, so it goes to pass 2 too. Swiggy reports its own
    platform categories ("Bath Body And Hair", "Beauty And Grooming"), so none of its rows
    matched and all its weekly gross was dropped -- the channel ran on the 11% default instead.
    A Kimirica category that just doesn't line up on a given day is left to pass 1 as before.
    """
    channels = set(weekly["channel"].dropna())
    part_mask = df["channel"].isin(channels) & df["gross_sales"].isna()
    if not part_mask.any():
        return df
    df = df.copy()

    known = set(df.loc[df["category"].notna(), ["channel", "category"]].itertuples(index=False, name=None))
    foreign = weekly["category"].notna() & ~pd.Series(
        [(c, k) in known for c, k in zip(weekly["channel"], weekly["category"])], index=weekly.index)

    # Pass 1: real-category weekly rows match a category row directly.
    real_w = weekly[weekly["category"].notna() & ~foreign]
    part = df[part_mask]
    if not real_w.empty and part["category"].notna().any():
        w_cat = real_w.groupby(["date", "channel", "category"])["gross_sales"].sum(min_count=1)
        matched = part.join(w_cat.rename("gross_w"), on=["date", "channel", "category"])["gross_w"].to_numpy()
        df.loc[part_mask, "gross_sales"] = _clamp_gross(matched, part["mrp_sales"].to_numpy())

    # Pass 2: whatever the weekly table couldn't attribute to a category is a channel-day total;
    # spread it across that date x channel's rows that are STILL empty after pass 1.
    still_gap = df["channel"].isin(channels) & df["gross_sales"].isna()
    w_chan = weekly[weekly["category"].isna() | foreign].groupby(["date", "channel"])["gross_sales"].sum(min_count=1)
    if still_gap.any() and w_chan.notna().any():
        rem = df[still_gap]
        joined = rem.join(w_chan.rename("gross_w"), on=["date", "channel"])
        grp = rem.groupby(["date", "channel"])["mrp_sales"]
        total = grp.transform("sum")
        share = (rem["mrp_sales"] / total.where(total > 0)).where(grp.transform("size") > 1, 1.0)
        filled = (joined["gross_w"] * share).to_numpy()
        df.loc[still_gap, "gross_sales"] = _clamp_gross(filled, rem["mrp_sales"].to_numpy())
    return df


def _from_weekly_discount(df: pd.DataFrame, weekly: pd.DataFrame) -> pd.DataFrame:
    """
    For config.WEEKLY_DISCOUNT_CHANNELS (Swiggy), gross = the sales master's MRP x (1 - that day's
    discount % from the weekly table), where the weekly table's discount % is its own gross / its
    own MRP for the whole channel-day. The weekly table's gross figure is never used directly: its
    MRP doesn't always match the master's (1 Oct 2026: 1.07 L weekly vs 2.51 L master), so its
    gross alone understated the day. Days the weekly table doesn't cover fall through to the
    normal estimate chain.
    """
    chans = [c for c in config.WEEKLY_DISCOUNT_CHANNELS if c in set(weekly["channel"].dropna())]
    if not chans or "mrp_sales" not in weekly:
        return df
    w = weekly[weekly["channel"].isin(chans)].groupby(["date", "channel"])[["gross_sales", "mrp_sales"]].sum(min_count=1)
    rate = (w["gross_sales"] / w["mrp_sales"].where(w["mrp_sales"] > 0)).rename("rate")
    rate = rate[(rate >= 0) & np.isfinite(rate)]
    gap = df["channel"].isin(chans) & df["gross_sales"].isna() & df["mrp_sales"].notna()
    if not gap.any() or rate.empty:
        return df
    df = df.copy()
    r = df.loc[gap].join(rate, on=["date", "channel"])["rate"]
    df.loc[gap, "gross_sales"] = df.loc[gap, "mrp_sales"] * r
    return df


def _fill_prior_fy_gross(df: pd.DataFrame, max_date) -> pd.DataFrame:
    """
    Derive gross for last financial year's gaps, channel-wise, so YoY / last-year comparisons have
    full coverage even where the sales master and weekly table don't go back that far or never had
    gross for that channel:

      1. Real gross (sales master or weekly table, already filled in by this point) always wins.
      2. Else, if this FY's matching month (the same calendar month, one year later) has real gross
         for that channel, apply that month's discount (1 - gross/MRP) to last year's MRP.
      3. Else -- this FY's matching month hasn't happened yet, or never had real gross either --
         apply that channel's average discount across whichever months of this FY DO have real
         gross. A channel with no real discount anywhere this FY falls back to DEFAULT_DISCOUNT.

    Runs after the weekly-table fill and before the general rolling-lookback estimate, so it wins
    for last-FY dates while every other period is untouched and still uses the general estimate.
    """
    fy_start_this = pd.Timestamp(config.year_start(max_date))
    fy_start_last = fy_start_this - pd.DateOffset(years=1)
    fy_end_last = fy_start_this - pd.Timedelta(days=1)

    gap = ((df["date"] >= fy_start_last) & (df["date"] <= fy_end_last)
           & df["gross_sales"].isna() & df["mrp_sales"].notna())
    if not gap.any():
        return df

    df = df.copy()
    df["_month"] = df["date"].dt.to_period("M")
    df["_ty_month"] = (df["date"] + pd.DateOffset(years=1)).dt.to_period("M")

    this_fy_actual = (df["date"] >= fy_start_this) & df["gross_sales"].notna() & df["mrp_sales"].notna()
    monthly = df.loc[this_fy_actual].groupby(["channel", "_month"]).agg(
        g=("gross_sales", "sum"), m=("mrp_sales", "sum"))
    monthly["discount"] = 1 - monthly["g"] / monthly["m"].where(monthly["m"] > 0)
    disc_by_month = monthly["discount"].dropna().to_dict()                       # (channel, Period) -> discount
    avg_discount = monthly["discount"].dropna().groupby(level=0).mean().to_dict()  # channel -> avg discount

    for ch in df.loc[gap, "channel"].dropna().unique():
        rows = gap & (df["channel"] == ch)
        rate = df.loc[rows, "_ty_month"].map(lambda p: disc_by_month.get((ch, p))).astype(float)
        rate = rate.fillna(avg_discount.get(ch, _default_discount(ch)))
        df.loc[rows, "gross_sales"] = df.loc[rows, "mrp_sales"] * (1 - rate.to_numpy())
        df.loc[rows, "est"] = 1.0
    return df.drop(columns=["_month", "_ty_month"])


def _fill_nearest_past(df: pd.DataFrame) -> pd.DataFrame:
    """
    For config.NEAREST_PAST_DISCOUNT_CHANNELS (Zepto): a day with MRP but no real gross takes the
    discount % of the nearest earlier day that has real gross (whole channel-day), applied to its
    own MRP. Days before the channel's first real day are left for the later steps.
    """
    for ch in config.NEAREST_PAST_DISCOUNT_CHANNELS:
        rows = df["channel"] == ch
        gap = rows & df["gross_sales"].isna() & df["mrp_sales"].notna()
        if not gap.any():
            continue
        real = rows & df["gross_sales"].notna() & df["mrp_sales"].notna()
        day = df.loc[real].groupby("date")[["gross_sales", "mrp_sales"]].sum()
        rate = (day["gross_sales"] / day["mrp_sales"].where(day["mrp_sales"] > 0)).dropna().sort_index()
        if rate.empty:
            continue
        pos = rate.index.searchsorted(df.loc[gap, "date"].to_numpy(), side="right") - 1
        r = np.where(pos >= 0, rate.to_numpy()[np.clip(pos, 0, None)], np.nan)
        if np.isnan(r).all():
            continue
        df = df.copy()
        fill = gap.copy()
        fill.loc[gap] = ~np.isnan(r)
        df.loc[fill, "gross_sales"] = df.loc[fill, "mrp_sales"] * r[~np.isnan(r)]
        df.loc[fill, "est"] = 1.0
    return df


def _fill_same_month_gross(df: pd.DataFrame) -> pd.DataFrame:
    """
    Within a channel's own calendar month, use whichever days already have real gross (sales
    master or a weekly-table match) to compute that month's own discount, and fill the rest of the
    month with it -- fresher than reaching back through the rolling-lookback estimate below, and
    exactly what a channel that's a few days behind on gross (but not missing MRP) should use. A
    channel-month with zero real gross anywhere falls through to that fallback untouched.
    """
    gap = df["gross_sales"].isna() & df["mrp_sales"].notna()
    if not gap.any():
        return df
    df = df.copy()
    df["_month"] = df["date"].dt.to_period("M")
    actual = df["gross_sales"].notna() & df["mrp_sales"].notna()
    monthly = df.loc[actual].groupby(["channel", "_month"]).agg(
        g=("gross_sales", "sum"), m=("mrp_sales", "sum"))
    monthly["discount"] = 1 - monthly["g"] / monthly["m"].where(monthly["m"] > 0)
    disc = monthly["discount"].dropna()
    for (ch, m), rate in disc.items():
        rows = gap & (df["channel"] == ch) & (df["_month"] == m)
        if rows.any():
            df.loc[rows, "gross_sales"] = df.loc[rows, "mrp_sales"] * (1 - rate)
            df.loc[rows, "est"] = 1.0
    return df.drop(columns=["_month"])


def fill_gross(sales: pd.DataFrame, weekly: pd.DataFrame | None,
               lookback_days: int | None = None, max_date=None) -> tuple[pd.DataFrame, EstimateMeta]:
    lookback = pd.Timedelta(days=lookback_days or config.EST_LOOKBACK_DAYS)
    df = sales.copy()
    df["est"] = 0.0
    df = _fill_zepto_override(df)
    if weekly is not None and not weekly.empty:
        df = _from_weekly_discount(df, weekly)
        df = _from_weekly(df, weekly[~weekly["channel"].isin(config.WEEKLY_DISCOUNT_CHANNELS)])
    df = _fill_nearest_past(df)
    if max_date is not None:
        df = _fill_prior_fy_gross(df, max_date)
    df = _fill_same_month_gross(df)

    meta: EstimateMeta = {}
    gap = df["gross_sales"].isna() & df["mrp_sales"].notna()
    for ch in df.loc[gap, "channel"].dropna().unique():
        rows = df["channel"] == ch
        actual = rows & df["gross_sales"].notna() & df["mrp_sales"].notna()
        last = df.loc[actual, "date"].max() if actual.any() else None

        if last is not None:
            hist = df[actual & (df["date"] > last - lookback) & (df["date"] <= last)]
            ch_rate = _ratio(hist["gross_sales"], hist["mrp_sales"])
            cat_rate = {}
            if hist["category"].notna().any():
                for cat, g in hist.groupby("category"):
                    r = _ratio(g["gross_sales"], g["mrp_sales"])
                    if not np.isnan(r):
                        cat_rate[cat] = r
        else:
            ch_rate, cat_rate = np.nan, {}
        default_rate = 1 - _default_discount(ch)
        if np.isnan(ch_rate):
            ch_rate = default_rate

        fill = rows & gap
        rate = df.loc[fill, "category"].map(cat_rate).astype(float).fillna(ch_rate)
        df.loc[fill, "gross_sales"] = df.loc[fill, "mrp_sales"] * rate
        df.loc[fill, "est"] = 1.0
        meta[ch] = {"last_actual": last, "discount": 1 - ch_rate,
                    "default_used": last is None,
                    "estimated_days": int(df.loc[fill, "date"].nunique())}
    return df, meta
