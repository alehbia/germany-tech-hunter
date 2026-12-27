"""One private Telegram bot, with independent config and SQLite data."""
import asyncio
import contextlib
import json
import logging
import os
import time
from pathlib import Path
from dotenv import load_dotenv

ROOT=Path(__file__).resolve().parent
load_dotenv(ROOT/".env")
from telegram import InlineKeyboardButton,InlineKeyboardMarkup,Update
from telegram.ext import Application,CommandHandler,CallbackQueryHandler
import offer_store as store
from offer_worker import scan,max_age,message
from classified_mail import read_saved_search_mail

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
    text=f"{CONFIG['title']}\nРежим: {'включён' if store.get('enabled')=='1' else 'пауза'}\n"
    if MODE=="discount":
        text+=f"Порог: от {limit()}% (расчёт по опубликованной паре цен)\n"
    elif MODE=="tech":
        text+=f"Бюджет: до {limit()} €; объявления без цены маркируются отдельно\n"
    text+=f"Уведомлений доставлено: {state.get('sent',0)}\nВ очереди: {state.get('pending',0)}\n\n"
    for src in CONFIG["sources"]:
        text+=f"• {src['name']}: {store.source(src['url'])['status']}\n"
    if MODE=="tech":
        text+=f"• Kleinanzeigen: {store.source('imap://kleinanzeigen-alerts')['status']}\n"
    return text


def collect():
    found=scan(CONFIG,limit())
    if MODE=="tech":
        found+=read_saved_search_mail(limit())
    return found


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
        CONFIG["title"]+"\n\nАвтомониторинг включён. Проверяет источники каждые 15 минут; "
        "сообщения отправляются только тебе.\n"
        "Никаких автоматических покупок, заказов или заявок.",
        reply_markup=keyboard())
    context.application.create_task(perform(context.application))


async def menu(update,context):
    q=update.callback_query
    await q.answer()
    if not owner(update):
        return
    if q.data=="status":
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
    await q.edit_message_text(text,reply_markup=keyboard())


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
    app=Application.builder().token(os.environ["BOT_TOKEN"]).post_init(post_init).post_stop(post_stop).build()
    app.add_handler(CommandHandler("start",start))
    app.add_handler(CallbackQueryHandler(menu))
    app.run_polling()


if __name__=="__main__":
    main()
