"""Conservative multilingual offer classification; no purchasing or form filling."""
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from xml.etree import ElementTree as ET

MAX_XML=2_000_000
COUNTRIES={"PL":"Польша","DE":"Германия","FR":"Франция","GB":"Великобритания"}
CURRENCIES={"PL":"PLN","DE":"EUR","FR":"EUR","GB":"GBP"}


class Plain(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts=[]
        self.hidden=0
    def handle_starttag(self,tag,attrs):
        if tag in ("script","style"):
            self.hidden+=1
        if tag in ("p","br","div","li","tr","h1","h2","h3"):
            self.parts.append(" ")
    def handle_endtag(self,tag):
        if tag in ("script","style") and self.hidden:
            self.hidden-=1
        if tag in ("p","div","li","tr"):
            self.parts.append(" ")
    def handle_data(self,text):
        if not self.hidden:
            self.parts.append(text)


def plain(text):
    p=Plain()
    p.feed(text or "")
    return " ".join(" ".join(p.parts).split())


def safe_url(url,host=None):
    try:
        p=urlsplit(url)
        if p.scheme!="https" or not p.hostname or p.username or p.password or p.port not in (None,443):
            return None
        if host and p.hostname.lower().removeprefix("www.")!=host.lower().removeprefix("www."):
            return None
        # Keep necessary query fields, not common affiliate/tracking params.
        query=urlencode([(k,v) for k,v in parse_qsl(p.query,keep_blank_values=True)
                         if not k.lower().startswith("utm_") and k.lower() not in ("fbclid","gclid","ref","tracking")])
        return urlunsplit(("https",p.netloc.lower(),p.path or "/",query,""))
    except (ValueError,TypeError):
        return None


def timestamp(text):
    try:
        dt=parsedate_to_datetime(text)
    except (ValueError,TypeError,OverflowError):
        try:
            dt=datetime.fromisoformat((text or "").replace("Z","+00:00"))
        except (ValueError,TypeError):
            return None
    if dt.tzinfo is None:
        return None
    return int(dt.timestamp())


def local(tag):
    return tag.rsplit("}",1)[-1].lower()


def parse_feed(raw,source):
    if len(raw)>MAX_XML or re.search(br"<!\s*(?:DOCTYPE|ENTITY)",raw,re.I):
        raise ValueError("Unsafe or excessive RSS content")
    root=ET.fromstring(raw)
    if local(root.tag) not in ("rss","feed","rdf"):
        raise ValueError("Not an RSS/Atom feed")
    records=[]
    host=urlsplit(source["url"]).hostname
    for node in root.iter():
        if local(node.tag) not in ("item","entry"):
            continue
        fields={}
        links=[]
        for child in node:
            key=local(child.tag)
            # XML text contains CDATA with HTML in common RSS feeds.
            value="".join(child.itertext()).strip()
            fields.setdefault(key,value)
            if key=="link":
                if child.attrib.get("rel","alternate")=="alternate":
                    links.append(child.attrib.get("href") or value)
        title=plain(fields.get("title",""))[:300]
        link=next((x for x in (safe_url(v,host) for v in links) if x),None)
        date=next((d for d in (timestamp(fields.get(k)) for k in ("pubdate","published","updated","date")) if d),None)
        if title and link and date:
            records.append({"title":title,"url":link,"published":date,
                            "summary":plain(fields.get("description") or fields.get("summary") or fields.get("encoded") or fields.get("content"))[:3000],
                            "fields":fields,"country":source["country"],"source":source["name"],"gift_specialist":source.get("gift_specialist",False)})
        if len(records)>=200:
            break
    return records


NUM=r"(?:\d{1,3}(?:[ .\u00a0]\d{3})+(?:[,.]\d{1,2})?|\d+(?:[,.]\d{1,2})?)"
CUR=r"(?:EUR|PLN|GBP|€|£|zł|zl)"
PRICE=rf"(?:{CUR}\s*{NUM}|{NUM}\s*{CUR})"
PRICE_RE=re.compile(PRICE,re.I)
C_MAP={"€":"EUR","£":"GBP","zł":"PLN","zl":"PLN","eur":"EUR","gbp":"GBP","pln":"PLN"}


def parse_price(text,default=None):
    t=(text or "").strip().lower()
    m=re.search(CUR,t,re.I)
    currency=C_MAP[m.group().lower()] if m else default
    if not currency:
        return None
    digits=re.sub(CUR,"",t,flags=re.I).strip().replace(" ","").replace("\u00a0","")
    if not re.fullmatch(r"[0-9.,]+",digits):
        return None
    if "," in digits and "." in digits:
        sep="," if digits.rfind(",")>digits.rfind(".") else "."
        other="." if sep=="," else ","
        digits=digits.replace(other,"").replace(sep,".")
    elif "," in digits or "." in digits:
        sep="," if "," in digits else "."
        pieces=digits.split(sep)
        if len(pieces[-1])==3:
            digits="".join(pieces)
        elif len(pieces[-1]) in (1,2):
            digits="".join(pieces[:-1])+"."+pieces[-1]
        else:
            return None
    try:
        val=Decimal(digits)
        if val.is_finite() and 0<=val<=Decimal("1000000"):
            return val,currency
    except InvalidOperation:
        pass
    return None


OLD=r"(?:previous price|original price|regular price|was|instead of|rrp|vorher|statt|vergleichspreis|uvp|alter preis|ursprünglicher preis|wcześniej|cena regularna|poprzednia cena|najniższa cena z 30 dni|zamiast|ancien prix|prix habituel|au lieu de|prix précédent)"
NEW=r"(?:now|current price|sale price|deal price|jetzt|angebotspreis|aktueller preis|nur|teraz|cena promocyjna|cena teraz|obecna cena|prix promo|maintenant|prix actuel)"
UP_TO=re.compile(r"\b(?:up to|bis zu|jusqu['’]?à|do)\s*[-–]?\s*(?:8\d|9\d|100)\s*%",re.I)
CONDITIONAL=re.compile(r"cashback|remboursement|zwrot pieniędzy|ratenzahlung|per month|monatlich|/monat|/mois|mensuel|subscription required|abonnement obligatoire",re.I)


def price_pair(record):
    c=CURRENCIES.get(record["country"])
    f=record["fields"]
    now=next((parse_price(f[k],c) for k in ("currentprice","dealprice","saleprice","price")
              if k in f and parse_price(f[k],c)),None)
    old=next((parse_price(f[k],c) for k in ("priorprice","originalprice","oldprice","previousprice","referenceprice","nextbestprice","rrp")
              if k in f and parse_price(f[k],c)),None)
    if now and old and now[1]==old[1]:
        return now,old,"Цены, указанные в RSS; тип исходной цены требует проверки"
    # Only explicit one current and one reference price in the SAME snippet.
    for text in (record["title"],record["summary"]):
        if CONDITIONAL.search(text):
            continue
        a=re.findall(rf"\b{NEW}\s*[:=]?\s*({PRICE})",text,re.I)
        b=re.findall(rf"\b{OLD}\s*[:=]?\s*({PRICE})",text,re.I)
        if len(a)==1 and len(b)==1:
            now,old=parse_price(a[0]),parse_price(b[0])
            if now and old and now[1]==old[1]:
                return now,old,"Сравнение с указанной в объявлении исходной ценой"
        # Common single-product format: 19,99 € statt 199,90 €.
        pairs=re.findall(rf"({PRICE})\s*(?:statt|instead of|au lieu de|zamiast)\s*({PRICE})",text,re.I)
        if len(pairs)==1 and len(PRICE_RE.findall(text))==2:
            now,old=map(parse_price,pairs[0])
            if now and old and now[1]==old[1]:
                return now,old,"Пара цен в объявлении"
    return None


def money(val,currency):
    return f"{val:.2f} {currency}"


def discount_offer(r,threshold=80):
    if UP_TO.search(r["title"]) or CONDITIONAL.search(r["title"]):
        return None
    pair=price_pair(r)
    if not pair:
        return None
    (current,c),(old,_),basis=pair
    if old<=0 or current>=old:
        return None
    pct=(old-current)*100/old
    if pct<Decimal(threshold):
        return None
    return {"headline":f"🔥 −{pct:.1f}%", "detail":f"Было: {money(old,c)}\nСтало: {money(current,c)}\n{basis}.",
            "warn":"Цена, наличие, доставка и реальная предыдущая цена не проверены.",
            "discount_pct":str(pct), "key":f"{current}:{old}:{c}"}


# Match actual gifts/samples, not mere free delivery or price advertising.
GIFT=re.compile(r"free sample|free gift|gift with purchase|freebie|free product|free to claim|free with registration|gratisprobe|gratisgeschenk|kostenlose probe|kostenlos.{0,18}produktprobe|geschenk (?:zum|beim) kauf|gratis dazu|darmow[ae] próbk|bezpłatn[ae] próbk|prezent do zakup|gratis do zakup|gratis za rejestracj|darmowy prezent|bezpłatny produkt|échantillons? gratuits?|cadeau offert|cadeau (?:à l['’]achat|pour tout achat)|offert dès|offert à l['’]inscription",re.I)
BUY=re.compile(r"with purchase|when you buy|minimum spend|min\. spend|buy \d+|zum kauf|beim kauf|ab einem|mindestbestell|gratis dazu|do zakup|przy zakup|za zakupy|od \d+\s*zł|à l['’]achat|pour tout achat|offert dès",re.I)
REG=re.compile(r"sign[ -]?up|register|registration|anmeld|registrier|rejestracj|zapisz się|inscription",re.I)
SHIP=re.compile(r"shipping|postage|delivery|versand|porto|wysyłk|dostaw|livraison|frais de port",re.I)
CONTEST=re.compile(r"\b(?:win|competition|lottery|sweepstakes|gewinnspiel|gewinnen|konkurs|loteria|wygraj|jeu.?concours|à gagner|gagnez)\b",re.I)
TRIAL=re.compile(r"free trial|trial subscription|probemonat|probeabo|okres próbny|essai gratuit",re.I)


def gift_offer(r):
    text=r["title"]+" "+r["summary"]
    if CONTEST.search(text) or TRIAL.search(text):
        return None
    if not GIFT.search(r["title"]):
        # Broader explicit offer titles are permitted only on dedicated freebie feeds.
        if not r.get("gift_specialist") or not re.search(
            r"^(?:free(?! shipping| delivery| trial)\b|gratis(?! versand)\b|kostenlos(?!er? versand)\b)",
            r["title"],re.I):
            return None
    conditions=[]
    if BUY.search(text):
        conditions.append("требуется покупка/минимальная сумма")
    if REG.search(text):
        conditions.append("указана регистрация")
    if SHIP.search(text):
        conditions.append("проверить стоимость и географию доставки")
    if not conditions:
        conditions=["заявлен подарок/образец; условия получения не подтверждены"]
    return {"headline":"🎁 Акционный подарок",
            "detail":"Условия: "+"; ".join(conditions)+".",
            "warn":"Проверь сайт организатора, страну, сроки и условия. Агент не оформляет заказ.",
            "key":"gift"}


TECH=re.compile(r"\b(?:notebook|laptop|thinkpad|macbook|chromebook|tablet|ipad|rechner|computer|desktop|mini.?pc|gaming.?pc|mainboard|grafikkarte|prozessor|motherboard|monitor)\b|\blaptops\b|\btablets\b",re.I)
BROKEN=re.compile(r"defekt|bastler|ersatzteil|nicht funktionsfähig|nicht funktionstüchtig|kaputt|schrott|elektroschrott|reparatur",re.I)
FREE=re.compile(r"zu verschenken|kostenlos abzugeben|\bgratis\b|\b0\s*€",re.I)
ACCESSORY=re.compile(r"^(?:hülle|schutzfolie|case|ladekabel|netzteil|adapter|tasche)\b",re.I)


def tech_offer(r,budget=20):
    if r["country"]!="DE" or not TECH.search(r["title"]) or ACCESSORY.search(r["title"]):
        return None
    text=r["title"]
    if CONDITIONAL.search(text) or CONTEST.search(text):
        return None
    if re.search(r"zu verschenken|kostenlos abzugeben",text,re.I):
        price=Decimal(0)
    else:
        pair=price_pair(r)
        if pair:
            price,c=pair[0]
            if c!="EUR":
                return None
        else:
            amounts=PRICE_RE.findall(text)
            if len(amounts)!=1:
                return None
            parsed=parse_price(amounts[0])
            if not parsed or parsed[1]!="EUR":
                return None
            price=parsed[0]
    if price>Decimal(budget):
        return None
    condition="в объявлении указана неисправность/запчасти" if BROKEN.search(text) else "состояние не подтверждено"
    return {"headline":"💻 Техника • Германия",
            "detail":f"Указанная цена: {money(price,'EUR')}\nСостояние: {condition}.",
            "warn":"Проверь состояние, комплектность, доставку и местоположение.",
            "price_eur":str(price), "key":f"tech:{price}"}


def classify(record,mode,limit):
    if mode=="discount":
        offer=discount_offer(record,limit)
    elif mode=="gift":
        offer=gift_offer(record)
    elif mode=="tech":
        offer=tech_offer(record,limit)
    else:
        return None
    if not offer:
        return None
    identifier=hashlib.sha256((mode+"|"+record["url"]+"|"+offer["key"]).encode()).hexdigest()
    offer.update(id=identifier,title=record["title"],url=record["url"],source=record["source"],
                 country=record["country"],published=record["published"])
    return offer
