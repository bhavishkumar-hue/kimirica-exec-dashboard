"""
SQL for the dashboard.

1. FRESHNESS  - last date with sales per channel (cheap, partition-pruned).
2. SUMMARY    - main sales table, date x channel x category, for a date window.
3. WEEKLY     - weekly-refreshed gross for quick commerce / Myntra / Nykaa / Tira.
4. ADS        - daily ad spends.

Everything visual is derived in pandas from SUMMARY, so each page load costs at
most one BigQuery job (the historical window is cached for hours).

NULL handling: BigQuery SUM() over only-NULL input returns NULL, so a metric
that a channel does not maintain (e.g. orders) stays NULL rather than 0.
"""
from __future__ import annotations

import config as c


def _opt(col: str, agg: str) -> str:
    return f"{agg}({col})" if col else "CAST(NULL AS FLOAT64)"


def summary_sql() -> str:
    category = f"CAST({c.COL_CATEGORY} AS STRING)" if c.COL_CATEGORY else "CAST(NULL AS STRING)"
    return f"""
SELECT
  {c.COL_DATE}                  AS date,
  {c.COL_CHANNEL}               AS channel,
  {category}                    AS category,
  SUM({c.COL_MRP})              AS mrp_sales,
  SUM({c.COL_GROSS})            AS gross_sales,
  SUM({c.COL_QTY})              AS quantity,
  {_opt(c.COL_ORDERS, c.AGG_ORDERS)} AS orders,
  {_opt(c.COL_TARGET, c.AGG_TARGET)} AS target_sales
FROM `{c.table_fqn()}`
WHERE {c.COL_DATE} BETWEEN @start AND @end
GROUP BY date, channel, category
""".strip()


def freshness_sql() -> str:
    return f"""
SELECT
  {c.COL_CHANNEL} AS channel,
  MAX(IF({c.COL_MRP} IS NOT NULL, {c.COL_DATE}, NULL)) AS last_date,
  MIN(IF({c.COL_MRP} IS NOT NULL, {c.COL_DATE}, NULL)) AS first_date
FROM `{c.table_fqn()}`
WHERE {c.COL_DATE} <= CURRENT_DATE('{c.TIMEZONE}')
GROUP BY channel
HAVING MAX(IF({c.COL_MRP} IS NOT NULL, {c.COL_DATE}, NULL)) IS NOT NULL
""".strip()



def weekly_sql() -> str:
    category = f"CAST({c.W_COL_CATEGORY} AS STRING)" if c.W_COL_CATEGORY else "CAST(NULL AS STRING)"
    return f"""
SELECT
  {c.W_COL_DATE}                AS date,
  {c.W_COL_CHANNEL}             AS channel,
  {category}                    AS category,
  SUM({c.W_COL_GROSS})          AS gross_sales,
  {_opt(c.W_COL_MRP, "SUM")}    AS mrp_sales
FROM `{c.fqn(c.BQ_WEEKLY_TABLE)}`
WHERE {c.W_COL_DATE} BETWEEN @start AND @end
GROUP BY date, channel, category
""".strip()


def ads_sql(table: str | None = None) -> str:
    """Daily ad spends; `table` is BQ_AD_TABLE unless given (BQ_AD_HISTORY_TABLE has the same columns)."""
    channel = f"CAST({c.AD_COL_CHANNEL} AS STRING)" if c.AD_COL_CHANNEL else "CAST(NULL AS STRING)"
    return f"""
SELECT
  {c.AD_COL_DATE}               AS date,
  {channel}                     AS channel,
  SUM({c.AD_COL_SPEND})         AS ad_spend
FROM `{c.fqn(table or c.BQ_AD_TABLE)}`
WHERE {c.AD_COL_DATE} BETWEEN @start AND @end
GROUP BY date, channel
""".strip()



def columns_sql() -> str:
    """Columns actually present in the dashboard's tables, so optional ones can be switched off."""
    return f"""
SELECT table_name, column_name
FROM `{c.GCP_PROJECT}.{c.BQ_DATASET}.INFORMATION_SCHEMA.COLUMNS`
WHERE table_name IN UNNEST(@tables)
""".strip()



def targets_sql() -> str:
    return f"""
SELECT
  DATE({c.T_COL_DATE})          AS date,
  {c.T_COL_CHANNEL}             AS channel,
  SUM({c.T_COL_TARGET})         AS target_sales,
  {("SUM(" + c.T_COL_ACHIEVED + ")") if c.T_COL_ACHIEVED else "CAST(NULL AS FLOAT64)"} AS achieved_sales
FROM `{c.fqn(c.BQ_TARGET_TABLE)}`
WHERE DATE({c.T_COL_DATE}) BETWEEN @start AND @end
GROUP BY date, channel
""".strip()



_KEY_EDGE = r"^[\s\x{00A0}\x{200B}\x{FEFF}]+|[\s\x{00A0}\x{200B}\x{FEFF}]+$"


def _clean_key(expr: str) -> str:
    """Same key cleaning as the product build / rollup notebooks (spaces, NBSP, zero-width)."""
    return f"NULLIF(REGEXP_REPLACE(CAST({expr} AS STRING), r'{_KEY_EDGE}', ''), '')"


def product_sales_sql() -> str:
    """Product MRP, own gross (where the source has it) and units, per date x channel x product.
    Rows with no Kimirica code keep the channel's own id (a "(no sku)" line: its title) and the name
    the channel's sale file gives it, so the product view can show them under that name."""
    return f"""
SELECT
  sales_date              AS date,
  channel,
  itemcode_kimirica       AS code,
  IF(NULLIF(TRIM(itemcode_kimirica), '') IS NULL,
     IF(source_product_key IS NULL OR source_product_key = '(no sku)',
        COALESCE(product_name, source_product_key), source_product_key),
     NULL)                AS source_key,
  IF(NULLIF(TRIM(itemcode_kimirica), '') IS NULL, MAX(product_name), NULL) AS source_name,
  SUM(mrp_sales)          AS mrp_sales,
  SUM(gross_sales)        AS own_gross,
  SUM(quantity_sold)      AS quantity
FROM `{c.fqn(c.BQ_PRODUCT_TABLE)}`
WHERE sales_date BETWEEN @start AND @end
GROUP BY 1, 2, 3, 4
""".strip()


def product_gross_sql() -> str:
    """The weekly reports' own MRP and gross per date x channel x product (for the discount %)."""
    return f"""
SELECT
  sales_date              AS date,
  channel,
  itemcode_kimirica       AS code,
  SUM(mrp_sales)          AS report_mrp,
  SUM(gross_sales)        AS report_gross
FROM `{c.fqn(c.BQ_GROSS_PRODUCT_TABLE)}`
WHERE sales_date BETWEEN @start AND @end
GROUP BY 1, 2, 3
""".strip()


def product_master_sql() -> str:
    return f"""
SELECT
  {_clean_key('`Old Material Code`')}     AS code,
  ANY_VALUE(`NEW SHORT DESCRIPTION`)      AS name,
  ANY_VALUE(`Matl Group`)                 AS category,
  ANY_VALUE(`Sub Group`)                  AS sub_category,
  ANY_VALUE(`Collection Name`)            AS collection
FROM `{c.fqn(c.BQ_PRODUCT_MASTER)}`
WHERE {_clean_key('`Old Material Code`')} IS NOT NULL
GROUP BY 1
""".strip()


def orders_sql() -> str:
    """
    Authoritative Website / EBO(Stores) daily order counts, straight from the raw Shopify order
    lines -- one row per real order, never per category, so an order with lines in several
    categories still counts once. A freebie line (original_unit_price < 10) doesn't disqualify the
    order, but an order with ONLY freebie lines is excluded entirely, matching how Executive_Sales_
    Master itself defines an eligible order.
    """
    return f"""
WITH order_level AS (
  SELECT
    DATE(order_date) AS sales_date,
    CAST(order_id AS STRING) AS order_id,
    CASE WHEN is_pos = TRUE THEN 'EBO(Stores)' ELSE 'Website' END AS channel,
    MAX(CASE WHEN original_unit_price >= 10 THEN 1 ELSE 0 END) AS has_non_freebie
  FROM `{c.fqn(c.BQ_ORDERS_TABLE)}`
  WHERE DATE(order_date) BETWEEN @start AND @end
  GROUP BY DATE(order_date), CAST(order_id AS STRING),
           CASE WHEN is_pos = TRUE THEN 'EBO(Stores)' ELSE 'Website' END
)
SELECT
  sales_date AS date,
  channel,
  COUNT(DISTINCT order_id) AS orders
FROM order_level
WHERE has_non_freebie = 1
GROUP BY date, channel
""".strip()


def aop_sql() -> str:
    """Monthly AOP by channel. Months are parsed in Python since the text format varies."""
    return f"""
SELECT
  CAST({c.A_COL_FY} AS STRING)    AS fy,
  CAST({c.A_COL_MONTH} AS STRING) AS month,
  {c.A_COL_CHANNEL}               AS channel,
  SUM({c.A_COL_REVENUE})          AS aop
FROM `{c.fqn(c.BQ_AOP_TABLE)}`
GROUP BY fy, month, channel
""".strip()
