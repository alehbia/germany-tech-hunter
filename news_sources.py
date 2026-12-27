"""Public German news and reuse feeds. No login, mail or listing scraping."""
import hashlib
import ipaddress
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlsplit, urlencode
from offer_logic import plain, safe_url, local, timestamp, PRICE_RE, parse_price, MAX_XML

# GDELT searches its English translations. Original titles and article links
# are returned; never scrape the returned websites.
GDELT_QUERY = ('(laptop OR laptops OR computer OR computers OR tablet OR tablets OR notebook) '
               '("give away" OR "free computers" OR "free laptops" OR "used computers" OR '
               '"discarded computers" OR "auction" OR "clearance sale" OR "second-hand computers" OR '
               '"computer donation" OR "hardware donation") sourcecountry:germany sourcelang:german')
GDELT_URL = 'https://api.gdeltproject.org/api/v2/doc/doc?' + urlencode({
    'query': GDELT_QUERY, 'mode': 'artlist', 'format': 'json',
    'timespan': '7d', 'maxrecords': 150, 'sort': 'datedesc'})

HARDWARE = re.compile(r'\b(?:laptops?|notebooks?|computer(?:n|s)?|rechner[n]?|tablets?|ipads?|'
                      r'macbooks?|thinkpads?|chromebooks?|desktop(?:s|rechner)?|pcs?|'
                      r'mini[- ]?pcs?|it[- ]?geräte|it[- ]?hardware|computerspende[n]?|'
                      r'laptopspende[n]?|computersammlung|pc[- ]?spende[n]?|'
                      r'grafikkarten?|mainboards?|festplatten?|prozessoren?|ssd[s]?|'
                      r'notebook[- ]?display[s]?|arbeitsspeicher|monitore?)\b', re.I)
GIVE = re.compile(r'zu verschenken|kostenlos.{0,50}(?:abzugeb|abgeb|erhalt|bekomm|verteil|ausgab|weitergeb|zur verfügung)|'
                  r'(?:abgeb|verteil|ausgab|weitergeb|überlass|erhalt|bekomm|verschenk).{0,55}(?:kostenlos|gratis)|'
                  r'\bverschenk\w*|\bgeräteausgabe\b|\bcomputerausgabe\b|'
                  r'\b(?:give away|giveaway|free laptops?|free computers?|free tablets?)\b', re.I)
AUCTION = re.compile(r'versteiger\w*|\bauktion\w*|\bauction\w*|insolvenzverkauf|auflösungsverkauf|'
                     r'liquidationsverkauf|ausverkauf|lagerverkauf|restposten|sonderverkauf|räumungsverkauf',re.I)
REUSE = re.compile(r'ausgemustert\w*|ausrangiert\w*|gebraucht\w*|wiederaufbereitet\w*|'
                   r'nicht mehr benötigt\w*|altgeräte[n]?|broken|defekt\w*|elektroschrott|'
                   r'computerspende[n]?|laptopspende[n]?|pc[- ]?spende[n]?|refurbished|'
                   r'ausgesondert\w*|second[- ]hand|discarded',re.I)
AVAILABLE = re.compile(r'abzugeb|abgegeben|abgeben|abgabe|abhol\w*|verkauf\w*|erhältlich|'
                       r'weitergeb\w*|weitergab\w*|angebot\w*|bekommen|erhalten|ausgab\w*|'
                       r'\bverfügbar\b|\büberlass\w*|\bverteil\w*|\bavailable\b|\bfor sale\b',re.I)
NEGATIVE = re.compile(r'\b(?:betrug|betrüger|scam|gefälscht|phishing|diebstahl|gestohlen|brand|'
                      r'warnung|rückruf|vergleichstest|kaufberatung|fake|gewinnspiel|'
                      r'verlost|verlosung|wettbewerb|lotterie|raffle|contest)\b|'
                      r'kostenlos(?:e[nrsm]?)? (?:software|reparatur|beratung|entsorgung|abholung|rücknahme)|'
                      r'\b(?:gesucht|spendenaufruf|spendensammlung|sammelaktion|ankauf)\b|'
                      r'(?:wir|verein) (?:such\w+|sammel\w+) (?:alte |gebrauchte )?(?:computer|laptops|notebooks|tablets)',re.I)
PART = re.compile(r'\b(?:hülle|schutzfolie|tasche|ladekabel|netzteil|adapter|tastatur|dock(?:ingstation)?|'
                  r'festplatte|ssd|display|arbeitsspeicher|mainboard|grafikkarte|prozessor|monitor)\b',re.I)
RESTRICTED = re.compile(r'bedürftig\w*|berechtigungsnachweis|sozialpass|bürgergeld|geringverdien\w*|'
                        r'schüler\w*|schulen|gemeinnützig\w*|einkommensnachweis',re.I)


def public_link(url):
    link=safe_url(url)
    if not link:
        return None
    h=urlsplit(link).hostname
    if not h or '.' not in h or h.endswith(('.local','.internal','.localhost')):
        return None
    try:
        ipaddress.ip_address(h)
        return None
    except ValueError:
        pass
    return link[:1500] if len(link)<=1500 else None


def parse_gdelt(raw,source):
    if len(raw)>MAX_XML:
        raise ValueError('oversized GDELT response')
    data=json.loads(raw)
    if not isinstance(data,dict):
        raise ValueError('unexpected GDELT response')
    articles=data.get('articles')
    if not isinstance(articles,list):
        raise ValueError('GDELT response has no article list')
    results=[]
    for a in articles[:150]:
        if not isinstance(a,dict):
            continue
        if str(a.get('sourcecountry','')).strip().casefold() not in ('germany','de','gm','deu'):
            continue
        lang=str(a.get('language','')).strip().casefold()
        if lang and lang not in ('german','de','deu','ger'):
            continue
        if not isinstance(a.get('url'),str) or not isinstance(a.get('title'),str):
            continue
        url=public_link(a['url'])
        title=plain(a['title'])[:300]
        try:
            seen=datetime.strptime(a.get('seendate',''),'%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
        except (ValueError,TypeError):
            continue
        if title and url:
            results.append({'title':title,'summary':'','fields':{},'url':url,
                'published':int(seen.timestamp()),'country':'DE','source':source['name'],
                'kind':'gdelt','indexed_date':True})
    return results


def classify_news(r,budget):
    if r.get('country')!='DE':
        return None
    title=r['title']
    summary=r.get('summary','')
    text=title+' '+summary
    kind=r.get('kind','news')
    if NEGATIVE.search(title) or re.search(r'\b(?:bereits vergeben|reserviert|nicht mehr verfügbar|ausverkauft)\b',title,re.I):
        return None
    is_fund=kind=='fundtruhe'
    # Fundtruhe's post body often holds the item name. News should focus on
    # actual hardware, not just an article mentioning a computer in passing.
    if not HARDWARE.search(text if is_fund or kind=='news' else title):
        return None
    if not is_fund:
        if not (GIVE.search(text) or AUCTION.search(text) or (REUSE.search(text) and AVAILABLE.search(text))):
            return None
        if re.search(r'\b(?:gesucht|spendenaufruf|sammelaktion)\b',summary,re.I) and not GIVE.search(title):
            return None
    amounts=PRICE_RE.findall(title)
    exact=None
    if len(amounts)==1:
        parsed=parse_price(amounts[0])
        if parsed and parsed[1]=='EUR':
            exact=parsed[0]
    # News prices are merely cited figures, potentially fees or bids.
    # An explicit amount above budget is not treated as a matching find.
    if exact is not None and exact>Decimal(budget):
        return None
    if is_fund:
        if not HARDWARE.search(title) and summary:
            title=(title+' — '+summary[:180])[:300]
        head='♻️ Fundtruhe • техника'
        detail=('Опубликовано в каталоге организации. Для компьютеров, ноутбуков и планшетов '
                'нужен действующий документ о праве на получение; отдельные запчасти могут '
                'иметь другие условия. Обычно самовывоз; доставка за свой счёт.')
    elif AUCTION.search(text):
        head='🔨 Аукцион / распродажа техники'
        detail='Есть упоминание аукциона или распродажи. Итоговая стоимость и доступность не подтверждены.'
    elif GIVE.search(text):
        head='🎁 Новость о возможной раздаче техники'
        detail='Упоминается бесплатная выдача или передача. Наличие, получатели и условия требуют проверки.'
    else:
        head='♻️ Новость о передаче или продаже б/у техники'
        detail='В материале есть признак передачи, продажи или повторного использования оборудования.'
    if exact is not None:
        detail+=f'\nВ заголовке упоминается {exact:.2f} € (не подтверждённая цена покупки).'
    else:
        detail+='\nЦена: не подтверждена.'
    if RESTRICTED.search(text) and not is_fund:
        detail+='\nВозможны ограничения для получателей.'
    if r.get('indexed_date'):
        detail+='\nДата относится к обнаружению материала индексом, а не обязательно к дате публикации.'
    warn='Проверь место в Германии, сроки, наличие, стоимость и условия на сайте источника.'
    if kind=='gdelt':
        warn+=' Источник индекса: The GDELT Project (https://www.gdeltproject.org/).'
    ident=hashlib.sha256(('tech-news|'+r['url']).encode()).hexdigest()
    result={'id':ident,'headline':head,'detail':detail,'warn':warn,'title':title,
            'url':r['url'],'source':r['source'],'country':'DE','published':r['published'],'key':'news'}
    if exact is not None:
        result['price_eur']=str(exact)
    return result
