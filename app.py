"""Веб-сервер: веб-чат, приём сообщений WhatsApp (Meta, 360dialog или Twilio) и панель ресторана."""
import base64
import hashlib
import hmac
import logging
import os
import secrets
import threading
import sys
import time
import traceback
from collections import defaultdict
from xml.sax.saxutils import escape

import requests
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, session

from bot import menu, storage
from bot.dialog import Dialog
from bot.texts import say

logging.basicConfig(level=logging.INFO, format="%(levelname)s pid=%(process)d thread=%(threadName)s %(name)s: %(message)s")
logging.getLogger("urllib3.connectionpool").setLevel(logging.DEBUG)
logging.warning("WA NET V2: diagnostics enabled pid=%s", os.getpid())
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024
locks = defaultdict(threading.Lock)


def answer(raw_user, text):
    """Общий вход для всех каналов: сообщение гостя → ответ бота."""
    logging.warning("WA DEBUG: answer entered")
    user = storage.user_id(raw_user)
    with locks[user]:  # два сообщения одного гостя обрабатываем по очереди
        logging.warning("WA DEBUG: lock acquired; loading state")
        state = storage.load(user)
        logging.warning("WA DEBUG: state loaded; dialog starting")
        try:
            reply = Dialog(user, state).reply(text)
            logging.warning("WA DEBUG: dialog finished")
        except Exception:
            logging.exception("Ошибка в диалоге")
            return {"text": say(state.get("lang", "ru"), "error"), "buttons": []}
        logging.warning("WA DEBUG: saving state")
        storage.save(user, state)
        logging.warning("WA DEBUG: state saved")
        return reply


# --- Веб-чат ---------------------------------------------------------------

@app.get("/")
def chat_page():
    return render_template("chat.html")


@app.post("/api/chat")
def chat_api():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    user, text = str(data.get("user") or "")[:64], str(data.get("text") or "")[:1000]
    if len(user) < 8:
        abort(400)
    return jsonify(answer("web:" + user, text))


@app.get("/health")
def health():
    return {"ok": True, "dishes": len(menu.MENU)}


# --- WhatsApp через Meta Cloud API --------------------------------------------

@app.get("/whatsapp/meta")
def meta_verify():
    """Meta один раз проверяет адрес: присылает наш секретный VERIFY_TOKEN и ждёт challenge обратно."""
    token = os.environ.get("META_VERIFY_TOKEN", "")
    if token and hmac.compare_digest(request.args.get("hub.verify_token", "").encode(), token.encode()):
        return Response(request.args.get("hub.challenge", ""), mimetype="text/plain")
    abort(403)


@app.post("/whatsapp/meta")
def meta_message():
    secret = os.environ.get("META_APP_SECRET", "")
    expected = "sha256=" + hmac.new(secret.encode(), request.get_data(), hashlib.sha256).hexdigest()
    if not secret or not hmac.compare_digest(request.headers.get("X-Hub-Signature-256", "").encode(), expected.encode()):
        abort(403)  # сообщение прислала не Meta
    receive(meta_reply)
    return "ok"


def receive(reply):
    """Достаёт сообщения гостей из запроса. У Meta и 360dialog формат одинаковый."""
    data = request.get_json(silent=True) or {}
    logging.warning("WA DEBUG: webhook keys=%s", list(data.keys()))
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            logging.warning("WA DEBUG: messages=%s statuses=%s", len(value.get("messages", [])), len(value.get("statuses", [])))
            for message in value.get("messages", []):
                logging.warning("WA DEBUG: incoming type=%s", message.get("type"))
                logging.warning("WA DEBUG: checking duplicate")
                if storage.first_time(message["id"]):
                    logging.warning("WA DEBUG: new message; starting thread")
                    threading.Thread(target=logged_reply, args=(reply, message), daemon=True).start()
                else:
                    logging.warning("WA DEBUG: duplicate skipped")


def logged_reply(reply, message):
    logging.warning("WA DEBUG: thread started")
    try:
        reply(message)
    except Exception as error:
        logging.error("WA DEBUG: thread failed: %s", type(error).__name__)
        raise
    finally:
        logging.warning("WA DEBUG: thread finished")


def meta_reply(message):
    version = os.environ.get("META_API_VERSION", "v23.0")
    send(message, f"https://graph.facebook.com/{version}/{os.environ.get('META_PHONE_NUMBER_ID')}/messages",
         {"Authorization": f"Bearer {os.environ.get('META_TOKEN')}"}, "Meta")


def send(message, url, headers, service):
    """Готовит ответ на сообщение гостя и отправляет его в WhatsApp."""
    logging.warning("WA DEBUG: preparing reply via %s", service)
    # Если гость скрыл номер, вместо него приходит from_user_id, и отвечать надо в поле recipient
    field, sender = ("to", message["from"]) if message.get("from") else ("recipient", message["from_user_id"])
    if message.get("type") == "text":
        text = answer("wa:" + sender, message["text"]["body"])["text"]
    else:
        text = say("ru", "media") + "\n" + say("kk", "media")
    started = time.monotonic()
    target = threading.get_ident()
    request_id = secrets.token_hex(4)
    done = threading.Event()

    def watchdog():
        if done.is_set():
            return
        frame = sys._current_frames().get(target)
        # Only file/function/line metadata: no locals, tokens or message bodies.
        stack = " > ".join(f"{os.path.basename(f.filename)}:{f.lineno}:{f.name}"
                           for f in traceback.extract_stack(frame)) if frame else "thread missing"
        logging.warning("WA NET %s: WATCHDOG elapsed=%.1fs pid=%s stack=%s",
                        request_id, time.monotonic() - started, os.getpid(), stack)

    timer = threading.Timer(30, watchdog)
    timer.daemon = True
    timer.start()
    try:
        logging.warning("WA NET %s: sending API request via %s connect=10s read=15s", request_id, service)
        with requests.post(url, headers=headers, timeout=(10, 15), stream=True, json={
            "messaging_product": "whatsapp", "recipient_type": "individual", field: sender, "type": "text", "text": {"body": text[:4096]}}) as r:
            logging.warning("WA NET %s: API HTTP %s headers received elapsed=%.2fs", request_id, r.status_code, time.monotonic() - started)
            r.content
            logging.warning("WA NET %s: response body received elapsed=%.2fs", request_id, time.monotonic() - started)
            if r.status_code == 429:
                logging.error("%s: API rate limit (HTTP 429)", service)
            elif not r.ok:
                logging.error("%s: API rejected request HTTP %s", service, r.status_code)
    except Exception as error:
        logging.error("WA NET %s: exception=%s elapsed=%.2fs", request_id, type(error).__name__, time.monotonic() - started)
        if not isinstance(error, requests.RequestException):
            raise
    finally:
        done.set()
        timer.cancel()
        logging.warning("WA NET %s: request finished elapsed=%.2fs", request_id, time.monotonic() - started)


# --- WhatsApp через песочницу 360dialog (без Facebook) ----------------------------

D360 = "https://waba-sandbox.360dialog.io/v1"


def d360_secret():
    """360dialog не подписывает запросы. Поэтому в адресе есть секретная часть, её знают только он и мы."""
    key = os.environ.get("D360_API_KEY", "")
    return hmac.new(key.encode(), b"webhook", hashlib.sha256).hexdigest()[:32] if key else ""


@app.post("/whatsapp/360dialog/<secret>")
def d360_message(secret):
    if not d360_secret() or not hmac.compare_digest(secret.encode(), d360_secret().encode()):
        abort(403)
    receive(d360_reply)
    return "ok"


def d360_reply(message):
    send(message, D360 + "/messages", {"D360-API-KEY": os.environ["D360_API_KEY"]}, "360dialog")


def d360_connect():
    """При запуске сами сообщаем 360dialog адрес бота. RENDER_EXTERNAL_URL сервер Render задаёт автоматически."""
    site = os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if not d360_secret() or not site:
        return
    try:
        r = requests.post(D360 + "/configs/webhook", headers={"D360-API-KEY": os.environ["D360_API_KEY"]}, timeout=15,
                          json={"url": f"{site.rstrip('/')}/whatsapp/360dialog/{d360_secret()}"})
        logging.info("360dialog: адрес бота %s", "записан" if r.ok else f"не принят, ошибка {r.status_code}")
    except requests.RequestException as error:
        logging.error("360dialog: не удалось записать адрес бота: %s", type(error).__name__)


threading.Thread(target=d360_connect, daemon=True).start()


# --- WhatsApp через песочницу Twilio --------------------------------------------

@app.post("/whatsapp/twilio")
def twilio_message():
    token = os.environ.get("TWILIO_AUTH_TOKEN", "")
    # Подпись Twilio: адрес + все поля формы по алфавиту, HMAC-SHA1 с нашим токеном
    url = os.environ.get("PUBLIC_URL", request.url_root).rstrip("/") + "/whatsapp/twilio"
    payload = url + "".join(k + v for k in sorted(request.form) for v in sorted(set(request.form.getlist(k))))
    expected = base64.b64encode(hmac.new(token.encode(), payload.encode(), hashlib.sha1).digest())
    if not token or not hmac.compare_digest(request.headers.get("X-Twilio-Signature", "").encode(), expected):
        abort(403)
    if not storage.first_time(request.form.get("MessageSid", "")):
        return Response("<Response/>", mimetype="text/xml")
    body = request.form.get("Body", "")
    text = answer("wa:" + request.form.get("From", ""), body)["text"] if body else say("ru", "media") + "\n" + say("kk", "media")
    parts, part = [], ""
    for line in text.split("\n"):  # Twilio режет сообщения длиннее 1600 символов, делим сами
        if len(part) + len(line) > 1500:
            parts.append(part)
            part = ""
        part += line[:1500] + "\n"
    parts.append(part)
    xml = "".join(f"<Message>{escape(p.strip())}</Message>" for p in parts if p.strip())
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{xml}</Response>', mimetype="text/xml")


# --- Панель ресторана ----------------------------------------------------------------

CUISINE_NAMES = {"asian": "азиатская кухня", "turkish": "турецкая кухня", "kazakh": "казахская кухня", "uzbek": "узбекская кухня",
                 "fastfood": "фастфуд", "european": "европейская кухня", "breakfast": "завтрак", "coffee": "кофе", "dessert": "десерты",
                 "family": "семейный ресторан"}


@app.route("/panel", methods=["GET", "POST"])
def panel():
    """Статистику и состав заказов видят все (чтобы жюри могло проверить). Адреса видит только менеджер с паролем."""
    password = os.environ.get("PANEL_PASSWORD", "")
    if request.method == "POST":
        session["manager"] = bool(password) and hmac.compare_digest(request.form.get("password", "").encode(), password.encode())
        return redirect("/panel")
    orders = storage.orders()
    return render_template(
        "panel.html", orders=orders, manager=session.get("manager", False), can_login=bool(password),
        revenue=sum(o["total"] for o in orders), average=round(sum(o["total"] for o in orders) / len(orders)) if orders else 0,
        wants=[(CUISINE_NAMES.get(v, v), n) for v, n in storage.top("want")], missing=storage.top("missing"), questions=storage.top("operator"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
