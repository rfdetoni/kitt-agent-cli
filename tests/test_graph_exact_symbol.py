import sqlite3
import threading
import unittest
from types import SimpleNamespace

from kitt.index.knowledge_graph import query_graph


class ExactSymbolGraphTests(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE files(file_id INTEGER, path TEXT);
            CREATE TABLE symbols(file_id INTEGER, name TEXT, qualified_name TEXT,
                                 kind TEXT, start_line INTEGER, end_line INTEGER);
            CREATE TABLE refs(file_id INTEGER, target_name TEXT, kind TEXT, line INTEGER);
            INSERT INTO files VALUES(1,'a.py'),(2,'b.py'),(3,'.private/a.py');
            INSERT INTO symbols VALUES(1,'run','A.run','method',2,8),
                                      (2,'run','B.run','method',2,9);
            INSERT INTO refs VALUES(2,'A.run','call',5),(1,'helper','call',4),
                                   (3,'A.run','call',2);
        """)
        self.addCleanup(db.close)
        self.index = SimpleNamespace(_conn=db, _lock=threading.RLock(),
                                     ready_stats=lambda: {"generation": 1, "state": "READY"})

    def test_qualified_symbol_and_visible_references(self):
        result = query_graph(self.index, {"action": "symbol", "query": "A.run"})
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["definitions"][0]["path"], "a.py")
        self.assertEqual([r["path"] for r in result["incoming_references"]], ["b.py"])
        self.assertEqual(result["references_in_symbol_range"][0]["target_name"], "helper")

    def test_ambiguous_symbol_does_not_invent_target(self):
        result = query_graph(self.index, {"action": "symbol", "query": "run"})
        self.assertEqual(result["status"], "missing_or_ambiguous")
        self.assertEqual(len(result["definitions"]), 2)
        self.assertNotIn("incoming_references", result)
