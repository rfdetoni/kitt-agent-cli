import sqlite3
import threading
from kitt.index.knowledge_graph import query_graph
from kitt.index.schema import INDEX_SCHEMA_SQL

class Index:
    def __init__(self):
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(":memory:")
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(INDEX_SCHEMA_SQL)
        for n,p in enumerate(["a.py","b.py","c.py",".hidden/x.py"],1):
            self._conn.execute("INSERT INTO files(file_id,path,language,size_bytes,mtime_ns,content_hash,parser_version,indexed_at) VALUES(?,?,?,0,0,'x','1','now')",(n,p,"python"))
            self._conn.execute("INSERT INTO symbols(file_id,name,kind,start_line,end_line,symbol_hash) VALUES(?,?,'function',1,1,'x')",(n,p.split(".")[0]))
        for a,b in [(1,2),(2,3),(4,3)]:
            self._conn.execute("INSERT INTO edges VALUES(?,?,'call',1)",(a,b))
        self._conn.execute("INSERT INTO refs(file_id,target_name,kind,line) VALUES(1,'b','call',7)")
    def ready_stats(self):
        return {"generation":1,"state":"READY","freshness":"now"}

def test_path_and_impact():
    index=Index()
    path=query_graph(index,{"action":"path","source":"a.py","target":"c.py"})
    assert path["path"]==["a.py","b.py","c.py"]
    assert path["edges"][0]["confidence"]=="INFERRED"
    assert path["edges"][0]["evidence"]["line"]==7
    impact=query_graph(index,{"action":"affected","query":"c.py"})
    assert set(impact["distances"])=={"a.py","b.py","c.py"}
    assert query_graph(index,{"action":"stats"})["files"]==3
    index._conn.close()

def test_communities_and_missing_path():
    index=Index()
    result=query_graph(index,{"action":"communities"})
    assert result["community_count"]==1
    assert result["communities"][0]["size"]==3
    assert query_graph(index,{"action":"path","source":"c.py","target":"a.py"})["status"]=="not_found_within_bounds"
    index._conn.close()

def test_argument_limits():
    import pytest
    with pytest.raises(ValueError):
        query_graph(Index(),{"action":"query","query":"a","limit":1000})
