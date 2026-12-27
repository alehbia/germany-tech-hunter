"""One private Telegram bot, with independent config and SQLite data."""
import asyncio
import contextlib
import json
import logging
import os
import time
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit
from pathlib import Path
from dotenv import load_dotenv

ROOT=Path(__file__).resolve().parent
load_dotenv(ROOT/".env")
from telegram import InlineKeyboardButton,InlineKeyboardMarkup,Update
from telegram.ext import Application,CommandHandler,CallbackQueryHandler
import offer_store as store
from offer_worker import scan,max_age,message,fetch
from offer_logic import parse_feed,classify
from news_sources import parse_gdelt,classify_news

CONFIG=json.loads((ROOT/"settings.json").read_text(encoding="utf-8"))
MODE=CONFIG["mode"]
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
        [InlineKeyboardButton("📋 Все найденные записи",callback_data="raw:menu")],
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
    text=f"Germany Tech Hunter 2.1\nРежим: {'включён' if store.get('enabled')=='1' else 'пауза'}\n"
    if MODE=="discount":
        text+=f"Порог: от {limit()}% (расчёт по опубликованной паре цен)\n"
    elif MODE=="tech":
        text+=f"Бюджет: до {limit()} €; новости без подтверждённой цены маркируются отдельно\n"
    text+=f"Уведомлений доставлено: {state.get('sent',0)}\nВ очереди: {state.get('pending',0)}\n\n"
    text+=f"Записей для просмотра: {raw_count()}\n\n"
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

def raw_init():
    """Add a separate cache without touching notification history or settings."""
    with store.connection() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS raw_records (
            source_url TEXT NOT NULL, url TEXT NOT NULL, source_name TEXT NOT NULL,
            title TEXT NOT NULL, published INTEGER NOT NULL, fetched INTEGER NOT NULL,
            matched INTEGER NOT NULL, note TEXT NOT NULL,
            PRIMARY KEY(source_url,url)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS raw_records_date ON raw_records(published DESC)")
        # Previous versions did not keep actual records. Re-fetch one time only,
        # without immediately retrying blocked or failed sources.
        migrated=db.execute("SELECT value FROM settings WHERE key='raw_view_migrated_v1'").fetchone()
        if not migrated:
            for src in CONFIG["sources"]:
                interval=max(900,int(src.get("interval",900)))
                db.execute("""UPDATE sources SET etag='', modified='',
                    next_at=MAX(0,next_at-?+900)
                    WHERE url=? AND (status LIKE 'OK:%' OR status LIKE 'Без изменений%')""",
                    (interval,src["url"]))
            db.execute("INSERT INTO settings(key,value) VALUES ('raw_view_migrated_v1','1')")

def raw_replace(source,records,threshold,now):
    rows={}
    kind=source.get("kind","deal")
    age=max_age(MODE) if kind!="deal" or MODE!="tech" else 2*86400
    for r in records:
        if not now-age<=r["published"]<=now+3600:
            continue
        r["kind"]=kind
        offer=classify_news(r,threshold) if MODE=="tech" and kind in ("gdelt","news","fundtruhe") else classify(r,MODE,threshold)
        note=("Подходит по текущему фильтру" if offer else
              "Не прошла фильтр тематики, цены или условий")
        rows[r["url"]]=(source["url"],r["url"],source["name"],r["title"][:300],
                         int(r["published"]),now,int(bool(offer)),note)
    # A successful fetch replaces only that source's latest view; no duplicate URLs.
    # A failed fetch or HTTP 304 leaves the previous successful snapshot intact.
    with store.connection() as db:
        db.execute("DELETE FROM raw_records WHERE source_url=?",(source["url"],))
        db.executemany("INSERT INTO raw_records VALUES (?,?,?,?,?,?,?,?)",rows.values())
    return len(rows)

def diagnostic(raw):
    # Only a short readable service error, with no request URLs or HTML dumps.
    txt=raw[:600].decode("utf-8",errors="replace").strip()
    if not txt:
        return "Пустой ответ"
    if txt.startswith("<"):
        return "Получена HTML/XML-страница вместо JSON"
    txt=" ".join(txt.split())
    txt=re.sub(r"https?://\S+","[ссылка]",txt)
    return txt[:160]

def recording_fetch(source,state,threshold,now=None,fetcher=fetch):
    raw,etag,modified=fetcher(source,state)
    kind=source.get("kind","deal")
    try:
        records=parse_gdelt(raw,source) if kind=="gdelt" else parse_feed(raw,source)
    except Exception:
        if kind=="gdelt":
            store.set("raw_diag:"+source["url"],diagnostic(raw))
        # Let the existing scanner process the error and keep its normal backoff.
        return raw,etag,modified
    raw_replace(source,records,threshold,int(time.time() if now is None else now))
    if kind=="gdelt":
        store.set("raw_diag:"+source["url"],"")
    return raw,etag,modified

def collect():
    threshold=limit()
    now=int(time.time())
    def observe(source,state):
        return recording_fetch(source,state,threshold,now=now)
    return scan(CONFIG,threshold,now=now,fetcher=observe)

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
    text=("📋 Все найденные записи\n\n"
        f"В базе просмотра: {total}\n"
        "Здесь доступны исходные результаты последней успешной проверки каждого источника. "
        "Открой ссылку, даже если запись не прошла фильтр.\n"
        "Отметка фильтра относится к моменту проверки.")
    if not total:
        text+="\n\nПока база просмотра пуста. Старые счётчики не содержали самих записей; они появятся после новой успешной проверки."
    buttons=[
        [InlineKeyboardButton(f"Все ({total})",callback_data="raw:all:0")],
        [InlineKeyboardButton(f"✅ Подходящие ({raw_count('ok')})",callback_data="raw:ok:0")],
        [InlineKeyboardButton(f"↪ Отсеянные ({raw_count('bad')})",callback_data="raw:bad:0")],
    ]
    for i,src in enumerate(CONFIG["sources"]):
        selector="s"+str(i)
        buttons.append([InlineKeyboardButton(f"{src['name']} ({raw_count(selector)})",callback_data=f"raw:{selector}:0")])
    buttons.append([InlineKeyboardButton("⬅ Главное меню",callback_data="home")])
    return text,InlineKeyboardMarkup(buttons)

def raw_view(selector,page):
    rows,total,page,pages=raw_rows(selector,page)
    names={"all":"Все записи","ok":"Подходящие","bad":"Не прошедшие фильтр"}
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
        "Germany Tech Hunter 2.1\n\nАвтомониторинг включён. Проверяет RSS и новости каждые 30–60 минут; "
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
        text="Germany Tech Hunter 2.1\nВыбери действие."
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
