import unittest
import sqlite3
import tempfile
from pathlib import Path

from datasette.app import Datasette
from datasette import plugins

import datasette_outliers
from datasette_outliers import SCRIPT, extra_body_script


class ScriptTests(unittest.TestCase):
    def test_script_contains_each_method(self):
        for token in ("iqr:1.5", "iqr:3", "logiqr:1.5", "mad:3.5", "z:2", "z:3"):
            self.assertIn(token, SCRIPT)

    def test_script_contains_core_machinery(self):
        # numeric guard, materialized wrap, and the unwrap that prevents
        # re-wrapping our own generated SQL
        self.assertIn("with base as materialized", SCRIPT)
        self.assertIn("not glob '*[^0-9.eE+-]*'", SCRIPT)
        self.assertIn("unwrapParent", SCRIPT)
        self.assertIn("row_number() over (order by", SCRIPT)

    def test_stats_output_leads_with_column_name(self):
        self.assertIn("as column_name", SCRIPT)

    def test_script_has_table_launcher(self):
        self.assertIn("Analyse this table for outliers", SCRIPT)

    def test_has_box_and_strip_chart(self):
        # self-contained SVG chart with a log-scale toggle, no external library
        self.assertIn("renderChart", SCRIPT)
        self.assertIn("Show chart", SCRIPT)
        self.assertIn("log scale", SCRIPT)
        self.assertIn("<svg", SCRIPT)
        self.assertNotIn("vega", SCRIPT.lower())
        self.assertNotIn("cdn", SCRIPT.lower())

    def test_chart_points_are_interactive(self):
        # outlier points carry a tooltip and a click-through link
        self.assertIn("data-tip", SCRIPT)
        self.assertIn("data-href", SCRIPT)
        self.assertIn("ol-pt", SCRIPT)
        self.assertIn("window.location.href", SCRIPT)

    def test_column_dropdown_prepopulates(self):
        # loaded on page open (not only on click) and rebound to CodeMirror so
        # it refreshes as the query changes
        self.assertIn("loadColumns(true)", SCRIPT)
        self.assertIn("bindCodeMirror", SCRIPT)
        self.assertNotIn("Open to load", SCRIPT)

    def test_enabled_on_editor_and_table_pages(self):
        self.assertEqual(SCRIPT, extra_body_script("database"))
        self.assertEqual(SCRIPT, extra_body_script("query"))
        self.assertEqual(SCRIPT, extra_body_script("table"))

    def test_disabled_elsewhere(self):
        self.assertIsNone(extra_body_script("index"))
        self.assertIsNone(extra_body_script("row"))


class DatasetteRenderTests(unittest.IsolatedAsyncioTestCase):
    plugin_name = "datasette-outliers-test"

    async def asyncSetUp(self):
        self.registered_plugin = not plugins.pm.is_registered(datasette_outliers)
        if self.registered_plugin:
            plugins.pm.register(datasette_outliers, name=self.plugin_name)

        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "fixtures.db"
        connection = sqlite3.connect(self.db_path)
        connection.execute("create table demo (id integer primary key, value integer)")
        connection.executemany(
            "insert into demo (value) values (?)",
            [(v,) for v in [1, 2, 2, 3, 3, 3, 4, 5, 999]],
        )
        connection.commit()
        connection.close()

        self.ds = Datasette([str(self.db_path)])

    async def asyncTearDown(self):
        if self.registered_plugin:
            plugins.pm.unregister(name=self.plugin_name)
        for database in self.ds.databases.values():
            database.close()
        self.tempdir.cleanup()

    async def test_panel_injected_on_sql_query_page(self):
        response = await self.ds.client.get("/fixtures?sql=select+*+from+demo")
        self.assertEqual(200, response.status_code)
        self.assertIn("outliers-box", response.text)

    async def test_panel_injected_on_database_page(self):
        response = await self.ds.client.get("/fixtures")
        self.assertEqual(200, response.status_code)
        self.assertIn("outliers-box", response.text)

    async def test_launcher_injected_on_table_page(self):
        response = await self.ds.client.get("/fixtures/demo")
        self.assertEqual(200, response.status_code)
        self.assertIn("Analyse this table for outliers", response.text)

    async def test_not_injected_on_index_page(self):
        response = await self.ds.client.get("/")
        self.assertEqual(200, response.status_code)
        self.assertNotIn("outliers-box", response.text)

    async def test_generated_iqr_sql_is_valid_sqlite(self):
        # A representative generated query (the shape the plugin builds for
        # IQR 1.5x stats) must be valid SQLite against a real table.
        sql = (
            "with base as materialized (select * from demo), "
            "vals as materialized (select cast(\"value\" as real) as v from base "
            "where \"value\" is not null), "
            "ordered as (select v, row_number() over (order by v) as rn, "
            "count(*) over () as n from vals), "
            "quart as (select "
            "max(case when rn = cast(round(0.25*(n-1)) as int)+1 then v end) as q1, "
            "max(case when rn = cast(round(0.75*(n-1)) as int)+1 then v end) as q3, "
            "count(*) as n from ordered), "
            "fences as (select q1, q3, (q3-q1) as iqr, "
            "q1 - 1.5*(q3-q1) as lower_fence, q3 + 1.5*(q3-q1) as upper_fence from quart) "
            "select 'value' as column_name, "
            "(select count(*) from vals where v < lower_fence or v > upper_fence) as outliers "
            "from fences"
        )
        response = await self.ds.client.get(
            "/fixtures.json", params={"sql": sql, "_shape": "array"}
        )
        self.assertEqual(200, response.status_code, response.text)
        rows = response.json()
        self.assertEqual("value", rows[0]["column_name"])
        self.assertEqual(1, rows[0]["outliers"])  # the 999 value


if __name__ == "__main__":
    unittest.main()
