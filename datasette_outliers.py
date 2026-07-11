"""datasette-outliers (prototype)

Adds an "Outlier analysis" panel to the Datasette SQL query page.

It takes whatever SQL is in the editor (a saved query you loaded, or something
you just typed), wraps it as a CTE named `base`, and builds an analytical query
that finds statistical outliers in a chosen numeric column of those results —
either a summary (quartiles / fences / outlier count) or the actual outlier
rows, ranked by how extreme they are.

Methods
  * IQR fences (1.5× / 3×)   — Tukey fences on the raw values
  * IQR on log10             — Tukey fences on log10(value); for heavy-tailed
                               positive data (counts, sizes) where raw fences
                               flag most of the tail. Positive values only.
  * MAD / modified z (3.5)   — robust: median ± k·MAD, unaffected by the very
                               outliers it looks for
  * Z-score (2σ / 3σ)        — mean ± k·stddev (classic, non-robust)

Everything happens client-side by rewriting the SQL editor. Nothing is saved
and the database is never modified. SQLite has no percentile/stddev functions,
so quartiles come from a window-function nearest-rank and variance is computed
as avg(v*v) - avg(v)^2. Requires SQLite >= 3.35 (WITH ... AS MATERIALIZED and
the math functions ln/log10/pow/sqrt).
"""

from datasette import hookimpl


SCRIPT = r"""
(() => {
  if (document.querySelector("style[data-outliers]")) return;
  const sqlForm = document.querySelector("form.sql");
  const sqlEditor = document.querySelector("textarea#sql-editor");

  const style = document.createElement("style");
  style.setAttribute("data-outliers", "1");
  style.textContent = `
    .outliers-box {
      background: #fff4f0; border: 1px solid #f3d3c6; border-radius: 3px;
      box-sizing: border-box; margin: 0.75rem 0 1rem;
      max-width: min(100%, 52rem); padding: 0.55rem 0.7rem 0.7rem;
    }
    .outliers-box h3 { font-size: 1rem; margin: 0 0 0.15rem; }
    .outliers-box p.outliers-hint { color: #555; font-size: 0.85rem; margin: 0 0 0.55rem; }
    .outliers-row { align-items: center; display: flex; flex-wrap: wrap; gap: 0.5rem; }
    .outliers-row label { font-size: 0.85rem; font-weight: bold; }
    .outliers-row button {
      appearance: none; -webkit-appearance: none;
      background: #d9480f; border: 1px solid #d9480f; border-radius: 3px;
      color: #fff; cursor: pointer; font: inherit; padding: 5px 10px;
    }
    .outliers-row button.secondary { background: #e9e9e9; border-color: #d4d4d4; color: #222; }
    .outliers-row button:hover { filter: brightness(0.95); }
    .outliers-row select {
      border: 1px solid #ccc; border-radius: 3px; font: inherit;
      max-width: 20rem; padding: 4px 6px;
    }
    .outliers-message {
      color: #555; flex-basis: 100%; font-size: 0.85rem; margin: 0.45rem 0 0; min-height: 1.1em;
    }
    .outliers-launcher { margin: 0.5rem 0 0.75rem; }
    .outliers-launcher a {
      background: #fff4f0; border: 1px solid #f3d3c6; border-radius: 3px;
      color: #d9480f; display: inline-block; font-size: 0.9rem;
      padding: 5px 10px; text-decoration: none;
    }
    .outliers-launcher a:hover { filter: brightness(0.97); text-decoration: underline; }
    .outliers-chart { margin: 0.55rem 0 0; position: relative; }
    .outliers-chart svg { background: #fff; border: 1px solid #eee; border-radius: 3px; }
    .outliers-chart .ol-pt { cursor: pointer; }
    .outliers-chart .ol-pt:hover { stroke: #222; stroke-width: 1; }
    .outliers-tip {
      position: absolute; z-index: 30; pointer-events: none; white-space: pre-line;
      background: #222; color: #fff; font-size: 0.78rem; line-height: 1.35;
      padding: 4px 7px; border-radius: 3px; max-width: 24rem;
      box-shadow: 0 1px 4px rgba(0, 0, 0, 0.3);
    }
    .outliers-tip[hidden] { display: none; }
  `;
  document.head.appendChild(style);

  // --- editor read/write (CodeMirror-aware) ---
  const getSql = () => {
    const w = sqlEditor.nextElementSibling;
    return w && w.CodeMirror ? w.CodeMirror.getValue() : sqlEditor.value;
  };
  const setSql = (sql) => {
    const w = sqlEditor.nextElementSibling;
    if (w && w.CodeMirror) { w.CodeMirror.setValue(sql); w.CodeMirror.focus(); return; }
    sqlEditor.value = sql; sqlEditor.focus();
  };

  const quoteIdent = (n) => `"${String(n).replaceAll('"', '""')}"`;
  const quoteLiteral = (v) => `'${String(v).replaceAll("'", "''")}'`;
  const cleanParent = (sql) => sql.replace(/;\s*$/, "").trim();

  // A plain table page (/db/table) has no SQL editor to attach to. Add a
  // launcher that opens the SQL page seeded with `select * from <table>`, so
  // the tool is reachable from any table, not only the SQL page.
  if (!sqlForm || !sqlEditor) {
    const parts = location.pathname.split("/").filter(Boolean);
    if (parts.length === 2) {
      const db = parts[0];
      const table = decodeURIComponent(parts[1]);
      const href = `/${db}?sql=` + encodeURIComponent(`select * from ${quoteIdent(table)}`);
      const launcher = document.createElement("div");
      launcher.className = "outliers-launcher";
      const a = document.createElement("a");
      a.href = href;
      a.textContent = "🔍 Analyse this table for outliers";
      launcher.appendChild(a);
      const h1 = document.querySelector("h1");
      if (h1) h1.insertAdjacentElement("afterend", launcher);
      else document.body.prepend(launcher);
    }
    return;
  }
  const indentSql = (sql) =>
    sql.split("\n").map((l) => (l ? "  " + l : l)).join("\n");
  const wrap = (parent, outer) => `with base as (\n${indentSql(parent)}\n)\n${outer}`;
  const wrapCTE = (parent, ctes, finalSelect) =>
    `with base as materialized (\n${indentSql(parent)}\n),\n${ctes}\n${finalSelect}`;

  // Recover the original parent query from one of our generated analyses, so
  // repeated clicks (or clicking again after Run reloads the page) always wrap
  // the real parent instead of nesting `with base as (...)` inside itself.
  const unwrapParent = (sql) => {
    const s = sql.trimStart();
    const head = "with base as materialized (";
    if (!s.toLowerCase().startsWith(head)) return null;
    let depth = 0, open = s.indexOf("(", head.length - 1), i = open;
    for (; i < s.length; i++) {
      if (s[i] === "(") depth++;
      else if (s[i] === ")" && --depth === 0) break;
    }
    if (depth !== 0) return null;
    return s.slice(open + 1, i)
      .replace(/^\n/, "").replace(/\n\s*$/, "")
      .split("\n").map((l) => (l.startsWith("  ") ? l.slice(2) : l)).join("\n")
      .trim();
  };
  // The effective parent: unwrap our own output if present, else the editor.
  const currentParent = () => unwrapParent(getSql()) || cleanParent(getSql());

  const databasePath = window.location.pathname;
  const jsonUrl = (sql) => {
    const url = new URL(databasePath + ".json", window.location.origin);
    url.searchParams.set("sql", sql);
    url.searchParams.set("_shape", "arrays");
    return url.pathname + url.search;
  };
  const fetchSample = async (parent, limit) => {
    const probe = wrap(parent, `select * from base limit ${limit}`);
    const res = await fetch(jsonUrl(probe), {
      credentials: "same-origin", headers: {Accept: "application/json"},
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      throw new Error((data && data.error) || "Could not read parent results");
    }
    return {columns: data.columns || [], rows: data.rows || []};
  };

  const numericRe = /^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$/;
  const isNumericLike = (rows, i) => {
    let seen = false;
    for (const row of rows) {
      const v = row[i];
      if (v === null || v === undefined) continue;
      if (typeof v === "number") { seen = true; continue; }
      if (typeof v === "string" && numericRe.test(v.trim())) { seen = true; continue; }
      return false;
    }
    return seen;
  };

  let cache = null, cacheFor = null;
  const ensureColumns = async () => {
    const parent = currentParent();
    if (!parent) throw new Error("The SQL editor is empty.");
    if (cacheFor === parent && cache) return {parent, ...cache};
    const {columns, rows} = await fetchSample(parent, 500);
    const numeric = columns.map((_, i) => isNumericLike(rows, i));
    cache = {columns, numeric, rows}; cacheFor = parent;
    return {parent, columns, numeric, rows};
  };

  const numGuard = (col, prefix) => {
    const c = (prefix || "") + quoteIdent(col);
    return (
      `(${c} is not null and (typeof(${c}) in ('integer','real') or ` +
      `(typeof(${c})='text' and trim(${c})<>'' and trim(${c}) not glob '*[^0-9.eE+-]*')))`
    );
  };

  // ---- method builders: each returns {ctes, statsSelect, rowsSelect} ----
  const nearestRank = (p, nv) => `cast(round(${p}*((${nv || "n"})-1)) as int)+1`;

  const IQR = (col, mult, log) => {
    const c = quoteIdent(col);
    const vexpr = (ref) => (log ? `log10(cast(${ref} as real))` : `cast(${ref} as real)`);
    const pos = (ref) => (log ? ` and cast(${ref} as real) > 0` : "");
    const disp = (x) => (log ? `pow(10, ${x})` : x);
    const vb = vexpr("base." + c);
    const ctes =
`vals as materialized (select ${vexpr(c)} as v from base where ${numGuard(col)}${pos(c)}),
ordered as (select v, row_number() over (order by v) as rn, count(*) over () as n from vals),
quart as (
  select
    max(case when rn = ${nearestRank("0.25")} then v end) as q1,
    max(case when rn = ${nearestRank("0.50")} then v end) as median,
    max(case when rn = ${nearestRank("0.75")} then v end) as q3,
    min(v) as min_v, max(v) as max_v, count(*) as n
  from ordered
),
fences as (
  select *, (q3-q1) as iqr,
    q1 - ${mult}*(q3-q1) as lower_fence,
    q3 + ${mult}*(q3-q1) as upper_fence
  from quart
)`;
    const statsSelect =
`select ${quoteLiteral(col)} as column_name, n,
  round(${disp("min_v")},2) as min, round(${disp("q1")},2) as q1,
  round(${disp("median")},2) as median, round(${disp("q3")},2) as q3,
  round(${disp("max_v")},2) as max,
  round(${disp("lower_fence")},2) as lower_fence,
  round(${disp("upper_fence")},2) as upper_fence,
  (select count(*) from vals where v < lower_fence or v > upper_fence) as outliers,
  round(100.0 * (select count(*) from vals where v < lower_fence or v > upper_fence) / n, 2) as outlier_pct
from fences`;
    const score = log ? "log_iqrs_beyond_fence" : "iqrs_beyond_fence";
    const rowsSelect =
`select base.*,
  round(${disp("f.lower_fence")},2) as lower_fence, round(${disp("f.upper_fence")},2) as upper_fence,
  round((case when ${vb} > f.upper_fence then ${vb} - f.upper_fence
              else f.lower_fence - ${vb} end) / nullif(f.iqr,0), 2) as ${score}
from base cross join fences f
where ${numGuard(col, "base.")}${pos("base." + c)}
  and (${vb} < f.lower_fence or ${vb} > f.upper_fence)
order by ${score} desc
limit 200`;
    return {ctes, statsSelect, rowsSelect};
  };

  const MAD = (col) => {
    const c = quoteIdent(col);
    const K = "(3.5/0.6745)";
    const ctes =
`vals as materialized (select cast(${c} as real) as v from base where ${numGuard(col)}),
med as (select v as median from
  (select v, row_number() over (order by v) as rn, count(*) over () as n from vals)
  where rn = ${nearestRank("0.50")}),
dev as materialized (select abs(v - (select median from med)) as d from vals),
madc as (select d as mad from
  (select d, row_number() over (order by d) as rn, count(*) over () as n from dev)
  where rn = ${nearestRank("0.50")}),
params as (select (select median from med) as median, (select mad from madc) as mad)`;
    const statsSelect =
`select ${quoteLiteral(col)} as column_name, (select count(*) from vals) as n, round(median,2) as median, round(mad,2) as mad,
  round(median - ${K}*mad,2) as lower_fence, round(median + ${K}*mad,2) as upper_fence,
  (select count(*) from vals where abs(v-median) > ${K}*mad) as outliers,
  round(100.0 * (select count(*) from vals where abs(v-median) > ${K}*mad) / (select count(*) from vals), 2) as outlier_pct
from params`;
    const rowsSelect =
`select base.*, round(p.median,2) as median, round(p.mad,2) as mad,
  round(0.6745*(cast(base.${c} as real) - p.median) / nullif(p.mad,0), 2) as modified_z
from base cross join params p
where ${numGuard(col, "base.")} and abs(cast(base.${c} as real) - p.median) > ${K}*p.mad
order by abs(cast(base.${c} as real) - p.median) desc
limit 200`;
    return {ctes, statsSelect, rowsSelect};
  };

  const Z = (col, k) => {
    const c = quoteIdent(col);
    const ctes =
`vals as materialized (select cast(${c} as real) as v from base where ${numGuard(col)}),
stats as (select avg(v) as mean, avg(v*v) - avg(v)*avg(v) as variance,
  count(*) as n, min(v) as min_v, max(v) as max_v from vals)`;
    const statsSelect =
`select ${quoteLiteral(col)} as column_name, n, min_v as min, round(mean,2) as mean, round(sqrt(variance),2) as stddev,
  round(mean - ${k}*sqrt(variance),2) as lower_fence,
  round(mean + ${k}*sqrt(variance),2) as upper_fence, max_v as max,
  (select count(*) from vals where (v-mean)*(v-mean) > ${k * k}*variance) as outliers,
  round(100.0 * (select count(*) from vals where (v-mean)*(v-mean) > ${k * k}*variance) / n, 2) as outlier_pct
from stats`;
    const rowsSelect =
`select base.*, round(s.mean,2) as mean, round(sqrt(s.variance),2) as stddev,
  round((cast(base.${c} as real) - s.mean) / nullif(sqrt(s.variance),0), 2) as z_score
from base cross join stats s
where ${numGuard(col, "base.")}
  and (cast(base.${c} as real) - s.mean)*(cast(base.${c} as real) - s.mean) > ${k * k}*s.variance
order by abs(cast(base.${c} as real) - s.mean) desc
limit 200`;
    return {ctes, statsSelect, rowsSelect};
  };

  // Data-quality scan: one row per numeric column, ranked by how far the
  // most extreme value sits beyond its IQR fence (severity). Uses raw IQR
  // (not log) because the point is to surface garbage in the tail.
  const scanColBlock = (col) => {
    const c = quoteIdent(col);
    return (
`select ${quoteLiteral(col)} as column_name,
  max(nn) as n,
  max(case when rn = ${nearestRank("0.25", "nn")} then v end) as q1,
  max(case when rn = ${nearestRank("0.50", "nn")} then v end) as median,
  max(case when rn = ${nearestRank("0.75", "nn")} then v end) as q3,
  min(v) as min_value, max(v) as max_value
from (
  select cast(${c} as real) as v,
    row_number() over (order by cast(${c} as real)) as rn,
    count(*) over () as nn
  from base where ${numGuard(col)}
)`
    );
  };
  const buildScan = (columns, numeric) => {
    const nums = columns.filter((_, i) => numeric[i]);
    if (!nums.length) return null;
    const ctes = "col_stats as (\n" + nums.map(scanColBlock).join("\n  union all\n") + "\n)";
    const finalSelect =
`select column_name, n,
  round(min_value,2) as min, round(q1,2) as q1, round(median,2) as median,
  round(q3,2) as q3, round(max_value,2) as max,
  round(q3 + 1.5*(q3-q1),2) as upper_fence,
  round((max_value - (q3 + 1.5*(q3-q1))) / nullif(q3-q1,0), 2) as max_iqrs_beyond,
  round(max(
    coalesce((max_value - (q3 + 1.5*(q3-q1))) / nullif(q3-q1,0), 0.0),
    coalesce(((q1 - 1.5*(q3-q1)) - min_value) / nullif(q3-q1,0), 0.0),
    0.0), 2) as severity
from col_stats
where n is not null
order by severity desc`;
    return {ctes, finalSelect, count: nums.length};
  };

  const buildMethod = (col, value) => {
    const [kind, p] = value.split(":");
    const param = Number(p);
    if (kind === "iqr") return IQR(col, param, false);
    if (kind === "logiqr") return IQR(col, param, true);
    if (kind === "mad") return MAD(col);
    return Z(col, param);
  };

  // ---- chart: self-contained SVG box plot + jittered strip (no libraries) ----
  // A box plot is the native picture of the IQR method, so the chart always
  // uses quartile stats. For MAD / z-score selections it falls back to IQR 1.5x
  // fences (labelled as such); log10-IQR keeps its back-transformed fences.
  const chartMethodFor = (sel) => (/^(iqr|logiqr):/.test(sel) ? sel : "iqr:1.5");

  const fetchJson = async (sql) => {
    const res = await fetch(jsonUrl(sql), {
      credentials: "same-origin", headers: {Accept: "application/json"},
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error((data && data.error) || "Query failed");
    return data;
  };

  const fetchChartData = async (parent, col, methodValue) => {
    const method = chartMethodFor(methodValue);
    const {ctes, statsSelect, rowsSelect} = buildMethod(col, method);
    const statsData = await fetchJson(wrapCTE(parent, ctes, statsSelect));
    const s = {};
    (statsData.columns || []).forEach((name, i) => { s[name] = statsData.rows[0][i]; });

    // bulk strip points (inliers) come from the cached sample
    const {columns, numeric, rows} = await ensureColumns();
    const vSample = columns.indexOf(col);
    const bulk = rows.map((r) => Number(r[vSample])).filter(Number.isFinite);

    // pick id / label columns for the tooltip and click-through
    const textCols = columns.filter((_, i) => !numeric[i]);
    const idCol = columns.find((c) => /(^id$)|(_id$)/i.test(c))
      || columns.find((c) => /lsid$/i.test(c)) || null;
    const labelCol = textCols.find((c) => /(label|name|title)/i.test(c))
      || textCols.find((c) => c !== idCol) || null;

    // full outlier rows (base.* + fences + score), most-extreme first
    const outData = await fetchJson(wrapCTE(parent, ctes, rowsSelect));
    const rc = outData.columns || [];
    const vIdx = rc.indexOf(col);
    const scoreName = rc.find((c) =>
      /^(iqrs_beyond_fence|log_iqrs_beyond_fence|z_score|modified_z)$/.test(c));
    const sIdx = scoreName ? rc.indexOf(scoreName) : rc.length - 1;
    const idIdx = idCol ? rc.indexOf(idCol) : -1;
    const lblIdx = labelCol ? rc.indexOf(labelCol) : -1;

    const outliers = (outData.rows || []).map((r) => {
      const value = Number(r[vIdx]);
      const tip = [];
      if (lblIdx >= 0 && r[lblIdx] != null) tip.push(String(r[lblIdx]));
      if (idIdx >= 0 && r[idIdx] != null) tip.push(`${idCol}: ${r[idIdx]}`);
      tip.push(`${col} = ${fmtNum(value)}`);
      if (scoreName) tip.push(`${scoreName}: ${fmtNum(r[sIdx])}`);
      // click-through: open a Datasette query isolating this record
      const useId = idIdx >= 0 && r[idIdx] != null;
      const raw = useId ? r[idIdx] : value;
      const lit = typeof raw === "number" ? raw : `'${String(raw).replaceAll("'", "''")}'`;
      const sql = `select * from (\n${parent}\n)\nwhere ${quoteIdent(useId ? idCol : col)} = ${lit}`;
      const href = databasePath + "?sql=" + encodeURIComponent(sql);
      return {value, tip: tip.join("\n"), href};
    }).filter((o) => Number.isFinite(o.value));

    return {col, method, stats: s, bulk, outliers, forceLog: method.startsWith("logiqr")};
  };

  const escapeAttr = (s) => String(s)
    .replace(/&/g, "&amp;").replace(/"/g, "&quot;")
    .replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\n/g, "&#10;");
  const fmtNum = (v) => {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return "–";
    v = Number(v);
    const a = Math.abs(v);
    if (a !== 0 && (a >= 100000 || a < 0.001)) return v.toExponential(1);
    if (a >= 1000) return Math.round(v).toLocaleString();
    return String(Math.round(v * 100) / 100);
  };
  const logTicks = (dmin, dmax) => {
    const ticks = [];
    for (let e = Math.ceil(Math.log10(dmin)); e <= Math.floor(Math.log10(dmax)); e++) {
      ticks.push(Math.pow(10, e));
    }
    return ticks.length ? ticks : [dmin, dmax];
  };

  const renderChart = (container, data, log) => {
    const s = data.stats;
    const min = Number(s.min), max = Number(s.max);
    const q1 = Number(s.q1), med = Number(s.median), q3 = Number(s.q3);
    const lo = Number(s.lower_fence), hi = Number(s.upper_fence);
    const canLog = min > 0;
    const useLog = log && canLog;

    const W = 540, H = 168, M = {l: 12, r: 14};
    const plotW = W - M.l - M.r;
    const boxY = 30, boxH = 26, cy = boxY + boxH / 2;
    const stripY = boxY + boxH + 10, stripH = 46;
    let dmin = min, dmax = max;
    if (dmin === dmax) { dmin -= 0.5; dmax += 0.5; }
    const tr = (v) => (useLog ? Math.log10(v) : v);
    const a = tr(dmin), b = tr(dmax), span = (b - a) || 1;
    const clamp = (v) => Math.min(Math.max(v, dmin), dmax);
    const X = (v) => M.l + (tr(clamp(v)) - a) / span * plotW;

    const wl = Math.max(lo, min), wh = Math.min(hi, max);
    const p = [];
    p.push(`<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" style="max-width:100%;font:11px sans-serif">`);
    p.push(`<text x="${M.l}" y="15" font-weight="bold">${data.col} — box &amp; strip (${data.method}${useLog ? ", log10" : ""})</text>`);
    p.push(`<text x="${W - M.r}" y="15" text-anchor="end" fill="#555">n=${s.n} · outliers=${s.outliers} (${s.outlier_pct}%)</text>`);
    // fences (dashed)
    [lo, hi].forEach((f) => {
      if (useLog && f <= 0) return;
      const x = X(f);
      p.push(`<line x1="${x}" y1="${boxY - 4}" x2="${x}" y2="${stripY + stripH}" stroke="#e0208a" stroke-dasharray="3 3" stroke-width="1" opacity="0.55"/>`);
    });
    // whiskers + caps
    p.push(`<line x1="${X(wl)}" y1="${cy}" x2="${X(wh)}" y2="${cy}" stroke="#555"/>`);
    [wl, wh].forEach((w) => p.push(`<line x1="${X(w)}" y1="${boxY + 3}" x2="${X(w)}" y2="${boxY + boxH - 3}" stroke="#555"/>`));
    // box + median
    p.push(`<rect x="${X(q1)}" y="${boxY}" width="${Math.max(1, X(q3) - X(q1))}" height="${boxH}" fill="#cfe0f7" stroke="#37629e"/>`);
    p.push(`<line x1="${X(med)}" y1="${boxY}" x2="${X(med)}" y2="${boxY + boxH}" stroke="#37629e" stroke-width="2"/>`);
    // strip: inlier sample (gray), then identity-carrying outliers (red)
    const jitterY = () => (stripY + 4 + Math.random() * (stripH - 8)).toFixed(1);
    data.bulk.forEach((v) => {
      if ((useLog && v <= 0) || v < lo || v > hi) return;  // outliers drawn below
      p.push(`<circle cx="${X(v).toFixed(1)}" cy="${jitterY()}" r="2" fill="#8aa0bd" opacity="0.45"/>`);
    });
    data.outliers.forEach((o) => {
      if (useLog && o.value <= 0) return;
      p.push(`<circle class="ol-pt" cx="${X(o.value).toFixed(1)}" cy="${jitterY()}" r="3" ` +
        `fill="#d9480f" opacity="0.9" data-tip="${escapeAttr(o.tip)}" data-href="${escapeAttr(o.href)}"/>`);
    });
    // axis
    const axisY = stripY + stripH + 6;
    p.push(`<line x1="${M.l}" y1="${axisY}" x2="${W - M.r}" y2="${axisY}" stroke="#bbb"/>`);
    (useLog ? logTicks(dmin, dmax) : [dmin, (dmin + dmax) / 2, dmax]).forEach((tk) => {
      const x = X(tk);
      p.push(`<line x1="${x}" y1="${axisY}" x2="${x}" y2="${axisY + 4}" stroke="#bbb"/>`);
      p.push(`<text x="${x}" y="${axisY + 15}" text-anchor="middle" fill="#555">${fmtNum(tk)}</text>`);
    });
    p.push(`</svg>`);
    if (log && !canLog) {
      p.push(`<div style="font-size:0.8rem;color:#a00">Log scale unavailable (values &le; 0).</div>`);
    }
    container.innerHTML = p.join("");
  };

  // ---- UI ----
  const box = document.createElement("div");
  box.className = "outliers-box";
  const h = document.createElement("h3");
  h.textContent = "Outlier analysis";
  const hint = document.createElement("p");
  hint.className = "outliers-hint";
  hint.innerHTML =
    "Find statistical outliers in a numeric column of the query results above. " +
    "Builds SQL you can review, then press Datasette's Run button.";
  box.append(h, hint);

  const row = document.createElement("div");
  row.className = "outliers-row";
  const label = document.createElement("label");
  label.textContent = "Column:";

  const colSelect = document.createElement("select");
  const ph = document.createElement("option");
  ph.value = ""; ph.textContent = "Loading columns…";
  colSelect.appendChild(ph);

  const methodSelect = document.createElement("select");
  [
    ["iqr:1.5", "IQR fences (1.5×)"],
    ["iqr:3", "IQR fences (3× extreme)"],
    ["logiqr:1.5", "IQR on log10 (skewed data)"],
    ["mad:3.5", "MAD / modified z (robust)"],
    ["z:2", "Z-score (2σ)"],
    ["z:3", "Z-score (3σ)"],
  ].forEach(([v, t]) => {
    const o = document.createElement("option");
    o.value = v; o.textContent = t;
    methodSelect.appendChild(o);
  });

  const statsBtn = document.createElement("button");
  statsBtn.type = "button"; statsBtn.textContent = "Outlier stats";
  const rowsBtn = document.createElement("button");
  rowsBtn.type = "button"; rowsBtn.className = "secondary"; rowsBtn.textContent = "Show outlier rows";

  const scanBtn = document.createElement("button");
  scanBtn.type = "button"; scanBtn.className = "secondary";
  scanBtn.textContent = "Scan all numeric columns";
  scanBtn.title = "Rank every numeric column by how extreme its worst value is (IQR fences)";

  const message = document.createElement("p");
  message.className = "outliers-message";
  const say = (t) => { message.textContent = t; };

  // Chart controls + container (second row).
  const chartRow = document.createElement("div");
  chartRow.className = "outliers-row";
  const chartBtn = document.createElement("button");
  chartBtn.type = "button"; chartBtn.className = "secondary"; chartBtn.textContent = "Show chart";
  const logLabel = document.createElement("label");
  logLabel.style.fontWeight = "normal"; logLabel.style.fontSize = "0.85rem";
  const logToggle = document.createElement("input");
  logToggle.type = "checkbox";
  logLabel.append(logToggle, document.createTextNode(" log scale"));
  chartRow.append(chartBtn, logLabel);
  const chartBox = document.createElement("div");
  chartBox.className = "outliers-chart";
  const chartSvg = document.createElement("div");
  const chartTip = document.createElement("div");
  chartTip.className = "outliers-tip"; chartTip.hidden = true;
  chartBox.append(chartSvg, chartTip);

  // Outlier-point tooltip + click-through, via delegation so it survives the
  // innerHTML re-render when the chart or log scale changes.
  const isPoint = (el) => el && el.classList && el.classList.contains("ol-pt");
  chartBox.addEventListener("mouseover", (e) => {
    if (isPoint(e.target)) { chartTip.textContent = e.target.dataset.tip || ""; chartTip.hidden = false; }
  });
  chartBox.addEventListener("mousemove", (e) => {
    if (chartTip.hidden) return;
    const r = chartBox.getBoundingClientRect();
    let x = e.clientX - r.left + 12;
    if (x + chartTip.offsetWidth > r.width) x = e.clientX - r.left - chartTip.offsetWidth - 12;
    chartTip.style.left = Math.max(2, x) + "px";
    chartTip.style.top = (e.clientY - r.top + 12) + "px";
  });
  chartBox.addEventListener("mouseout", (e) => { if (isPoint(e.target)) chartTip.hidden = true; });
  chartBox.addEventListener("click", (e) => {
    if (isPoint(e.target) && e.target.dataset.href) window.location.href = e.target.dataset.href;
  });

  row.append(label, colSelect, methodSelect, statsBtn, rowsBtn, scanBtn);
  box.append(row, chartRow, message, chartBox);
  const controls = sqlForm.querySelector("p:last-of-type") || sqlForm;
  controls.insertAdjacentElement("afterend", box);

  // Populate the column dropdown from the current query's numeric columns.
  // `quiet` (used for the load-on-open and edit refreshes) suppresses status
  // messages and leaves the dropdown untouched on error. A generation counter
  // ensures a slow earlier fetch can't overwrite a newer one.
  let loadGen = 0;
  const loadColumns = async (quiet) => {
    const gen = ++loadGen;
    try {
      const {columns, numeric} = await ensureColumns();
      if (gen !== loadGen) return;
      const nums = columns.filter((_, i) => numeric[i]);
      const prev = colSelect.value;
      colSelect.replaceChildren();
      const first = document.createElement("option");
      first.value = "";
      first.textContent = nums.length ? "Choose a numeric column…" : "No numeric columns found";
      colSelect.appendChild(first);
      nums.forEach((col) => {
        const o = document.createElement("option");
        o.value = col; o.textContent = col;
        colSelect.appendChild(o);
      });
      if (nums.includes(prev)) colSelect.value = prev;   // keep the user's choice
      else if (nums.length === 1) colSelect.value = nums[0];  // unambiguous
      if (!quiet) say(`Found ${nums.length} numeric column(s).`);
    } catch (e) {
      if (gen !== loadGen) return;
      if (!quiet) say(e.message);
      // quiet: leave the placeholder in place
    }
  };
  // Manual retry if the load-on-open failed; refresh (debounced) as you edit.
  colSelect.addEventListener("focus", () => loadColumns(false));
  let editTimer;
  const onEdit = () => {
    clearTimeout(editTimer);
    editTimer = setTimeout(() => loadColumns(true), 400);
  };
  // CodeMirror may initialise after this script runs, so bind to it as soon as
  // it appears (typing there doesn't fire the raw textarea's input event).
  sqlEditor.addEventListener("input", onEdit);
  let cmTries = 0;
  const bindCodeMirror = () => {
    const w = sqlEditor.nextElementSibling;
    if (w && w.CodeMirror) { w.CodeMirror.on("change", onEdit); return; }
    if (++cmTries <= 25) setTimeout(bindCodeMirror, 200);
  };
  bindCodeMirror();
  loadColumns(true);   // pre-populate on page load

  const run = async (wantRows) => {
    const parent = currentParent();
    if (!parent) { say("The SQL editor is empty."); return; }
    if (!colSelect.value) { await loadColumns(true); say("Pick a numeric column, then try again."); return; }
    const col = colSelect.value;
    const {ctes, statsSelect, rowsSelect} = buildMethod(col, methodSelect.value);
    setSql(wrapCTE(parent, ctes, wantRows ? rowsSelect : statsSelect));
    const label = methodSelect.options[methodSelect.selectedIndex].textContent;
    say(wantRows
      ? `Outlier rows for ${col} — ${label}, most extreme first, top 200. Press Run.`
      : `Outlier stats for ${col} — ${label}. Press Run.`);
  };
  statsBtn.addEventListener("click", () => run(false));
  rowsBtn.addEventListener("click", () => run(true));

  let lastChart = null;
  chartBtn.addEventListener("click", async () => {
    const parent = currentParent();
    if (!parent) { say("The SQL editor is empty."); return; }
    if (!colSelect.value) { await loadColumns(true); say("Pick a numeric column, then Show chart."); return; }
    say("Building chart…");
    chartBtn.disabled = true;
    try {
      lastChart = await fetchChartData(parent, colSelect.value, methodSelect.value);
      if (lastChart.forceLog) logToggle.checked = true;
      renderChart(chartSvg, lastChart, logToggle.checked);
      say(`Chart for ${lastChart.col} (${lastChart.method}). Toggle log scale as needed.`);
    } catch (e) { say(e.message); } finally { chartBtn.disabled = false; }
  });
  logToggle.addEventListener("change", () => {
    if (lastChart) renderChart(chartSvg, lastChart, logToggle.checked);
  });

  scanBtn.addEventListener("click", async () => {
    say("Reading columns and inferring types…");
    scanBtn.disabled = true;
    try {
      const {parent, columns, numeric} = await ensureColumns();
      const built = buildScan(columns, numeric);
      if (!built) { say("No numeric columns found to scan."); return; }
      setSql(wrapCTE(parent, built.ctes, built.finalSelect));
      say(`Scanning ${built.count} numeric column(s), worst offenders first. Press Run.`);
    } catch (e) { say(e.message); } finally { scanBtn.disabled = false; }
  });
})();
"""


@hookimpl
def extra_body_script(view_name):
    # database/query pages render the SQL editor (full panel); table pages get
    # a launcher link into the SQL page. The script picks the right one.
    if view_name not in {"database", "query", "table"}:
        return None
    return SCRIPT
