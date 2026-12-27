"""Read-only relay of the user's own official Kleinanzeigen saved-search emails.
Optional: use a dedicated mailbox/folder. No scraping, account login to listings,
auto-contact, service form submission, or reading other folders."""
import email
import hashlib
import imaplib
import os
import re
import ssl
import time
from datetime import datetime,timezone,timedelta
from email.policy import default
from email.utils import parseaddr
from html.parser import HTMLParser
from urllib.parse import urlsplit,urlunsplit
import offer_store as store
from offer_logic import plain,timestamp,safe_url,TECH,BROKEN,PRICE_RE,parse_price,tech_offer,classify


class ListingLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active=None
        self.links=[]
    def handle_starttag(self,tag,attrs):
        if tag=="a":
            self.active=[dict(attrs).get("href",""),[]]
    def handle_data(self,text):
        if self.active:
            self.active[1].append(text)
    def handle_endtag(self,tag):
        if tag=="a" and self.active:
            url,text=self.active
            self.links.append((url," ".join(" ".join(text).split())))
            self.active=None


def listing_url(url):
    valid=safe_url(url,"kleinanzeigen.de")
    if not valid:
        return None
    p=urlsplit(valid)
    if not re.fullmatch(r"/s-anzeige/[^/]+/\d+-\d+-\d+/?",p.path):
        return None
    return urlunsplit(("https",p.netloc,p.path,"",""))


def from_kleinanzeigen(message):
    address=parseaddr(message.get("From",""))[1].lower()
    domain=address.rsplit("@",1)[-1]
    if domain!="kleinanzeigen.de" and not domain.endswith(".kleinanzeigen.de"):
        return False
    # Provider-added authentication headers vary. Explicit failures disqualify.
    auth=" ".join(message.get_all("Authentication-Results",[])).lower()
    if re.search(r"(?:dkim|dmarc)=fail",auth):
        return False
    return True


def parse_email(raw,budget,now):
    if len(raw)>300_000:
        return []
    msg=email.message_from_bytes(raw,policy=default)
    if not from_kleinanzeigen(msg):
        return []
    published=timestamp(msg.get("Date"))
    if published is None or published<now-2*86400 or published>now+3600:
        return []
    subject=plain(str(msg.get("Subject","")))[:200]
    entries={}
    for part in msg.walk():
        if part.get_content_disposition()=="attachment":
            continue
        if part.get_content_type()!="text/html":
            continue
        try:
            content=part.get_content()[:200_000]
        except Exception:
            continue
        parser=ListingLinks()
        parser.feed(content)
        for url,title in parser.links:
            target=listing_url(url)
            if not target or not TECH.search(title):
                continue
            record={"title":title[:300],"url":target,"published":published,"summary":"",
                    "fields":{},"country":"DE","source":"Kleinanzeigen • письмо сохранённого поиска"}
            result=classify(record,"tech",budget)
            if not result and BROKEN.search(title) and not PRICE_RE.findall(title):
                result={"id":hashlib.sha256(("tech:email:"+target).encode()).hexdigest(),
                        "headline":"🛠 Неисправная техника • Германия",
                        "detail":"Упомянут дефект/запчасти. В письме нет цены — уточни у продавца.",
                        "warn":"Цена, местоположение и отправитель письма независимо не подтверждены.",
                        "key":"unknown","title":record["title"],"url":target,"source":record["source"],
                        "country":"DE","published":published}
            if result:
                entries[target]=result
    # Some official alert emails contain tracking links only. Do not follow them.
    # Notify of the saved search itself only when clearly about relevant hardware.
    if not entries and TECH.search(subject) and BROKEN.search(subject):
        key=msg.get("Message-ID") or subject+str(published)
        ident=hashlib.sha256(("tech:mail_notice:"+str(key)).encode()).hexdigest()
        entries["notice"]={"id":ident,"headline":"📩 Новый результат сохранённого поиска",
            "title":subject,"detail":"В письме не найдена прямая ссылка или цена конкретного объявления. Открой сохранённый поиск в Kleinanzeigen.",
            "url":"https://www.kleinanzeigen.de/","source":"Kleinanzeigen • письмо",
            "country":"DE","published":published,
            "warn":"Это уведомление о поиске, не подтверждённая покупка. Проверь письмо и продавца."}
    return list(entries.values())


def read_saved_search_mail(budget,now=None):
    now=int(time.time() if now is None else now)
    key="imap://kleinanzeigen-alerts"
    state=store.source(key)
    if now<state["next_at"]:
        return 0
    host=os.getenv("IMAP_HOST","")
    user=os.getenv("IMAP_USER","")
    password=os.getenv("IMAP_PASSWORD","")
    folder=os.getenv("IMAP_FOLDER","Kleinanzeigen")
    if not all((host,user,password,folder)):
        store.save_source(key,"","",now+900,"Не настроены параметры отдельной почты Kleinanzeigen",0)
        return 0
    client=None
    count=0
    try:
        # A dedicated folder/account of the user's own saved search alerts.
        client=imaplib.IMAP4_SSL(host,int(os.getenv("IMAP_PORT","993")),
                                 ssl_context=ssl.create_default_context(),timeout=15)
        client.login(user,password)
        if client.select(folder,readonly=True)[0]!="OK":
            raise ValueError("folder unavailable")
        since=(datetime.fromtimestamp(now,timezone.utc)-timedelta(days=2)).strftime("%d-%b-%Y")
        typ,parts=client.uid("search",None,"FROM",'"kleinanzeigen.de"',"SINCE",since)
        if typ!="OK":
            raise OSError("search failed")
        for uid in parts[0].split()[-30:]:
            typ,meta=client.uid("fetch",uid,"(RFC822.SIZE)")
            if typ!="OK":
                continue
            text=b" ".join(v for v in meta if isinstance(v,bytes))
            size=re.search(br"RFC822\.SIZE\s+(\d+)",text)
            if not size or int(size.group(1))>300_000:
                continue
            typ,data=client.uid("fetch",uid,"(BODY.PEEK[])")
            if typ!="OK":
                continue
            for value in data:
                if isinstance(value,tuple):
                    for offer in parse_email(value[1],budget,now):
                        if store.enqueue(offer,now):
                            count+=1
        store.save_source(key,"","",now+900,f"OK: новых подходящих писем/объявлений {count}",count)
    except (OSError,ValueError,imaplib.IMAP4.error) as exc:
        store.save_source(key,"","",now+3600,f"Почта недоступна: {type(exc).__name__}. Повтор через час.",0)
    finally:
        if client is not None:
            try: client.logout()
            except Exception: pass
    return count
