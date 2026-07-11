# datasette-outliers

Find statistical outliers in Datasette SQL query results.

This plugin adds an **Outlier analysis** panel to the Datasette SQL query page.
It takes whatever SQL is in the editor — something you just typed, or a saved
query you loaded — wraps it as a common table expression named `base`, and
builds an analytical query over a chosen numeric column of those results. You
can produce either a **summary** (quartiles, fences, outlier count) or the
**actual outlier rows**, ranked by how extreme they are.

Everything happens by rewriting the SQL in the editor, so you always see the
query that produced the numbers, can edit it, and can export the result as CSV
or JSON like any other Datasette query. Nothing is saved and the database is
never modified.

## Installation

Install the plugin in the same environment as Datasette:

```bash
datasette install datasette-outliers
```

For local development from this checkout:

```bash
pip install -e . --no-build-isolation
```

## Usage

Run Datasette as normal:

```bash
datasette data.db
```

On the SQL query page (`/database?sql=...`), an **Outlier analysis** panel
appears under the SQL editor. On a normal table page it adds an **"Analyse this
table for outliers"** link that opens the SQL page seeded with
`select * from <table>`.

1. Write or load a query, or follow the link from a table page.
2. Open the **Column** dropdown — it lists the numeric columns of the results
   (columns whose sampled values are all numbers, including numbers stored as
   text such as a year column).
3. Choose a **method** (see below).
4. Click **Outlier stats** for a summary, or **Show outlier rows** for the
   records themselves.
5. Review the generated SQL and press Datasette's **Run** button.

Clicking again always re-wraps the original query, so you can switch column or
method freely without nesting queries.

### Methods

| Method | What it flags |
| --- | --- |
| **IQR fences (1.5× / 3×)** | Tukey fences: values below `Q1 − k·IQR` or above `Q3 + k·IQR`. |
| **IQR on log10** | Tukey fences applied to `log10(value)`, with fences shown back on the original scale. Best for heavy-tailed positive data (counts, sizes) where raw fences flag most of the tail. Positive values only. |
| **MAD / modified z (3.5)** | Robust: `median ± k·MAD`, unaffected by the very outliers it looks for. |
| **Z-score (2σ / 3σ)** | Classic `mean ± k·stddev`. Simple but sensitive to the outliers themselves. |

The summary output leads with the `column_name` and reports `n`, `min`, `q1`,
`median`, `q3`, `max`, the fences, and the outlier count and percentage. The
row output returns the source rows plus the fences and a score column
(`iqrs_beyond_fence`, `z_score`, or `modified_z`) sorted most-extreme first.

### Scan all numeric columns

The **Scan all numeric columns** button runs a data-quality pass: one row per
numeric column, ranked by `severity` (how many IQRs beyond its fence the most
extreme value sits). It is good for catching parser and import errors.

For example, scanning a citation-profile table immediately surfaces a
`page_max` of `20231015` — a date (`2023-10-15`) that was parsed into a page
number — sitting tens of thousands of IQRs beyond a fence of ~800, while the
genuinely clean columns score a severity near zero.

## How it works

The plugin uses Datasette's `extra_body_script` hook to inject a small script
on database, query, and table pages. On pages with the SQL editor it adds the
analysis panel; on table pages it adds the launcher link.

SQLite has no percentile or standard-deviation functions, so quartiles are
computed with a window-function nearest-rank and variance as
`avg(v*v) - avg(v)*avg(v)`. The parent query is wrapped with
`with base as materialized (...)` so an expensive query is evaluated once even
though later steps reference it repeatedly.

## Compatibility and limitations

- **Requires SQLite 3.35 or newer** for `WITH ... AS MATERIALIZED` and the math
  functions (`log10`, `sqrt`, `pow`). This is the SQLite bundled with Python
  3.11+ on most platforms; older SQLite will raise an error on the generated
  SQL. Tested with Datasette 0.65.2.
- **Large scans can exceed Datasette's SQL time limit.** Scanning many columns
  over a large table sorts once per column and can take longer than the default
  `sql_time_limit_ms` of 1000 ms. Raise it for scans, e.g.
  `datasette data.db --setting sql_time_limit_ms 15000`.
- **Columns dominated by a single value** (for example more than 75% zeros)
  have `Q1 = Q3` and therefore no IQR, so IQR-based methods and the scan report
  them as clean even when a large maximum exists.
- **MAD with `MAD = 0`** (more than half the values identical) flags everything
  that differs from the median; prefer another method for such columns.
- **The log10 method ignores non-positive values.**
- **Table names with unusual characters** in the launcher link rely on simple
  URL decoding and may need the SQL written by hand.
