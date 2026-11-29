"""Bounded zero-key domain hypothesis discovery; positive evidence only."""
from __future__ import annotations
import argparse
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from autonomous_pipeline import dns_query, eligible_domain
from evidence_index import open_index, ingest_overture, find_hints, summarize
from lead_engine import live_rows
from market_pipeline import MARKETS, discover
from website_review import GENERIC_WORDS, phone_digits, words

MAX_BUDGET = 100
WORKERS = 4
AGENT = "WebsiteSalesEvidenceBot"
TIMEOUT = 4
MAX_ROBOTS = 512000
MAX_HTML = 262144
LEGAL = {"llc","inc","corp","corporation","ltd","co","company"}
PARKED = ("domain is for sale","buy this domain","domain name for sale",
          "this domain may be for sale","website coming soon","parked domain")

@dataclass(frozen=True)
class Result:
    state: str
    content_hash: str = ""

def hypotheses(lead):
    # One exact-name .com hypothesis plus an existing business email domain.
    # No permutations, port scans, contact data in queries or arbitrary TLD enumeration.
    tokens=re.findall(r"[a-z0-9]+",lead.name.lower())
    tokens=[x for x in tokens if x not in LEGAL]
    slug="".join(tokens)
    known=eligible_domain(lead.email)
    guessed=slug+".com" if 5<=len(slug)<=55 and any(x not in GENERIC_WORDS for x in tokens) else ""
    return list(dict.fromkeys((d,source) for d,source in
                [(known,"email_domain"),(guessed,"exact_name_com")] if d and
                eligible_domain("x@"+d)==d and (source!="exact_name_com" or d!=known)))

def public_ipv4(payload):
    if not isinstance(payload,dict) or payload.get("TC") or payload.get("Status") not in (0,3):
        raise ValueError("DNS unavailable")
    if payload["Status"]==3:
        return ""
    addresses=[]
    for answer in payload.get("Answer") or []:
        if answer.get("type")==1:
            ip=ipaddress.IPv4Address(answer["data"])
            if not ip.is_global or ip.is_multicast:
                raise ValueError("non-public address")
            addresses.append(str(ip))
    return sorted(set(addresses))[0] if addresses else ""

class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self,host,ip):
        super().__init__(host,port=443,timeout=TIMEOUT,context=ssl.create_default_context())
        self.ip=ip
    def connect(self):
        # Connect to the validated public IPv4 address, not a second DNS resolution.
        raw=socket.create_connection((self.ip,443),self.timeout)
        try:
            self.sock=self._context.wrap_socket(raw,server_hostname=self.host)
        except BaseException:
            raw.close()
            raise

def request(host,ip,path,limit):
    connection=PinnedHTTPS(host,ip)
    try:
        connection.request("GET",path,headers={"User-Agent":AGENT+"/1.0",
                           "Accept-Encoding":"identity","Connection":"close"})
        with connection.getresponse() as response:
            status=response.status
            ctype=response.getheader("Content-Type","").lower()
            if status!=200:
                return status,ctype,b""
            if response.getheader("Content-Encoding","identity").lower() not in ("","identity"):
                raise ValueError("unexpected encoding")
            body=response.read(limit+1)
            if len(body)>limit:
                raise ValueError("response too large")
            return status,ctype,body
    finally:
        connection.close()

def robots_allows(status,ctype,body):
    if status in (404,410):
        return True
    if status!=200 or "text/plain" not in ctype:
        return False
    # Deliberately conservative: any restriction or crawl delay for any group
    # stops this pilot. Redirects, errors and malformed files also stop.
    for line in body.decode("utf-8-sig",errors="strict").splitlines():
        line=line.split("#",1)[0].strip()
        if not line:
            continue
        if ":" not in line:
            return False
        key,value=line.split(":",1)
        if key.strip().lower() in {"disallow","crawl-delay","request-rate"} and value.strip():
            return False
    return True

class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden=0
        self.heading=0
        self.all=[]
        self.headings=[]
    def handle_starttag(self,tag,attrs):
        if tag in {"script","style","noscript","template"}:
            self.hidden+=1
        if tag in {"title","h1"}:
            self.heading+=1
    def handle_endtag(self,tag):
        if tag in {"script","style","noscript","template"}:
            self.hidden=max(0,self.hidden-1)
        if tag in {"title","h1"}:
            self.heading=max(0,self.heading-1)
    def handle_data(self,data):
        if not self.hidden:
            self.all.append(data)
            if self.heading:
                self.headings.append(data)

PHONE_PATTERN=re.compile(r"(?<!\d)(?:\+?1[\s.\-]*)?\(?\d{3}\)?[\s.\-]*\d{3}[\s.\-]*\d{4}(?!\d)")

def classify_page(lead,body):
    page=Page()
    page.feed(body.decode("utf-8",errors="replace"))
    text=" ".join(page.all)
    lower=text.lower()
    if any(p in lower for p in PARKED):
        return "parked_or_placeholder"
    name=words(lead.name)-GENERIC_WORDS-LEGAL
    phone=phone_digits(lead.phone)
    numbers={phone_digits(m.group()) for m in PHONE_PATTERN.finditer(text)}
    title=words(" ".join(page.headings))
    city=words(lead.city)
    trade={"plumbing":{"plumbing","plumber","plumbers"},
           "electrical":{"electrician","electricians","electric","electrical"}}
    trade_words=set().union(*(trade.get(x,set()) for x in lead.trade.split("+")))
    all_words=words(text)
    if (name and name<=title and phone and phone in numbers and city and city<=all_words
            and trade_words&all_words):
        return "strong_live_identity_match"
    if name and name<=all_words:
        return "ambiguous_live_match"
    return "unrelated_page"

def probe(lead,domain,*,dns=dns_query,fetch=request):
    try:
        ip=public_ipv4(dns(domain,"A"))
    except (OSError,ValueError,TypeError,KeyError):
        return Result("dns_unavailable")
    if not ip:
        return Result("no_public_ipv4")
    try:
        status,ctype,body=fetch(domain,ip,"/robots.txt",MAX_ROBOTS)
        if not robots_allows(status,ctype,body):
            return Result("robots_or_access_deferred")
        status,ctype,body=fetch(domain,ip,"/",MAX_HTML)
        if status!=200 or "text/html" not in ctype:
            return Result("non_html_or_non200")
        return Result(classify_page(lead,body),hashlib.sha256(body).hexdigest())
    except (OSError,ValueError,TypeError,http.client.HTTPException):
        return Result("https_unavailable")

CACHE_SCHEMA="""
CREATE TABLE IF NOT EXISTS domain_attempts (
 identity_hash TEXT NOT NULL, domain TEXT NOT NULL, strategy TEXT NOT NULL,
 state TEXT NOT NULL, content_hash TEXT NOT NULL, checked_at INTEGER NOT NULL,
 PRIMARY KEY(identity_hash,domain,strategy)
);
"""
def identity_hash(lead):
    return hashlib.sha256(json.dumps([lead.id,lead.name,lead.city,lead.trade,lead.phone,lead.email],
                                    ensure_ascii=False).encode()).hexdigest()

def ttl(state):
    if state=="strong_live_identity_match":
        return 7*86400
    if state in {"dns_unavailable","https_unavailable","robots_or_access_deferred"}:
        return 3600
    return 86400

def scan(db,candidates,budget,lookup=probe,now=None):
    if not 0<=budget<=MAX_BUDGET:
        raise ValueError("invalid budget")
    db.executescript(CACHE_SCHEMA)
    now=int(time.time()) if now is None else now
    outcomes=Counter()
    per_candidate={}
    pending=[]
    for lead in candidates:
        identity=identity_hash(lead)
        for domain,strategy in hypotheses(lead):
            row=db.execute("""SELECT state,content_hash,checked_at FROM domain_attempts
                    WHERE identity_hash=? AND domain=? AND strategy=?""",
                    (identity,domain,strategy)).fetchone()
            if row and 0<=now-row[2]<ttl(row[0]):
                outcomes["cache_hits"]+=1
                per_candidate.setdefault(identity,[]).append(row[0])
            else:
                pending.append((lead,identity,domain,strategy))
    # Prioritize one known domain per host per run; ambiguous shared hosts deferred.
    selected=[]
    seen=set()
    for item in pending:
        if item[2] in seen or len(selected)>=budget:
            outcomes["deferred_domain_or_budget"]+=1
            continue
        seen.add(item[2])
        selected.append(item)
    strategy_counts={}
    # The number of attempts is bounded, and no request is retried.
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        # Batches permit a provider-outage circuit breaker.
        for offset in range(0,len(selected),WORKERS):
            group=selected[offset:offset+WORKERS]
            results=list(pool.map(lambda x:lookup(x[0],x[2]),group))
            with db:
                for (_,identity,domain,strategy),result in zip(group,results):
                    db.execute("INSERT OR REPLACE INTO domain_attempts VALUES(?,?,?,?,?,?)",
                               (identity,domain,strategy,result.state,result.content_hash,now))
                    outcomes[result.state]+=1
                    per_candidate.setdefault(identity,[]).append(result.state)
                    strategy_counts.setdefault(strategy,Counter())[result.state]+=1
            if results and all(x.state=="dns_unavailable" for x in results):
                outcomes["deferred_provider_outage"]+=len(selected)-offset-len(group)
                break
    counts=Counter()
    for lead in candidates:
        states=per_candidate.get(identity_hash(lead),[])
        if "strong_live_identity_match" in states:
            counts["strong_live_website_hint"]+=1
        elif "ambiguous_live_match" in states:
            counts["ambiguous_live_website_hint"]+=1
        else:
            counts["unresolved"]+=1
    return {"candidate_states":dict(counts),"attempt_outcomes":dict(outcomes),
            "strategy_outcomes":{k:dict(v) for k,v in strategy_counts.items()},
            "request_upper_bound":3*len(selected),"budget":budget,
            "verified_no_website":0,"eligible_for_automated_outreach":0}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path)
    p.add_argument("--budget",type=int,default=32)
    args=p.parse_args()
    if not 0<=args.budget<=MAX_BUDGET:
        p.error("budget 0-100")
    os.umask(0o077)
    start=time.monotonic()
    db=open_index(args.db)
    try:
        with db:
            db.execute("DELETE FROM documents WHERE source='overture'")
            def reader(bbox,release):
                for row in live_rows(bbox,release):
                    ingest_overture(db,row,release)
                    yield row
            candidates,discovery=discover(list(MARKETS),reader=reader,limit=250,target=100)
            local=summarize(db,candidates,discovery)
            unmatched=[x for x in candidates if find_hints(db,x)[0]=="not_found_in_local_index"]
        report=scan(db,unmatched,args.budget)
        print(json.dumps({"local_index":local,"domain_discovery":report,
                          "elapsed_seconds":round(time.monotonic()-start,2),
                          "paid_api_calls":0,"persistent_private_cache":bool(args.db)},indent=2))
    finally:
        db.close()

if __name__=="__main__":
    main()
