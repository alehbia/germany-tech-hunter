import os
import sqlite3
import time
import json
from decimal import Decimal
from pathlib import Path
from contextlib import contextmanager

DB=os.getenv("OFFER_DB",str(Path(__file__).with_name("offers.db")))

@contextmanager
def connection():
    db=sqlite3.connect(DB,timeout=15)
    try:
        db.row_factory=sqlite3.Row
        with db:
            yield db
    finally:
        db.close()

def init():
    with connection() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sources(url TEXT PRIMARY KEY,etag TEXT,modified TEXT,next_at INTEGER NOT NULL DEFAULT 0,status TEXT NOT NULL DEFAULT '',last_count INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS offers(id TEXT PRIMARY KEY,published INTEGER NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',created INTEGER NOT NULL);
        """)

def get(key,default=""):
    with connection() as db:
        row=db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

def set(key,value):
    with connection() as db:
        db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(key,str(value)))

def source(url):
    with connection() as db:
        row=db.execute("SELECT * FROM sources WHERE url=?", (url,)).fetchone()
        return dict(row) if row else {"etag":"","modified":"","next_at":0,"status":"ещё не проверен","last_count":0}

def save_source(url,etag,modified,next_at,status,count):
    with connection() as db:
        db.execute("INSERT INTO sources VALUES (?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET etag=excluded.etag,modified=excluded.modified,next_at=excluded.next_at,status=excluded.status,last_count=excluded.last_count",(url,etag,modified,next_at,status,count))

def enqueue(offer,now=None):
    with connection() as db:
        return db.execute("INSERT OR IGNORE INTO offers(id,published,payload,created) VALUES (?,?,?,?)",(offer["id"],offer["published"],json.dumps(offer,ensure_ascii=False),int(time.time() if now is None else now))).rowcount==1

def next_batch(now,max_age,limit=8,mode=None,threshold=None):
    with connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE offers SET state='expired' WHERE state='pending' AND published<?",(now-max_age,))
        rows=db.execute("SELECT id,payload FROM offers WHERE state='pending' ORDER BY published DESC").fetchall()
        chosen=[]
        for row in rows:
            offer=json.loads(row["payload"])
            if threshold is not None:
                if mode=="discount" and ("discount_pct" not in offer or Decimal(offer["discount_pct"])<threshold):
                    continue
                if mode=="tech" and "price_eur" in offer and Decimal(offer["price_eur"])>threshold:
                    continue
            db.execute("UPDATE offers SET state='attempted' WHERE id=?",(row["id"],))
            chosen.append(offer)
            if len(chosen)>=limit:
                break
        return chosen

def mark_sent(identifier):
    with connection() as db:
        db.execute("UPDATE offers SET state='sent' WHERE id=?",(identifier,))

def stats():
    with connection() as db:
        return dict(db.execute("SELECT state,COUNT(*) n FROM offers GROUP BY state").fetchall())
