"""Время: кто открыт, когда самое раннее время заказа, успеем ли к нужному часу."""
from datetime import datetime, timedelta, timezone

from .menu import DELIVERY, RESTAURANTS

TZ = timezone(timedelta(hours=5))  # Актобе, UTC+5
PREPARE = timedelta(minutes=DELIVERY["min_minutes"])  # 60 минут на заказ


def now():
    return datetime.now(TZ).replace(second=0, microsecond=0)


def _span(day, opens, closes):
    """Часы работы → (открытие, закрытие). «02:00» после «09:00» это уже следующий день."""
    def at(text):
        hours, minutes = map(int, text.split(":"))
        return day + timedelta(hours=hours, minutes=minutes)
    start, end = at(opens), at(closes)
    return start, end if end > start else end + timedelta(days=1)


def windows(restaurant, method=None, branch=None, moment=None):
    """Промежутки, в которые гость может получить заказ: (самое раннее, самое позднее, открыт ли сейчас)."""
    moment = moment or now()
    today = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    branches = RESTAURANTS[restaurant]["branches"]
    if branch is not None:
        branches = [branches[branch]]
    result = []
    for shift in (-1, 0, 1):  # вчерашняя смена может работать до 02:00
        day = today + timedelta(days=shift)
        for b in branches:
            opens, closes = _span(day, b["opens"], b["closes"])
            for way in ([method] if method else ["delivery", "pickup"]):
                first, last = max(opens, moment) + PREPARE, closes
                if way == "delivery":  # курьеры работают с 10:00 до 24:00
                    d_open, d_close = _span(day, DELIVERY["opens"], DELIVERY["closes"])
                    first, last = max(first, d_open), min(last, d_close)
                if first <= last:
                    result.append((first, last, opens <= moment < closes))
    return sorted(result)


def is_open(restaurant, moment=None, branch=None):
    moment = moment or now()
    today = moment.replace(hour=0, minute=0)
    branches = RESTAURANTS[restaurant]["branches"]
    if branch is not None:
        branches = [branches[branch]]
    for shift in (-1, 0):
        for b in branches:
            opens, closes = _span(today + timedelta(days=shift), b["opens"], b["closes"])
            if opens <= moment < closes:
                return True
    return False


def _round_up(moment, step=5):
    extra = (step - moment.minute % step) % step
    return moment + timedelta(minutes=extra)


def nearest(restaurant, method=None, branch=None, moment=None):
    """Ближайшее реальное время. Небольшой запас, чтобы гость успел подтвердить заказ."""
    moment = moment or now()
    spans = windows(restaurant, method, branch, moment)
    first, last, _ = spans[0]
    if first == moment + PREPARE:
        first = min(_round_up(first + timedelta(minutes=5)), last)
    return first


def possible(when, restaurant, method=None, branch=None, moment=None):
    return any(first <= when <= last for first, last, _ in windows(restaurant, method, branch, moment))


def can_order_now(restaurant, moment=None):
    """Ресторан открыт и успеет приготовить заказ сегодня."""
    return any(open_now for _, _, open_now in windows(restaurant, moment=moment))


def candidates(asked, moment=None):
    """Что гость мог иметь в виду. «к 7» это 07:00 или 19:00, «через 10 минут» это точное время."""
    moment = moment or now()
    if "minutes" in asked:
        return [moment + timedelta(minutes=asked["minutes"])]
    today = moment.replace(hour=0, minute=0)
    hours = [asked["hour"]]
    if asked.get("vague") and asked["hour"] < 12:
        hours.append(asked["hour"] + 12)
    days = [1] if asked.get("day") == "tomorrow" else [0] if asked.get("day") == "today" else [0, 1]
    return sorted(today + timedelta(days=d, hours=h, minutes=asked.get("minute", 0)) for d in days for h in hours)


def resolve(asked, restaurant, method=None, branch=None, moment=None):
    """Просьба гостя → (время, None), если успеваем, или (ближайшее реальное, причина), если нет."""
    moment = moment or now()
    if asked.get("asap"):
        return nearest(restaurant, method, branch, moment), None
    options = candidates(asked, moment)
    today = moment.date()
    for when in options:
        if possible(when, restaurant, method, branch, moment):
            # Гость сказал «к 19:00», а сегодня уже не успеть: не переносим молча на завтра.
            late_today = any(o < when and o.date() == today for o in options)
            night = when.hour < 6  # «в 2 ночи» это ближайшая ночь, а не ошибка
            if when.date() == today or asked.get("day") == "tomorrow" or night or not late_today:
                return when, None
    close = nearest(restaurant, method, branch, moment)
    future = [o for o in options if o > moment]
    reason = "soon" if any(o < moment + PREPARE for o in future) or not future else "closed"
    if options[0] < moment and not asked.get("day") == "tomorrow" and "minutes" not in asked and not \
            any(o < moment + PREPARE for o in future):
        reason = "past" if options[0].date() == today else "closed"
    if options[0].hour < 6 and reason == "past":  # «в 3 ночи»: дело не в том, что время прошло, а в том, что закрыто
        reason = "closed"
    if reason == "closed" and future:  # просят слишком поздно: предлагаем самое позднее в тот же вечер
        for first, last, _ in windows(restaurant, method, branch, moment):
            if first <= last < future[0] and future[0] - last < timedelta(hours=4):
                close = last
    if asked.get("day") == "tomorrow":  # просили завтра, но ещё закрыто: первое время завтра
        spans = [s for s in windows(restaurant, method, branch, moment) if s[0].date() > today]
        if spans and reason == "closed" and options[-1] < spans[0][0]:
            close = spans[0][0]
    return close, reason
