"""Диалог: что ответить гостю. Один и тот же код работает для WhatsApp и веб-чата.

Состояние гостя (словарь state):
  want     пожелания: people, budget, spicy, cuisine, restaurant, exclude, time
  cart     заказ: [[id блюда, количество], ...]
  order    доставка: method, zone, address, branch, time, payment
  stage    какой вопрос бот задал последним: ask_people, options, cart, upsell, method, address, ..., confirm
"""
import re
from datetime import datetime, timedelta
from math import ceil

from . import ai, menu, picker, schedule, storage
from .texts import CUISINE_KK, RESTRICTION_KK, feed_text, money, people_text, say
from .understand import Text, parse, parse_items

ITEM = menu.BY_ID
CHECKOUT = ("method", "branch", "address", "zone", "time", "payment", "confirm")
MAX_QTY, MAX_PEOPLE = 50, 60


class Dialog:
    def __init__(self, user, state, moment=None):
        self.user, self.s = user, state
        self.now = moment or schedule.now()
        self.lines = []       # готовые строки ответа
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
        if clock == "00:00":  # полночь пишем как в часах работы: «сегодня в 24:00»
            moment, clock = moment - timedelta(minutes=1), "24:00"
        if moment.date() == self.now.date():
            return self.t("today", t=clock)
        if (moment.date() - self.now.date()).days == 1:
            return self.t("tomorrow", t=clock)
        return moment.strftime("%d.%m %H:%M")

    def what(self, restrictions):
        return ", ".join(RESTRICTION_KK.get(r, r) if self.lang == "kk" else r for r in restrictions)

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
        before = self.s["stage"]
        r = parse(text, before, self.lang)
        nothing = not (r["intents"] or r["items"] or any(k in r for k in ("people", "budget", "spicy", "cuisine", "restaurant", "exclude", "time", "method", "zone", "address", "payment")) or r["vague"])
        picked = before == "options" and re.search(r"\d|перв|втор|трет|биринш|екинш|ушинш", menu.norm(text))
        if ai.enabled() and (r["left"] or nothing) and not picked and before not in ("address", "zone") and not r["intents"] & {"hack", "discount"}:
            ai.merge(r, ai.understand(text, self.s.get("question", "")))
        self.s["lang"] = r["lang"]
        self.route(r, text)
        if not self.lines:
            self.add("unclear")
        self.s["question"] = self.lines[-1]
        answer = "\n".join(self.lines)
        answer = re.sub(r"«([^«»\n]*)«([^«»\n]*)»([^«»\n]*)»", r"«\1„\2“\3»", answer)  # кавычки внутри кавычек
        return {"text": answer, "buttons": self.buttons}

    def route(self, r, text):
        s, intents, stage = self.s, r["intents"], self.s["stage"]
        first = not s.get("greeted")
        s["greeted"] = True
        if stage == "ask_people" and not r.get("people") and "budget" not in r:
            m = re.search(r"\b\d{1,3}\b", text)
            if m and int(m[0]):
                r["people"] = int(m[0])

        if intents & {"hack", "offtopic"} and "discount" not in intents:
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
        if "cancel" in intents:
            keep = {"lang": s["lang"], "greeted": True}
            s.clear()
            s.update(keep, want={}, order={}, cart=[], shown=[], stage=None)
            self.add("cancelled")
            return
        if self.info(r):
            return
        if first and "greet" in intents:
            self.add("hi")

        changed = self.remember(r)
        if changed is None:
            return
        if r.get("alien"):
            self.add("alien", names=", ".join(menu.RESTAURANTS))
            return self.ask_again()

        if stage in ("ask_people", "ask_spicy") and "any" in intents:
            return self.recommend()
        if stage == "options" and self.pick_option(r, text):
            return
        if stage == "closed":
            if "yes" in intents or text.strip() == "1":
                s["want"]["preorder"] = True
                return self.dish_request(s.pop("later")) if s.get("later") else self.recommend()
            if "no" in intents or "other" in intents:
                s["want"].pop("restaurant", None)
                return self.recommend()
        if stage == "confirm" and "change" in intents:
            self.checkout_answer(r, text, [c for c in changed if c in ("time", "address", "payment", "method", "zone")])
            return
        items = [i for i in r["items"] if i["words"]]
        # Прилагательные вроде «романтический» не блюда, если остальное понятно.
        if changed or r.get("cuisine") or r["vague"]:
            items = [i for i in items if not all(self.is_adjective(w) and not menu.expand(w) for w in i["words"])]
        if s["cart"] and stage != "options":
            if self.cart_edit(r, text, items):
                return
            if self.cart_answer(r, text, items, changed):
                return
        if len(r.get("restaurants", [])) > 1 and len(items) == len(r["restaurants"]):
            self.add("one_rest", first=r["restaurants"][0], second=", ".join(r["restaurants"][1:]))
            s["want"]["restaurant"] = r["restaurants"][0]
            return self.dish_request(items[:1])
        if items and not r["wants"] and not changed and all(not menu.expand(w) for i in items for w in i["words"]) \
                and sum(len(i["words"]) for i in items) > 1:
            self.add("hack")  # «кто президент Франции?»: это не про еду
            return self.ask_again()
        if items and (changed or r["vague"]) and not r["wants"] or r["vague"] and changed:
            items = [i for i in items if any(menu.expand(w) for w in i["words"])]  # «нас 20, юбилей»: юбилей не ищем в меню
        if items:
            return self.dish_request(items)
        if "cheaper" in intents and not s["cart"] and not s["want"].get("people"):
            meals = [m for m in menu.MENU if m["kind"] == "main" and picker.is_meal(m, {}) and picker.allowed(m, s["want"]) and schedule.can_order_now(m["restaurant"], self.now)]
            if meals:
                return self.options(sorted(meals, key=lambda m: m["price_kzt"])[:5], "cheapest")
        if "again" in intents:
            return self.repeat_last()
        if "other" in intents or "cheaper" in intents:
            return self.recommend(other=True)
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
        if "yes" in intents or r["wants"]:
            self.add("ask_wish")
            return self.stage("ask_people")
        if "no" in intents:
            return self.add("ask_instead")
        self.add("unclear")
        self.ask_again()

    @staticmethod
    def is_adjective(word):
        return bool(re.search(r"(?:ый|ий|ой|ая|яя|ое|ее|ую|юю|ые|ие|ого|его|ых|их|ным|ную|ски|ша|ше)$", word))

    def ask_again(self):
        """Повторяет вопрос, на котором остановились, чтобы заказ не потерялся."""
        stage = self.s["stage"]
        if stage in CHECKOUT:
            self.next_step()
        elif stage == "upsell" and self.s.get("upsell"):
            self.offer_upsell()
        elif self.s["cart"]:
            self.add("checkout_q")
            self.stage("cart", ("Да, оформляем", "Иә, рәсімдейміз"), ("Другой вариант", "Басқа нұсқа"))
        elif stage == "ask_people":
            self.add("ask_people")

    # --- справочные вопросы ---

    def info(self, r):
        s, intents = self.s, r["intents"]
        rest = r.get("restaurant") or self.rest()
        items = [i for i in r["items"] if i["words"]]
        d = menu.DELIVERY
        if "order_status" in intents:
            orders = storage.orders(self.user, 1)
            self.add("status", n=orders[0]["number"], time=orders[0]["time"]) if orders else self.add("no_orders")
        elif "halal" in intents and not (r.get("people") or r.get("budget")):
            self.add("halal")
        elif "booking" in intents:
            storage.event("operator", "бронь столика")
            self.add("booking")
        elif "operator" in intents:
            storage.event("operator", "гость просит оператора")
            self.add("operator")
        elif "delivery_info" in intents:
            self.add("delivery", hours=self.t("d_hours"), city=money(d["free_from_city_kzt"]), suburb=money(d["free_from_suburb_kzt"]), courier=money(d["courier_from_kzt"]))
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
            self.show_cart()
        elif "composition" in intents or ("price" in intents and items) or (items and "spicy" in r and r["question"] and s["stage"] in ("options", "cart")):
            found = []
            for i in items:
                found += menu.search(i["words"], r.get("restaurant") or (self.rest() if "composition" in intents else None))[:4]
            if not items and s["cart"]:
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

    # --- запоминаем пожелания ---

    def remember(self, r):
        """Переносит понятое в память. Возвращает, что изменилось, или None, если уже ответили."""
        s, want, order, changed = self.s, self.s["want"], self.s["order"], []
        if r.get("people") is not None:
            if r["people"] > MAX_PEOPLE:
                storage.event("operator", f"заказ на {r['people']} человек")
                self.add("big_people", n=r["people"])
                return None
            if r["people"] > 0:
                want["people"] = r["people"]
                changed.append("people")
        if r.get("budget") is not None and s["stage"] not in ("time", "payment"):
            want["budget"] = r["budget"]
            want["each"] = bool(r.get("budget_each"))
            changed.append("budget")
        if want.get("each") and want.get("people") and want.get("budget"):
            want["budget"] *= want["people"]
            want["each"] = False
        if r.get("spicy"):
            want["spicy"] = r["spicy"]
            changed.append("spicy")
        if r.get("exclude"):
            want["exclude"] = list(dict.fromkeys(want.get("exclude", []) + r["exclude"]))
            changed.append("exclude")
        if r.get("allergy"):
            s["allergy"] = want.get("exclude") or [self.t("allergy_what")]
            storage.event("operator", "аллергия: " + ", ".join(s["allergy"]))
            self.add("allergy", what=self.what(s["allergy"]))
            changed.append("note")
        if r.get("kids_only"):
            want.update(kids_only=True, people=want.get("people") or 1)
            if not want.get("restaurant") and not r.get("cuisine"):
                want["cuisine"] = "kids"
            changed.append("kids")
        for key in ("restaurant", "cuisine"):
            if r.get(key) and r[key] != want.get(key):
                want[key] = r[key]
                want.pop("kids_only", None) if key == "cuisine" else None
                if key == "cuisine" and not r.get("restaurant"):
                    want.pop("restaurant", None)
                if key == "restaurant" and not r.get("cuisine"):
                    want.pop("cuisine", None)
                want.pop("preorder", None)
                changed.append(key)
        if r.get("cuisine"):
            storage.event("want", r["cuisine"])
        for key in ("method", "zone", "address", "payment"):
            if r.get(key) and r[key] != order.get(key):
                order[key] = r[key]
                changed.append(key)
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

    def recommend(self, other=False, limit=None):
        s, want = self.s, self.s["want"]
        vague = not any(want.get(k) for k in ("cuisine", "restaurant", "exclude", "kids_only"))
        if not other and not s.get("asked"):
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
        sets = [(n, picker.build_set(n, search, s["shown"])) for n in names]
        if other and s["cart"] and not any(c for _, c in sets):
            self.add("no_other")
            return self.ask_again()
        if picker.COMPANY <= want["people"] and not want.get("cuisine"):
            sets.sort(key=lambda x: x[1] is None or sum(ITEM[i]["kind"] in ("main", "combo") for i, _ in x[1]) < 3)
        sets = [(n, c) for n, c in sets if c]
        if want.get("spicy") == "yes":  # сначала те, где острое действительно есть
            sets.sort(key=lambda x: not any(ITEM[i]["spicy_dish"] for i, _ in x[1]))
        if not sets:
            return self.no_set(search, names)
        rest, s["cart"] = sets[0]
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
            grams = sum((ITEM[i]["weight_g"] or 0) * q for i, q in cart if ITEM[i]["kind"] != "drink")
            self.add("grams", g=round(grams / people / 10) * 10)
            groups = [m for m in menu.restaurant_items(rest) if (m["kind"] == "group" or m["id"] == "MK572") and picker.allowed(m, want)
                      and (not budget or m["price_kzt"] <= budget)]
            if groups:
                best = next((m for m in groups if m["id"] in ("MK572", "MK326")), groups[0])
                self.add("group", name=best["title"], portion=best["portion"], sum=money(best["price_kzt"]))
        self.taste_notes(rest, want)
        if s.get("alt"):
            short = " + ".join(f"{ITEM[i]['title']}{f' ×{q}' if q > 1 else ''}" for i, q in s["alt"][:4]) + ("…" if len(s["alt"]) > 4 else "")
            self.add("alt", rest=ITEM[s["alt"][0][0]]["restaurant"], items=short, sum=money(picker.total(s["alt"])))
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
            self.add("spicy_yes", names=", ".join(hot)) if hot else self.add("spicy_none")
        if want.get("exclude"):
            self.add("restrict", what=self.what(want["exclude"]))

    def ask_again_cart(self):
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
            return self.stage(None)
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
                return self.craving(good, names)
            cheapest = min(m["price_kzt"] for m in good)
            if want.get("budget") and cheapest * (item["qty"] or 1) > want["budget"]:
                self.add("price_fixed", price=money(cheapest))
            if want.get("spicy") == "yes":
                hot = [m for m in good if m["spicy_dish"]]
                good = hot or good
                if not hot:
                    self.add("spicy_none")
            if len(good) > 1:
                return self.options(self.spread(good), "found", item["qty"])
            matches = good
            return self.set_cart([[matches[0]["id"], item["qty"] or want.get("people") or 1]])
        cart = []
        for item, matches in found:
            here = [m for m in matches if m["restaurant"] == names[0]]
            here = [m for m in here if picker.allowed(m, want)] or here
            if here:
                cart.append([here[0]["id"], item["qty"] or 1])
            else:
                self.add("separate", dish=item["raw"], rest=matches[0]["restaurant"], here=names[0])
        self.set_cart(cart)

    def fits_later(self, rest):
        """Гость сам назвал время, и к нему ресторан будет открыт."""
        asked = self.s["order"].get("asked")
        return bool(asked and "hour" in asked and schedule.resolve(asked, rest, None, None, self.now)[1] is None)

    @staticmethod
    def find(item, rest):
        found = menu.search(item["words"], rest)
        if not found:  # «сочный бургер»: «сочный» есть в описаниях, но это не название
            core = [w for w in item["words"] if not (Dialog.is_adjective(w) and menu.expand(w) and not set(menu.expand(w)) & menu.NAME_VOCAB)]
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
        else:
            self.add("not_found", dish=dish)

    def missing(self, item, rest):
        """Блюда нет: честно говорим и предлагаем настоящее из базы."""
        dish = item["raw"] or " ".join(item["words"])
        self.not_found(item, rest)
        words = item["words"]
        known = [w for w in words if menu.expand(w) and not self.is_adjective(w)]
        near, whole = [], self.find(item, None) if rest else []
        want = {**self.s["want"], "spicy": self.s["want"].get("spicy") if self.s["want"].get("spicy") != "any" else None}
        if whole:
            near = whole
        else:
            if rest:
                self.add("not_in_group")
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

    def options(self, matches, title, qty=None):
        self.add(title)
        self.lines += [self.line(m["id"], number=n) + f" ({m['restaurant']})" for n, m in enumerate(matches, 1)]
        if self.s["want"].get("exclude"):
            self.add("restrict", what=self.what(self.s["want"]["exclude"]))
        self.add("choose")
        self.s.update(options=[m["id"] for m in matches], opt_qty=qty)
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
        chosen += [n for w, n in names.items() if re.search(rf"\b{w}", clean) and not r.get("people")]
        if "оба" in clean.split() or "обе" in clean.split():
            chosen = [1, 2]
        if "yes" in r["intents"] and not chosen and not r["items"]:
            chosen = [1]
        chosen = [ids[n - 1] for n in dict.fromkeys(chosen) if 0 < n <= len(ids)]
        if not chosen and r["items"] and r["items"][0]["words"] and not r["add"]:
            hits = {m["id"] for i in r["items"] for m in menu.search(i["words"], r.get("restaurant"))}
            chosen = [i for i in ids if i in hits][:1]
            qty = next((i["qty"] for i in r["items"] if i["qty"]), qty)
        if not chosen and r.get("restaurant"):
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
        s["cart"], s["alt"], s["auto"] = cart, None, False
        s.pop("upsold", None)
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
            self.add("over_budget", budget=money(want["budget"]), diff=money(total - want["budget"]))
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
            parts = re.split(r"\s+на\s+", menu.norm(text), maxsplit=1)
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
                    fresh = self.find(new[0], rest)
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
                if not found:
                    self.not_found(item, rest)
                    continue
                have = next((c for c in s["cart"] if any(c[0] == m["id"] for m in found)), None)
                if have and item["qty"] and not r["add"]:
                    have[1] = item["qty"]
                elif have:
                    have[1] = min(have[1] + (item["qty"] or 1), MAX_QTY)
                else:
                    s["cart"].append([found[0]["id"], item["qty"] or 1])
                    self.add("added", name=found[0]["title"])
            return self.after_edit()
        return False

    def in_cart(self, items):
        hit = []
        for item in items:
            terms = [t for t in map(menu.expand, item["words"]) if t]
            hit += [i for i, _ in self.s["cart"] if terms and menu.match_score(ITEM[i], terms)]
        return hit

    def after_edit(self):
        self.s["auto"] = False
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
            s["cart"], s["alt"] = s["alt"], s["cart"]
            s["order"].pop("branch", None)
            self.show_cart()
            self.ask_again_cart()
            return True
        if stage == "cart" and s.get("alt") and re.fullmatch(r"\W*(?:1|перв\w+(?: вариант\w*)?|биринши\w*)\W*", menu.norm(text)):
            intents = {"yes"}
        if items:
            return False
        if stage == "upsell" and s.get("upsell"):
            offer = s.pop("upsell")
            if "yes" in intents or r["add"]:
                s["cart"].append([offer, 1])
                self.add("added", name=ITEM[offer]["title"])
            else:
                self.add("ok_no")
            s["upsold"] = True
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
            if set(wishes) == {"budget"} and not s.get("auto") and picker.total(s["cart"]) <= s["want"]["budget"]:
                self.ask_again()
                return True
            if stage in CHECKOUT and wishes == ["restaurant"] and s["want"]["restaurant"] == self.rest():
                self.next_step()
                return True
            self.recommend()
            return True
        if stage in CHECKOUT:
            return self.checkout_answer(r, text, delivery)
        if delivery:  # «ок, доставка к 19:00»: гость согласен с заказом
            self.accept()
            return True
        if "yes" in intents or "thanks" in intents and "no" not in intents:
            self.accept()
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
            s["want"]["budget"] = max(s["want"]["budget"], picker.total(s["cart"]))
        if not s.get("upsold"):
            item = picker.upsell(s["cart"], {**s["want"], "spicy": "no" if s["want"].get("spicy") != "yes" else None})
            if item:
                s["upsell"] = item["id"]
                return self.offer_upsell()
        self.next_step()

    def offer_upsell(self):
        s, m = self.s, ITEM[self.s["upsell"]]
        total, budget = picker.total(s["cart"]), s["want"].get("budget")
        after = total + m["price_kzt"]
        self.add("upsell", name=m["title"], portion=f" ({m['portion']})" if m["portion"] else "", price=money(m["price_kzt"]), sum=money(after))
        if budget and after > budget:
            self.add("upsell_over", diff=money(after - budget))
        if total < menu.DELIVERY["free_from_city_kzt"] <= after and s["order"].get("method") != "pickup" and s["order"].get("zone") != "suburb":
            self.add("upsell_free")
        self.stage("upsell", ("Да, добавь", "Иә, қос"), ("Нет, спасибо", "Жоқ, рақмет"))

    def checkout_answer(self, r, text, delivery):
        s, order, stage, intents = self.s, self.s["order"], self.s["stage"], r["intents"]
        clean = menu.norm(text)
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
        keep = {"lang": s["lang"], "greeted": True}
        s.clear()
        s.update(keep, want={}, order={}, cart=[], shown=[], stage=None)
