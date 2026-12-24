import gzip
import importlib.util
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unicodedata import normalize

from catalog_query import match_expression


class CatalogQuery(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.execute("""
            create virtual table words using fts5(title,author,
                tokenize='unicode61 remove_diacritics 2',detail=column,columnsize=0)
        """)
        self.db.executemany(
            "insert into words(title,author) values(?,?)",
            [
                ("Война и мир", "Лев Толстой"),
                ("Война и мир", "Другой автор"),
                ("Les Misérables", "Victor Hugo"),
                ("Список растении\u0306", "Иваницкии\u0306"),
            ],
        )

    def hits(self, q="", title="", author=""):
        expr = match_expression(q, title, author)
        rows = self.db.execute(
            "select rowid from words where words match ? order by rowid", (expr,)
        )
        return [r[0] for r in rows]

    def test_decomposed_words(self):
        self.assertEqual(self.hits(normalize("NFD", "Les Misérables")), [3])
        self.assertEqual(self.hits(author="Толстои\u0306"), [1])
        self.assertEqual(self.hits(title="Вои\u0306н*"), [1, 2])

    def test_keep_field_and_boolean_constraints(self):
        self.assertEqual(self.hits(title="Вои\u0306на", author="Толстои\u0306"), [1])
        self.assertEqual(self.hits("missing", title="Вои\u0306на"), [])
        self.assertEqual(self.hits(author="Вои\u0306на"), [])

    def test_existing_index_still_matches_original_spelling(self):
        self.assertEqual(
            self.hits(title="растении\u0306", author="Иваницкии\u0306"), [4]
        )
        self.assertEqual(self.hits(title="растении\u0306", author="Hugo"), [])

    def test_literal_terms_and_limits(self):
        self.assertEqual(
            match_expression("OR ---", "A_b*", ""), '"OR" AND title:"A" AND title:"b"*'
        )
        self.assertEqual(match_expression("---", "", "\u0301"), "")
        self.assertEqual(
            match_expression("a " * 20 + "b", "", ""), " AND ".join(['"a"'] * 20)
        )
        self.assertEqual(match_expression(" " * 256 + "a", "", ""), "")


@unittest.skipUnless(importlib.util.find_spec("duckdb"), "Build requires DuckDB")
class StarterCatalog(unittest.TestCase):
    def test_build_normalizes_title_and_author(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "source.json").write_text('{"siblings":[]}')
            with gzip.open(root / "gutenberg.csv.gz", "wt", encoding="utf-8") as f:
                f.write("Text#,Type,Title,Authors,Language\n")
                f.write(normalize("NFD", "1,Text,Война и мир,Лев Толстой,ru\n"))
            subprocess.run(
                [sys.executable, Path(__file__).resolve().with_name("build.py")],
                cwd=root,
                check=True,
                stdout=subprocess.PIPE,
            )
            with closing(sqlite3.connect(root / "swarmholler.db")) as db:
                expr = match_expression("", "Война", "Толстой")
                rows = db.execute("select rowid from words where words match ?", (expr,))
                self.assertEqual(rows.fetchall(), [(1,)])
