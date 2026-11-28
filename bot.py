"""Telegram-бот 3D Типографии: приём заявок от клиентов и с сайта."""
import asyncio
import html
import json
import logging
import os
import re
import smtplib
import sqlite3
import time
import urllib.request
from email.message import EmailMessage

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove
from aiogram.utils.keyboard import InlineKeyboardBuilder

TOKEN = os.environ["BOT_TOKEN"]
DATA_DIR = os.getenv("DATA_DIR", "data")
DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "requests.db"))
WEB_PORT = int(os.getenv("PORT") or os.getenv("WEB_PORT") or 8080)
ALLOWED_ORIGIN = os.getenv("ALLOWED_ORIGIN", "*")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")


def resolve_team_chat():
    """Берёт TEAM_CHAT_ID и проверяет его через Telegram. Если это супергруппа,
    у неё ID с приставкой -100, её подставляем автоматически."""
    raw = int(os.getenv("TEAM_CHAT_ID", "-5520804066"))
    candidates = [raw] if raw < -10**12 else [raw, int("-100" + str(abs(raw)))]
    for cid in candidates:
        try:
            url = f"https://api.telegram.org/bot{TOKEN}/getChat?chat_id={cid}"
            with urllib.request.urlopen(url, timeout=10) as resp:
                if json.load(resp).get("ok"):
                    log.info("Чат команды: %s", cid)
                    return cid
        except Exception:
            continue
    log.warning("Не удалось проверить чат команды %s: бот добавлен в группу?", raw)
    return raw


TEAM_CHAT_ID = resolve_team_chat()
esc = html.escape

KINDS = {"figure": "Фигурка или коллекционная модель", "corp": "Корпоративные изделия",
         "part": "Техническая деталь или корпус", "other": "Другое"}
MATS = {"PLA": "PLA", "PETG": "PETG", "ABS": "ABS / ASA", "TPU": "TPU", "PA": "Нейлон", "?": "Не знаю, подскажите"}
FINS = {"none": "Без обработки", "sand": "Шлифовка", "paint": "Шлифовка и покраска"}
MODELS = {"have": "Есть готовая модель", "need": "Нужна разработка модели"}
FIELDS = [("kind", "Что"), ("mat", "Материал"), ("size", "Размер"), ("qty", "Количество"),
          ("fin", "Обработка"), ("model", "Модель"), ("desc", "Описание"),
          ("estimate", "Расчёт на сайте"), ("term", "Срок по расчёту")]
STATUS = {"new": "🆕 Новая", "work": "🔧 В работе", "done": "✅ Выполнена", "rejected": "❌ Отклонена"}
CLIENT_STATUS = {"work": "мы взяли её в работу 🔧", "done": "она выполнена ✅",
                 "rejected": "к сожалению, мы не можем её принять. Напишите нам, если хотите обсудить детали."}

BTN_NEW, BTN_MY, BTN_TG = "Оставить заявку", "Мои заявки", "Связаться в Telegram"
MENU = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_NEW), KeyboardButton(text=BTN_MY)]], resize_keyboard=True)
CONTACT_KB = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Поделиться номером", request_contact=True)],
                                           [KeyboardButton(text=BTN_TG)]], resize_keyboard=True, one_time_keyboard=True)

# ---------- База данных ----------
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute("""CREATE TABLE IF NOT EXISTS requests(
    id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT DEFAULT CURRENT_TIMESTAMP,
    source TEXT, user_id INTEGER, username TEXT, name TEXT, contact TEXT,
    data TEXT, status TEXT DEFAULT 'new', team_msg_id INTEGER, assignee TEXT)""")
db.commit()


def get(rid):
    return db.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()


def clean(v, n):
    return str(v or "").strip()[:n]


def make_pairs(a):
    return [[label, a[k]] for k, label in FIELDS if a.get(k)]


def create_request(source, user_id, username, name, contact, answers, files):
    data = json.dumps({"fields": make_pairs(answers), "files": files}, ensure_ascii=False)
    cur = db.execute("INSERT INTO requests(source,user_id,username,name,contact,data) VALUES(?,?,?,?,?,?)",
                     (source, user_id, username, name, contact, data))
    db.commit()
    return cur.lastrowid


def card(r):
    d = json.loads(r["data"])
    lines = [f"<b>Заявка #{r['id']}</b> · {STATUS[r['status']]}",
             f"Источник: {'сайт' if r['source'] == 'site' else 'Telegram'} · {r['created'][:16]} UTC",
             f"<b>Клиент:</b> {esc(r['name'])}", f"<b>Контакт:</b> {esc(r['contact'])}"]
    if r["username"]:
        lines.append(f"<b>Telegram:</b> @{esc(r['username'])}")
    lines += [f"<b>{k}:</b> {esc(v)}" for k, v in d["fields"]]
    if r["assignee"]:
        lines.append(f"<b>Ответственный:</b> {esc(r['assignee'])}")
    lines.append("\n<i>Ответьте на это сообщение, чтобы написать клиенту.</i>")
    return "\n".join(lines)


def team_kb(rid, status):
    b = InlineKeyboardBuilder()
    if status == "new":
        b.button(text="Взять в работу", callback_data=f"st:{rid}:work")
        b.button(text="Отклонить", callback_data=f"st:{rid}:rejected")
    elif status == "work":
        b.button(text="Выполнена", callback_data=f"st:{rid}:done")
        b.button(text="Отклонить", callback_data=f"st:{rid}:rejected")
    b.adjust(2)
    return b.as_markup() if status in ("new", "work") else None


def send_email(subject, body):
    host = os.getenv("SMTP_HOST")
    if not host:
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, os.getenv("SMTP_USER"), os.getenv("EMAIL_TO")
    msg.set_content(body)
    with smtplib.SMTP_SSL(host, int(os.getenv("SMTP_PORT", "465"))) as s:
        s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD"))
        s.send_message(msg)


async def publish(bot, rid):
    """Отправляет карточку заявки в чат команды и копию на почту."""
    r = get(rid)
    if TEAM_CHAT_ID:
        msg = await bot.send_message(TEAM_CHAT_ID, card(r), reply_markup=team_kb(rid, "new"))
        db.execute("UPDATE requests SET team_msg_id=? WHERE id=?", (msg.message_id, rid))
        db.commit()
        for kind, fid in json.loads(r["data"])["files"]:
            try:
                send = bot.send_photo if kind == "photo" else bot.send_document
                await send(TEAM_CHAT_ID, fid, reply_to_message_id=msg.message_id)
            except TelegramAPIError:
                log.exception("не удалось переслать файл")
    else:
        log.error("TEAM_CHAT_ID не задан, заявка #%s не отправлена в Telegram", rid)
    try:
        body = re.sub(r"<[^>]+>", "", card(r).replace("\n<i>", "\n<i>"))
        await asyncio.to_thread(send_email, f"Заявка #{rid} — 3D Типография", html.unescape(body))
    except Exception:
        log.exception("не удалось отправить письмо")


# ---------- Общие команды ----------
common = Router()


@common.message(Command("id"))
async def show_id(m: Message):
    await m.answer(f"ID этого чата: <code>{m.chat.id}</code>")


# ---------- Команда ----------
team = Router()
team.message.filter(F.chat.id == TEAM_CHAT_ID)
team.callback_query.filter(F.message.chat.id == TEAM_CHAT_ID)


@team.callback_query(F.data.startswith("st:"))
async def on_status(cb: CallbackQuery, bot: Bot):
    _, rid, status = cb.data.split(":")
    rid = int(rid)
    if status not in STATUS or not get(rid):
        return await cb.answer()
    who = cb.from_user.full_name if status == "work" else None
    db.execute("UPDATE requests SET status=?, assignee=COALESCE(?,assignee) WHERE id=?", (status, who, rid))
    db.commit()
    r = get(rid)
    await cb.message.edit_text(card(r), reply_markup=team_kb(rid, status))
    if r["user_id"] and status in CLIENT_STATUS:
        try:
            await bot.send_message(r["user_id"], f"Заявка #{rid}: {CLIENT_STATUS[status]}")
        except TelegramAPIError:
            pass
    await cb.answer("Статус обновлён")


@team.message(Command("list"))
async def list_open(m: Message):
    rows = db.execute("SELECT * FROM requests WHERE status IN ('new','work') ORDER BY id").fetchall()
    if not rows:
        return await m.answer("Открытых заявок нет.")
    await m.answer("\n".join(f"#{r['id']} · {STATUS[r['status']]} · {esc(r['name'])}" for r in rows[-30:]))


@team.message(F.reply_to_message)
async def reply_to_client(m: Message, bot: Bot):
    src = m.reply_to_message
    if not src.from_user or src.from_user.id != bot.id:
        return
    found = re.search(r"#(\d+)", src.text or src.caption or "")
    r = get(int(found[1])) if found else None
    if not r:
        return
    if not r["user_id"]:
        return await m.reply(f"Это заявка с сайта, ответьте клиенту напрямую: {r['contact']}")
    try:
        await bot.send_message(r["user_id"], f"Сообщение от 3D Типографии по заявке #{r['id']}:")
        await m.copy_to(r["user_id"])
        await m.reply("Отправлено клиенту ✓")
    except TelegramAPIError:
        await m.reply("Не удалось доставить: клиент мог заблокировать бота.")


# ---------- Клиент ----------
client = Router()
client.message.filter(F.chat.type == "private")
client.callback_query.filter(F.message.chat.type == "private")


class Form(StatesGroup):
    kind = State()
    mat = State()
    size = State()
    qty = State()
    fin = State()
    model = State()
    desc = State()
    files = State()
    contact = State()
    confirm = State()


def kb(prefix, opts):
    b = InlineKeyboardBuilder()
    for k, v in opts.items():
        b.button(text=v, callback_data=f"{prefix}:{k}")
    b.adjust(1)
    return b.as_markup()


def one_button(text, data):
    b = InlineKeyboardBuilder()
    b.button(text=text, callback_data=data)
    return b.as_markup()


async def pick(cb: CallbackQuery, state: FSMContext, opts, key):
    label = opts[cb.data.split(":", 1)[1]]
    await state.update_data(**{key: label})
    await cb.message.edit_text(f"{cb.message.text}\n→ <b>{esc(label)}</b>")
    await cb.answer()


@client.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Здравствуйте! Это бот 3D Типографии. Мы разрабатываем и печатаем пластиковые изделия "
                   "для бизнеса и частных лиц.\n\nНажмите «Оставить заявку» и ответьте на несколько вопросов.",
                   reply_markup=MENU)


@client.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=MENU)


@client.message(Command("new"))
@client.message(F.text == BTN_NEW)
async def new(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Form.kind)
    await m.answer("Что нужно изготовить? В любой момент можно отменить командой /cancel.", reply_markup=MENU)
    await m.answer("Выберите вариант:", reply_markup=kb("kind", KINDS))


@client.message(Command("my"))
@client.message(F.text == BTN_MY)
async def my(m: Message):
    rows = db.execute("SELECT * FROM requests WHERE user_id=? ORDER BY id DESC LIMIT 5", (m.from_user.id,)).fetchall()
    if not rows:
        return await m.answer("У вас пока нет заявок.", reply_markup=MENU)
    await m.answer("\n".join(f"#{r['id']} · {STATUS[r['status']]} · {r['created'][:10]}" for r in rows))


@client.callback_query(Form.kind, F.data.startswith("kind:"))
async def h_kind(cb: CallbackQuery, state: FSMContext):
    await pick(cb, state, KINDS, "kind")
    await state.set_state(Form.mat)
    await cb.message.answer("Из какого материала печатать?", reply_markup=kb("mat", MATS))


@client.callback_query(Form.mat, F.data.startswith("mat:"))
async def h_mat(cb: CallbackQuery, state: FSMContext):
    await pick(cb, state, MATS, "mat")
    await state.set_state(Form.size)
    await cb.message.answer("Какой размер по самой длинной стороне, в сантиметрах? Например: 12. "
                            "Если не знаете, напишите «не знаю».")


@client.message(Form.size, F.text)
async def h_size(m: Message, state: FSMContext):
    await state.update_data(size=clean(m.text, 50))
    await state.set_state(Form.qty)
    await m.answer("Сколько штук нужно?")


@client.message(Form.qty, F.text)
async def h_qty(m: Message, state: FSMContext):
    if not m.text.strip().isdigit() or not 0 < int(m.text) <= 100000:
        return await m.answer("Введите количество числом, например: 5")
    await state.update_data(qty=m.text.strip())
    await state.set_state(Form.fin)
    await m.answer("Нужна ли обработка?", reply_markup=kb("fin", FINS))


@client.callback_query(Form.fin, F.data.startswith("fin:"))
async def h_fin(cb: CallbackQuery, state: FSMContext):
    await pick(cb, state, FINS, "fin")
    await state.set_state(Form.model)
    await cb.message.answer("Есть ли у вас 3D-модель?", reply_markup=kb("model", MODELS))


@client.callback_query(Form.model, F.data.startswith("model:"))
async def h_model(cb: CallbackQuery, state: FSMContext):
    await pick(cb, state, MODELS, "model")
    await state.set_state(Form.desc)
    await cb.message.answer("Опишите задачу: для чего изделие, какие у него особенности, нужны ли цвета и логотип.")


@client.message(Form.desc, F.text)
async def h_desc(m: Message, state: FSMContext):
    await state.update_data(desc=clean(m.text, 2000), files=[])
    await state.set_state(Form.files)
    await m.answer("Пришлите фото, эскизы или файл модели (STL, STEP, ZIP), можно несколько. "
                   "Когда закончите, нажмите «Готово».", reply_markup=one_button("Готово, без файлов", "files_done"))


@client.message(Form.files, F.photo | F.document)
async def h_file(m: Message, state: FSMContext):
    files = (await state.get_data()).get("files", [])
    if len(files) >= 10:
        return await m.answer("Максимум 10 файлов. Нажмите «Готово».", reply_markup=one_button("Готово", "files_done"))
    files.append(["photo", m.photo[-1].file_id] if m.photo else ["document", m.document.file_id])
    await state.update_data(files=files)
    await m.answer(f"Принято файлов: {len(files)}. Пришлите ещё или нажмите «Готово».",
                   reply_markup=one_button("Готово", "files_done"))


@client.callback_query(Form.files, F.data == "files_done")
async def h_files_done(cb: CallbackQuery, state: FSMContext):
    await cb.message.edit_reply_markup(reply_markup=None)
    await state.set_state(Form.contact)
    await cb.message.answer("Как с вами связаться? Поделитесь номером, напишите телефон или почту, "
                            "или выберите связь через Telegram.", reply_markup=CONTACT_KB)
    await cb.answer()


@client.message(Form.contact, F.contact | F.text)
async def h_contact(m: Message, state: FSMContext):
    if m.contact:
        contact = m.contact.phone_number
    elif m.text == BTN_TG:
        u = m.from_user.username
        contact = f"Telegram @{u}" if u else "Telegram (без username, писать через бота)"
    else:
        contact = clean(m.text, 150)
    await state.update_data(contact=contact)
    d = await state.get_data()
    summary = "\n".join(f"<b>{k}:</b> {esc(v)}" for k, v in make_pairs(d))
    await state.set_state(Form.confirm)
    await m.answer(f"Проверьте заявку:\n\n{summary}\n<b>Контакт:</b> {esc(contact)}\n"
                   f"<b>Файлов:</b> {len(d.get('files', []))}", reply_markup=MENU)
    b = InlineKeyboardBuilder()
    b.button(text="Отправить", callback_data="send")
    b.button(text="Отменить", callback_data="abort")
    await m.answer("Всё верно?", reply_markup=b.as_markup())


@client.callback_query(Form.confirm, F.data == "send")
async def h_send(cb: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await state.clear()
    u = cb.from_user
    rid = create_request("bot", u.id, u.username, u.full_name, d["contact"], d, d.get("files", []))
    await cb.message.edit_text(f"Заявка #{rid} принята. Менеджер свяжется с вами в течение рабочего дня. "
                               "Статус можно посмотреть в разделе «Мои заявки».")
    await cb.answer()
    await publish(bot, rid)


@client.callback_query(Form.confirm, F.data == "abort")
async def h_abort(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.edit_text("Заявка отменена.")
    await cb.answer()


@client.message(StateFilter(None))
async def free_message(m: Message, bot: Bot):
    r = db.execute("SELECT * FROM requests WHERE user_id=? AND status IN ('new','work') ORDER BY id DESC LIMIT 1",
                   (m.from_user.id,)).fetchone()
    if not r or not TEAM_CHAT_ID:
        return await m.answer("Нажмите «Оставить заявку», чтобы описать задачу.", reply_markup=MENU)
    head = f"💬 #{r['id']} {m.from_user.full_name}"
    if m.text:
        await bot.send_message(TEAM_CHAT_ID, f"{esc(head)}:\n{esc(m.text)}", reply_to_message_id=r["team_msg_id"])
    else:
        await m.copy_to(TEAM_CHAT_ID, caption=f"{head}\n{m.caption or ''}"[:1000], reply_to_message_id=r["team_msg_id"])
    await m.answer("Передали сообщение команде.")


# ---------- Приём заявок с сайта ----------
CORS = {"Access-Control-Allow-Origin": ALLOWED_ORIGIN, "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type"}
HITS = {}


async def api_options(_):
    return web.Response(headers=CORS)


async def api_health(_):
    return web.json_response({"ok": True})


async def api_request(request: web.Request):
    ip = request.headers.get("X-Forwarded-For", request.remote or "").split(",")[0].strip()
    now = time.time()
    HITS[ip] = [t for t in HITS.get(ip, []) if now - t < 3600]
    if len(HITS[ip]) >= 5:
        return web.json_response({"ok": False, "error": "rate_limit"}, status=429, headers=CORS)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False}, status=400, headers=CORS)
    if data.get("website"):  # скрытое поле-ловушка для ботов
        return web.json_response({"ok": True}, headers=CORS)
    name, contact, desc = clean(data.get("name"), 100), clean(data.get("contact"), 150), clean(data.get("desc"), 2000)
    if not (name and contact and desc):
        return web.json_response({"ok": False, "error": "required"}, status=400, headers=CORS)
    answers = {"kind": KINDS.get(data.get("kind"), clean(data.get("kind"), 60)),
               "mat": MATS.get(data.get("mat"), clean(data.get("mat"), 30)),
               "size": clean(data.get("size"), 10) and clean(data.get("size"), 10) + " см",
               "qty": clean(data.get("qty"), 10),
               "fin": FINS.get(data.get("fin"), clean(data.get("fin"), 30)),
               "model": MODELS.get(data.get("model"), clean(data.get("model"), 30)),
               "desc": desc, "estimate": clean(data.get("estimate"), 60), "term": clean(data.get("term"), 60)}
    HITS[ip].append(now)
    rid = create_request("site", None, None, name, contact, answers, [])
    await publish(request.app["bot"], rid)
    return web.json_response({"ok": True, "id": rid}, headers=CORS)


async def main():
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_routers(common, team, client)
    app = web.Application()
    app["bot"] = bot
    app.router.add_get("/health", api_health)
    app.router.add_route("OPTIONS", "/api/request", api_options)
    app.router.add_post("/api/request", api_request)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", WEB_PORT).start()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
