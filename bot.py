"""One private Telegram bot, with independent config and SQLite data."""
import asyncio
import contextlib
import json
import logging
import os
import time
import re
import hashlib
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit
from pathlib import Path
from decimal import Decimal
from urllib.error import HTTPError, URLError
from xml.etree.ElementTree import ParseError
from dotenv import load_dotenv

ROOT=Path(__file__).resolve().parent
load_dotenv(ROOT/".env")
from telegram import InlineKeyboardButton,InlineKeyboardMarkup,Update
from telegram.ext import Application,CommandHandler,CallbackQueryHandler
import offer_store as store
from offer_worker import max_age,message,fetch,retry_after,INTERVAL
from offer_logic import parse_feed,classify,PRICE_RE,parse_price,price_pair,CONDITIONAL,CONTEST
from news_sources import parse_gdelt,classify_news,GIVE,AUCTION,REUSE,AVAILABLE

CONFIG=json.loads((ROOT/"settings.json").read_text(encoding="utf-8"))
MODE=CONFIG["mode"]
# Direct product feed from a German hardware retailer; no account or mail.
if MODE=="tech" and not any("mindfactory.de" in src["url"] for src in CONFIG["sources"]):
    CONFIG["sources"].append({"name":"Mindfactory — уценка и акции", "country":"DE",
        "url":"https://www.mindfactory.de/schnaepp_shop_rss.xml","kind":"deal","interval":3600})

ADMIN_ID=int(os.getenv("ADMIN_ID","407615803"))
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log=logging.getLogger(__name__)


def owner(update):
    return bool(update.effective_chat and update.effective_user and
                update.effective_chat.type=="private" and update.effective_user.id==ADMIN_ID)


def limit():
    return int(store.get("limit",str(CONFIG.get("limit",80))))


def keyboard():
    rows=[
        [InlineKeyboardButton("🔎 Проверить сейчас",callback_data="scan")],
        [InlineKeyboardButton("💻 Найденная компьютерная техника",callback_data="raw:menu")],
        [InlineKeyboardButton("📊 Источники и статистика",callback_data="status")],
        [InlineKeyboardButton("▶️ Включить",callback_data="resume"),
         InlineKeyboardButton("⏸ Пауза",callback_data="pause")]
    ]
    if MODE=="discount":
        rows.insert(1,[InlineKeyboardButton("От 80%",callback_data="limit:80"),
                       InlineKeyboardButton("От 90%",callback_data="limit:90")])
    elif MODE=="tech":
        rows.insert(1,[InlineKeyboardButton("До 10 €",callback_data="limit:10"),
                       InlineKeyboardButton("До 20 €",callback_data="limit:20"),
                       InlineKeyboardButton("До 50 €",callback_data="limit:50")])
    return InlineKeyboardMarkup(rows)


def status():
    state=store.stats()
    text=f"Germany Tech Hunter 2.2\nРежим: {'включён' if store.get('enabled')=='1' else 'пауза'}\n"
    if MODE=="discount":
        text+=f"Порог: от {limit()}% (расчёт по опубликованной паре цен)\n"
    elif MODE=="tech":
        text+=f"Бюджет: до {limit()} €; новости без подтверждённой цены маркируются отдельно\n"
    text+=f"Уведомлений доставлено: {state.get('sent',0)}\nВ очереди: {state.get('pending',0)}\n\n"
    text+=f"Техники для просмотра: {raw_count()}\n\n"
    for src in CONFIG["sources"]:
        text+=f"• {src['name']}: {store.source(src['url'])['status']}\n"
        if src.get("kind")=="gdelt":
            diagnostic=store.get("raw_diag:"+src["url"])
            if diagnostic and "Недоступен" in store.source(src["url"])["status"]:
                text+=f"  Ответ источника: {diagnostic}\n"

    if MODE=="tech":
        text+="\nЛичные аккаунты и почта не используются."
    return text


PAGE_SIZE=5
COMPUTER=re.compile(
    r"\b(?:laptops?|notebooks?|netbooks?|chromebooks?|macbooks?|thinkpads?|thinkcentres?|"
    r"computers?|rechner[n]?|desktop(?:s|rechner)?|mini[- ]?pcs?|gaming[- ]?pcs?|"
    r"pcs?|tablets?|ipads?|imacs?|mac mini|surface (?:pro|go|laptop)|galaxy tab|"
    r"latitude|optiplex|ideapad|elitebook|probook|vivobook|aspire|precision workstation|"
    r"workstations?|raspberry pi|mainboards?|motherboards?|grafikkarten?|graphikkarten?|"
    r"prozessoren?|cpu[s]?|gpu[s]?|arbeitsspeicher|ram[- ]?riegel|ram|ddr[345]|ssd[s]?|hdd[s]?|"
    r"festplatten?|monitore?|computertechnik|pc[- ]?hardware|it[- ]?hardware|it[- ]?geräte|"
    r"computerteile|pc[- ]?teile|pc[- ]?netzteil[e]?|computerspende[n]?|laptopspende[n]?|"
    r"notebook[- ]?display[s]?|rtx[ -]?\d{3,4}|gtx[ -]?\d{3,4}|radeon rx[ -]?\d{3,4}|"
    r"ryzen[ -]?[3579]|core i[3579]|intel core|samsung 9[789]0 (?:pro|evo))\b",
    re.I
)
NONTECH=re.compile(r"\b(?:parfum|parfüm|parfuem|eau de toilette|eau de parfum|duftwasser|"
    r"kosmetik|make[- ]?up|shampoo|duschgel|deo|deodorant|kleid|kleidung|jacke|jacken|"
    r"schuhe|sneaker|stiefel|jeans|hose|hosen|t[- ]?shirts?|pullover|hoodies?|mode|"
    r"handtasche|rucksack|badeanzug|bikini|socken|unterwäsche|"
    r"perfume|fragrance|clothing|shoes|dress|shirt|sweater|shampoo|"
    r"pc[- ]?spiel[e]?|pc[- ]?games?|spielcode|game key|softwarelizenz|"
    r"antivirus|vpn[- ]?abo|windows[- ]?key|office[- ]?lizenz|steam[- ]?key)\b",re.I)
ACCESSORY_ONLY=re.compile(r"\b(?:laptop|notebook|tablet|ipad|macbook)[- ]?(?:hülle|tasche|rucksack|ständer|schutzfolie|"
    r"schutzhülle|sleeve|case|halterung)\b|^(?:hülle|schutzhülle|schutzfolie|tasche|"
    r"rucksack|ständer|halterung|case|sleeve|ladekabel|usb[- ]?kabel|ladestation)\b",re.I)
NOT_OFFER_NEWS=re.compile(r"\b(?:kaufberatung|vergleichstest|produkttest|review|gewinnspiel|"
    r"verlosung|betrug|gestohlen|diebstahl|spendenaufruf|gesucht|sammelaktion)\b",re.I)

def tech_candidate(title,summary="",kind="deal"):
    title=title or ""
    if NONTECH.search(title) or ACCESSORY_ONLY.search(title):
        return False
    if kind=="fundtruhe":
        # The Mastodon RSS description may contain the actual article name.
        if NONTECH.search(summary) or ACCESSORY_ONLY.search(summary):
            return False
        return bool(COMPUTER.search(title+" "+summary))
    if kind in ("gdelt","news"):
        t=title+" "+summary
        if NOT_OFFER_NEWS.search(title):
            return False
        # Not a generic article about computing: must mention a possible transfer,
        # clearance, auction or reuse opportunity.
        hardware=COMPUTER.search(title) or (
            (GIVE.search(title) or AUCTION.search(title) or REUSE.search(title)) and COMPUTER.search(summary))
        return bool(hardware and (GIVE.search(t) or AUCTION.search(t) or
                                  (REUSE.search(t) and AVAILABLE.search(t))))
    return bool(COMPUTER.search(title))

NOT_DIRECT_PRICE=re.compile(r"\b(?:gutschein|coupon|cashback|rabattcode|monatlich|rate|miete|leasing|abo|"
                            r"anzahlung|pfand|versandkosten|preisfehler|gewinnspiel|pro monat)\b|"
                            r"\d+(?:[,.]\d+)?\s*€\s*(?:rabatt|ersparnis|sparen)",re.I)

def record_price(r,offer):
    if offer and "price_eur" in offer:
        try:
            return Decimal(offer["price_eur"])
        except Exception:
            pass
    if r.get("kind")=="deal":
        pair=price_pair(r)
        if pair and pair[0][1]=="EUR":
            return pair[0][0]
        if re.search(r"zu verschenken|kostenlos abzugeben",r["title"],re.I):
            return Decimal(0)
        amounts=PRICE_RE.findall(r["title"])
        if len(amounts)==1:
            val=parse_price(amounts[0])
            if val and val[1]=="EUR":
                return val[0]
    return None

def raw_init():
    with store.connection() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS raw_records (
            source_url TEXT NOT NULL, url TEXT NOT NULL, source_name TEXT NOT NULL,
            title TEXT NOT NULL, published INTEGER NOT NULL, fetched INTEGER NOT NULL,
            matched INTEGER NOT NULL, note TEXT NOT NULL,
            PRIMARY KEY(source_url,url)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS raw_records_date ON raw_records(published DESC)")
        migrated=db.execute("SELECT value FROM settings WHERE key='raw_tech_only_v2'").fetchone()
        if not migrated:
            # Remove off-topic previous cache while preserving all unrelated
            # settings, offer history and delivery state.
            for row in db.execute("SELECT source_url,url,title FROM raw_records").fetchall():
                kind=next((src.get("kind","deal") for src in CONFIG["sources"] if src["url"]==row["source_url"]),"deal")
                if not tech_candidate(row["title"],"",kind):
                    db.execute("DELETE FROM raw_records WHERE source_url=? AND url=?",(row["source_url"],row["url"]))
            # Successful sources are allowed a single refresh after >=15 min.
            # Do not reset errors or rate-limit pauses.
            for src in CONFIG["sources"]:
                interval=max(900,int(src.get("interval",900)))
                db.execute("""UPDATE sources SET etag='', modified='',
                    next_at=MAX(0,next_at-?+900)
                    WHERE url=? AND (status LIKE 'OK:%' OR status LIKE 'Без изменений%')""",
                    (interval,src["url"]))
            db.execute("INSERT INTO settings(key,value) VALUES ('raw_tech_only_v2','1')")

def raw_replace(source,records,threshold,now):
    rows={}
    offers={}
    kind=source.get("kind","deal")
    age=max_age(MODE) if kind!="deal" or MODE!="tech" else 2*86400
    total=0
    for r in records:
        if not now-age<=r["published"]<=now+3600:
            continue
        total+=1
        r["kind"]=kind
        if not tech_candidate(r["title"],r.get("summary",""),kind):
            continue
        offer=classify_news(r,threshold) if kind in ("gdelt","news","fundtruhe") else classify(r,MODE,threshold)
        price=record_price(r,offer)
        uncertain=kind=="deal" and (NOT_DIRECT_PRICE.search(r["title"]) or CONDITIONAL.search(r["title"]) or CONTEST.search(r["title"]))
        if uncertain:
            offer=None
            price=None
        if kind=="deal" and offer is None and price is not None and price<=Decimal(threshold):
            # Models and components accepted by the more specific hardware matcher.
            offer={"id":hashlib.sha256(("tech-model|"+r["url"]+"|"+str(price)).encode()).hexdigest(),
                   "headline":"💻 Компьютерная техника • Германия","detail":f"Указана цена: {price:.2f} €.",
                   "warn":"Проверь, что цена относится к товару, а также наличие, доставку и состояние.",
                   "price_eur":str(price),"key":"tech-model","title":r["title"],"url":r["url"],
                   "source":source["name"],"country":"DE","published":r["published"]}
        if kind=="fundtruhe":
            note="Условия организации и доступность нужно проверить."
        elif kind in ("gdelt","news"):
            note="Возможность получить технику; цена и наличие не подтверждены."
            if price is not None:
                note+=f" В тексте: {price:.2f} €."
        elif price is None:
            note="Цена не указана в заголовке — проверь по ссылке."
        elif price>Decimal(threshold):
            note=f"Цена в источнике {price:.2f} € — выше бюджета {threshold} €."
        else:
            note=f"Указана цена {price:.2f} €; проверь условия, доставку и наличие."
        title=r["title"]
        if kind=="fundtruhe" and not COMPUTER.search(title):
            title=(title+" — "+r.get("summary","")[:180])[:300]
        rows[r["url"]]=(source["url"],r["url"],source["name"],title[:300],
                         int(r["published"]),now,int(bool(offer)),note)
        if offer:
            offers[offer["id"]]=offer
    with store.connection() as db:
        db.execute("DELETE FROM raw_records WHERE source_url=?",(source["url"],))
        db.executemany("INSERT INTO raw_records VALUES (?,?,?,?,?,?,?,?)",rows.values())
    return total,len(rows),list(offers.values())

def diagnostic(raw):
    txt=raw[:600].decode("utf-8",errors="replace").strip()
    if not txt:
        return "Пустой ответ"
    if txt.startswith("<"):
        return "Получена HTML/XML-страница вместо JSON"
    return re.sub(r"https?://\S+","[ссылка]"," ".join(txt.split()))[:160]

def collect(fetcher=fetch,now=None):
    """Retrieve actual RSS/API data once, filter before saving or sending."""
    threshold=limit()
    now=int(time.time() if now is None else now)
    fresh=0
    for source in CONFIG["sources"]:
        url=source["url"]
        state=store.source(url)
        if now<state["next_at"]:
            continue
        etag,modified=state["etag"] or "",state["modified"] or ""
        interval=max(INTERVAL,int(source.get("interval",INTERVAL)))
        kind=source.get("kind","deal")
        try:
            raw,new_etag,new_modified=fetcher(source,state)
            try:
                records=parse_gdelt(raw,source) if kind=="gdelt" else parse_feed(raw,source)
            except (ValueError,ParseError):
                if kind=="gdelt":
                    store.set("raw_diag:"+url,diagnostic(raw))
                raise
            total,tech,found=raw_replace(source,records,threshold,now)
            if kind=="gdelt":
                store.set("raw_diag:"+url,"")
            for offer in found:
                if store.enqueue(offer,now):
                    fresh+=1
            store.save_source(url,new_etag,new_modified,now+interval,
                              f"OK: техника {tech} из {total}; подходят {len(found)}",tech)
        except HTTPError as exc:
            if exc.code==304:
                store.save_source(url,etag,modified,now+interval,"Без изменений (304)",state["last_count"])
            else:
                delay=retry_after(exc.headers.get("Retry-After") if exc.headers else None,now) if exc.code==429 else 86400 if exc.code in (401,403,404) else 3600
                store.save_source(url,etag,modified,now+delay,f"HTTP {exc.code}; пауза",0)
        except (OSError,ValueError,ParseError,URLError) as exc:
            store.save_source(url,etag,modified,now+3600,f"Недоступен: {type(exc).__name__}; пауза",0)
    return fresh

def raw_where(selector):
    if selector=="all":
        return "",()
    if selector=="ok":
        return " WHERE matched=1",()
    if selector=="bad":
        return " WHERE matched=0",()
    if selector.startswith("s") and selector[1:].isdigit():
        i=int(selector[1:])
        if 0<=i<len(CONFIG["sources"]):
            return " WHERE source_url=?",(CONFIG["sources"][i]["url"],)
    raise ValueError("Invalid source selector")

def raw_count(selector="all"):
    where,args=raw_where(selector)
    with store.connection() as db:
        return db.execute("SELECT COUNT(*) FROM raw_records"+where,args).fetchone()[0]

def raw_rows(selector,page):
    where,args=raw_where(selector)
    with store.connection() as db:
        total=db.execute("SELECT COUNT(*) FROM raw_records"+where,args).fetchone()[0]
        pages=max(1,(total+PAGE_SIZE-1)//PAGE_SIZE)
        page=max(0,min(page,pages-1))
        rows=db.execute("SELECT * FROM raw_records"+where+
                        " ORDER BY published DESC,source_url,url LIMIT ? OFFSET ?",
                        args+(PAGE_SIZE,page*PAGE_SIZE)).fetchall()
        return [dict(row) for row in rows],total,page,pages

def raw_menu():
    total=raw_count()
    text=("💻 Найденная компьютерная техника\n\n"
        f"Компьютерной техники: {total}\n"
        "Здесь только компьютерная техника и новости о её передаче, распродаже или аукционах. "
        "Варианты дороже бюджета или без указанной цены отмечены отдельно.\n"
        "Отметка фильтра относится к моменту проверки.")
    if not total:
        text+="\n\nПока база просмотра пуста. Старые счётчики не содержали самих записей; они появятся после новой успешной проверки."
    buttons=[
        [InlineKeyboardButton(f"Вся компьютерная техника ({total})",callback_data="raw:all:0")],
        [InlineKeyboardButton(f"✅ Подходящие ({raw_count('ok')})",callback_data="raw:ok:0")],
        [InlineKeyboardButton(f"↪ Вне бюджета/без точных условий ({raw_count('bad')})",callback_data="raw:bad:0")],
    ]
    for i,src in enumerate(CONFIG["sources"]):
        selector="s"+str(i)
        buttons.append([InlineKeyboardButton(f"{src['name']} ({raw_count(selector)})",callback_data=f"raw:{selector}:0")])
    buttons.append([InlineKeyboardButton("♻ Открыть каталог Fundtruhe",url="https://computertruhe.de/fundtruhe/")])
    buttons.append([InlineKeyboardButton("⬅ Главное меню",callback_data="home")])
    return text,InlineKeyboardMarkup(buttons)

def raw_view(selector,page):
    rows,total,page,pages=raw_rows(selector,page)
    names={"all":"Вся компьютерная техника","ok":"Подходящие","bad":"Техника вне фильтра цены или условий"}
    title=names.get(selector)
    if title is None:
        title=CONFIG["sources"][int(selector[1:])]["name"]
    text=f"📋 {title}\nВсего: {total} • Страница {page+1}/{pages}\n\n"
    buttons=[]
    for n,r in enumerate(rows,start=page*PAGE_SIZE+1):
        try:
            date=datetime.fromtimestamp(r["published"],timezone.utc).astimezone(ZoneInfo("Europe/Berlin")).strftime("%d.%m %H:%M")
        except Exception:
            date=datetime.fromtimestamp(r["published"],timezone.utc).strftime("%d.%m %H:%M UTC")
        text+=f"{n}. {'✅' if r['matched'] else '↪'} {r['title']}\n{r['source_name']} • {date}\n{r['note']}\n\n"
        url=r["url"]
        if len(url)<=2000 and urlsplit(url).scheme=="https":
            buttons.append([InlineKeyboardButton(f"{n}. Открыть источник",url=url)])
    if not rows:
        text+="Записей нет. Проверь статус источников; новые данные появятся при очередном успешном запросе."
    nav=[]
    if page>0:
        nav.append(InlineKeyboardButton("⬅ Назад",callback_data=f"raw:{selector}:{page-1}"))
    if page+1<pages:
        nav.append(InlineKeyboardButton("Далее ➡",callback_data=f"raw:{selector}:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("📋 Источники и фильтры",callback_data="raw:menu")])
    buttons.append([InlineKeyboardButton("⬅ Главное меню",callback_data="home")])
    return text,InlineKeyboardMarkup(buttons)



async def perform(app,force=False):
    if app.bot_data.get("busy"):
        return "Проверка уже выполняется."
    if store.get("enabled")!="1" or not store.get("report_chat"):
        return "Мониторинг на паузе, нажми «Включить»."
    app.bot_data["busy"]=True
    try:
        fresh=await asyncio.to_thread(collect)
        if store.get("enabled")!="1":
            return "Поставлено на паузу."
        for _ in range(8):
            if store.get("enabled")!="1":
                break
            batch=store.next_batch(int(time.time()),max_age(MODE),limit=1,mode=MODE,threshold=limit())
            if not batch:
                break
            offer=batch[0]
            try:
                await app.bot.send_message(int(store.get("report_chat")),message(offer),
                                           disable_web_page_preview=True)
                store.mark_sent(offer["id"])
            except Exception as exc:
                # Do not repeat an ambiguous delivery. State remains 'attempted'.
                log.warning("Alert delivery uncertain: %s",type(exc).__name__)
        return f"Новых предложений: {fresh}. Проверено с учётом допустимых интервалов.\n"+status()
    except Exception as exc:
        log.warning("Scan failed: %s",type(exc).__name__)
        return "Проверка завершилась с ошибкой. Смотри статус источников."
    finally:
        app.bot_data["busy"]=False


async def start(update:Update,context):
    if not owner(update):
        return
    store.set("report_chat",update.effective_chat.id)
    store.set("enabled","1")
    await update.effective_message.reply_text(
        "Germany Tech Hunter 2.2\n\nАвтомониторинг включён. Проверяет RSS и новости каждые 30–60 минут; "
        "сообщения отправляются только тебе.\n"
        "Никаких автоматических покупок, заказов или заявок.",
        reply_markup=keyboard())
    context.application.create_task(scan_manual(context.application,update.effective_chat.id))


async def menu(update,context):
    q=update.callback_query
    await q.answer()
    if not owner(update):
        return
    markup=keyboard()
    if q.data=="home":
        text="Germany Tech Hunter 2.2\nВыбери действие."
    elif q.data=="raw:menu":
        text,markup=raw_menu()
    elif q.data.startswith("raw:"):
        try:
            _,selector,page=q.data.split(":")
            text,markup=raw_view(selector,int(page))
        except (ValueError,IndexError):
            text,markup=raw_menu()
    elif q.data=="status":
        text=status()
    elif q.data=="pause":
        store.set("enabled","0")
        text="Мониторинг поставлен на паузу."
    elif q.data=="resume":
        store.set("enabled","1")
        store.set("report_chat",update.effective_chat.id)
        text="Мониторинг включён."
        context.application.create_task(perform(context.application))
    elif q.data=="scan":
        text="Проверяю доступные источники с соблюдением интервалов запросов."
        context.application.create_task(scan_manual(context.application,update.effective_chat.id))
    elif q.data.startswith("limit:"):
        value=int(q.data.split(":")[1])
        valid=(MODE=="discount" and value in (80,90)) or (MODE=="tech" and value in (10,20,50))
        if not valid:
            return
        store.set("limit",value)
        text=status()
    else:
        return
    try:
        await q.edit_message_text(text,reply_markup=markup,disable_web_page_preview=True)
    except Exception as exc:
        if "message is not modified" not in str(exc).casefold():
            raise


async def scan_manual(app,chat_id):
    report=await perform(app)
    try:
        await app.bot.send_message(chat_id,report,reply_markup=keyboard())
    except Exception:
        pass


async def worker(app):
    await asyncio.sleep(10)
    while True:
        await perform(app)
        await asyncio.sleep(15*60)


async def post_init(app):
    app.bot_data["worker"]=asyncio.create_task(worker(app))


async def post_stop(app):
    task=app.bot_data.pop("worker",None)
    if task:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def main():
    store.init()
    raw_init()
    app=Application.builder().token(os.environ["BOT_TOKEN"]).post_init(post_init).post_stop(post_stop).build()
    app.add_handler(CommandHandler("start",start))
    app.add_handler(CallbackQueryHandler(menu))
    app.run_polling()


if __name__=="__main__":
    main()
