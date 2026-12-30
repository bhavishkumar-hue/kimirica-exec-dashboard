# Kimirica Executive Sales Dashboard

Streamlit dashboard for Kimirica Lifestyle's leadership (CEO, co-founders, CGO). A manager should
understand the business in 30 seconds. Power BI handles drilldowns; this stays lean and fast.

Owner runs it on **Windows (PowerShell)**, Python 3.14. Use `python -m streamlit run app.py`
(the `streamlit` command isn't on PATH). Never use `%-d` in Python `strftime`; use `metrics.strf()`.

## Commands

```powershell
python -m streamlit run app.py          # run the dashboard
python check_numbers.py                 # reconcile against raw BigQuery (MTD)
python check_numbers.py 2026-09-01 2026-09-17
python make_secrets.py path\to\key.json # write .streamlit/secrets.toml from a service-account key
$env:DEMO_MODE="true"; python -m streamlit run app.py   # synthetic data
```

Add `?refresh=1` to the URL to clear all caches. `.streamlit/secrets.toml` must never be committed.

## Hosting (Cloud Run, Dec 2026)

```powershell
.\deploy_cloudrun.ps1                         # build in Cloud Build + deploy (deploys the folder as on disk)
.\viewers.ps1 -Add someone@kimirica.shop      # who can open it (-Remove, or no args to list)
```

Service `exec-dashboard`, asia-south1, behind IAP (Kimirica Google sign-in, like `po-tool`), so APP_PASSWORD is
unset there. Runs as `exec-dashboard@` (no key file; `.gcloudignore` keeps secrets.toml out of the upload);
GCP_PROJECT / BQ_DATASET come from env vars. min = max = 1 instance with session affinity: Streamlit sessions and
caches live in memory, so Refresh must clear the one copy everyone sees. Streamlit Cloud + the keep-alive
workflow are the old host until retired. Tables are rebuilt by BigQuery Studio notebook schedules, not by the app.
The deployer's account is project Editor: it can deploy, but granting the IAP service agent `run.invoker` and
adding viewers needs `run.services.setIamPolicy` / IAP Policy Admin, which only the project Owner can give.

## Layout of the code

- `app.py` page layout and filters. `config.py` every setting (overridable via secrets/env).
- `bigquery.py` loading, caching, schema detection (`INFORMATION_SCHEMA`), demo fallback.
- `queries.py` SQL. `estimates.py` gross fallback chain. `metrics.py` all business logic.
- `components/` theme (CSS, logo header), kpi_cards (cards + pacing), charts (Plotly), tables, insights.
- `demo_data.py` synthetic data shaped like the real tables. `assets/kimirica_logo.svg` traced logo.

## Data (BigQuery `aerobic-copilot-494105-b6.Datachannel`, all day grain)

| Table | Used for |
| --- | --- |
| `Executive_Sales_Master` (sales_date, channel, category, mrp_sales, gross_sales, quantity_sold, orders) | MRP (authoritative), gross, quantity, orders |
| `Executive_Weekly_Gross_Sales` (sales_date, channel, category, gross_sales; updated weekly by hand) | gross where the master's gross is NULL |
| `Executive_Spends_Master` (spend_date, channel, spend) | ad spends; ignore `source` |
| `Channel_Wise_Spends` (same columns; loaded once by hand, Dec 2026) | ad spends before the master starts (Apr-Aug 2026), only for channel-months the master has no spend for |
| `AOP_Daily_Target_vs_Achievement` (sales_date DATETIME, Channel, Target_Revenue, Achieved_Revenue) | daily target (Day view) and **achieved** |
| `AOP_targets` (Financial_Year e.g. '2026-27', Month, Channel, Revenue, product columns) | month AOP and year AOP |

## Business rules (agreed with the owner)

- Unloaded days are NULL, never zero. NULL stays NULL end to end (sums use `min_count=1`).
- **Real values in the tables are never discarded or replaced by an estimate.** Estimates only fill
  days that have no value. The one exception is negative gross. A weekly gross above that day's MRP is
  kept, because the tables book some orders on different days. Any new rule that drops or overrides
  real data needs the owner's approval first, and must be listed here.
- **Freebie categories** (Consumables, Freebie, Primary, Secondary, Uncategorised, any spelling) are dropped at load
  from everything, including MRP. Owner hasn't confirmed whether MRP should keep them.
- **Gross in the product build (v3, 19 Oct 2026):** Nykaa and Myntra take their files' own
  `gross_sales` (Myntra has it from Jul 2026). **Swiggy: the discount is on Swiggy's whole MRP**
  (owner's rule) -- `Swiggy_sales_discount` only lists discounted products, so a product with no row
  that day sold at zero discount: gross = MRP - discount_spend, or MRP if no row; days the discount
  feed hasn't loaded stay NULL (from 8 Oct 2026). Where the master has this gross the dashboard uses
  it; NULL days still fall back to the weekly-table rule below.
- **Weekly-table gross (owner's rule; Swiggy from 6 Oct 2026, all weekly channels from 14 Oct):**
  never taken straight from the weekly table. Each day's discount % = weekly table's gross / weekly
  table's own `mrp_sales` (whole channel-day), applied to that day's sales-master MRP. Days missing
  from the weekly table go through the fallback below. (`config.WEEKLY_DISCOUNT_CHANNELS`)
- **Sales master is a rollup of `Executive_Sales_Product`** (product build notebook, then rollup
  notebook, daily). `check_numbers.py` section "PRODUCT TABLE vs SALES MASTER" must show 0 diff.
  The product build must run after every raw loader (14 Oct: it ran mid-way through the Myntra
  reload and quadrupled 7-12 Oct).
- **Gross fallback:** sales master -> weekly table (real category match, else spread by MRP share --
  "Unmapped" is normalized to no-category at load, so it can't falsely fail to match a real category
  elsewhere; a weekly category that never appears for that channel in the sales master, like
  Swiggy's own "Bath Body And Hair" / "Beauty And Grooming", is spread the same way -- before, all of
  Swiggy's weekly gross was dropped and it ran on the 11% default) -> this channel's own current-month discount (from whichever days that month already
  have real gross) -> MRP x (1 - channel's discount over its last 28 days of actuals, per category)
  -> MRP x (1 - 11%, or CHANNEL_DEFAULT_DISCOUNT) if the channel has no gross history at all.
  **Zepto is temporarily overridden** ahead of all of this: `config.ZEPTO_DISCOUNT_ABS` holds the
  owner's own monthly rupee discount for Apr-Sep 2026; discount% = that ÷ Zepto's own MRP that
  month. Remove once Zepto's weekly/sales-master gross is trustworthy again. October 2026 has no
  claim file and is a flat 8% (`config.ZEPTO_DISCOUNT_PCT`, owner, Nov 2026).
  **Zepto from Oct 2026 (owner, Nov 2026):** the BDPO claim file (one `GeneratedFrom`-`GeneratedTill`
  period per ~10 days) is loaded into `Executive_Weekly_Gross_Product` by the owner's
  `Zepto_Claim_Discount_Weekly_Gross` notebook, then `Executive_Weekly_Gross_Sales_rollup` is run, like
  every other channel. Per product: discount = SUM(`promo_claim_amt`) per period, MRP = Zepto's in
  `Executive_Sales_Product` (the file leaves out zero-discount sales; those products get discount 0),
  spread over the period's days by the product's own MRP.
  The `ZEPTO_DISCOUNT_ABS` figures are the same Σ `promo_claim_amt` per month. Days after the last
  loaded period take the **nearest earlier real day's discount** (`config.NEAREST_PAST_DISCOUNT_CHANNELS`,
  `estimates._fill_nearest_past`), ahead of the same-month and 28-day rules.
- **Gross is only ever estimated on days with real MRP.** Every estimate step is MRP x (1 - discount),
  so a day with no MRP loaded gets no gross either. A channel whose feed stops (e.g. Tira after Sept
  22) simply ends there; nothing is carried forward. Owner's call, Oct 2026 -- an earlier version
  synthesised gross for those days from the last real discount and was removed.
- **Amazon-UAE has no Discount** (`config.NO_DISCOUNT_CHANNELS`, channel table only): its MRP feed
  is still in testing, so MRP isn't trustworthy and its figures are effectively gross only. Shows
  "--"; a note explains why whenever Amazon-UAE is in scope. Same for a channel group made up only
  of such channels ("International"). Remove once its real MRP is live.
- **Ratios pair numerator and denominator.** Discount and ASP (tables via `_grouped`, KPI cards via
  `block`) only count gross from rows that also have MRP / quantity. ROAS and ad share only count
  gross over the dates ad spend covers (spend data starts partway through the FY; a full-year view
  was dividing six months of gross by one month of spend: 29x ROAS).
- **Net sales** = gross / 1.18.
- **Tira** gross in the source tables is really net from 1 May 2026, so it is x1.18 at load (all tables) before
  discount is worked out (`config.GROSS_IS_NET_FROM`). Mar-Apr 2026 weekly figures are already gross.
- **AOV:** orders where the sales master has them; elsewhere quantity counts as orders, so AOV = ASP.
  Orders data is unreliable; no orders column is shown. **Website and EBO(Stores) never use
  Executive_Sales_Master's own `orders`** -- it's per category row, so summing it across a channel
  double-counts any order whose lines span more than one category. Their orders come straight from
  `shopify_kimirica.master_orders_flat` (`BQ_ORDERS_TABLE`), one row per real order (`metrics.
  channel_daily`'s `orders_override`, wired from `bigquery.fetch_website_ebo_orders`). Only applies
  to the unfiltered, whole-channel view; a single-category slice keeps its own category-allocated
  orders, which are already correct for that narrower case.
- **Growth** is measured on MRP sales everywhere.
- **AOP is on MRP.** Year AOP = `SUM(Revenue) WHERE Financial_Year = '2026-27'` across all channels
  (unless filtered). Month AOP = that month's Revenue. **Achieved = MRP sales, channel-wise, from
  Executive_Sales_Master up to the selected date** (`metrics.achieved_series`) -- NOT
  `AOP_Daily_Target_vs_Achievement`'s `Achieved_Revenue`. That daily table only carries a combined
  "Amazon" row (no Amazon-SC / Amazon-VC split) and is missing several plan-only channels entirely,
  so it can't represent the FY26-27 plan's per-channel breakdown; MRP sales can, and it's what the
  plan is measured against anyway. The Day view of the AOP-vs-actual chart still takes its *target*
  from the daily table's `Target_Revenue` (no daily figure exists in the monthly AOP plan), but its
  achieved figure is MRP sales too, same as everywhere else. Projected = achieved extended at the
  current daily pace. **AOP achievement to date (owner's rule, 15 Oct 2026):** the channel table's
  "AOP to date" / "AOP ach." and the AOP-vs-actual chart (Period view) compare achieved with the AOP
  for the days passed -- each AOP month pro-rated by days elapsed, and each channel only up to its own
  last day with MRP sales (Flipkart a few days behind, Tira 0 days before its monthly upload),
  coloured against 100% (`metrics.aop_to_date`, `Periods.last_dates`). Only the month / FY pacing
  panels use the full-period AOP with projected and pace.
- **Monthly target / % achieved** (channel table, after AOP ach.; owner, Nov 2026): Monthly target = projected AOP
  (`aop_plan.projected_aop`) for the period's months in full; % achieved = achieved so far ÷ it, coloured against
  the share of the target's days passed for that row (`_mt_td`), not against 100%. Column padding was trimmed
  (`_CELL_PAD, _HEADER_PAD, _MIN_WIDTH = 12, 10, 48`) so the table still fits 1366px.
- **Units** (channel, category, product tables) = quantity sold in the period. Channel and category tables also show
  units as % change and discount as a pp change vs the comparison period ("vs LMTD" after Discount and Units; a rising
  discount is red). Headers are short on screen so the channel table fits 1366px; the CSV spells them out.
- **ROAS** (card and channel table) = gross ÷ ad spend, with gross counted only over the dates that
  channel's ad spend covers. Card and table Total are blended: gross from every channel, with ad spend or not.
- **Product view** (below categories; `products.py`, owner's rules 15 Oct 2026): MRP and units from
  `Executive_Sales_Product`; names / categories from `Product_Master_New` (freebie and uncategorised
  products left out, as in the category table). Gross is shared out per date x channel x category so
  products add up exactly to the dashboard's gross, weighted by the product's own gross (Website, EBO,
  Amazon, Flipkart), else its discount % in `Executive_Weekly_Gross_Product`, else the channel-day's
  discount. Zepto (`MONTH_DISCOUNT_PRODUCT_CHANNELS`) gets the channel's month discount on every
  product only on days with no rows in `Executive_Weekly_Gross_Product`; days covered by a BDPO claim
  file use each product's own claim discount (Dec 2026). All products, scrolling inside a 15-row box (`PRODUCT_VISIBLE_ROWS`); growth shows "New"
  when the comparison period's MRP is missing or under 1% of this period's (`NEW_PRODUCT_SHARE`).
- **Unmapped products** (no Kimirica code: channel id not in `Channel_Wise_Information` when that day was
  built; owner, 11 Dec 2026) are shown, not dropped, under the sale file's own name (`product_name`;
  the latest one when an id sold under several). Key `unmapped:<channel>:<id>` (no-SKU Website / EBO
  lines: the title); itemcode column blank, not offered in the SKU filter, no category. Gross = own
  gross, else MRP x that channel-day's no-category discount, never scaled to the no-category bucket
  (it also holds codes missing from `Product_Master_New`). Amazon ASINs with no MRP, units or gross
  are left out. Codes that exist but are missing from `Product_Master_New` are still left out
  (Blinkit FG60654LUXP, ₹17 L FY26-27, Dec 2026).
- **Products filter (top bar, searchable multi-select):** picking products runs the whole page on
  those products' rows (`products.as_sales_frame`, same date x channel x category grain): cards,
  channel / category / product tables, drivers, monthly trend, highlights. AOP (pacing, AOP columns,
  AOP chart) and ad spends / ROAS are hidden then -- they aren't split by product; AOV = ASP.
- **Sub category / Collection / SKU ID filters** = Product_Master_New `Sub Group`, `Collection Name`,
  the Kimirica item code (`products.product_attributes`). Picking any of them selects the matching
  products and works exactly like the Products filter (intersected with it if both are set).
  Placeholders (None, Not Applicable) count as not set; case-only spelling variants are merged.
  Each list (and Products) only offers values that fit the categories and other picks.
- **Sub category performance** (panel between Category and Product performance; owner, Dec 2026): the
  product table's columns (MRP, gross, net, discount, units, ASP, growth, share) with one row per
  `Sub Group` within each category (`metrics.subcategory_table`), from the same product frame and top
  filters. Products without a Sub Group or a Kimirica code share a "No sub category" row, so its Total
  equals the product table's. Scrolls inside a box `SUBCATEGORY_VISIBLE_ROWS` (10) rows tall, a little
  shorter than the product table's 15. Full values toggle and CSV like the other tables.
- **Product table's own category filter** (multi-select in its header, next to search; owner, Nov 2026):
  narrows only the product table (Share, Total and CSV follow it); the rest of the page keeps the top filters.
- **Export:** channel, category and product tables each have a CSV button (whole table + Total,
  plain numbers, percentages as numbers, "New" kept).
- **Amazon-VC** lags ~1 day; its latest date is detected at runtime and its current and comparison windows
  end on that day number. Only flagged if later than its usual 1 day. This lag applies to sales only,
  never ad spend (`metrics.prepare_ads` sets lag 0): VC's spend is recorded on time, and lagging it
  dropped its last day so the Ad spends card didn't match the spends table. `check_numbers.py` has an
  "AD SPEND: raw vs dashboard" section; its diff should be 0 for every channel.
- **Periods:** View = Month (default, this month to date) / Financial year / Custom. Compare = Previous
  period (LMTD for a month to date, full previous month for a completed month, previous FY same days,
  or for Custom the same dates one month earlier, or the same dates last year if the range spans more than one month) /
  Custom (owner picks the comparison dates directly) / Last year (same dates a year earlier).
- Show a red "these numbers are not real" banner whenever running on demo data or when secrets fail to parse.
- The channel and category tables (`components/tables.py`) are each TWO `st.dataframe` calls, not
  one: `st.dataframe`'s interactive column-header sort has no way to keep one row pinned, which is
  what a Total row needs, so the Total row is a second, separate `st.dataframe` with identical
  `column_config` stacked right under the sortable one, its own header hidden via CSS (see the long
  comment in `components/theme.py`). Both use an explicit `row_height=` (`tables.ROW_HEIGHT`, 30px)
  and an exact-fit `height=` (`_fit_height`, no cap, +2px for the frame border) so neither grid ever
  scrolls vertically. Column widths come from `_col_widths`: each column gets just enough for its
  header and widest value (Total included), and `width="stretch"` spreads the spare room. Fixed
  widths made the channel table scroll sideways on 1280-1366px laptops and with Full values on.
  Verified no overflow either way, both tables, 1280-1920px, short and Full values (owner: tables
  must show everything in one view, no scrolling).

## Design preferences (owner is strict about these)

- Minimal and clean. **No taglines or subtitles under section headings** (`T.section()`), no
  explanatory footnotes, no `*`/`†` markers, no "pp" except discount changes (Discount card and the tables' discount "vs LMTD"; owner, Nov 2026). The one exception is the
  main header itself -- see below. The only note allowed under the cards is exactly
  "AOV is ASP for channels where order data isn't available. Amazon-UAE discount isn't shown." --
  kept deliberately short (owner, Oct 2026); no data-coverage notes are appended to it any more
  (`metrics.coverage_notes` / `bigquery._spans` were removed along with their only caller).
- Header: Kimirica logo, centred, with "Executive Business Performance" as a small uppercase
  subheading directly under it (`.k-sub` in theme.py; owner, Oct 2026). No status line otherwise.
- Filter headings (Date, Month, Compare with, Channels, Categories) share one style: 12.5px, bold,
  ink. The view control is labelled "Date" (was "View"); its Custom picker is "Date range".
  Segmented controls are 40px tall like the dropdowns so all headings sit on one line.
- Total row lines: never put `overflow: hidden` on an ancestor of the Total grid -- it makes the grid
  draw its column lines 1px left of the main table's. Its header is cut off with `clip-path` instead.
  Measured 0px offset at 1280-1920px and 100/125/150% display scaling.
- Dark mode's last-year ghost bars use `GHOST_FAINT` `#3B4842`; the old `#20262C` was invisible
  against the panel.
- "Refresh" is a small button at the very bottom of the page, right-aligned, after Highlights (owner,
  Oct 2026: at the top it was too easy to hit by accident). It uses `on_click=_refresh_data`, which
  clears every cache *before* the rerun the click triggers, so one rerun loads fresh data. Clearing
  inline and then calling `st.rerun()` meant two reruns. A toast ("Refreshing data…") is the loading
  cue, since the top-of-page spinner is off screen when the button is clicked.
- **Speed (Nov 2026; owner: filter changes were slow and "glitchy").** Measured locally: a click
  went from 4-10 s to ~1-3 s (~1 s when the filter combination was seen before).
  - Big frames (sales history/recent, product rows, the combined frames) use `st.cache_resource`: one
    shared object, no copy per click. Never modify `data.df` / `data.products` in place (pandas
    copy-on-write keeps derived frames separate; switched on explicitly for pandas 2).
  - Each fetch returns a fingerprint (`bigquery._fp`); `combine` / `combine_products` rebuild only when
    the data changed. `DashboardData.version` is built from these and keys the page's caches.
  - Product rows are split like sales: the last `PRODUCT_RECENT_DAYS` (35) every 15 min, older ones
    every 12 h (the full ~45 s download used to repeat every 15 min).
  - `app.memo(name, state, fn)` remembers each section's result (tables, snapshots, trends, CSVs) per
    page state (`STATE` = data version + filters + `Periods`). Anything new a section depends on must
    be part of its key.
  - The product table works on just the period's and comparison's dates (verified identical).
  - Same element layout on every run: the password gate's slot, the login-cookie slot and the
    first-load spinner's slot are drawn on every run, used or not. Streamlit matches elements by
    position, so when only the login run had them, the first filter change after login rebuilt the
    whole page (the "first filter glitch"). Don't add elements that only appear on some runs above
    the page content.
  - Stay signed in: a signed `k_auth` cookie (expiry + HMAC keyed by APP_PASSWORD, no password in it)
    keeps a browser logged in for 30 days across dropped connections / idle tabs. Changing
    APP_PASSWORD signs everyone out.
  - Loading sign: thin bar + "Updating…" pill while a rerun runs (`.k-loading`, theme.py), shown after
    0.3 s so quick reruns don't flash.
- `[data-stale="true"]` is forced to full opacity in theme.py. Streamlit fades every element from the
  previous run while a rerun is in progress; a Refresh reloads BigQuery for several seconds, so the
  whole page sat washed out that long (owner called it a glitch). Now numbers swap in place.
- All KPI cards the same size: 3 x 3 grid (MRP, gross, net / discount, quantity, AOV / ASP, ad spends, ROAS).
- Pacing ("Current month trend" / "Current FY trend"): month and year panels side by side. Labels (owner, Nov 2026): AOP Target, Monthly / Yearly Target (= projected AOP), Achieved so Far, Expected Monthly / Yearly Ach. (= estimated landing), Daily / Monthly runrate. Earlier names: AOP, achieved,
  Projected AOP, Estimated landing (was "Projected"), Daily runrate (month) / Monthly runrate (FY) (was
  "Pace x/day"); figures on the bar. Projected AOP = the owner's re-forecast in `aop_plan._PROJECTION_CSV`
  (Jul 2026 on), the original AOP for months/channels it doesn't cover (Apr-Jun, EBO); a black tick on
  the bar with its label above. Always describes the latest loaded month/FY to date, regardless of
  the View/date filters (same for Highlights). **No "Needs attention" section** -- owner had it removed
  (Sep 2026); `metrics.watchlist()` / `insights.watchlist()` still exist but nothing calls them.
- Monthly trend: Month view January to the selected month, Financial year view April to it, Custom
  every month the range touches; bars, last year's same months as faint ghost bars; tooltip shows only value, last year, YoY, MoM.
- Section order: cards, pacing, channel table, category table, what-moved + AOP vs actual,
  monthly trend, highlights.
- Pacing bar has no vertical "today" tick (owner had it removed, Sep 2026); the only tick is Projected AOP.
- Channel performance table has an Ad spend column (money-formatted, hidden if the channel/group has
  no ad spend at all). Owner now enters Myntra/Nykaa/Tira's monthly ad spend directly into
  `Executive_Spends_Master` -- no hardcoded override in config.py (removed Sep 2026).
- **Older ad spends** (`BQ_AD_HISTORY_TABLE` = `Channel_Wise_Spends`): `Executive_Spends_Master` starts 1 Sep
  2026, so Apr-Aug 2026 come from the finance sheet "Ecommerce - Portal Level Ads Spend - Monthly Spend
  FY-27" ("Actual Spends" column; RK = Amazon-VC, Amazon = Amazon-SC, Instamart = Swiggy, Apr/May's
  second "Flipkart" row = FK-Minutes). Each month is spread evenly over its days, except Website, which
  is split by that day's Meta + Google spends from the "Reporting Data - Daily Data" sheet (the
  monthly sheet's total wins; it includes email/WhatsApp -- except May, whose sheet figure was a copy
  of April's, so May is the daily sheet's Meta + Google alone, owner's call). Owner's rule: never replace a month that's
  already in the master -- `bigquery.add_older_ads` uses an older row only where the master has no
  spend for that channel-month. A missing table is skipped without a note.
- Table growth column header states the actual comparison ("Growth vs LMTD" / "... vs LY" /
  "... vs Last month", from `P.cmp_short`). The MRP basis is in the column's tooltip; "(MRP)" was
  dropped from the header itself because it got truncated on laptop widths.
- Custom compare pre-fills with what "Previous period" would compare against (all of August for
  September), and its widget is keyed by the selected period so changing the month resets it.
- **Dark mode**: Streamlit detects the viewer's OS/browser preference itself (`st.context.theme`,
  confirmed via testing -- no config.toml entry, no in-app toggle since the menu is hidden).
  `components/theme.py` holds a light and a dark palette; `_apply_theme()` (called first thing in
  `inject_css()`) reassigns the module's colour names (`T.INK`, `T.POS`, ...) each rerun. Every
  other module reads them as plain attribute lookups at the point it builds CSS or a Plotly figure
  (never cached at import), so both the CSS and the charts -- which bake in real hex colours and
  can't be themed via CSS alone -- pick up the right palette automatically. Adding a new hardcoded
  hex colour anywhere instead of a `T.` token will not adapt to dark mode; don't do that.

## Status and open items

- BigQuery connected; service account needed BigQuery Job User + Data Viewer (granted).
- Owner reported the year AOP showed 122 Cr vs their SQL total; fixed (all channels, filter on
  Financial_Year). Confirm with `check_numbers.py` section "AOP BY FINANCIAL YEAR" (diff should be 0).
- Verify channel names match across all five tables; mismatches go in `CHANNEL_ALIASES` in config.py.
- Unconfirmed: exact text format of `AOP_targets.Month` (parser handles Apr / April / Apr-26 / 2026-04 / 04).
- Always run `python check_numbers.py` after logic changes and compare with the owner's own SQL.
- **Myntra has no real gross data anywhere** (found Oct 2026, investigating why its Discount showed
  a flat 11%): `Executive_Sales_Master.gross_sales` is NULL for every single Myntra row in all of
  2026 (checked Jan-Sept), and `Executive_Weekly_Gross_Sales` has never had a single Myntra row,
  checked back to 2024 (that table has only ever held Blinkit/Nykaa/Tira/Zepto, even though
  `config.WEEKLY_GROSS_CHANNELS` lists Myntra too -- it never actually reports into it). With no real
  gross anywhere to learn a rate from, `estimates.fill_gross` is correctly falling through to
  `DEFAULT_DISCOUNT` (11%) for 100% of Myntra's gross, all the time -- this is the dashboard behaving
  exactly as designed given the data it's been handed, not a dashboard bug. Owner's call (Oct 2026):
  fix the upstream pipeline/notebook so Myntra's gross actually loads, rather than hardcoding a
  manual discount in the dashboard (the FK-Minutes/Zepto-style override was offered and declined).
  Nothing to do here until that's fixed upstream.
- **Month AOP and year AOP currently come from `aop_plan.py`, not the live `AOP_targets` BigQuery
  table.** The owner's FY26-27 plan splits Amazon into Amazon-SC / Amazon-VC / Amazon-UAE and adds
  Tata Cliq_Others; `AOP_targets` only has one combined "Amazon" row and no Tata Cliq_Others, so it
  can't represent this yet. `bigquery.load_dashboard_data` calls `aop_plan.hardcoded_aop()` instead of
  `_prepare_aop(fetch_aop_raw())`. This is FY26-27 only and is edited by hand — once `AOP_targets` is
  loaded with the same channel-level detail, switch that one line back to the live query (the swap-back
  comment is right above it in bigquery.py) and delete aop_plan.py. `check_numbers.py`'s AOP section
  still reads the live table, so it will disagree with the dashboard until then.
