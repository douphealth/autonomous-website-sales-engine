"""Local, incremental business website evidence index; no raw records in public CI."""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path

from lead_engine import RELEASE, classify, live_rows, normalize_name, strings
from market_pipeline import MARKETS, discover
from website_review import DIRECTORY_HOSTS, GENERIC_WORDS, host_matches, host_of, phone_digits, words

SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS documents (
 id INTEGER PRIMARY KEY, source TEXT NOT NULL, source_key TEXT NOT NULL,
 snapshot TEXT NOT NULL, name_key TEXT NOT NULL, name TEXT NOT NULL,
 city_key TEXT NOT NULL, trade TEXT NOT NULL, host TEXT NOT NULL,
 provenance TEXT NOT NULL,
 UNIQUE(source,source_key,host,name_key,city_key)
);
CREATE INDEX IF NOT EXISTS name_city_idx ON documents(name_key,city_key);
CREATE INDEX IF NOT EXISTS source_key_idx ON documents(source,source_key);
CREATE TABLE IF NOT EXISTS contacts (
 document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
 kind TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(document_id,kind,value)
);
CREATE INDEX IF NOT EXISTS contact_idx ON contacts(kind,value);
CREATE TABLE IF NOT EXISTS runs (
 id INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 snapshot TEXT NOT NULL, aggregate_json TEXT NOT NULL
);
"""

def open_index(path=None):
    if path is None:
        db = sqlite3.connect(":memory:")
    else:
        if os.environ.get("GITHUB_ACTIONS","").lower()=="true":
            raise RuntimeError("Persistent raw evidence index forbidden in CI")
        path = Path(path).expanduser()
        path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        fd = os.open(path,os.O_CREAT|os.O_RDWR|getattr(os,"O_NOFOLLOW",0),0o600)
        try:
            if os.fstat(fd).st_mode & 0o077:
                raise PermissionError("Evidence database must be private (0600)")
        finally:
            os.close(fd)
        db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db

def email_key(value):
    value = value.strip().casefold()
    return value if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",value) else ""

def normalized_contacts(phones,emails):
    return {(kind,key) for kind,items,normalizer in
            (("phone",phones,phone_digits),("email",emails,email_key))
            for item in items if (key:=normalizer(item))}

def positive_hosts(sites):
    return {host for site in sites if (host:=host_of(site))
            and "." in host and re.fullmatch(r"[a-z0-9.-]+",host)
            and not any(host_matches(host,d) for d in DIRECTORY_HOSTS)}

def add_document(db,*,source,source_key,snapshot,name,city,trade,sites,
                 phones=(),emails=(),provenance=""):
    name_key,city_key=normalize_name(name),normalize_name(city)
    if not source_key or not name_key or not trade or not provenance:
        return 0
    count=0
    contacts=normalized_contacts(phones,emails)
    for host in positive_hosts(sites):
        db.execute("""INSERT INTO documents(source,source_key,snapshot,name_key,name,city_key,trade,host,provenance)
                     VALUES(?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(source,source_key,host,name_key,city_key)
                     DO UPDATE SET snapshot=excluded.snapshot,provenance=excluded.provenance""",
                   (source,source_key,snapshot,name_key,name,city_key,trade,host,provenance))
        doc=db.execute("""SELECT id FROM documents WHERE source=? AND source_key=? AND host=?
                         AND name_key=? AND city_key=?""",(source,source_key,host,name_key,city_key)).fetchone()[0]
        db.executemany("INSERT OR IGNORE INTO contacts VALUES(?,?,?)",
                       [(doc,k,v) for k,v in contacts])
        count+=1
    return count

def ingest_overture(db,row,snapshot):
    if not strings(row.get("websites")):
        return
    trade=classify(row)
    if not trade or row.get("operating_status") in {"permanently_closed","temporarily_closed"}:
        return
    name=(row.get("names") or {}).get("primary")
    if not isinstance(name,str) or not row.get("id"):
        return
    address=next((a for a in row.get("addresses") or [] if a and a.get("country")=="US"
                  and a.get("region") in {"OH","US-OH"}),None)
    if not address:
        return
    add_document(db,source="overture",source_key=str(row["id"]),snapshot=snapshot,
                 name=name,city=address.get("locality") or "",trade=trade,
                 sites=strings(row.get("websites")),phones=strings(row.get("phones")),
                 emails=strings(row.get("emails")),
                 provenance=json.dumps(row.get("sources") or [],sort_keys=True,default=str))

def import_snapshot(db,path,source,snapshot):
    """Optional authorized independent dataset, never scraped or fabricated."""
    if source=="overture" or not re.fullmatch(r"[a-z0-9_-]{1,40}",source):
        raise ValueError("Use a distinct source identifier")
    if os.environ.get("GITHUB_ACTIONS","").lower()=="true":
        raise RuntimeError("External raw imports forbidden in public CI")
    required={"source_key","name","city","trade","website","phone","email","provenance"}
    with open(path,encoding="utf-8",newline="") as stream:
        reader=csv.DictReader(stream)
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("Missing source fields")
        with db:
            db.execute("DELETE FROM documents WHERE source=?",(source,))
            for row in reader:
                if row["trade"] not in {"plumbing","electrical","plumbing+electrical"}:
                    raise ValueError("Invalid trade")
                if not row["provenance"].strip() or not row["source_key"].strip():
                    raise ValueError("Every import requires source reference and provenance")
                add_document(db,source=source,source_key=row["source_key"],snapshot=snapshot,
                             name=row["name"],city=row["city"],trade=row["trade"],
                             sites=[row["website"]],phones=[row["phone"]],emails=[row["email"]],
                             provenance=row["provenance"])

def find_hints(db,lead):
    name_key,city_key=normalize_name(lead.name),normalize_name(lead.city)
    own_contacts=normalized_contacts([lead.phone],[lead.email])
    ids=set()
    overflow=False
    queries=[("SELECT id FROM documents WHERE source='overture' AND source_key=?",(lead.id,))]
    if name_key and city_key:
        queries.append(("SELECT id FROM documents WHERE name_key=? AND city_key=?",(name_key,city_key)))
    queries.extend(("SELECT document_id FROM contacts WHERE kind=? AND value=?",(k,v))
                   for k,v in own_contacts)
    for query,params in queries:
        rows=db.execute(query+" LIMIT 201",params).fetchall()
        if len(rows)>200:
            overflow=True
        ids.update(x[0] for x in rows[:200])
    strong=set()
    weak=set()
    sources=set()
    lead_words=words(lead.name)-GENERIC_WORDS
    for doc_id in sorted(ids):
        d=db.execute("SELECT * FROM documents WHERE id=?",(doc_id,)).fetchone()
        other_contacts={(x[0],x[1]) for x in db.execute(
            "SELECT kind,value FROM contacts WHERE document_id=?",(doc_id,))}
        same_contact=bool(own_contacts&other_contacts)
        same_name=name_key==d["name_key"]
        same_city=bool(city_key and city_key==d["city_key"])
        same_trade=bool(set(lead.trade.split("+"))&set(d["trade"].split("+")))
        other_words=words(d["name"])-GENERIC_WORDS
        # Only candidate website hints, never confirmed official ownership.
        same_id=d["source"]=="overture" and d["source_key"]==lead.id
        name_overlap=bool(lead_words and other_words and
                          (lead_words<=other_words or other_words<=lead_words))
        if same_id or (same_contact and same_trade and (same_name or (same_city and name_overlap))):
            strong.add(d["host"]); sources.add(d["source"])
        elif same_contact or (same_name and same_city and same_trade):
            weak.add(d["host"]); sources.add(d["source"])
    if overflow:
        state="ambiguous_match_overflow"
    elif len(strong|weak)>1:
        state="conflicting_website_hints"
    elif strong:
        state="corroborated_identity_website_hint"
    elif weak:
        state="ambiguous_website_hint"
    else:
        state="not_found_in_local_index"
    return state,sources

def summarize(db,candidates,discovery):
    states=Counter()
    matches=Counter()
    for lead in candidates:
        state,sources=find_hints(db,lead)
        states[state]+=1
        matches.update(sources)
    sources={r[0]:r[1] for r in db.execute("SELECT source,COUNT(*) FROM documents GROUP BY source")}
    report={"discovery":discovery,"index_documents_by_source":sources,
            "candidate_index_states":dict(sorted(states.items())),
            "candidate_matches_by_source":dict(sorted(matches.items())),
            "verified_no_website":0,"verified_official_website":0,
            "eligible_for_automated_outreach":0,
            "note":"Positive hints require current first-party verification. No match is not proof of absence."}
    db.execute("INSERT INTO runs(snapshot,aggregate_json) VALUES(?,?)",
               (RELEASE,json.dumps(report,sort_keys=True)))
    return report

def pipeline(db,reader=live_rows):
    # One source scan for both candidate discovery and positive website index.
    with db:
        db.execute("DELETE FROM documents WHERE source='overture'")
        def indexed_rows(bbox,release):
            for row in reader(bbox,release):
                ingest_overture(db,row,release)
                yield row
        candidates,discovery=discover(list(MARKETS),reader=indexed_rows,limit=250,target=100)
        return summarize(db,candidates,discovery)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,help="Private local SQLite database (default: ephemeral)")
    p.add_argument("--import-csv",type=Path)
    p.add_argument("--source")
    p.add_argument("--snapshot")
    args=p.parse_args()
    if args.import_csv and not (args.db and args.source and args.snapshot):
        p.error("Import requires a private database, source and snapshot identifier")
    os.umask(0o077)
    start=time.monotonic()
    db=open_index(args.db)
    try:
        if args.import_csv:
            import_snapshot(db,args.import_csv,args.source,args.snapshot)
        report=pipeline(db)
        report["elapsed_seconds"]=round(time.monotonic()-start,2)
        report["paid_api_calls"]=0
        report["persistent_private_index"]=bool(args.db)
        print(json.dumps(report,indent=2))
    finally:
        db.close()

if __name__=="__main__":
    main()
