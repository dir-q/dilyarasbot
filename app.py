"""Веб-сервер: веб-чат, приём сообщений WhatsApp (Meta или Twilio) и панель ресторана."""
import base64
import hashlib
import hmac
import logging
import os
import secrets
import threading
from collections import defaultdict
from xml.sax.saxutils import escape

import requests
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, session

from bot import menu, storage
from bot.dialog import Dialog
from bot.texts import say

logging.basicConfig(level=logging.INFO)
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024
locks = defaultdict(threading.Lock)


def answer(raw_user, text):
    """Общий вход для всех каналов: сообщение гостя → ответ бота."""
    user = storage.user_id(raw_user)
    with locks[user]:  # два сообщения одного гостя обрабатываем по очереди
        state = storage.load(user)
        try:
            reply = Dialog(user, state).reply(text)
        except Exception:
            logging.exception("Ошибка в диалоге")
            return {"text": say(state.get("lang", "ru"), "error"), "buttons": []}
        storage.save(user, state)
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
    for entry in (request.get_json(silent=True) or {}).get("entry", []):
        for change in entry.get("changes", []):
            for message in change.get("value", {}).get("messages", []):
                if storage.first_time(message["id"]):
                    # Отвечаем в фоне: Meta ждёт быстрый ответ 200
                    threading.Thread(target=meta_reply, args=(message,), daemon=True).start()
    return "ok"


def meta_reply(message):
    if message.get("type") == "text":
        text = answer("wa:" + message["from"], message["text"]["body"])["text"]
    else:
        text = say("ru", "media") + "\n" + say("kk", "media")
    version = os.environ.get("META_API_VERSION", "v23.0")
    try:
        r = requests.post(f"https://graph.facebook.com/{version}/{os.environ['META_PHONE_NUMBER_ID']}/messages", timeout=15,
                          headers={"Authorization": f"Bearer {os.environ['META_TOKEN']}"},
                          json={"messaging_product": "whatsapp", "to": message["from"], "type": "text", "text": {"body": text[:4096]}})
        if not r.ok:
            logging.error("Meta не приняла ответ: %s %s", r.status_code, r.text[:300])
    except (requests.RequestException, KeyError) as error:
        logging.error("Не удалось ответить в WhatsApp: %s", type(error).__name__)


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
