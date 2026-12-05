"""Armazenamento do Nexo: tarefas, eventos (auditoria), aprovações, memória, políticas, snapshots, agendamentos."""
import json
import re
import sqlite3
import threading
import time
import uuid

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, parent_id TEXT, title TEXT, goal TEXT, origin TEXT,
  status TEXT, result TEXT, steps INTEGER DEFAULT 0,
  messages TEXT DEFAULT '[]', pending TEXT DEFAULT '[]', skills TEXT DEFAULT '[]',
  created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, task_id TEXT, kind TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS ev_task ON events(task_id);
CREATE TABLE IF NOT EXISTS approvals(
  id TEXT PRIMARY KEY, task_id TEXT, call_id TEXT, tool TEXT, args TEXT, risk TEXT,
  status TEXT, created_at REAL, decided_at REAL);
CREATE TABLE IF NOT EXISTS memory(
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, tags TEXT, source TEXT, created_at REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(text, tags, content='memory', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory BEGIN
  INSERT INTO memory_fts(rowid, text, tags) VALUES (new.id, new.text, new.tags); END;
CREATE TRIGGER IF NOT EXISTS memory_ad AFTER DELETE ON memory BEGIN
  INSERT INTO memory_fts(memory_fts, rowid, text, tags) VALUES ('delete', old.id, old.text, old.tags); END;
CREATE TABLE IF NOT EXISTS policies(tool TEXT PRIMARY KEY, rule TEXT);
CREATE TABLE IF NOT EXISTS snapshots(
  id TEXT PRIMARY KEY, task_id TEXT, path TEXT, backup TEXT, existed INTEGER, ts REAL, restored INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS schedules(
  id TEXT PRIMARY KEY, goal TEXT, every_minutes INTEGER, next_run REAL, enabled INTEGER DEFAULT 1, created_at REAL);
"""

TASK_JSON = ("messages", "pending", "skills")


def new_id():
    return uuid.uuid4().hex[:12]


class DB:
    def __init__(self, path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

    # ---------- tarefas ----------
    def create_task(self, goal, origin="user", parent_id=None):
        tid = new_id()
        now = time.time()
        title = goal.strip().split("\n")[0][:90]
        self.x("INSERT INTO tasks(id,parent_id,title,goal,origin,status,messages,created_at,updated_at) "
               "VALUES(?,?,?,?,?,?,?,?,?)",
               (tid, parent_id, title, goal, origin, "queued",
                json.dumps([{"role": "user", "content": goal}], ensure_ascii=False), now, now))
        return self.get_task(tid)

    def get_task(self, tid):
        rows = self.q("SELECT * FROM tasks WHERE id=?", (tid,))
        if not rows:
            return None
        t = rows[0]
        for k in TASK_JSON:
            t[k] = json.loads(t[k] or "[]")
        return t

    def save_task(self, t):
        t["updated_at"] = time.time()
        self.x("UPDATE tasks SET status=?,result=?,steps=?,messages=?,pending=?,skills=?,updated_at=? WHERE id=?",
               (t["status"], t.get("result"), t.get("steps", 0),
                json.dumps(t["messages"], ensure_ascii=False), json.dumps(t["pending"], ensure_ascii=False),
                json.dumps(t["skills"], ensure_ascii=False), t["updated_at"], t["id"]))

    def set_status(self, tid, status, result=None):
        if result is None:
            self.x("UPDATE tasks SET status=?,updated_at=? WHERE id=?", (status, time.time(), tid))
        else:
            self.x("UPDATE tasks SET status=?,result=?,updated_at=? WHERE id=?", (status, result, time.time(), tid))

    def list_tasks(self, limit=100):
        return self.q("SELECT id,parent_id,title,origin,status,result,steps,created_at,updated_at "
                      "FROM tasks ORDER BY updated_at DESC LIMIT ?", (limit,))

    # ---------- eventos ----------
    def add_event(self, kind, data, task_id=None):
        ts = time.time()
        eid = self.x("INSERT INTO events(ts,task_id,kind,data) VALUES(?,?,?,?)",
                     (ts, task_id, kind, json.dumps(data, ensure_ascii=False, default=str)))
        return {"id": eid, "ts": ts, "task_id": task_id, "kind": kind, "data": data}

    def events(self, task_id=None, limit=200):
        if task_id:
            rows = self.q("SELECT * FROM events WHERE task_id=? ORDER BY id ASC LIMIT ?", (task_id, limit))
        else:
            rows = self.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows

    # ---------- aprovações ----------
    def create_approval(self, task_id, call, risk):
        aid = new_id()
        self.x("INSERT INTO approvals(id,task_id,call_id,tool,args,risk,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
               (aid, task_id, call["id"], call["name"], json.dumps(call.get("args", {}), ensure_ascii=False),
                risk, "pending", time.time()))
        return self.get_approval(aid)

    def get_approval(self, aid):
        rows = self.q("SELECT * FROM approvals WHERE id=?", (aid,))
        if rows:
            rows[0]["args"] = json.loads(rows[0]["args"])
        return rows[0] if rows else None

    def approval_for_call(self, task_id, call_id):
        rows = self.q("SELECT * FROM approvals WHERE task_id=? AND call_id=? ORDER BY created_at DESC LIMIT 1",
                      (task_id, call_id))
        return rows[0] if rows else None

    def approvals(self, status="pending"):
        rows = self.q("SELECT a.*, t.title AS task_title FROM approvals a LEFT JOIN tasks t ON t.id=a.task_id "
                      "WHERE a.status=? ORDER BY a.created_at DESC", (status,))
        for r in rows:
            r["args"] = json.loads(r["args"])
        return rows

    def decide_approval(self, aid, approved):
        self.x("UPDATE approvals SET status=?,decided_at=? WHERE id=?",
               ("approved" if approved else "denied", time.time(), aid))

    # ---------- memória ----------
    def remember(self, text, tags="", source="user"):
        return self.x("INSERT INTO memory(text,tags,source,created_at) VALUES(?,?,?,?)",
                      (text.strip(), tags or "", source, time.time()))

    def recall(self, query="", limit=8):
        words = [w for w in re.findall(r"\w+", query or "", re.UNICODE) if len(w) > 2]
        if not words:
            return self.q("SELECT * FROM memory ORDER BY id DESC LIMIT ?", (limit,))
        fts = " OR ".join('"%s"' % w.replace('"', "") for w in words[:20])
        try:
            return self.q("SELECT m.* FROM memory_fts f JOIN memory m ON m.id=f.rowid "
                          "WHERE memory_fts MATCH ? ORDER BY rank LIMIT ?", (fts, limit))
        except sqlite3.OperationalError:
            return []

    def forget(self, mid):
        self.x("DELETE FROM memory WHERE id=?", (mid,))

    # ---------- políticas ----------
    def policies(self):
        return {r["tool"]: r["rule"] for r in self.q("SELECT * FROM policies")}

    def set_policy(self, tool, rule):
        if rule in (None, "", "default"):
            self.x("DELETE FROM policies WHERE tool=?", (tool,))
        else:
            self.x("INSERT INTO policies(tool,rule) VALUES(?,?) ON CONFLICT(tool) DO UPDATE SET rule=excluded.rule",
                   (tool, rule))

    # ---------- snapshots ----------
    def add_snapshot(self, task_id, path, backup, existed):
        sid = new_id()
        self.x("INSERT INTO snapshots(id,task_id,path,backup,existed,ts) VALUES(?,?,?,?,?,?)",
               (sid, task_id, path, backup, int(existed), time.time()))
        return sid

    def snapshots(self, task_id=None):
        if task_id:
            return self.q("SELECT * FROM snapshots WHERE task_id=? ORDER BY ts DESC", (task_id,))
        return self.q("SELECT * FROM snapshots ORDER BY ts DESC LIMIT 200")

    # ---------- agendamentos ----------
    def add_schedule(self, goal, every_minutes):
        sid = new_id()
        now = time.time()
        self.x("INSERT INTO schedules(id,goal,every_minutes,next_run,enabled,created_at) VALUES(?,?,?,?,1,?)",
               (sid, goal, int(every_minutes), now + int(every_minutes) * 60, now))
        return sid

    def schedules(self):
        return self.q("SELECT * FROM schedules ORDER BY created_at DESC")
