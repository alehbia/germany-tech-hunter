"""Public RSS client with conditional fetches, bounded data and backoff."""
import time
import logging
from datetime import datetime,timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from urllib.request import build_opener,Request,HTTPRedirectHandler
from urllib.error import HTTPError,URLError
from xml.etree.ElementTree import ParseError
from offer_logic import parse_feed,classify,MAX_XML,COUNTRIES
import offer_store as store

log=logging.getLogger(__name__)
INTERVAL=15*60

class RestrictedRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        old,new=urlsplit(req.full_url),urlsplit(newurl)
        if new.scheme!="https" or not new.hostname or not old.hostname or new.hostname.removeprefix("www.")!=old.hostname.removeprefix("www."):
            return None
        return super().redirect_request(req,fp,code,msg,headers,newurl)


def retry_after(value,now):
    if not value:
        return 3600
    try:
        return max(3600,int(value))
    except ValueError:
        try:
            return max(3600,int(parsedate_to_datetime(value).timestamp())-now)
        except (ValueError,TypeError):
            return 3600


def fetch(source,state):
    headers={"User-Agent":"PersonalOfferAlertRSSReader/1.0","Accept":"application/rss+xml, application/atom+xml, application/xml, text/xml"}
    if state.get("etag"):
        headers["If-None-Match"]=state["etag"]
    if state.get("modified"):
        headers["If-Modified-Since"]=state["modified"]
    req=Request(source["url"],headers=headers)
    with build_opener(RestrictedRedirect()).open(req,timeout=15) as response:
        raw=response.read(MAX_XML+1)
        if len(raw)>MAX_XML:
            raise ValueError("oversized feed")
        return raw,response.headers.get("ETag",""),response.headers.get("Last-Modified","")


def max_age(mode):
    return (7 if mode=="gift" else 2)*86400


def scan(config,limit,now=None,fetcher=fetch):
    now=int(time.time() if now is None else now)
    fresh=0
    for source in config["sources"]:
        url=source["url"]
        state=store.source(url)
        if now<state["next_at"]:
            continue
        etag,modified=state["etag"] or "",state["modified"] or ""
        try:
            raw,new_etag,new_modified=fetcher(source,state)
            records=parse_feed(raw,source)
            count=0
            for record in records:
                if not now-max_age(config["mode"])<=record["published"]<=now+3600:
                    continue
                count+=1
                offer=classify(record,config["mode"],limit)
                if offer and store.enqueue(offer,now):
                    fresh+=1
            store.save_source(url,new_etag,new_modified,now+INTERVAL,f"OK: {count} свежих записей",count)
        except HTTPError as exc:
            if exc.code==304:
                store.save_source(url,etag,modified,now+INTERVAL,"Без изменений (304)",state["last_count"])
            else:
                delay=retry_after(exc.headers.get("Retry-After"),now) if exc.code==429 else 86400 if exc.code in (401,403,404) else 3600
                store.save_source(url,etag,modified,now+delay,f"HTTP {exc.code}; пауза до следующей разрешённой проверки",0)
        except (OSError,ValueError,ParseError,URLError) as exc:
            store.save_source(url,etag,modified,now+3600,f"Недоступен: {type(exc).__name__}; пауза",0)
    return fresh


def message(offer):
    return (f"{offer['headline']}\n\n{offer['title']}\n"
            f"Страна источника: {COUNTRIES.get(offer['country'],offer['country'])}\n"
            f"{offer['detail']}\nИсточник: {offer['source']}\n"
            f"{offer['url']}\n\n{offer['warn']}")
