"""Диалог: что ответить гостю. Один и тот же код работает для WhatsApp и веб-чата.

Состояние гостя (словарь state):
  want     пожелания: people, budget, spicy, cuisine, restaurant, exclude, time
  cart     заказ: [[id блюда, количество], ...]
  order    доставка: method, zone, address, branch, time, payment
  stage    какой вопрос бот задал последним: ask_people, options, cart, upsell, method, address, ..., confirm
"""
import re
from datetime import datetime, timedelta
from itertools import combinations
from math import ceil

from . import ai, menu, picker, removal, schedule, smalltalk, storage
from .texts import T, CUISINE_KK, KIND_NAMES, WITHOUT, RESTRICTION_KK, feed_text, money, people_text, say
from . import diet
from .understand import EACH, RESTRICTION_WORDS, VERB, Text, chosen_set, language, no_kinds, other_city, parse, parse_items, protein

ITEM = menu.BY_ID
# «Нас 20, юбилей»: повод и компания, а не блюдо
OCCASION = (r"юбиле|корпоратив|праздн|вечерин|свадьб|рожден|банкет|свидан|встреч|офис|обед|ужин|перекус|пикник|семь|друз|подруг|коллег|компан|гост|дет[иея]|взросл|родител|муж|жен[аыуе]|мама|папа|сын|доч|"
            r"девоч|мальчик|парн|девушк|мужчин|женщин|студент|туган|той\b|мереке|отбас|дос|кыз|жигит|бюджет|человек|скидк|привет|салем|спасибо|рахмет|пожалуйст|голод|вечер|утр|сегодн|завтр|кино|матч|поминк|годовщин|учеб|работ|школ")
CHECKOUT = ("method", "branch", "address", "zone", "time", "payment", "confirm")
MAX_QTY, MAX_PEOPLE = 50, 60
CHANGE_RX = "врем|уакыт|адрес|мекен|оплат|толем|доставк|жеткиз|самовывоз"


class Dialog:
    def __init__(self, user, state, moment=None):
        self.user, self.s = user, state
        self.now = moment or schedule.now()
        self.lines = []       # готовые строки ответа
        self.biggest = False  # просят самое большое блюдо
        self.buttons = []     # подсказки-кнопки, их видно только в веб-чате
        for key, empty in (("want", {}), ("order", {}), ("cart", []), ("shown", []), ("lang", "ru"), ("stage", None)):
            state.setdefault(key, empty)

    # --- мелкие помощники ---

    @property
    def lang(self):
        return self.s["lang"]

    def t(self, key, **values):
        return say(self.lang, key, **values)

    def add(self, key, **values):
        self.lines.append(self.t(key, **values))

    def stage(self, name, *buttons):
        self.s["stage"] = name
        self.buttons = [b[1] if self.lang == "kk" else b[0] for b in buttons]

    def cuisine(self, rest):
        return CUISINE_KK[rest] if self.lang == "kk" else menu.RESTAURANTS[rest]["cuisine"]

    def hours(self, rest):
        parts = [f"{b['opens']}–{b['closes']}" for b in menu.RESTAURANTS[rest]["branches"]]
        if len(parts) == 1:
            return parts[0]
        return ", ".join(f"{b['address'].split(', ')[1]}: {p}" for b, p in zip(menu.RESTAURANTS[rest]["branches"], parts))

    def when(self, moment):
        clock = moment.strftime("%H:%M")
        if clock == "00:00":  # «сегодня в 00:00» можно понять по-разному, поэтому пишем «в полночь»
            days = (moment.date() - self.now.date()).days
            if days in (1, 2):
                return self.t("midnight_today" if days == 1 else "midnight_tomorrow")
        if moment.date() == self.now.date():
            return self.t("today", t=clock)
        if (moment.date() - self.now.date()).days == 1:
            return self.t("tomorrow", t=clock)
        return moment.strftime("%d.%m %H:%M")

    def what(self, restrictions):
        if "животное" in restrictions:  # мясо и молочное уже входят
            restrictions = [r for r in restrictions if r not in ("мясо", "молочное", "яйца", "рыба", "мед")]
        return ", ".join(RESTRICTION_KK.get(r, r) if self.lang == "kk" else "продукты животного происхождения" if r == "животное" else r for r in restrictions)

    def without(self, restrictions):
        """«без мяса, молочного»"""
        return self.what(restrictions) if self.lang == "kk" else ", ".join(WITHOUT.get(r, r) for r in restrictions)

    def rest(self):
        return ITEM[self.s["cart"][0][0]]["restaurant"] if self.s["cart"] else None

    def line(self, item_id, qty=1, number=None):
        m = ITEM[item_id]
        portion = f", {m['portion']}" if m["portion"] else ""
        spicy = " 🌶" if m["spicy_dish"] else ""
        price = money(m["price_kzt"]) if qty == 1 else f"{qty} × {money(m['price_kzt'])} = {money(qty * m['price_kzt'])}"
        return f"{f'{number}.' if number else '•'} {m['title']}{portion}{spicy}: {price}"

    # --- главный вход ---

    def reply(self, text):
        if self.s.pop("ask_allergy", None) and len(menu.words(text)) <= 5 and diet.products(menu.norm(text)):
            text = "аллергия на " + re.sub(r"^\W*(?:на|у меня на)\s+", "", text, flags=re.I)  # ответ на вопрос «На что аллергия?»
        text = self.take_set(text)
        before, self.text = self.s["stage"], text
        skipped = no_kinds(text)
        plain = re.sub(diet.NO_ALLERGY.replace("е", "[её]"), " ", text, flags=re.I).strip(" ,.") if re.search(diet.NO_ALLERGY, menu.norm(text)) else text
        city, plain = other_city(plain or text, before)
        gone = (self.fewer(plain) or self.removal(plain)) if not city else None
        if gone:  # «лагман не надо»: блюдо убираем, остальную фразу разбираем как обычно
            plain = "нет" if gone[0] == "refuse" else gone[2] or " . "
        r = parse(plain or text, before, self.lang)  # «аллергии нет, плов на двоих»: разбираем только заказ
        if skipped and not (gone and gone[0] == "less"):  # «напитки не нужны»: в набор и в добавку их не берём
            self.s["want"]["no_kinds"] = list(dict.fromkeys(self.s["want"].get("no_kinds", []) + skipped))
        r["ingredient"] = None if r["objection"] else diet.question(text)
        self.food = bool(re.search(rf"{diet.EMERGENCY}|{diet.HEALTH}|{diet.NO_ALLERGY}|гарантир|безопасн", menu.norm(text)))
        if city:  # туда не возим: адрес и способ доставки из этого сообщения не берём
            r["city"], r["place"], r["lang"] = city, None, language(text, self.lang)
            for key in ("address", "zone", "area"):
                r.pop(key, None)
        if gone:
            r["gone"], r["lang"] = gone, language(text, self.lang)
            r["intents"] -= {"yes", "no", "change"} if gone[0] != "refuse" else set()
        r["special"] = r["special"] or bool(gone) or bool(city) or bool(r["ingredient"]) or self.food or r["allergy"]  # об аллергии отвечают только правила, не AI
        nothing = not (r["intents"] or r["items"] or any(k in r for k in ("people", "budget", "spicy", "cuisine", "restaurant", "exclude", "time", "method", "zone", "address", "payment")) or r["vague"] or r["qty"] or r["list"] or r["special"] or r["diets"])
        if skipped and nothing and self.s["cart"]:  # «без напитков», а их в заказе и нет
            self.s["lang"] = r["lang"]
            self.show_cart()
            self.ask_again_cart()
            return {"text": "\n".join(self.lines).strip(), "buttons": self.buttons}
        picked = before == "options" and re.search(r"\d|перв|втор|трет|биринш|екинш|ушинш", menu.norm(text))
        if r["place"] and r["correction"] and before in CHECKOUT:
            r["intents"] = set()
        self.topic = None if r["place"] and before in CHECKOUT else smalltalk.topic(menu.norm(text), urgent=self.about_order(r))
        if self.topic and self.topic[0] == "payment" and self.s["cart"] and not re.search(r"\bкак\b|\bкалай\b", menu.norm(text)):
            self.topic = None  # это ответ на вопрос об оплате
        if ai.enabled() and not r["special"] and not r["diets"] and (not self.topic or self.topic[0] in smalltalk.FREE and not self.about_order(r)) and (self.topic or r["left"] or nothing or "offtopic" in r["intents"]) and not picked and before not in ("address", "zone") and not r["intents"] & {"hack", "discount"}:
            ai.merge(r, ai.understand(text, self.s.get("question", "")))
            if skipped:  # AI мог вернуть «напиток» как блюдо, хотя гость от напитков отказался
                r["items"] = [i for i in r["items"] if not no_kinds("без " + " ".join(i["words"]))]
        self.s["lang"] = r["lang"]
        self.route(r, plain if gone and gone[0] == "less" else text)
        if not self.lines:
            self.add("unclear")
        if self.lines[0] == self.t("unclear"):  # не поняли дважды подряд: объясняем иначе
            self.s["misses"] = self.s.get("misses", 0) + 1
            if self.s["misses"] > 1:
                self.lines[0] = self.t("unclear2")
        else:
            self.s["misses"] = 0
        self.s["question"] = self.lines[-1]
        answer = "\n".join(self.lines).replace("24:00", "00:00").strip()  # в базе полночь записана как 24:00
        answer = re.sub(r"\n{3,}", "\n\n", answer)
        answer = re.sub(r"«([^«»\n]*)«([^«»\n]*)»([^«»\n]*)»", r"«\1„\2“\3»", answer)  # кавычки внутри кавычек
        return {"text": answer, "buttons": self.buttons}

    def route(self, r, text):
        s, intents, stage = self.s, r["intents"], self.s["stage"]
        first = not s.get("greeted")
        if r["qty"] and not r["qty"]["unit"] and not stage and not s["cart"]:
            r["people"] = r["qty"]["n"]  # просто «2» в начале разговора
        s["greeted"] = True
        if r.get("city"):
            storage.event("missing", f"доставка: {r['city']}")
            self.add("other_city", city="" if r["city"] == "другой город" else f" ({r['city']})", suburb=", ".join(z for z in menu.DELIVERY["suburb"] if z != "пригород"))
            if "cancel" not in intents and not self.about_order({**r, "special": False}):
                if s["cart"] or stage:
                    return self.ask_again()
                self.add("ask_wish")
                return self.stage("ask_people")
        if "cancel" in intents and re.search(r"\bотмени\w*", menu.norm(text)) and self.in_cart([i for i in r["items"] if i["words"]]):
            intents.discard("cancel")  # «отмени колу»: убираем одно блюдо, а не весь заказ
            r["remove"] = True
        if "cancel" in intents:
            self.cancel()
            first = False
            if not self.about_order(r):
                self.add("cancelled")
                return self.stage("ask_people")
            stage, intents = None, intents - {"cancel"}  # «отмена, хочу плов»: сразу собираем новый
            self.add("cancel_new")
        if r.get("gone") and self.take_out(r):
            return
        if r["compare"]:
            return self.compare(r)
        if (r["ingredient"] or self.food or r["allergy"] or r.get("exclude") or r["kids"]) and self.food_question(r, text):
            return
        if r["what_is"] and self.what_is(r):
            return
        if r["objection"]:
            self.objection(r, text)
            if self.lines and not (r["special_change"] or r.get("people") or r.get("budget")):
                named = self.lines[-1] != self.t("sorry_what")
                return self.recommend() if named and s["want"].get("people") else self.ask_again()
        if len(menu.words(text)) > 8 or r["special"] or r["diets"]:  # в длинной фразе незнакомые слова это не блюда
            r["items"] = [i for i in r["items"] if any(menu.dish_word(w) or menu.stem(w) in menu.SIMILAR for w in i["words"]) or self.asked_for(i, text)]
        if stage == "ask_people" and not r.get("people") and "budget" not in r:
            m = re.search(r"\b\d{1,3}\b", text)
            if m and int(m[0]):
                r["people"] = int(m[0])

        if intents & {"cheaper", "price", "delivery_info", "hours", "order_status"}:
            intents.discard("offtopic")  # «почему так дорого?» это о заказе
        if "hack" not in intents and "discount" not in intents and self.chat(r, text):
            return
        if intents & {"hack", "offtopic"} and "discount" not in intents:
            if "hack" not in intents:
                return self.offtopic()
            self.add("hack")
            return self.ask_again()
        if "discount" in intents:
            self.add("discount")
            r["items"] = [i for i in r["items"] if i["words"] and all(menu.expand(w) for w in i["words"])]
            if not (r.get("people") or r.get("budget") or r["items"]):
                return self.ask_again()
        if "who" in intents and not (r["items"] or r.get("people") or r.get("budget")):
            self.add("hello")
            return self.ask_again()
        if self.info(r):
            return
        if first and "greet" in intents:
            self.add("hi")

        if s["cart"] and r.get("cuisine") == "dessert" and not (r.get("people") or r.get("budget") or r["items"] or r["remove"]):
            return self.show_kind("dessert", self.rest())  # «а десерт есть?»: добавка к заказу, а не новый заказ
        changed = self.remember(r)
        if changed is None:
            return
        if r.get("alien"):
            self.add("alien", names=", ".join(menu.RESTAURANTS))
            return self.ask_again()

        if stage in ("ask_people", "ask_spicy") and "any" in intents:
            return self.recommend()
        if stage == "options":
            if r["qty"] and r["qty"]["unit"] and r["qty"]["n"] <= MAX_QTY:  # «2 штуки», а номер ещё не назван
                s["opt_qty"] = r["qty"]["n"]
                return self.add("qty_noted", n=r["qty"]["n"])
            if "other" in intents and not r["items"] and s.get("more"):
                return self.options([ITEM[i] for i in s["more"]], "of_kind", s.get("opt_qty"), s.get("opt_add"))
            if r["qty"] and r["qty"]["more"]:
                return self.add("choose")
            if intents & {"cheaper", "price"} and not r["items"] and not changed and s.get("options"):
                if "price" in intents:
                    return self.add("choose")
                self.set_cart([[min(s["options"], key=lambda i: ITEM[i]["price_kzt"]), s.get("opt_qty") or 1]])
                return
            if self.pick_option(r, text):
                return
            words = [w for i in r["items"] for w in i["words"]]
            if words and s.get("opt_words") and all(map(protein, words)):  # «хочу шашлык», потом «из баранины»
                narrow = menu.search(s["opt_words"] + words)
                if narrow:
                    return self.options(self.spread(narrow), "found", s.get("opt_qty"), s.get("opt_add"), words=s["opt_words"])
            if changed == ["people"] and not r["items"]:
                s["opt_qty"] = r["people"]
                return self.add("qty_noted", n=r["people"])
            if s["cart"] and s.get("opt_add"):  # выбирали добавку, заказ остаётся
                stage = s["stage"] = "cart"
            elif set(changed) & {"method", "zone", "address", "time", "payment"} and set(changed) <= {"method", "zone", "address", "time", "payment"} and not r["items"]:
                return self.add("choose")
        if stage == "closed":
            if "yes" in intents or text.strip() == "1":
                s["want"]["preorder"] = True
                return self.dish_request(s.pop("later")) if s.get("later") else self.recommend()
            if "no" in intents or "other" in intents:
                s["want"].pop("restaurant", None)
                return self.recommend()
        if r["list"] and not (r.get("people") or r.get("budget")):
            return self.show_kind(r["list"], r.get("restaurant") or self.rest() or s["want"].get("restaurant"))
        if s["cart"] and r["qty"] and r["qty"]["unit"]:
            self.noted([c for c in changed if c in ("budget", "method", "zone")])
        if s["cart"] and self.quantity(r):
            return
        if s["cart"] and stage in CHECKOUT and "other" in intents and not re.search("вариант|блюд|тагам|нуска", menu.norm(text)):
            intents.add("change")
        early = not s["order"].get("address") and (s["order"].get("method") == "delivery" or stage == "method") and stage in ("cart", "upsell", "method")
        fix = s["order"].get("address") and r["correction"] and stage in CHECKOUT
        if r["place"] and s["cart"] and (early or fix) and "address" not in changed and not any(menu.search(i["words"]) for i in r["items"]):
            s["order"].update(method="delivery", address=r["place"])  # адрес раньше вопроса о нём
            r["items"], r["intents"] = [], set()
            changed.append("address")
            changed = [c for c in changed if c not in ("budget", "people")]
        if s["cart"] and stage in (*CHECKOUT, "cart", "upsell") and "change" in intents and not r["items"] and (stage in CHECKOUT or re.search(CHANGE_RX, menu.norm(text))):
            self.checkout_answer(r, text, [c for c in changed if c in ("time", "address", "payment", "method", "zone")])
            return
        items = [i for i in r["items"] if i["words"]]
        if s["cart"] and changed and not (r["add"] or r["remove"] or r["replace"]):  # «на самом деле нас 6»: лишние слова это не блюда
            items = [i for i in items if any(menu.dish_word(w) for w in i["words"])]
        # Прилагательные вроде «романтический» не блюда, если остальное понятно.
        if changed or r.get("cuisine") or r["vague"]:
            items = [i for i in items if not all(self.is_adjective(w) and not menu.expand(w) and menu.stem(w) not in menu.FOREIGN for w in i["words"])]
        proteins = list(dict.fromkeys(protein(w) for i in items for w in i["words"]))
        generic = bool(proteins) and all(proteins) and not any(i["qty"] for i in items) and not (r["add"] or r["remove"] or r["replace"])
        if generic and s["want"].get("people"):  # «что-то с мясом», «он любит мясо, а я рыбу»
            s["want"].update(proteins=proteins, exclude=[e for e in s["want"].get("exclude", []) if e not in proteins])
            if not r.get("restaurant") and s["cart"]:
                s["want"].pop("restaurant", None)
            return self.recommend()
        drinks = [w for i in items for w in i["words"]]
        if items and r["meal"] and s["want"].get("people") and all(menu.search(i["words"]) and menu.search(i["words"])[0]["kind"] == "drink" for i in items):
            s["want"]["drink"] = drinks[:1]
            return self.recommend()
        self.biggest = r["biggest"]
        if s["cart"] and self.instead(text):
            return
        if s["cart"] and items and re.search(r"\bгде\b|\bкайда\b|\bкуда (?:дел|пропал|исчез)", menu.norm(text)):  # «а где бешбармак?»
            hit = self.in_cart(items)
            if hit:
                self.add("in_order", name=ITEM[hit[0]]["title"])
                self.show_cart()
                return self.ask_again()
            if any(self.find(i, self.rest()) for i in items):
                return self.same_rest(items)
        if s["cart"] and stage != "options":
            if self.cart_edit(r, text, items):
                return
            if self.cart_answer(r, text, items, changed):
                return
        if len(r.get("restaurants", [])) > 1 and len(items) == len(r["restaurants"]):
            self.add("one_rest", first=r["restaurants"][0], second=", ".join(r["restaurants"][1:]))
            s["want"]["restaurant"] = r["restaurants"][0]
            return self.dish_request(items[:1])
        if items and not r["wants"] and not changed and all(not (menu.dish_word(w) if r["question"] else menu.expand(w)) for i in items for w in i["words"]) \
                and (sum(len(i["words"]) for i in items) > 1 or r["question"]):
            return self.offtopic()  # «кто президент Франции?»: это не про еду
        if items and (changed or r["vague"]) and not r["wants"] or r["vague"] and changed:
            items = [i for i in items if i.get("named") or self.unknown_dish(i, text) or any(menu.expand(w) or menu.stem(w) in menu.FOREIGN for w in i["words"])]  # «нас 20, юбилей»: юбилей не ищем в меню
        if items:
            return self.dish_request(items)
        if "cheaper" in intents and not s["cart"] and not s["want"].get("people"):
            meals = [m for m in menu.MENU if m["kind"] == "main" and picker.is_meal(m, {}) and picker.allowed(m, s["want"]) and schedule.can_order_now(m["restaurant"], self.now)]
            if meals:
                return self.options(sorted(meals, key=lambda m: m["price_kzt"])[:5], "cheapest")
        if "again" in intents:
            return self.repeat_last()
        if "other" in intents or "cheaper" in intents:
            return self.recommend(other=bool(s["want"].get("people")))
        if changed or r["vague"] or r.get("cuisine") or r.get("restaurant") or stage in ("ask_people", "ask_spicy"):
            wish = s["want"]
            if set(changed) <= {"time", "method", "zone", "address", "payment", "note"} and not r["vague"] and not wish.get("people"):
                self.add("ask_wish")
                return self.stage("ask_people")
            return self.recommend()
        if "greet" in intents:
            self.lines = [self.t("hello")]
            return self.stage(None, ("Что-нибудь до 5000", "5000 теңгеге дейін бірдеңе"), ("Азиатское на двоих", "Екі адамға азиялық тамақ"),
                              ("Нас 12, бюджет 40000", "Біз 12 адамбыз, бюджет 40000"))
        if "thanks" in intents or "bye" in intents:
            return self.add("thanks" if "thanks" in intents else "bye")
        if "any" in intents:  # «не знаю, чего хочу»
            return self.recommend()
        if "yes" in intents or r["wants"]:
            self.add("ask_wish")
            return self.stage("ask_people")
        if "no" in intents:
            return self.add("ask_instead")
        self.add("unclear")
        self.ask_again()

    def cancel(self):
        """«Отмена»: забываем блюда, гостей, бюджет, ограничения и адрес. Следующее сообщение это новый заказ."""
        s = self.s
        placed = s.get("placed")
        if placed and not s["cart"] and not s["want"]:  # отменяют заказ, который уже ушёл оператору
            storage.event("operator", f"гость просит отменить заказ №{placed}")
            self.add("cancel_placed", n=placed)
            placed = None
        keep = {"lang": s["lang"], "greeted": True, **({"placed": placed} if placed else {})}
        s.clear()
        s.update(keep, want={}, order={}, cart=[], shown=[], stage=None)

    # --- обычный разговор ---

    @staticmethod
    def about_order(r):
        """В сообщении есть что-то для заказа: число людей, бюджет, известное блюдо и так далее."""
        return bool(any(r.get(k) for k in ("people", "budget", "spicy", "cuisine", "exclude", "method", "zone", "address", "payment", "list", "special", "diets"))
                    or set(r.get("time") or {}) - {"day", "asap"} or any(menu.dish_word(w) for i in r["items"] for w in i["words"])
                    or r["remove"] or r["replace"] or r["allergy"])

    def chat(self, r, text):
        """Разговор не о заказе. Отвечаем по-человечески и возвращаемся к тому, на чём остановились."""
        s, clean, kk = self.s, menu.norm(text), self.lang == "kk"
        if re.search(r"что (?:я|мы) (?:говорил|заказ|просил|писал)\w*|(?:ты )?помнишь|что ты запомнил|есинде ме", clean):
            self.memory()
        elif self.about_order(r) and not self.topic:
            if re.search(r"день рожд|днем рожд|юбиле|годовщин|свадьб|туган кун", clean) and not s.get("congrats"):
                s["congrats"] = True
                self.add("congrats")
            return False
        elif re.search(r"(?:расскажи\w*|что (?:за|такое)|что это за|чем (?:отлича|хорош|славит|знаменит)\w*|туралы айт\w*|деген\w* (?:не|кандай))", clean) and r.get("restaurant"):
            for name in r["restaurants"]:
                self.about(name)
        elif re.search(r"(?:как(?:ой|ие)|что|какой из) (?:\w+ ){0,3}(?:лучш|хорош|посовету|интересн)\w*.{0,20}(?:ресторан|заведен|место|кафе)|(?:лучш|хорош)\w+ (?:ресторан|место|заведение)|чем (?:они |рестораны )?отлича|куда (?:лучше )?(?:сходить|пойти)|какой ресторан|расскажи\w* (?:о|про) (?:ваших |ваши )?(?:рестора|заведен)\w*|какое (?:место|заведение)|кай мейрамхана", clean) and not r.get("restaurant"):
            self.add("about_all")
            self.lines += [f"• *{n}*: {self.cuisine(n)}" for n in menu.RESTAURANTS]
            self.stage(s["stage"] if s["cart"] else "ask_people")
            return True
        elif self.topic:
            name, _, ru, kz = self.topic
            if name == "wait" and s["stage"] == "time" and r.get("time"):
                return False
            if name in ("complaint", "facility"):
                storage.event("operator", f"{'жалоба' if name == 'complaint' else 'вопрос'}: {text[:150]}")
            if name == "language":
                kk = bool(re.search("казак|казах", clean))
                s["lang"] = "kk" if kk else "ru"
            if "greet" in r["intents"]:
                self.add("hi")
            own = smalltalk.safe(r.get("chat"), menu.NAME_WORDS) if name in smalltalk.FREE else None
            self.lines.append(own or smalltalk.pick(kz if kk else ru, s, name))
            if name in ("wait", "here", "rude", "can", "complaint") and s["stage"] not in CHECKOUT:
                return True  # вопрос уже внутри фразы, не торопим гостя
        elif smalltalk.safe(r.get("chat"), menu.NAME_WORDS) and not r["intents"] - {"offtopic", "greet"}:
            self.lines.append(r["chat"].strip())
        elif re.search(r"день рожд|днем рожд|юбиле|годовщин|свадьб|туган кун", clean) and not s.get("congrats"):
            s["congrats"] = True
            self.add("congrats")
            if s["cart"] or s["stage"] or r["items"]:
                return False
        else:
            return False
        self.come_back()
        return True

    def offtopic(self):
        self.lines.append(smalltalk.pick(smalltalk.OFFTOPIC[self.lang == "kk"], self.s, "offtopic"))
        self.come_back()

    def come_back(self):
        """Заказ начат: повторяем вопрос. Не начат: ненавязчиво предлагаем помощь."""
        if self.s["cart"] or self.s["stage"] in ("options", "ask_people", "ask_spicy", "closed"):
            return self.ask_again()
        if self.lines[-1:] and self.lines[-1].endswith("?"):
            return
        self.lines.append(smalltalk.pick(smalltalk.BACK[self.lang == "kk"], self.s, "back"))

    def memory(self):
        want, facts = self.s["want"], []
        for key, value in (("people", want.get("people")), ("budget", want.get("budget") and money(want["budget"])), ("exclude", self.what(want.get("exclude", [])))):
            if value:
                facts.append(self.t("m_" + key, x=value))
        if want.get("spicy") in ("yes", "no"):
            facts.append(self.t("m_hot" if want["spicy"] == "yes" else "m_mild"))
        if self.s["cart"]:
            facts.append(self.t("m_cart", x=", ".join(f"{ITEM[i]['title']} × {q}" for i, q in self.s["cart"])))
        self.add("memory", facts="; ".join(facts)) if facts else self.add("memory_empty")

    def about(self, rest):
        """Рассказ о ресторане только из полей базы."""
        meals = [m for m in menu.restaurant_items(rest) if m["kind"] == "main" and not m["mismatch"]]
        seen = {m["category"]: m for m in reversed(meals)}
        dishes = ", ".join(f"{m['title']} ({money(m['price_kzt'])})" for m in list(seen.values())[-3:])
        address = "; ".join(b["address"] for b in menu.RESTAURANTS[rest]["branches"])
        self.add("about", rest=rest, cuisine=self.cuisine(rest), address=address, hours=self.hours(rest), dishes=dishes)

    @staticmethod
    def unknown_dish(item, text):
        """«Урамаки, нас двое»: незнакомое слово стоит отдельно в короткой фразе, значит, это просят блюдо."""
        words = item["words"]
        if any(menu.stem(w) in menu.FOREIGN and not menu.expand(w) for w in words):
            return True
        if len(menu.words(text)) > 7 or len(words) > 2 or re.search(OCCASION, " ".join(words)) or any(Dialog.is_adjective(w) for w in words):
            return False
        return all(len(w) > 2 for w in words) and not any(re.search(VERB, w) for w in words)

    @staticmethod
    def is_adjective(word):
        return bool(re.search(r"(?:ый|ий|ой|ая|яя|ое|ее|ую|юю|ые|ие|ого|его|ых|их|ным|ную|ски|ша|ше)$", word))

    def quantity(self, r):
        """«2 порции» после выбора блюда: меняем количество."""
        s, q = self.s, r.get("qty")
        if s["stage"] not in ("cart", "upsell", *CHECKOUT) or not q or not q["n"]:
            return False
        if not q["unit"] and (s["stage"] != "cart" or s.get("alt") or s.get("auto")):
            return False  # просто «2» это номер варианта или ответ на другой вопрос
        n = q["n"] * (s["want"].get("people") or 1) if q.get("each") else q["n"]
        if n > MAX_QTY:
            self.add("big_qty")
            return True
        if (s.get("dish") or s.get("mix") or q.get("each")) and len(s["cart"]) > 1 and not s.get("last"):  # «4 порции» пиццы, а в заказе три разные
            s["cart"] = self.share([[i, None] for i, _ in s["cart"]][:n], n)
            s["mix"] = True
            return self.after_edit()
        mains = [c for c in s["cart"] if ITEM[c[0]]["kind"] in ("main", "soup", "breakfast", "kids")]
        line = s["cart"][0] if len(s["cart"]) == 1 else mains[0] if len(mains) == 1 and not s.get("last") else next((c for c in s["cart"] if c[0] == s.get("last")), None)
        if not line:
            self.add("which_qty", n=q["n"], name=ITEM[s["cart"][0][0]]["title"])
            return True
        line[1] = min(line[1] + n if q["more"] else n, MAX_QTY)
        return self.after_edit()

    def show_kind(self, kind, rest):
        """«Какие есть десерты?»"""
        pool = [m for m in menu.MENU if m["kind"] == kind and rest in (None, m["restaurant"]) and picker.allowed(m, {**self.s["want"], "spicy": None})]
        if not pool:
            self.add("not_here", rest=rest, dish=KIND_NAMES[kind][self.lang == "kk"], cuisine=self.cuisine(rest)) if rest else self.add("no_fit")
            return self.ask_again()
        pool.sort(key=lambda m: m["price_kzt"])
        self.options(self.spread(pool), "of_kind", None, bool(self.s["cart"]), pool)

    def ask_again(self):
        """Повторяет вопрос, на котором остановились, чтобы заказ не потерялся."""
        stage = self.s["stage"]
        if stage in CHECKOUT:
            self.next_step()
        elif stage == "upsell" and self.s.get("upsell"):
            self.offer_upsell()
        elif stage == "options" and self.s.get("options"):
            self.add("choose")
        elif self.s["cart"]:
            self.add("checkout_q")
            self.stage("cart", ("Да, оформляем", "Иә, рәсімдейміз"), ("Другой вариант", "Басқа нұсқа"))
        elif stage == "ask_people":
            self.add("ask_people")
        elif stage == "ask_spicy":
            self.add("ask_spicy")

    # --- справочные вопросы ---

    def delivery_rules(self):
        d = menu.DELIVERY
        self.add("delivery", hours=self.t("d_hours"), city=money(d["free_from_city_kzt"]), suburb=money(d["free_from_suburb_kzt"]), courier=money(d["courier_from_kzt"]))

    def info(self, r):
        s, intents = self.s, r["intents"]
        rest = r.get("restaurant") or self.rest()
        items = [i for i in r["items"] if i["words"]]
        if "order_status" in intents:
            orders = storage.orders(self.user, 1)
            if orders:
                self.add("status", n=orders[0]["number"], time=orders[0]["time"])
            elif re.search("когда", menu.norm(self.text)):
                self.delivery_rules()
            else:
                self.add("no_orders")
        elif "halal" in intents and not (r.get("people") or r.get("budget")):
            self.add("halal")
        elif "booking" in intents:
            storage.event("operator", "бронь столика")
            self.add("booking")
        elif "operator" in intents:
            storage.event("operator", "гость просит оператора")
            self.add("operator")
        elif "delivery_info" in intents:
            self.delivery_rules()
        elif intents & {"hours", "where", "restaurants"}:
            names = [rest] if rest and "restaurants" not in intents else list(menu.RESTAURANTS)
            if len(names) > 1:
                self.add("restaurants")
            for n in names:
                address = "; ".join(b["address"] for b in menu.RESTAURANTS[n]["branches"])
                self.lines.append(f"• *{n}*: {self.cuisine(n)}. {address}. {self.hours(n)}, {self.t('open' if schedule.is_open(n, self.now) else 'closed')}.")
        elif "menu" in intents and "cheaper" not in intents and not items and not (r.get("people") or r.get("budget") or r.get("cuisine")):
            if not rest:
                self.add("restaurants")
                self.lines += [f"• *{n}*: {self.cuisine(n)}" for n in menu.RESTAURANTS]
            else:
                self.add("menu_of", rest=rest)
                seen = {}
                for m in menu.restaurant_items(rest):
                    seen.setdefault(m["category"], []).append(m)
                for category, dishes in list(seen.items())[:14]:
                    self.lines.append(f"• {category}: " + ", ".join(f"{m['title']} {money(m['price_kzt'])}" for m in dishes[:2]))
            if not s["cart"]:
                self.add("ask_wish")
                s["stage"] = "ask_people"
                if r.get("restaurant"):
                    s["want"]["restaurant"] = rest
                return True
        elif "cart" in intents:
            if not s["cart"]:
                self.add("empty")
                return True
            if s["stage"] != "confirm":  # там заказ и так повторяется
                self.show_cart()
        elif "composition" in intents or ("price" in intents and items) or (items and "spicy" in r and r["question"] and s["stage"] in ("options", "cart")):
            found = []
            for i in items:
                found += menu.search(i["words"], r.get("restaurant") or (self.rest() if "composition" in intents else None))[:4]
            if not items and s["stage"] == "options":
                found = [ITEM[i] for i in s.get("options", [])]
            elif not items and s["cart"]:
                found = [ITEM[i] for i, _ in s["cart"]]
            if not found:
                if not items:
                    return False
                self.missing(items[0], r.get("restaurant"))
                return True
            if "composition" in intents or len(found) == 1:
                for m in found[:3]:
                    about = m["composition"] or m["description"] or self.t("no_desc")
                    self.lines.append(f"• {m['title']} ({m['restaurant']}), {money(m['price_kzt'])}{', ' + m['portion'] if m['portion'] else ''}, {self.t('hot' if m['spicy_dish'] else 'not_hot')}. {about[:350]}")
                    if m["mismatch"]:
                        self.add("mismatch", name=m["title"])
                self.add("not_full")
            else:
                return self.options(found[:6], "found") or True
        else:
            return False
        self.ask_again()
        return True

    # --- объяснить, сравнить, признать ошибку ---

    @staticmethod
    def asked_for(item, text):
        """Неизвестное слово сразу после «хочу», «дайте»: гость точно просит блюдо."""
        return bool(item["words"]) and bool(re.search(rf"(?:хочу|хотим|дайте|нуж\w+|закажи\w*|есть ли) {re.escape(item['words'][0])}", menu.norm(text)))

    def food_question(self, r, text):
        """Вопросы о составе, аллергии, вегетарианском и детском меню. True, если ответ уже полный."""
        s, clean = self.s, menu.norm(text)
        if re.search(diet.EMERGENCY, clean):
            self.add("emergency")
            storage.event("operator", "СРОЧНО: гостю плохо")
            return True
        order = r.get("people") or r.get("budget") or r["qty"]
        if re.search(diet.NO_ALLERGY, clean):
            r["allergy"] = False
            if s.pop("allergy", None):
                gone = s.pop("allergens", [])
                s["want"]["exclude"] = [e for e in s["want"].get("exclude", []) if e not in gone]
                self.add("allergy_off")
            else:
                self.add("allergy_none")
            if not order and not r["items"]:
                self.ask_again()
                return True
            r.pop("exclude", None)
            return False
        if re.search(diet.HEALTH, clean):
            self.add("health")
            r["items"] = [i for i in r["items"] if not re.search(diet.HEALTH, " ".join(i["words"]))]
            if not order and not r["items"]:
                self.ask_again()
                return True
            return False
        if r["ingredient"]:
            if r["allergy"]:
                self.remember({**r, "items": []})
            return self.ingredient(r["ingredient"])
        if re.search(r"гарантир|безопасн\w* (?:ли|для)|это безопасн|точно безопасн", clean):
            if r["allergy"]:
                self.remember(r)
            self.lines = []
            self.add("no_guarantee")
            storage.event("operator", f"просят гарантию по составу: {text[:80]}")
            self.ask_again()
            return True
        if r["allergy"] and not r.get("exclude"):
            self.remember({**r, "items": []})
            self.lines = []
            self.add("allergy_ask")
            s["ask_allergy"] = True
            return True
        asks = re.search(r"\b(?:что|какие|какое|какая|есть|покажи\w*|меню|бар ма|не бар|кандай|мазир\w*)\b", clean)
        kids = bool(re.search(r"\bдетск\w*|\bдля (?:детей|ребенка|малыш\w*)|\bбалалар\w*", clean))
        named = [i for i in r["items"] if any(menu.dish_word(w) for w in i["words"])]
        if asks and not order and not named and (kids or r.get("exclude") and re.search(r"вегет|веган|\bпост|безглют|безлакт|етсиз|сутсиз|\bбез\b|аллерг", clean)):
            return self.diet_menu(r, kids)
        return False

    def ingredient(self, asked):
        """«В плове есть орехи?»: разбор описаний."""
        s = self.s
        if asked["dish"]:
            item = {"words": asked["dish"]}
            dishes = [ITEM[i] for i in self.in_cart([item])] or self.find(item, self.rest()) or self.find(item, None)
            dishes = sorted(dishes[:12], key=self.big)[:3]
        else:
            dishes = [ITEM[i] for i in (s.get("options") if s["stage"] == "options" else [c[0] for c in s["cart"]]) or []][:10]
        if not dishes:
            return False
        self.add("ing_head", what=self.what(asked["what"]))
        sure = True
        for m in dishes:
            results = [diet.check(m, product) for product in asked["what"]]
            best = next((x for state in ("yes", "no_data", "likely", "silent") for x in results if x[0] == state))
            sure = sure and all(x[0] == "yes" for x in results)
            if best[0] == "yes" and len(asked["what"]) > 1:
                best = ("yes", "; ".join(dict.fromkeys(x[1] for x in results if x[0] == "yes")))
            self.add("ing_" + best[0], name=m["title"], rest=m["restaurant"], text=best[1])
        if not sure:
            self.add("ing_note")
            storage.event("operator", f"есть ли {', '.join(asked['what'])}: {', '.join(m['title'] for m in dishes[:3])}")
        self.ask_again()
        return True

    def diet_menu(self, r, kids):
        """«Что есть вегетарианского?», «детское меню»: список блюд, а не готовый заказ."""
        s, want = self.s, self.s["want"]
        exclude = list(dict.fromkeys(want.get("exclude", []) + (r.get("exclude") or [])))
        if not s["cart"] or r["allergy"]:  # заказ уже собран: это просто вопрос, условия заказа не меняем
            self.remember({**r, "items": [], "kids_only": False})
        found = diet.suitable(exclude, kids, want.get("spicy"), r.get("restaurant"))
        if not found:
            self.add("no_fit")
        else:
            self.add("kids_head" if kids else "fit_head")
            for name, dishes in found.items():
                self.lines.append(f"*{name}*: " + ", ".join(f"{m['title']} {money(m['price_kzt'])}" for m in dishes))
        if exclude and self.t("allergy", what=self.what(s.get("allergy") or [])) not in self.lines:
            self.add("restrict", what=self.what(exclude))
        if s["cart"] or want.get("people"):
            self.ask_again()
        else:
            if kids:
                want.update(kids_only=True, cuisine="kids", spicy=want.get("spicy") or "no")
            self.add("ask_people")
            self.stage("ask_people")
        return True

    def what_is(self, r):
        """«Что это такое?» Блюда бот не объясняет: коротко отвечает, а заказ не трогает."""
        clean = menu.norm(self.text)
        names = r.get("restaurants") or ([self.rest()] if re.search(r"ресторан|заведени|мейрамхана", clean) and self.rest() else [])
        if names:  # «что такое Wok Point?», «что это за ресторан?»
            for name in names:
                self.about(name)
        elif re.search(r"достав|жеткиз|пригород", clean):
            self.delivery_rules()
        elif re.search(r"mk ?family|\bбот", clean):
            self.add("hello")
        elif self.s["cart"] and re.search(r"сумм|цен|много|дорог|баг", clean):
            self.show_cart()
        else:
            self.add("what_is")
        self.ask_again()
        return True

    def objection(self, r, text):
        """Гость указал на ошибку: «там же есть молочное». Признаём и учитываем."""
        want, clean = self.s["want"], menu.norm(text)
        named = [name for name, rx in RESTRICTION_WORDS if re.search(rf"\b(?:{rx})(?!\w)", clean)]
        named += ["молочное"] if re.search(r"\bсыр\w*|\bсливк\w*|\bсливоч\w*", clean) and "молочное" not in named else []
        dishes = [m for i in r["items"] for m in self.find({"words": [w for w in i["words"] if not any(re.fullmatch(rx, w) for _, rx in RESTRICTION_WORDS)]}, None)[:1]]
        r["special_change"] = False
        if named and not re.search(r"\bпочему (?:нет|без)\b", clean):
            wrong = next((m for m in dishes if set(menu.conflicts(m, named)) & set(named)), None)
            real = [n for n in named if wrong and n in menu.conflicts(wrong, [n])]
            self.add("you_right", name=wrong["title"], what=self.what(real)) if real else self.add("noted", what=self.without(named))
            want["exclude"] = list(dict.fromkeys(want.get("exclude", []) + named))
            want["diets"] = [d for d in want.get("diets", []) if not set(d["exclude"]) <= set(named)]
            want["proteins"] = [p for p in want.get("proteins") or [] if p not in named]
            want.pop("restaurant", None)
            r["items"] = []
        elif self.about_order({**r, "special": False}) and (r["items"] or r.get("people") or r.get("budget") or r.get("exclude") or r["diets"]):
            self.add("sorry_fix")
            r["special_change"] = True
        else:
            self.add("sorry_what")

    def compare(self, r):
        """Одни и те же блюда в разных ресторанах: где дешевле."""
        s = self.s
        if r["reset"]:
            self.reset()
        items = [i for i in r["items"] if i["words"] and any(menu.dish_word(w) for w in i["words"])]
        if items:
            kinds = [(i["raw"] or " ".join(i["words"]), {n: min(found, key=lambda m: m["price_kzt"]) for n in menu.RESTAURANTS
                      if (found := [m for m in self.find(i, n) if (m["serves"] or 1) == 1])}) for i in items[:5]]
        else:
            kinds = [(name[self.lang == "kk"], menu.same_dish(rx)) for name, rx in menu.COMMON]
        names = r["restaurants"]
        if len(names) < 2:
            count = min(max(r["compare_count"], 2) if r["compare_count"] else 3 if not items else 8, 8)
            shared = lambda group: sum(sum(n in d for n in group) == len(group) for _, d in kinds)
            pool = [n for n in menu.RESTAURANTS if any(n in d for _, d in kinds)]
            if items and not r["compare_count"]:
                names = pool
            elif len(pool) >= 2:  # берём те рестораны, где общих блюд больше всего
                names = max(combinations(pool, min(count, len(pool))), key=lambda g: (shared(g), sum(n in d for n in g for _, d in kinds)))
        kinds = [(name, {n: d[n] for n in names if n in d}) for name, d in kinds]
        kinds = [(name, d) for name, d in kinds if len(d) >= 2]
        if not kinds:
            self.add("cmp_none")
            return self.ask_again()
        self.add("cmp_head", names=", ".join(f"*{n}*" for n in names))
        for name, dishes in kinds[:8]:
            self.lines.append(f"\n{name}:")
            for n, m in sorted(dishes.items(), key=lambda x: x[1]["price_kzt"]):
                self.lines.append(f"• {n}: {m['title']}, {money(m['price_kzt'])}{' (' + m['portion'] + ')' if m['portion'] else ''}")
        full = [d for _, d in kinds[:8] if len(d) == len(names)]
        if full:
            sums = sorted((sum(d[n]["price_kzt"] for d in full), n) for n in names)
            if len(full) > 1:
                self.lines.append("\n" + self.t("cmp_sum", n=len(full)))
                self.lines += [f"• {n}: {money(total)}" for total, n in sums]
            best = [n for total, n in sums if total == sums[0][0]]
            self.add("cmp_best", rest=best[0]) if len(best) == 1 else self.add("cmp_same", names=", ".join(best))
        self.add("cmp_note")
        self.ask_again()

    def reset(self):
        self.s.pop("allergens", None)
        """«Убери все ограничения»."""
        for key in ("exclude", "diets", "spicy", "no_salad", "proteins", "restaurant"):
            self.s["want"].pop(key, None)
        self.s.pop("allergy", None)
        self.add("reset_done")

    # --- запоминаем пожелания ---

    def remember(self, r):
        """Переносит понятое в память. Возвращает, что изменилось, или None, если уже ответили."""
        s, want, order, changed = self.s, self.s["want"], self.s["order"], []
        if r["reset"]:
            self.reset()
            changed.append("reset")
            r["remove"] = False
        if r["people_add"] and want.get("people") and not r.get("people"):
            r["people"] = max(1, want["people"] + r["people_add"])
            if r["people"] <= MAX_PEOPLE:
                self.add("now_people", n=r["people"])
        if r["not_only"]:
            want["no_salad"] = True
            self.add("not_only")
            changed.append("no_salad")
        for one in r["diets"]:
            same = [d for d in want.get("diets", []) if d["exclude"] != one["exclude"]]
            want["diets"] = same + [one]
            if one["n"] is None:  # «можно ещё и варианты без мяса»: значит, остальным мясо можно
                want["exclude"] = [e for e in want.get("exclude", []) if e not in one["exclude"]]
            changed.append("diets")
        if r.get("people") is not None:
            if r["people"] > MAX_PEOPLE:
                storage.event("operator", f"заказ на {r['people']} человек")
                self.add("big_people", n=r["people"])
                return None
            if r["people"] > 0:
                want["people"] = r["people"]
                if r.get("eaters"):
                    self.add("eaters", all=r["eaters"][0], n=r["eaters"][1])
                changed.append("people")
        if r.get("budget") is not None and (s["stage"] not in ("time", "payment") or "бюджет" in menu.norm(self.text)):
            want["budget"] = r["budget"]
            want.pop("stated", None)
            want["each"] = bool(r.get("budget_each"))
            want["with_delivery"] = r.get("with_delivery") or bool(want.get("with_delivery") and order.get("method") != "pickup")
            changed.append("budget")
        if want.get("each") and want.get("people") and want.get("budget"):
            want["budget"] *= want["people"]
            want["each"] = False
        if r.get("spicy"):
            want["spicy"] = r["spicy"]
            changed.append("spicy")
        if r.get("exclude"):
            want["exclude"] = list(dict.fromkeys(want.get("exclude", []) + r["exclude"]))
            want["proteins"] = [] if "мясо" in r["exclude"] else [p for p in want.get("proteins", []) if p not in r["exclude"]]
            changed.append("exclude")
        if r.get("allergy"):
            unclear = T["allergy_what"]  # «не уточнено» на обоих языках
            s["allergy"] = list(dict.fromkeys([a for a in s.get("allergy") or [] if a not in unclear] + (r.get("exclude") or [])) ) or [self.t("allergy_what")]
            s["allergens"] = [a for a in s["allergy"] if a not in unclear]
            storage.event("operator", "аллергия: " + ", ".join(s["allergy"]))
            self.add("allergy", what=self.what(s["allergy"]))
            lost = [a for a in r.get("exclude") or [] if diet.unknown(a)]
            if lost:  # честно: такого слова нет ни в одном описании
                self.add("allergy_unknown", what=", ".join(lost))
                want["exclude"] = [e for e in want["exclude"] if e not in lost]
            changed.append("note")
        if r.get("kids_n"):
            want["kids_n"] = r["kids_n"]
            if want.pop("kids_only", None):
                want.pop("cuisine", None)
        elif "people" in changed:
            want.pop("kids_n", None)
        if r.get("kids_only"):
            want.update(kids_only=True, people=want.get("people") or 1, spicy=want.get("spicy") or "no")
            if not want.get("restaurant") and not r.get("cuisine"):
                want["cuisine"] = "kids"
            changed.append("kids")
        for key in ("restaurant", "cuisine"):
            if r.get(key) and r[key] != want.get(key):
                want[key] = r[key]
                want.pop("drink", None)
                want.pop("proteins", None) if key == "cuisine" else None
                want.pop("kids_only", None) if key == "cuisine" else None
                if key == "cuisine" and not r.get("restaurant"):
                    want.pop("restaurant", None)
                if key == "restaurant" and not r.get("cuisine"):
                    want.pop("cuisine", None)
                want.pop("preorder", None)
                changed.append(key)
        if r.get("cuisine"):
            storage.event("want", r["cuisine"])
        if r.get("zone") and (r.get("area") or r["zone"] != order.get("zone")):
            order["area"] = r.get("area") or ""
        for key in ("method", "zone", "address", "payment"):
            if r.get(key) and r[key] != order.get(key):
                order[key] = r[key]
                changed.append(key)
        if "zone" in changed and not order.get("method"):  # «в Заречный» значит доставка
            order["method"] = "delivery"
        if "address" in changed and not r.get("method"):
            order["method"] = "delivery"
        if r.get("time") and set(r["time"]) - {"day"}:
            order.pop("time", None)
            self.early_time(r["time"])
            changed.append("time")
        elif r.get("time"):
            order["day"] = r["time"]["day"]
            order.pop("time", None)
            changed.append("time")
        if order.get("asked") and order.get("day") and "day" not in order["asked"] and "minutes" not in order["asked"] and not order["asked"].get("asap"):
            order["asked"]["day"] = order["day"]
        return changed

    def early_time(self, asked):
        """Гость назвал время до выбора блюд. Если к нему не успеть, говорим сразу."""
        order = self.s["order"]
        order["asked"] = asked
        names = [self.rest()] if self.rest() else list(menu.RESTAURANTS)
        if asked.get("asap") or self.s["stage"] in CHECKOUT:
            return  # точный ответ даст next_step
        results = [schedule.resolve(asked, n, order.get("method"), None, self.now) for n in names]
        if all(reason for _, reason in results):
            wish = next((c for c in schedule.candidates(asked, self.now) if c > self.now), self.now)
            near, reason = min(results, key=lambda x: abs(x[0] - wish))
            self.add("t_early" if reason == "soon" else "t_early_closed", near=self.when(near))
            order["asked"] = {"asap": True}
            if reason != "soon":
                order.pop("asked")
        elif "minutes" not in asked:
            self.add("t_ok", near=self.when(min(when for when, reason in results if not reason)))

    # --- подбор ---

    def noted(self, changed, eaters=False):
        """«Понял: 15 чел., доставка, Заречный»: гость видит, что изменение услышали."""
        want, order, parts = self.s["want"], self.s["order"], []
        if "people" in changed and self.t("now_people", n=want["people"]) not in self.lines and not eaters:
            parts.append(self.t("n_people", n=want["people"]))
        if "budget" in changed:
            parts.append(self.t("n_budget_delivery" if want.get("with_delivery") else "n_budget", sum=money(want["budget"])))
        if {"method", "zone"} & set(changed) and order.get("method"):
            area = order.get("area") or (self.t("zone_" + order["zone"]) if order.get("zone") else "")
            parts.append(self.t("n_" + order["method"]) + (f" ({area})" if area and order["method"] == "delivery" else ""))
        if parts:
            self.add("noted_change", what=", ".join(parts))

    def same_rest(self, items):
        """Подбирает блюдо заново, но ресторан не меняет."""
        want, asked = self.s["want"], self.s["want"].get("restaurant")
        want["restaurant"] = self.rest()
        self.dish_request(items)
        want["restaurant"] = asked
        if not asked:
            want.pop("restaurant")

    def new_terms(self, wishes, changed, eaters=False):
        """Заказ уже есть, а гостей или бюджет поменяли: пересчитываем и показываем новый итог."""
        s, want = self.s, self.s["want"]
        self.noted(changed, eaters)
        if s.get("auto"):
            return self.recommend(keep=self.rest())
        if s.get("dish"):  # блюдо выбрал гость: оно остаётся
            return self.same_rest(s["dish"])
        if "people" in wishes:
            each = [i for i, _ in s["cart"] if ITEM[i]["kind"] in ("main", "soup", "breakfast", "kids") or ITEM[i]["kind"] == "drink" and (ITEM[i]["volume_ml"] or 0) < 800]
            s["cart"] = self.share([[i, None if i in each else q] for i, q in s["cart"]])  # десерт и хлеб не умножаем
            return self.after_edit()
        self.show_cart()
        if picker.total(s["cart"]) <= want["budget"]:
            self.add("fits_budget", budget=money(want["budget"]))
        else:
            self.add("keep_dish")
        if s["stage"] in CHECKOUT:
            return self.next_step()
        self.ask_again_cart()

    # --- доставка и бюджет ---

    def full(self, total):
        """Сколько выйдет вместе с курьером, если гость просил уложить в бюджет и доставку."""
        order, d = self.s["order"], menu.DELIVERY
        if order.get("method") != "delivery" or not self.s["want"].get("with_delivery"):
            return total
        return total + (d["courier_from_kzt"] if total < self.free_from() else 0)

    def free_from(self):
        return menu.DELIVERY["free_from_suburb_kzt" if self.s["order"].get("zone") == "suburb" else "free_from_city_kzt"]

    def bridge(self):
        """До бесплатной доставки не хватает чуть-чуть: недорогая добавка выгоднее курьера."""
        s, want, total = self.s, self.s["want"], picker.total(self.s["cart"])
        need, courier = self.free_from() - total, menu.DELIVERY["courier_from_kzt"]
        if s["order"].get("method") != "delivery" or not s["order"].get("zone") or s.get("upsold") or not 0 < need <= courier:
            return False
        fit = [m for m in menu.restaurant_items(self.rest()) if m["kind"] in ("dessert", "drink", "side", "salad", "bread") and need <= m["price_kzt"] <= courier and not m["mismatch"]
               and picker.allowed(m, {**want, "spicy": "no" if want.get("spicy") != "yes" else None}) and (not want.get("budget") or total + m["price_kzt"] <= want["budget"])]
        if not fit:
            return False
        have = {ITEM[i]["kind"] for i, _ in s["cart"]}
        best = min(fit, key=lambda m: (m["kind"] in have, m["price_kzt"], m["kind"] != "dessert"))
        s["upsell"] = best["id"]
        self.add("bridge", need=money(need), courier=money(courier))
        self.offer_upsell()
        return True

    def recommend(self, other=False, limit=None, keep=None):
        s, want = self.s, self.s["want"]
        s.pop("dish", None)
        s.pop("mix", None)
        vague = not any(want.get(k) for k in ("cuisine", "restaurant", "exclude", "kids_only", "proteins", "diets"))
        if not other and not s.get("asked") and not s["cart"]:
            no_people, no_spicy = not want.get("people"), vague and not want.get("spicy")
            if not no_people and no_spicy:  # компании и при слишком малом бюджете отвечаем сразу, без лишних вопросов
                enough = not want.get("budget") or picker.cheapest_meal({})["price_kzt"] * want["people"] <= want["budget"]
                no_spicy = enough and want["people"] < picker.COMPANY
            if no_people or no_spicy:
                s["asked"] = True
                self.add("ask_both" if no_people and no_spicy else "ask_people" if no_people else "ask_spicy")
                if no_people:
                    return self.stage("ask_people", ("На двоих, неострое", "Екі адамға, ащы емес"), ("На одного, острое", "Бір адамға, ащы"))
                return self.stage("ask_spicy", ("Неострое", "Ащы емес"), ("Острое", "Ащы"))
        want["people"] = want.get("people") or 1
        if want.get("diets") and sum(picker.diet_size(d, want["people"]) for d in want["diets"]) > want["people"] or want["people"] == 1 and want.get("diets"):
            want["exclude"] = list(dict.fromkeys(want.get("exclude", []) + [e for d in want.pop("diets") for e in d["exclude"]]))
        if not other:
            s["shown"] = []
        time = s["order"].get("asked") or {}
        search = {**want, "time": time if "hour" in time else None, "method": s["order"].get("method")}
        if want.get("spicy") == "any":
            search["spicy"] = None
        if limit:  # «подешевле»: ищем дешевле, чем показали в прошлый раз
            search["budget"] = min(limit, want.get("budget") or limit)
        if want.get("preorder"):
            names = [want["restaurant"]] if want.get("restaurant") else (picker.CUISINES.get(want.get("cuisine")) or picker.DEFAULT_ORDER)
        else:
            names = picker.choose_restaurants(search, self.now)
        if s["order"].get("method") == "delivery" and not want.get("preorder"):
            quick = [n for n in names if self.delivery_today(n)]
            if names and not quick:
                self.add("no_delivery_now")
            names = quick or names
        if not names:
            return self.closed(want.get("restaurant"))
        if other and len(names) > 1:  # «другой вариант»: сначала рестораны, которых ещё не показывали
            used = [ITEM[i]["restaurant"] for i in s["shown"]]
            names = sorted(names, key=used.count)
        if keep in names:
            names = [keep] + [n for n in names if n != keep]
        sets = [(n, picker.build_set(n, search, s["shown"])) for n in names]
        if want.get("budget") and want.get("with_delivery"):  # в бюджет должен войти и курьер
            less = {**search, "budget": search["budget"] - menu.DELIVERY["courier_from_kzt"]}
            sets = [(n, picker.build_set(n, less, s["shown"]) or c if c and self.full(picker.total(c)) > want["budget"] else c) for n, c in sets]
        if other and s["cart"] and not any(c for _, c in sets):
            self.add("no_other")
            return self.ask_again()
        if picker.COMPANY <= want["people"] and not want.get("cuisine"):
            sets.sort(key=lambda x: x[1] is None or sum(ITEM[i]["kind"] in ("main", "combo") for i, _ in x[1]) < 3)
        sets = [(n, c) for n, c in sets if c]
        if want["people"] > 2 and not want.get("cuisine") and not want.get("restaurant"):  # восемь одинаковых пицц хуже, чем разные блюда
            sets.sort(key=lambda x: sum(ITEM[i]["kind"] not in ("drink", "bread", "sauce") for i, _ in x[1]) < 3)
        if want.get("spicy") == "yes":  # сначала те, где острое действительно есть
            sets.sort(key=lambda x: not any(ITEM[i]["spicy_dish"] for i, _ in x[1]))
        if not sets:
            return self.no_set(search, names)
        if keep:  # ресторан без причины не меняем
            sets.sort(key=lambda x: x[0] != keep)
            if sets[0][0] != keep:
                self.add("same_rest_no", rest=keep)
        if want.get("kids_n"):  # сначала рестораны, где есть детское меню
            sets.sort(key=lambda x: not any(ITEM[i]["kind"] == "kids" for i, _ in x[1]))
        rest, s["cart"] = sets[0]
        s["first"] = s.get("first") if other and s.get("first") else [list(x) for x in sets[0][1]]
        s["alt"] = sets[1][1] if len(sets) > 1 else None
        s["auto"] = True
        s["order"].pop("branch", None)
        s.pop("upsold", None)
        self.propose(rest, {**search, "budget": want.get("budget")})

    def delivery_today(self, rest):
        return any(o and first.date() == self.now.date() for first, _, o in schedule.windows(rest, "delivery", None, self.now))

    def status(self, rest):
        now = [b for i, b in enumerate(menu.RESTAURANTS[rest]["branches"]) if schedule.is_open(rest, self.now, i)]
        if now:
            return self.t("open_till", time=now[0]["closes"])
        return self.t("opens_at", time=menu.RESTAURANTS[rest]["branches"][0]["opens"])

    def propose(self, rest, want):
        s, cart = self.s, self.s["cart"]
        people, budget = want["people"], want.get("budget")
        address = menu.RESTAURANTS[rest]["branches"][0]["address"].split(", ул")[0]
        self.add("advise", rest=rest, why=self.t("why_cuisine", cuisine=self.cuisine(rest), address=address, status=self.status(rest)))
        self.add("set_for", people=people_text(self.lang, people), budget=self.t("in_budget", sum=money(budget)) if budget else "")
        self.lines += [self.line(i, q) for i, q in cart]
        self.add("total", sum=money(picker.total(cart)))
        if people >= picker.COMPANY:
            groups = [m for m in menu.restaurant_items(rest) if (m["kind"] == "group" or m["id"] == "MK572") and picker.allowed(m, want)
                      and (not budget or m["price_kzt"] <= budget)]
            if groups:
                best = next((m for m in groups if m["id"] in ("MK572", "MK326")), groups[0])
                self.add("group", name=best["title"], portion=best["portion"], sum=money(best["price_kzt"]))
        child = [ITEM[i]["title"] for i, _ in cart if ITEM[i]["kind"] == "kids"]
        if want.get("kids_n") and child:
            self.add("kids_for", names=", ".join(f"«{c}»" for c in child))
        self.taste_notes(rest, want)
        if s.get("alt"):
            self.add("alt", rest=ITEM[s["alt"][0][0]]["restaurant"], items="\n".join(self.line(i, q) for i, q in s["alt"]), sum=money(picker.total(s["alt"])))
        s["shown"] = (s["shown"] + [i for i, _ in cart])[-60:]
        self.ask_again_cart()

    def taste_notes(self, rest, want, avoid=False):
        cart = [ITEM[i] for i, _ in self.s["cart"]]
        if want.get("spicy") == "no":
            self.add("spicy_ok")
            hot = [m["title"] for m in menu.restaurant_items(rest) if m["spicy_dish"] and m["kind"] == "main"][:2]
            if hot and avoid:
                self.add("spicy_avoid", names=", ".join(f"«{h}»" for h in hot))
        elif want.get("spicy") == "yes":
            hot = [m["title"] for m in cart if m["spicy_dish"]]
            if hot:
                self.add("spicy_yes", names=", ".join(hot))
            else:
                self.add("spicy_none")
                spicy = [m for m in menu.MENU if m["spicy_dish"] and picker.is_meal(m, {}) and picker.allowed(m, want) and schedule.can_order_now(m["restaurant"], self.now)]
                if spicy:
                    m = min(spicy, key=lambda m: m["price_kzt"])
                    self.add("hot_from", name=m["title"], rest=m["restaurant"], price=money(m["price_kzt"]))
        if want.get("exclude") and not (set(want["exclude"]) <= set(self.s.get("allergy") or []) and self.t("allergy", what=self.what(self.s["allergy"])) in self.lines):
            self.add("restrict", what=self.what(want["exclude"]))
        if want.get("diets"):
            self.add("diet_head")
            for d in want["diets"]:
                fit = [m["title"] for m in cart if not menu.conflicts(m, want.get("exclude", []) + d["exclude"]) and m["kind"] not in ("drink", "sauce")]
                self.lines.append("• " + self.t("diet", what=self.without(d["exclude"]), n=self.t("diet_guests", n=picker.diet_size(d, want["people"])), names=", ".join(fit)))
            if not want.get("exclude"):
                self.add("diet_note")

    def ask_again_cart(self):
        if self.bridge():
            return
        budget, total = self.s["want"].get("budget"), picker.total(self.s["cart"])
        if budget and total <= budget < self.full(total):
            self.add("with_courier_over", budget=money(budget))
        self.add("checkout_q")
        extra = [] if self.s["want"].get("spicy") == "no" else [("А без острого?", "Ащы емес болса")]
        self.stage("cart", ("Да, оформляем", "Иә, рәсімдейміз"), ("Другой вариант", "Басқа нұсқа"), *extra)

    def no_set(self, want, names):
        """Набор не собрался: либо мало денег, либо слишком строгие ограничения."""
        s, people = self.s, want["people"]
        best = picker.cheapest_meal(want, names) or (picker.cheapest_meal(want) if not want.get("restaurant") else None)
        if not best or not want.get("budget"):
            self.add("no_fit")
            if want.get("exclude"):
                self.add("restrict", what=self.what(want["exclude"]))
                if any(menu.conflicts(ITEM[c[0]], want["exclude"]) for c in s["cart"]):
                    s["cart"] = []  # блюда с запретным продуктом в заказе не оставляем
            return self.stage(None)
        if best["price_kzt"] * people > want["budget"] and s["want"].get("cuisine") not in (None, "kids", "breakfast") and not s["want"].get("restaurant"):
            other = picker.cheapest_meal(want)
            if other and other["price_kzt"] * people <= want["budget"]:
                self.add("cuisine_over", people=people_text(self.lang, people), budget=money(want["budget"]))
                s["want"].pop("cuisine")
                return self.recommend(other=True)
        s["cart"], s["alt"], s["auto"] = [[best["id"], people]], None, True
        self.add("too_cheap", budget=money(want["budget"]), people=feed_text(self.lang, people), name=best["title"], rest=best["restaurant"],
                 qty=people, price=money(best["price_kzt"]), sum=money(best["price_kzt"] * people))
        self.stage("cart", ("Да, оформляем", "Иә, рәсімдейміз"))

    def closed(self, rest, later=None):
        """Ресторан закрыт: честно говорим и предлагаем предзаказ или другой."""
        names = [rest] if rest else list(menu.RESTAURANTS)
        near = min(schedule.nearest(n, self.s["order"].get("method"), None, self.now) for n in names)
        if rest:
            self.add("rest_late" if schedule.is_open(rest, self.now) else "rest_closed", rest=rest, hours=self.hours(rest), near=self.when(near))
            self.s["later"] = later
            return self.stage("closed", ("Да, предзаказ", "Иә, алдын ала"), ("Подбери другой", "Басқасын тап"))
        available = [n for n in menu.RESTAURANTS if schedule.can_order_now(n, self.now)]
        self.add("none_open") if available else None
        self.add("all_closed", near=self.when(near)) if not available else None
        if available:
            self.s["want"].pop("cuisine", None)
        else:
            self.s["want"]["preorder"] = True
        return self.recommend()

    # --- гость называет блюда ---

    def dish_request(self, items):
        s, want = self.s, self.s["want"]
        want.pop("proteins", None)
        if any((i["qty"] or 0) > MAX_QTY for i in items):
            storage.event("operator", "очень большой заказ")
            return self.add("big_qty")
        rest = want.get("restaurant")
        found, lost = [], []
        for item in items:
            storage.event("want", item["raw"] or " ".join(item["words"]))
            matches = self.find(item, rest)
            (found if matches else lost).append((item, matches))
        for item, _ in lost:
            if not found:
                return self.missing(item, rest)
            self.not_found(item, rest)
        # Оставляем рестораны, где есть больше всего названного, потом открытые.
        count = {n: sum(any(m["restaurant"] == n for m in ms) for _, ms in found) for n in menu.RESTAURANTS}
        ready = {n: want.get("preorder") or schedule.can_order_now(n, self.now) or self.fits_later(n) for n in count}
        best = max(count.values())
        names = [n for n in count if count[n] == best]
        if not any(ready[n] for n in names):
            if len(names) == 1 or rest:
                return self.closed(names[0], items)
            self.add("all_closed", near=self.when(min(schedule.nearest(n, None, None, self.now) for n in names)))
            want["preorder"] = True
        else:
            names = [n for n in names if ready[n]]

        if len(found) == 1:
            item, matches = found[0]
            matches = [m for m in matches if m["restaurant"] in names]
            good = [m for m in matches if picker.allowed(m, {**want, "spicy": want.get("spicy") if want.get("spicy") != "any" else None})]
            if not good:
                bad = matches[0]
                reasons = [c for c in menu.conflicts(bad, want.get("exclude", [])) if c != "?"] or want.get("exclude") or []
                if reasons and want.get("exclude"):
                    self.add("conflict", name=bad["title"], what=self.what(reasons))
                else:
                    self.add("spicy_avoid", names=f"«{bad['title']}»")
                return self.recommend(other=True) if want.get("people") else (self.add("ask_instead"), self.stage("ask_people"))[1]
            if item["qty"] is None and want.get("people") and not (want["people"] == 1 and len(good) > 1):
                s["dish"] = [item]
                return self.craving(good, names)
            cheapest = min(m["price_kzt"] for m in good)
            if want.get("budget") and cheapest * (item["qty"] or 1) > want["budget"]:
                self.add("price_fixed", price=money(cheapest))
            if want.get("spicy") == "yes":
                hot = [m for m in good if m["spicy_dish"]]
                good = hot or good
                if not hot:
                    self.add("spicy_none")
            if self.biggest:
                good.sort(key=lambda m: -(m["weight_g"] or 0))
                return self.options(good[:4], "found", item["qty"])
            if len(good) > 1:
                return self.options(self.spread(good), "found", item["qty"], pool=good, words=item["words"])
            matches = good
            return self.set_cart([[matches[0]["id"], item["qty"] or want.get("people") or 1]])
        cart = []
        for item, matches in found:
            here = [m for m in matches if m["restaurant"] == names[0]]
            here = [m for m in here if picker.allowed(m, want)] or here
            if here:
                here.sort(key=self.big)
                cart.append([here[0]["id"], item["qty"]])
                names_ = [m["title"] for m in here[1:4] if m["title"] != here[0]["title"]]
                if names_ and here[0]["kind"] == "main":
                    self.add("more_same", name=here[0]["title"], names=", ".join(names_))
            else:
                self.add("separate", dish=item["raw"], rest=matches[0]["restaurant"], here=names[0])
        guests = want.get("people")
        if guests and re.search(EACH, menu.norm(self.text)):  # «фри и чизбургеры каждому»
            cart = [[i, q or guests] for i, q in cart]
        self.set_cart(self.share(cart))

    def share(self, cart, people=None):
        """Количество не назвали: делим основные блюда на всех гостей, напиток каждому."""
        guests, people = not people, people or self.s["want"].get("people") or 1
        if cart and all(any("пицц" in w for w in ITEM[i]["name_stems"]) for i, _ in cart) and guests:
            people = ceil(people / 2)  # пиццу делят на двоих
        mains = [c for c in cart if c[1] is None and ITEM[c[0]]["kind"] in ("main", "soup", "breakfast", "kids") and (ITEM[c[0]]["serves"] or 1) == 1]
        for n, line in enumerate(mains):
            line[1] = max(1, people // len(mains) + (n < people % len(mains)))
        for line in cart:
            if line[1] is None:
                m = ITEM[line[0]]
                line[1] = 1 if m["kind"] not in ("drink", "dessert") else ceil(people / 4) if (m["volume_ml"] or 0) >= 800 else people
        return cart

    @staticmethod
    def big(m):
        """Блюда «на 4х» и «на компанию» предлагаем после обычных порций."""
        return (m["serves"] or 1) > 1 or m["kind"] == "group"

    def fits_later(self, rest):
        """Гость сам назвал время, и к нему ресторан будет открыт."""
        asked = self.s["order"].get("asked")
        return bool(asked and "hour" in asked and schedule.resolve(asked, rest, None, None, self.now)[1] is None)

    @staticmethod
    def find(item, rest):
        found = menu.search(item["words"], rest)
        head = item["words"][0] if item["words"] else ""
        if len(item["words"]) > 1 and menu.dish_word(head) and not protein(head) and not Dialog.is_adjective(head):
            # «плов с курицей»: «плов» должен быть в названии, а не в описании другого блюда
            found = [m for m in found if menu.match_score(m, [menu.expand(head)]) >= 2]
        if not found:  # гость написал название точно как в меню: «Ет береке», «Айс-ти персик-манго»
            found = [m for m in menu.MENU if rest in (None, m["restaurant"]) and set(item["words"]) <= set(menu.words(m["name"])) and len(item["words"]) > 1]
            found.sort(key=lambda m: (len(menu.words(m["name"])), m["price_kzt"]))
        if not found:  # «сочный бургер»: «сочный» есть в описаниях, но это не название
            raw = menu.norm(item.get("raw") or "")  # «манты с капустой»: «капустой» это продукт, а не прилагательное
            core = [w for w in item["words"] if re.search(rf"\b(?:с|со|из) {re.escape(w)}\b", raw) or not (Dialog.is_adjective(w) and menu.expand(w) and not set(menu.expand(w)) & menu.NAME_VOCAB)]
            found = menu.search(core, rest) if core != item["words"] else []
        return found

    @staticmethod
    def spread(matches, limit=6):
        """До шести вариантов, по возможности из разных ресторанов."""
        result, by_rest = [], {}
        for m in matches:
            by_rest.setdefault(m["restaurant"], []).append(m)
        while len(result) < limit and any(by_rest.values()):
            for group in by_rest.values():
                if group and len(result) < limit:
                    result.append(group.pop(0))
        return sorted(result, key=lambda m: (list(by_rest).index(m["restaurant"]), m["price_kzt"]))

    def not_found(self, item, rest):
        dish = item["raw"] or " ".join(item["words"])
        storage.event("missing", f"{dish} ({rest})" if rest else dish)
        if rest:
            self.add("not_here", rest=rest, dish=dish, cuisine=self.cuisine(rest))
            if not self.find(item, None):
                self.add("not_in_group")
        else:
            self.add("not_found", dish=dish)

    def missing(self, item, rest):
        """Блюда нет: честно говорим и предлагаем настоящее из базы."""
        dish = item["raw"] or " ".join(item["words"])
        words = item["words"]
        if self.s["cart"]:  # заказ уже собран: не теряем его
            if self.s["stage"] in CHECKOUT and not any(map(menu.dish_word, words)):
                self.add("unclear")
            else:
                self.not_found(item, rest)
            return self.ask_again()
        self.not_found(item, rest)
        known = [menu.SIMILAR[menu.stem(w)] for w in words if menu.stem(w) in menu.SIMILAR] or [w for w in words if menu.expand(w) and not self.is_adjective(w)]
        near, whole = [], self.find(item, None) if rest else []
        want = {**self.s["want"], "spicy": self.s["want"].get("spicy") if self.s["want"].get("spicy") != "any" else None}
        if whole:
            near = whole
        else:
            for w in known:  # «пицца с ананасами» → ищем просто «пицца»
                near = (menu.search([w], rest) if rest else []) or menu.search([w])
                if near:
                    break
        if not near and want.get("people"):
            return self.recommend()  # похожего нет, но знаем, на сколько человек: предлагаем набор
        near = [m for m in near if picker.allowed(m, want) and (schedule.can_order_now(m["restaurant"], self.now) or self.fits_later(m["restaurant"]))] or near
        if near:
            self.s["want"].pop("restaurant", None)
            return self.options(self.spread(near, 4), "elsewhere" if whole else "similar", item["qty"])
        self.add("ask_instead")
        self.ask_again() if self.s["cart"] else self.stage(None)

    def options(self, matches, title, qty=None, add=False, pool=(), words=()):
        """Нумерованный список. add: выбранное добавится к заказу, а не заменит его."""
        self.add(title)
        self.lines += [self.line(m["id"], number=n) + f" ({m['restaurant']})" for n, m in enumerate(matches, 1)]
        if self.s["want"].get("exclude"):
            self.add("restrict", what=self.what(self.s["want"]["exclude"]))
        self.add("choose")
        shown = [m["id"] for m in matches]
        self.s.update(options=shown, opt_words=list(words), opt_qty=qty, opt_add=add, more=[m["id"] for m in pool if m["id"] not in shown][:6])
        self.stage("options", *[(str(n), str(n)) for n in range(1, len(matches) + 1)])

    def pick_option(self, r, text):
        s, clean = self.s, menu.norm(text)
        ids, qty = s.get("options") or [], s.get("opt_qty") or s["want"].get("people") or 1
        m = re.search(r"(\d+)\s*(?:порц|шт|раз|дана)|(?:x|х|×|по)\s*(\d+)", clean)
        if m:
            qty = int(m[1] or m[2])
            clean = clean.replace(m[0], " ")
        names = {"перв": 1, "втор": 2, "трет": 3, "четверт": 4, "пят": 5, "шест": 6, "биринш": 1, "екинш": 2, "ушинш": 3, "тортинш": 4}
        chosen = [int(n) for n in re.findall(r"(?<!\d)\d(?!\d)", clean)] if not (r.get("budget") or r.get("people")) else []
        owned = {i["qty"] for i in r["items"] if i["words"]}  # «2 лимонада»: это количество, а не номер
        chosen = [n for n in chosen if n not in owned]
        if not chosen and r["qty"] and not r["qty"]["unit"]:
            chosen = [r["qty"]["n"]]  # «давай два»
        chosen += [n for w, n in names.items() if re.search(rf"\b{w}", clean) and not r.get("people")]
        if "оба" in clean.split() or "обе" in clean.split():
            chosen = [1, 2]
        if "yes" in r["intents"] and not chosen and not r["items"] and not s.get("opt_add"):
            chosen = [1]
        chosen = [ids[n - 1] for n in dict.fromkeys(chosen) if 0 < n <= len(ids)]
        if not chosen and r["items"] and r["items"][0]["words"] and not r["add"]:
            hits = {m["id"] for i in r["items"] for m in menu.search(i["words"], r.get("restaurant"))}
            chosen = [i for i in ids if i in hits][:1]
            qty = next((i["qty"] for i in r["items"] if i["qty"]), qty)
        if not chosen and r.get("restaurant") and not r["items"]:
            chosen = [i for i in ids if ITEM[i]["restaurant"] == r["restaurant"]][:1]
        if not chosen:
            return False
        if qty > MAX_QTY:
            self.add("big_qty")
            return True
        rest = ITEM[chosen[0]]["restaurant"]
        if not self.s["want"].get("preorder") and not schedule.can_order_now(rest, self.now) and not self.fits_later(rest):
            self.closed(rest, [{"qty": qty, "words": menu.words(ITEM[chosen[0]]["name"]), "raw": ITEM[chosen[0]]["title"]}])
            s["want"]["restaurant"] = rest
            return True
        if s.get("opt_add") and rest == self.rest():
            for i in chosen:
                s["cart"].append([i, qty if m or s.get("opt_qty") else 1])
                s["last"] = i
                self.add("added", name=ITEM[i]["title"])
            s["stage"] = "cart"
            return self.after_edit()
        self.set_cart([[i, qty] for i in chosen if ITEM[i]["restaurant"] == rest])
        return True

    def craving(self, matches, names):
        """«Нас пятеро, хотим бешбармак»: блюдо известно, число людей тоже."""
        s, want = self.s, self.s["want"]
        people, budget = want["people"], want.get("budget")
        sets = []
        filling = [m for m in matches if (m["weight_g"] or 200) >= 200]  # онигири 130 г за обед не считаем
        for n in names:
            if filling and not any(m["restaurant"] == n for m in filling):
                continue
            here = [m for m in matches if m["restaurant"] == n and not m["mismatch"] and (m["serves"] or 1) == 1 and m["price_kzt"] < 15000]
            if not here:
                continue
            here = [m for m in here if not m["weight_g"] or m["weight_g"] >= 200] or here
            here.sort(key=lambda m: m["price_kzt"])
            count = people
            if all("пицц" in " ".join(m["name_stems"]) for m in here):
                count = ceil(people / 2)  # пиццу делят на двоих
            if all(m["kind"] == "drink" and (m["volume_ml"] or 0) >= 800 for m in here):
                count = ceil(people / 4)
            if budget:
                here = [m for m in here if m["price_kzt"] * count <= budget] or here[:1]
            chosen = picker._variety(here, min(count, 3), picker.median([m["price_kzt"] for m in here]), want) if len(here) > 3 else here[:1]
            sets.append([[m["id"], count // len(chosen) + (k < count % len(chosen))] for k, m in enumerate(chosen)])
        if not sets:
            return self.options(self.spread(matches), "found")
        order = picker.DEFAULT_ORDER if want.get("cuisine") != "kazakh" else ["Sarqyt"]
        fits = [c for c in sets if not budget or picker.total(c) <= budget]
        if not fits:
            cheap = min(sets, key=picker.total)
            m = ITEM[cheap[0][0]]
            s["cart"], s["alt"], s["auto"] = cheap, None, False
            self.add("dish_over", budget=money(budget), people=people_text(self.lang, people), name=m["title"], rest=m["restaurant"], qty=cheap[0][1],
                     price=money(m["price_kzt"]), sum=money(picker.total(cheap)))
            return self.stage("cart", ("Да, оформляем", "Иә, рәсімдейміз"), ("Другой вариант", "Басқа нұсқа"))
        fits.sort(key=lambda c: (order.index(ITEM[c[0][0]]["restaurant"]) if ITEM[c[0][0]]["restaurant"] in order else 99))
        s["cart"], s["alt"], s["auto"] = fits[0], fits[1] if len(fits) > 1 else None, False
        s.pop("upsold", None)
        self.propose(self.rest(), {**want, "spicy": None if want.get("spicy") == "any" else want.get("spicy")})

    def set_cart(self, cart):
        s = self.s
        if not cart:
            return self.add("ask_instead")
        old = self.rest()
        s["cart"], s["alt"], s["auto"], s["last"], s["first"] = cart, None, False, None, None
        s.pop("upsold", None)
        s.pop("dish", None)
        s.pop("mix", None)
        if old and old != self.rest():
            self.add("replaced")
            s["order"].pop("branch", None)
        self.show_cart()
        self.ask_again_cart()

    def show_cart(self):
        s, want = self.s, self.s["want"]
        self.add("your_order", rest=self.rest())
        self.lines += [self.line(i, q) for i, q in s["cart"]]
        total = picker.total(s["cart"])
        self.add("total", sum=money(total))
        if want.get("budget") and total > want["budget"]:
            stated = want.get("stated") or want["budget"]
            self.add("over_budget", budget=money(stated), diff=money(total - stated))
        for i, _ in s["cart"]:
            if ITEM[i]["mismatch"]:
                self.add("mismatch", name=ITEM[i]["title"])
            bad = [c for c in menu.conflicts(ITEM[i], want.get("exclude", [])) if c != "?"]
            if bad:
                self.add("conflict", name=ITEM[i]["title"], what=self.what(bad))

    def repeat_last(self):
        last = storage.orders(self.user, 1)
        if not last:
            self.add("no_orders")
            self.add("ask_wish")
            return self.stage("ask_people")
        self.add("again")
        self.set_cart([list(x) for x in last[0]["cart"]])

    # --- ответы, когда заказ уже собран ---

    def cart_edit(self, r, text, items):
        """«убери колу», «добавь фри», «замени плов на лагман»."""
        s, rest = self.s, self.rest()
        if r["remove"] and r["add"] and "добав" in menu.norm(text):  # «убери колу и добавь айран»
            first, second = menu.norm(text).split("добав", 1)
            if "убер" in second:
                first, second = second, first
            hit = self.in_cart([i for i in parse_items(Text(first)) if i["words"]])
            if hit:
                self.add("removed", names=", ".join(ITEM[i]["title"] for i in hit))
                new = [i for i in parse_items(Text("добавь" + second.lstrip("абвгдежзийклмнопрстуфхцчшщъыьэюя"))) if i["words"]]
                s["cart"] = [c for c in s["cart"] if c[0] not in hit]
                for item in new:
                    found = self.find(item, rest)
                    found.sort(key=self.big)
                    if found:
                        s["cart"].append([found[0]["id"], min(item["qty"] or 1, MAX_QTY)])
                        self.add("added", name=found[0]["title"])
                    else:
                        self.not_found(item, rest)
                if s["cart"]:
                    return self.after_edit()
                self.add("empty")
                self.stage("ask_people")
                return True
        if r["replace"]:
            clean = menu.norm(text)
            parts = re.split(r"\s+на\s+", clean, maxsplit=1)
            m = re.search(r"вместо (\w+)\s+(.+)", clean) or re.search(r"(\w+?)(?:ны|ни|ды|ди|ты|ти) (?:\w+ )?орнына (.+)", clean) or re.search(r"(\w+?)(?:ны|ни|ды|ди|ты|ти) (.+?)(?:га|ге|ка|ке) ауыстыр", clean)
            if m:
                parts = [m[1], m[2]]
            elif re.search(r"\bвместо\b", clean):
                parts = clean.split("вместо", 1)[::-1]
            if len(parts) == 2:
                old = [i for i in parse_items(Text(parts[0])) if i["words"]]
                new = [i for i in parse_items(Text(parts[1])) if i["words"]]
                hit = self.in_cart(old)
                if old and not hit:
                    self.add("not_in_cart")
                    self.show_cart()
                    self.ask_again()
                    return True
                if hit and new:
                    fresh = sorted(self.find(new[0], rest), key=self.big)
                    if not fresh:
                        self.not_found(new[0], rest)
                        self.ask_again()
                        return True
                    qty = next(q for i, q in s["cart"] if i == hit[0])
                    s["cart"] = [[fresh[0]["id"], new[0]["qty"] or qty] if i == hit[0] else [i, q] for i, q in s["cart"]]
                    return self.after_edit()
        if r["remove"]:
            hit = self.in_cart(items)
            if not hit:
                self.add("not_in_cart")
                self.ask_again()
                return True
            left = []
            for i, q in s["cart"]:
                take = next((x["qty"] for x in items if x["qty"]), q) if i in hit else 0
                if q - take > 0:
                    left.append([i, q - take])
            self.add("removed", names=", ".join(ITEM[i]["title"] for i in hit))
            s["cart"] = left
            if not left:
                self.add("empty")
                self.stage("ask_people")
                return True
            return self.after_edit()
        if items and (r["add"] or (not r["vague"] and not r.get("restaurant") and all(self.find(i, rest) for i in items) and not r.get("people"))):
            for item in items:
                if (item["qty"] or 0) > MAX_QTY:
                    self.add("big_qty")
                    return True
                found = self.find(item, rest)
                found = [m for m in found if picker.allowed(m, {**s["want"], "spicy": None})] or found
                found.sort(key=self.big)
                if not found:
                    self.not_found(item, rest)
                    continue
                have = next((c for c in s["cart"] if any(c[0] == m["id"] for m in found)), None)
                if have and (r.get("exclude") or r.get("spicy")) and not item["qty"] and not r["add"]:
                    continue  # «лагман без лука»: пожелание к блюду, а не ещё одна порция
                if have and item["qty"] and not r["add"]:
                    have[1] = item["qty"]
                elif have:
                    have[1] = min(have[1] + (item["qty"] or 1), MAX_QTY)
                else:
                    s["cart"].append([found[0]["id"], item["qty"] or 1])
                    self.add("added", name=found[0]["title"])
                s["last"] = (have or s["cart"][-1])[0]
            return self.after_edit()
        return False

    def removal(self, text):
        """Просит ли гость убрать блюдо из заказа. Сами фразы разбирает removal.py."""
        s = self.s
        asked = s.pop("ask_drop", False)
        if not s["cart"] or s["stage"] == "options":
            return None
        offer = ITEM[s["upsell"]] if s["stage"] == "upsell" and s.get("upsell") else None
        return removal.understand(text, [ITEM[i] for i, _ in s["cart"]], offer, s.get("last"), asked)

    def take_out(self, r):
        """Убирает названные блюда. False: в сообщении есть что-то ещё («…, лучше манты»), разбираем дальше."""
        s, (action, ids, _) = self.s, r["gone"]
        if action == "refuse":
            return False
        if action == "less":
            return self.set_less(r, ids)
        if action == "enough":  # «трое не будут пить», а напитков в заказе и нет
            self.show_cart()
            self.ask_again()
            return True
        if action == "ask":
            self.add("which_drop")
            self.lines += [self.line(i, q, n) for n, (i, q) in enumerate(s["cart"], 1)]
            s["ask_drop"] = True
            return True
        if action == "keep":  # «Что убрать?» → «ничего»
            self.ask_again()
            return True
        if action == "absent":
            self.add("not_in_cart")
            self.show_cart()
            self.ask_again()
            return True
        qty = next(q for i, q in s["cart"] if i in ids)
        s["cart"] = [c for c in s["cart"] if c[0] not in ids]
        self.add("removed", names=", ".join(ITEM[i]["title"] for i in ids))
        s.pop("dish", None)
        # «плов хороший, а лагман не надо»: плов уже в заказе, второй раз не добавляем
        items = [i for i in r["items"] if any(menu.dish_word(w) for w in i["words"]) and (i["qty"] or r["add"] or not self.in_cart([{"words": [w for w in i["words"] if menu.dish_word(w)]}]))]
        for item in items:  # «лагман не надо, лучше манты»: новое блюдо в том же количестве
            item["qty"] = item["qty"] or qty
        r["items"], r["add"] = items, bool(items)
        if s["stage"] == "upsell":
            s["stage"] = "cart"
            s.pop("upsell", None)
        if items or "other" in r["intents"] or self.about_order({**r, "special": False}):
            s["auto"] = False
            return False
        if s["cart"]:
            return self.after_edit()
        self.add("empty")
        self.stage("ask_people")
        return True

    def set_less(self, r, minus):
        """«Двоим не нужны фри, а трое не будут бургеры»: уменьшаем количество, а не убираем блюдо."""
        s, minus = self.s, dict(minus)
        if 0 < (r.get("people") or 0) <= MAX_PEOPLE:  # «…, нас 8»: число гостей запоминаем, порции уже посчитаны
            s["want"]["people"] = r.pop("people")
        left = [[i, q - minus.get(i, 0)] for i, q in s["cart"]]
        names = [ITEM[i]["title"] for i, q in left if q <= 0]
        s["cart"] = [c for c in left if c[1] > 0]
        if names:
            self.add("removed", names=", ".join(names))
        now = [f"{ITEM[i]['title']} × {q}" for i, q in s["cart"] if minus.get(i)]
        if now:
            self.add("now_qty", what=", ".join(now))
        s.pop("dish", None)
        s["auto"] = False
        for item in r["items"]:  # «двое не едят бургеры, им сэндвичи»: столько же порций
            item["qty"] = item["qty"] or max(minus.values(), default=1) or 1
        r["add"] = bool(r["items"])
        if s["stage"] == "upsell":
            s["stage"] = "cart"
            s.pop("upsell", None)
        if r["items"] or self.about_order({**r, "special": False}):
            return False
        if s["cart"]:
            return self.after_edit()
        self.add("empty")
        self.stage("ask_people")
        return True

    def diet_swap(self, diets):
        """Блюда выбрал гость, а двое не едят мясо: меняем две порции, остальной заказ оставляем."""
        s, want, rest = self.s, self.s["want"], self.rest()
        cart, minus, added = [list(c) for c in s["cart"]], {}, []
        for d in diets:
            own = {**want, "exclude": want.get("exclude", []) + d["exclude"], "proteins": None, "spicy": "no" if want.get("spicy") != "yes" else None}
            bad = [c for c in cart if menu.conflicts(ITEM[c[0]], d["exclude"]) and ITEM[c[0]]["kind"] not in ("side", "bread", "sauce", "drink", "dessert")]
            pool = [m for m in menu.restaurant_items(rest) if picker.allowed(m, own) and picker.is_meal(m, own) and m["kind"] == "main"]
            if not d["n"] or not bad or not pool:
                return False
            n = min(d["n"], sum(q for _, q in bad))
            new = min(pool, key=lambda m: (abs(m["price_kzt"] - ITEM[bad[0][0]]["price_kzt"]), m["id"]))
            for _ in range(n):
                most = max(bad, key=lambda c: c[1])
                most[1] -= 1
                minus[most[0]] = most[1]
            cart.append([new["id"], n])
            added.append(new["title"])
        cart = picker.join([c for c in cart if c[1] > 0])
        if want.get("budget") and picker.total(cart) > max(want["budget"], picker.total(s["cart"])):
            return False
        s["cart"] = cart
        self.add("now_qty", what=", ".join([f"{ITEM[i]['title']} × {q}" for i, q in minus.items() if q > 0] + [f"{ITEM[i]['title']} × {q}" for i, q in cart if ITEM[i]["title"] in added]))
        self.add("restrict", what=self.what([e for d in diets for e in d["exclude"]]))
        return self.after_edit()

    def fewer(self, text):
        """Не нужно ли блюдо только части гостей. Фразу разбирает removal.py."""
        s = self.s
        if not s["cart"] or s["stage"] == "options" or s.get("ask_drop"):
            return None
        return removal.fewer(text, [(ITEM[i], q) for i, q in s["cart"]], s["want"].get("people"))

    def take_set(self, text):
        """«Давай второе, добавь напиток»: сначала берём второй вариант, потом разбираем остальное."""
        s = self.s
        if s["stage"] not in ("cart", "upsell") or not s.get("alt"):
            return text
        number, rest = chosen_set(text)
        if not number:
            return text
        s["lang"] = language(text, self.lang)
        if not rest:
            return "2" if number == "2" else text
        second = s.get("first") == s["alt"]  # гость уже перешёл на второй вариант
        if (number == "2") != second:
            s["cart"], s["alt"] = s["alt"], s["cart"]
            s["order"].pop("branch", None)
        elif number == "1" and s.get("first") and s["first"] != s["cart"]:
            s["cart"], s["alt"] = [list(x) for x in s["first"]], None
            s["order"].pop("branch", None)
        s["stage"] = "cart"
        s.pop("upsell", None)
        self.add("took_set", rest=self.rest())
        return rest

    def instead(self, text):
        """«Не бешбармак, а плов»"""
        s, m = self.s, re.search(r"\bне ([а-я ]+?),? а ([а-я ]+)", menu.norm(text))
        if not m:
            return False
        old, new = ([i for i in parse_items(Text(part)) if i["words"]] for part in m.groups())
        hit = self.in_cart(old)
        if not hit or not new or not self.find(new[0], None):
            return False
        here = sorted(self.find(new[0], self.rest()), key=self.big)
        if len(s["cart"]) > 1 and here:
            s["cart"] = [[here[0]["id"] if i == hit[0] else i, q] for i, q in s["cart"]]
            return self.after_edit()
        if not here:
            self.add("not_here", rest=self.rest(), dish=new[0]["raw"], cuisine=self.cuisine(self.rest()))
            s["want"].pop("restaurant", None)
        self.dish_request(new[:1])
        return True

    def in_cart(self, items):
        hit = []
        for item in items:
            terms = [t for t in map(menu.expand, item["words"]) if t]
            hit += [i for i, _ in self.s["cart"] if terms and menu.match_score(ITEM[i], terms)]
        return hit

    def after_edit(self):
        self.s["auto"] = False
        self.s.pop("dish", None)
        self.show_cart()
        if self.s["stage"] in CHECKOUT:
            self.next_step()
        else:
            self.ask_again_cart()
        return True

    def cart_answer(self, r, text, items, changed):
        """Да, нет, второй вариант, а также ответы на вопросы оформления."""
        s, intents, stage = self.s, r["intents"], self.s["stage"]
        delivery = [c for c in changed if c in ("method", "zone", "address", "time", "payment")]
        if stage in ("cart", "upsell") and s.get("alt") and re.fullmatch(r"\W*(?:2|втор\w+(?: вариант\w*)?|екинши\w*(?: нуска\w*)?|вариант 2)\W*", menu.norm(text)):
            if s.get("first") != s["alt"]:  # иначе второй вариант уже выбран
                s["cart"], s["alt"] = s["alt"], s["cart"]
                s["order"].pop("branch", None)
            self.show_cart()
            self.ask_again_cart()
            return True
        if stage in ("cart", "upsell") and s.get("alt") and s.get("first") == s["alt"] and not items and re.fullmatch(r"\W*(?:давай\w* |лучше |нет |все[- ]таки )*(?:1|перв\w+(?: вариант\w*)?|биринши\w*(?: нуска\w*)?)\W*", menu.norm(text)):
            s["cart"], s["alt"] = s["alt"], s["cart"]  # был второй, вернулись к первому
            s["order"].pop("branch", None)
            self.show_cart()
            self.ask_again_cart()
            return True
        if stage == "cart" and s.get("alt") and re.fullmatch(r"\W*(?:1|перв\w+(?: вариант\w*)?|биринши\w*)\W*", menu.norm(text)):
            intents = {"yes"}
        elif stage in ("cart", "upsell") and not items and re.search(r"\bперв(?:ый|ое|ая|ую|ого)\b|\bбиринши", menu.norm(text)):
            if s.get("first") and s["first"] != s["cart"]:
                s["cart"], s["alt"] = [list(x) for x in s["first"]], None
                s["order"].pop("branch", None)
                self.add("back_first")
                self.show_cart()
                self.ask_again_cart()
                return True
            intents = {"yes"}
        if items:
            return False
        if stage == "upsell" and s.get("upsell"):
            offer = s.pop("upsell")
            only_checkout = re.search(r"\bоформ|\bрасимде", menu.norm(text)) and not re.search(r"\bда\b|\bиа\b|добав|\bкос", menu.norm(text))
            if set(changed) - set(delivery):
                pass  # гость меняет заказ, а не отвечает на предложение
            elif ("yes" in intents or r["add"]) and not only_checkout:  # «оформляем» не значит «добавь айран»
                s["cart"].append([offer, 1])
                self.add("added", name=ITEM[offer]["title"])
            else:
                self.add("ok_no")
            s["upsold"] = not set(changed) - set(delivery)
            if not (set(changed) - set(delivery)):
                self.next_step()
                return True
        if "other" in intents or "cheaper" in intents:
            self.recommend(other=True, limit=int(picker.total(s["cart"]) * 0.85) if "cheaper" in intents else None)
            return True
        wishes = [c for c in changed if c not in delivery]
        if wishes == ["note"]:
            self.ask_again()
            return True
        if wishes:
            if "restaurant" in wishes and set(wishes) <= {"people", "budget", "restaurant"} and s.get("dish") and self.find(s["dish"][0], s["want"]["restaurant"]):
                self.dish_request(s["dish"])  # «тогда из AFSONA»: блюдо то же
                return True
            if set(wishes) <= {"people", "budget"}:
                self.new_terms(wishes, changed, bool(r.get("eaters")))
                return True
            if set(wishes) <= {"spicy", "exclude", "note"}:
                want = {**s["want"], "spicy": None if s["want"].get("spicy") == "any" else s["want"].get("spicy")}
                bad = [i for i, _ in s["cart"] if not picker.allowed(ITEM[i], want)]
                if not bad and s["want"].get("spicy") != "yes":
                    self.taste_notes(self.rest(), want, avoid="spicy" in wishes)
                    self.ask_again()
                    return True
                if not s.get("auto") and bad:
                    hot = [i for i in bad if ITEM[i]["spicy_dish"] or ITEM[i]["spicy_side"]] if want.get("spicy") == "no" else []
                    if hot:
                        self.add("spicy_avoid", names=", ".join(f"«{ITEM[i]['title']}»" for i in hot))
                    for i in bad:
                        why = [c for c in menu.conflicts(ITEM[i], want.get("exclude", [])) if c != "?"]
                        if why:
                            self.add("conflict", name=ITEM[i]["title"], what=self.what(why))
                    self.add("fix_cart")
                    self.stage("cart", ("Другой вариант", "Басқа нұсқа"), ("Да, оформляем", "Иә, рәсімдейміз"))
                    return True
            if stage in CHECKOUT and wishes == ["restaurant"] and s["want"]["restaurant"] == self.rest():
                self.next_step()
                return True
            if set(wishes) <= {"diets", "note"} and not s.get("auto") and self.diet_swap(r["diets"]):
                return True
            self.recommend()
            return True
        if stage in CHECKOUT:
            return self.checkout_answer(r, text, delivery)
        if delivery:  # «ок, доставка к 19:00»: гость согласен с заказом
            self.noted(delivery)
            self.accept()
            return True
        if "thanks" in intents and not intents & {"yes", "no"}:
            self.add("thanks")
            self.ask_again()
            return True
        if "any" in intents:
            self.ask_again()
            return True
        if "yes" in intents:
            self.accept()
            return True
        if "no" in intents and "thanks" in intents:
            self.add("later")
            return True
        if "no" in intents or "change" in intents:
            self.add("what_change")
            self.stage("cart", ("Другой вариант", "Басқа нұсқа"), ("Дешевле", "Арзанырақ"), ("Отменить", "Болдырмау"))
            return True
        return False

    # --- оформление ---

    def accept(self):
        s = self.s
        if s["want"].get("budget"):  # гость согласился на сумму выше бюджета: это его новый бюджет
            s["want"].setdefault("stated", s["want"]["budget"])
            s["want"]["budget"] = max(s["want"]["budget"], picker.total(s["cart"]))
        if not s.get("upsold"):
            item = picker.upsell(s["cart"], {**s["want"], "spicy": "no" if s["want"].get("spicy") != "yes" else None}, self.full)
            if item:
                s["upsell"] = item["id"]
                return self.offer_upsell()
        self.next_step()

    def offer_upsell(self):
        s, m = self.s, ITEM[self.s["upsell"]]
        total = picker.total(s["cart"])
        after = total + m["price_kzt"]
        self.add("upsell", name=m["title"], portion=f" ({m['portion']})" if m["portion"] else "", price=money(m["price_kzt"]), sum=money(after))
        if total < self.free_from() <= after and s["order"].get("method") == "delivery" and s["order"].get("zone"):
            self.add("bridge_free")
        elif total < self.free_from() <= after and s["order"].get("method") != "pickup":
            self.add("upsell_free")
        self.stage("upsell", ("Да, добавь", "Иә, қос"), ("Нет, спасибо", "Жоқ, рақмет"))

    def checkout_answer(self, r, text, delivery):
        s, order, stage, intents = self.s, self.s["order"], self.s["stage"], r["intents"]
        clean = menu.norm(text)
        if "change" in intents and stage != "confirm" and not delivery:
            stage = "confirm"
        if stage == "confirm":
            if "yes" in intents and "no" not in intents and not delivery:
                self.place()
                return True
            if ("no" in intents or "change" in intents) and not delivery:
                words = {"врем|уакыт": "time", "адрес|мекен": "address", "оплат|толем": "payment", "доставк|жеткиз|самовывоз": "method"}
                field = next((f for rx, f in words.items() if re.search(rx, clean)), None)
                if field:
                    for key in {"address": ("address", "zone"), "method": ("method", "branch")}.get(field, (field,)):
                        order.pop(key, None)
                    self.next_step()
                else:
                    self.add("what_change")
                return True
        elif stage == "time" and not order.get("asked") and not order.get("time") and s.get("suggest") and (
                "yes" in intents or re.search(r"\bлюбое\b|\bвсе равно\b|\bподойд|\bближайш", clean)):
            order["time"] = s["suggest"]
        elif stage == "branch":
            m = re.search(r"\b(1|2|67|52)|перв|втор|биринш|екинш", clean)
            if m:
                order["branch"] = 0 if m[0] in ("1", "67", "перв", "биринш") else 1
        elif stage == "zone" and "zone" not in order and "yes" in intents:
            order["zone"] = "city"
        elif stage == "time" and "no" in intents and not delivery:
            s.pop("suggest", None)
        elif not delivery and not intents & {"yes", "no", "change", "greet", "thanks"}:
            self.add("unclear")
        self.next_step()
        return True

    def next_step(self):
        """Спрашивает первое, чего не хватает для заказа."""
        s, o, rest = self.s, self.s["order"], self.rest()
        branches = menu.RESTAURANTS[rest]["branches"]
        if not o.get("method"):
            self.add("ask_method")
            if schedule.can_order_now(rest, self.now) and not self.delivery_today(rest):
                self.add("no_delivery_now")
            return self.stage("method", ("Доставка", "Жеткізу"), ("Самовывоз", "Өзім алып кетемін"))
        if o["method"] == "pickup" and len(branches) > 1 and o.get("branch") is None:
            self.add("ask_branch", a=f"{branches[0]['address']}, {branches[0]['opens']}–{branches[0]['closes']}", b=f"{branches[1]['address']}, {branches[1]['opens']}–{branches[1]['closes']}")
            return self.stage("branch", ("1", "1"), ("2", "2"))
        if o["method"] == "delivery":
            if not o.get("address"):
                self.add("ask_address_only" if o.get("zone") else "ask_address")
                return self.stage("address")
            if not re.search(r"\d", o["address"]) and not o.get("house_asked"):
                o["street"], o["house_asked"] = o.pop("address"), True
                self.add("ask_house")
                return self.stage("address")
            if o.get("street"):
                street = o.pop("street")
                o["address"] = o["address"] if menu.norm(street) in menu.norm(o["address"]) else f"{street}, {o['address']}"
            if o.get("area") and o.get("zone") == "suburb" and menu.norm(o["area"])[:5] not in menu.norm(o["address"]):
                o["address"] = f"{o['area']}, {o['address']}"
            if not o.get("zone"):
                self.add("ask_zone", city=money(menu.DELIVERY["free_from_city_kzt"]), suburb=money(menu.DELIVERY["free_from_suburb_kzt"]))
                return self.stage("zone", ("Город", "Қала іші"), ("Пригород", "Қала маңы"))
        args = (rest, o["method"], o.get("branch") if o["method"] == "pickup" else None, self.now)
        near = schedule.nearest(*args)
        asked = o.pop("asked", None)
        problem = None
        if asked:
            when, problem = schedule.resolve(asked, *args)
            if not problem:
                o["time"] = when.isoformat()
            near = when
        elif o.get("time") and not schedule.possible(datetime.fromisoformat(o["time"]), *args):
            self.add("t_slipped")
            problem = "soon" if datetime.fromisoformat(o["time"]) - self.now < schedule.PREPARE else "closed"
        if problem:
            o.pop("time", None)
            s["suggest"] = near.isoformat()
            self.add("t_" + problem, near=self.when(near), rest=rest, hours=self.hours(rest), delivery="10:00–24:00")
            return self.stage("time", ("Да, подойдёт", "Иә, жарайды"))
        if not o.get("time"):
            s["suggest"] = near.isoformat()
            self.add("ask_time", near=self.when(near))
            if o["method"] == "delivery" and near.date() != self.now.date():
                sooner = schedule.nearest(rest, "pickup", None, self.now)
                if sooner < near and schedule.can_order_now(rest, self.now):
                    self.add("pickup_today", near=self.when(sooner))
            return self.stage("time", ("Ближайшее", "Ең жақыны"))
        if not o.get("payment"):
            self.add("ask_payment")
            return self.stage("payment", ("Картой", "Картамен"), ("Kaspi", "Kaspi"), ("Наличными", "Қолма-қол"))
        self.summary()
        self.add("confirm")
        self.stage("confirm", ("Да, подтверждаю", "Иә, растаймын"), ("Изменить", "Өзгерту"))

    def price(self):
        """Сумма блюд, бесплатна ли доставка и сколько не хватает до бесплатной."""
        total, d = picker.total(self.s["cart"]), menu.DELIVERY
        if self.s["order"]["method"] == "pickup":
            return total, None
        limit = d["free_from_suburb_kzt"] if self.s["order"]["zone"] == "suburb" else d["free_from_city_kzt"]
        return total, max(limit - total, 0)

    def notes(self, lang="ru"):
        """Пожелания для кухни. Оператору всегда по-русски, гостю на его языке."""
        s, notes, kk = self.s, [], lang == "kk"
        names = (lambda rs: ", ".join(RESTRICTION_KK.get(r, r) if kk else r for r in rs))
        if s["want"].get("spicy") == "no":
            notes.append(say(lang, "not_hot"))
        if s["want"].get("exclude"):
            notes.append(("мыналарсыз: " if kk else "без: ") + names(s["want"]["exclude"]))
        for d in s["want"].get("diets", []):
            notes.append(("мыналарсыз: " if kk else "без: ") + names(d["exclude"]) + f" ({say(lang, 'diet_guests', n=picker.diet_size(d, s['want'].get('people') or 1))})")
        if s.get("allergy"):
            notes.append("АЛЛЕРГИЯ: " + names(s["allergy"]))
        return "; ".join(notes)

    def summary(self):
        s, o = self.s, self.s["order"]
        self.add("summary")
        self.lines.append(f"*{self.rest()}*")
        self.lines += [self.line(i, q) for i, q in s["cart"]]
        total, need = self.price()
        if need is None:
            branch = menu.RESTAURANTS[self.rest()]["branches"][o.get("branch") or 0]
            self.add("s_pickup", address=branch["address"])
        else:
            self.add("s_delivery", address=o["address"], zone=self.t("zone_" + o["zone"]))
        self.add("s_time", time=self.when(datetime.fromisoformat(o["time"])))
        self.add("s_pay", pay=self.t("pay_" + o["payment"]))
        if self.notes():
            self.add("s_note", notes=self.notes(self.lang))
        for i, _ in s["cart"]:
            bad = [c for c in menu.conflicts(ITEM[i], s["want"].get("exclude", [])) if c != "?"]
            if bad and s.get("allergy"):
                self.add("conflict", name=ITEM[i]["title"], what=self.what(bad))
        if s.get("allergy"):
            self.add("allergy_check", what=self.what(s["allergy"]))
        if need is None:
            self.add("total", sum=money(total))
        elif need == 0:
            self.add("free", sum=money(total))
        else:
            courier = menu.DELIVERY["courier_from_kzt"]
            self.add("paid", sum=money(total), courier=money(courier), all=money(total + courier), need=money(need))
            budget = s["want"].get("budget")
            if budget and total <= budget < total + courier:
                self.add("with_courier_over", budget=money(budget))

    def place(self):
        s, o = self.s, self.s["order"]
        args = (self.rest(), o["method"], o.get("branch") if o["method"] == "pickup" else None, self.now)
        if not schedule.possible(datetime.fromisoformat(o["time"]), *args):
            return self.next_step()
        total, need = self.price()
        branch = menu.RESTAURANTS[self.rest()]["branches"][o.get("branch") or 0]
        number_ = storage.add_order(self.user, {
            "restaurant": self.rest(), "cart": s["cart"], "total": total, "method": o["method"],
            "items": [{"name": ITEM[i]["title"], "qty": q, "price": ITEM[i]["price_kzt"]} for i, q in s["cart"]],
            "address": o["address"] if o["method"] == "delivery" else branch["address"], "zone": o.get("zone") if o["method"] == "delivery" else None,
            "delivery": "самовывоз" if need is None else "бесплатно" if need == 0 else f"от {menu.DELIVERY['courier_from_kzt']} ₸",
            "time": datetime.fromisoformat(o["time"]).strftime("%d.%m %H:%M"), "payment": o["payment"], "notes": self.notes(), "people": s["want"].get("people"),
        })
        self.add("done", n=number_)
        keep = {"lang": s["lang"], "greeted": True, "placed": number_}
        s.clear()
        s.update(keep, want={}, order={}, cart=[], shown=[], stage=None)
