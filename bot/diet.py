"""Ограничения по питанию: аллергии, вегетарианское и детское меню, «без лука».

Главное правило: в базе есть только описания с сайта, полного состава нет.
Поэтому бот различает четыре ответа и никогда не говорит «точно нет»:
  yes      продукт прямо назван в описании;
  likely   не назван, но в таких блюдах он обычно есть (лагман и глютен);
  silent   в описании не упомянут, полный состав неизвестен;
  no_data  описания нет совсем.
"""
import re

from . import menu
from .understand import RESTAURANT, RESTRICTION_WORDS, STOP, canon

# Слова, которые прямо называют продукт. Остальные слова из menu.RESTRICTIONS это догадка по типу блюда.
NAMED = {
    "молочное": r"\bсыр(?!ник)|сливк|сливоч|молок|молоч|сметан|йогурт|творо|моцарел|чеддер|пармезан|брынз|\bфет[аыу]\b|айран|кефир|\bкурт|каймак|дорблю|гальбани|galbani|сулугун|гауд",
    "яйца": r"яйц|яич|омлет|глазунь|пашот|скрэмбл|майонез",
    "глютен": r"\bтест[оаеу]|лапш|хлеб|булоч|\bбулк|лепеш|лаваш|\bпаст[аыуе]\b|спагет|панировк|темпур|тост|багет|чиабат|крутон|сухарик|гренк",
    "орехи": r"орех|орешк|арахис|миндал|кешью|фисташ|фундук|пралин|марципан|грецк",
    "мясо": r"куриц|курин|цыпл|говя|телят|баран|ягн|конин|казы|мяс|колбас|ветчин|бекон|фарш|рыб|семг|лосос|кревет|краб",
    "кунжут": r"кунжут|тахин", "соя": r"\bсоя|\bсоев|тофу", "мед": r"\bмед\b|\bмедом\b|\bмедов",
    "помидоры": r"помидор|томат|кетчуп", "говядина": r"говяд|говяж|телят", "баранина": r"баран|ягн", "конина": r"конин|казы|жая|шужык",
}

OWN = r"там|тут|здесь|нем|ней|них|этом|нашем заказе|моем заказе|заказе|тапсырыста|онда|мында|осында"
WHAT = r"(?P<what>[а-я]+(?:(?:,| и| или| жане| немесе) ?[а-я]+){0,3})"
HAS = r"(?:есть|нет|имеется|имеются|содерж\w+|добавл\w+|вход(?:ит|ят)|клад\w+|бывает|будет|присутств\w+)"
DISH = r"(?P<dish>[а-я]+(?: [а-я]+){0,3}?)"
QUESTIONS = (
    rf"\bв[о]? {DISH} (?:точно |тоже )?{HAS}(?: ли)? {WHAT}\W*$",
    rf"\b{HAS}(?: ли)? в[о]? {DISH} {WHAT}\W*$",
    rf"\b{HAS}(?: ли)? {WHAT} в[о]? {DISH}\W*$",
    rf"(?:^|[, ]){WHAT} (?:{HAS} )?в[о]? {DISH}(?: {HAS})?\W*$",
    rf"(?:^|[, ]){WHAT} (?P<dish>там|тут|здесь) (?:точно )?{HAS}\W*$",
    rf"\b(?P<dish>там|тут|здесь) (?:точно )?{HAS}(?: ли)? {WHAT}\W*$",
    rf"\b{HAS}(?: ли)? (?P<dish>там|тут|здесь) {WHAT}\W*$",
    rf"(?:^|[, ])(?P<dish>[а-я]+(?: [а-я]+){{0,2}}?)(?:нын|нин|дын|дин|тын|тин) курамында {WHAT} бар ма\W*$",
    rf"(?:^|[, ])(?P<dish>[а-я]+(?: [а-я]+){{0,2}}?)(?:да|де|та|те) {WHAT} бар ма\W*$",
    rf"(?:^|[, ]){WHAT} (?P<dish>[а-я]+?)(?:да|де|та|те) бар ма\W*$",
    rf"\b(?P<dish>курамында|онда|мында|осында) {WHAT} бар ма\W*$",
)
EMERGENCY = r"задыха\w*|трудно дышать|не могу дышать|анафилак\w*|(?:отек\w*|опух\w*|распух\w*) (?:горл|лиц|язык|губ)\w*|(?:горло|лицо|язык|губы) (?:отек\w*|опух\w*|распух\w*)|тыныс ал\w* алма\w*|тунш\w*"
HEALTH = r"диабет\w*|беремен\w*|кормящ\w*|гастрит\w*|холестерин\w*|калори\w*|\bккал\b|\bбжу\b|кант диабет\w*|жукти\w*"
NO_ALLERGY = r"(?:нет|никакой|никаких|без) (?:у (?:меня|нас) )?(?:никак\w+ )?аллерги\w*|аллерги\w* (?:у (?:меня|нас) )?(?:уже |больше )?(?:нет|жок)\b|не аллерги\w+"


def products(text, anything=False):
    """«орехи и молоко» → ["орехи", "молочное"]. Непонятные слова пропускаем, если не попросили anything."""
    found = []
    for word in re.findall(r"[а-я]+", text):
        name = canon(word) or (word if word not in STOP and len(word) > 2 and (anything or menu.stem(word) in menu.TEXT_VOCAB) else None)
        if name:
            found.append(name)
    return list(dict.fromkeys(found))


def question(text):
    """«В плове есть орехи?» → {"dish": ["плове"], "what": ["орехи"]}. dish = None: вопрос о текущем заказе."""
    clean = menu.norm(text)
    if any(re.search(rx, clean) for _, rx in RESTAURANT) or re.search(r"\bостр|\bащы|\bже\b|\bведь\b", clean):
        return None
    for part in re.findall(r"[^.!?;\n]+[.!?;\n]*", clean):
        for rx in QUESTIONS:
            m = re.search(rx, part)
            if not m:
                continue
            what, dish = products(m["what"]), m["dish"]
            if re.fullmatch(rf"(?:{OWN}|курамында|моем|нашем)", dish):
                if what and ("?" in part or re.search(r"\bли\b|\bбар ма\b", part)):
                    return {"dish": None, "what": what}
            else:
                asked = "?" in part or re.search(rf"\b{HAS}\b|\bбар ма\b", part)  # «кролик в сметане» это блюдо, а не вопрос
                what = products(m["what"], anything=True) if asked else []
                if any(menu.stem(w) in menu.FOREIGN and not canon(w) for w in what):
                    return None  # «есть кролик в сметане?»: просят блюдо, которого нет  # «в плове есть киноа?»: честно скажем, что не упоминается
                names = [w for w in dish.split() if w not in STOP]
                if what and names and all(menu.dish_word(w) for w in names) and not any(re.fullmatch(rx, w) for w in names for _, rx in RESTRICTION_WORDS if w != "меде"):
                    return {"dish": names, "what": what}
    return None


def check(item, product):
    """Разбор одного блюда: (ответ, кусок описания, где продукт назван)."""
    if not (item["description"] or item["composition"]) or item["mismatch"]:
        named = re.search(NAMED.get(product, menu.RESTRICTIONS.get(product) or re.escape(menu.stem(product))), menu.norm(item["name"]))
        return ("yes", item["title"]) if named else ("no_data", "")
    wide = menu.RESTRICTIONS.get(product) or re.escape(menu.stem(product))
    original = " ".join([item["name"], item["description"], item["composition"]])
    for rx in [NAMED.get(product, wide)]:
        m = re.search(rx, menu.norm(original))
        if m:
            left = max((original.rfind(c, 0, m.start()) for c in ",.;:!?—"), default=-1) + 1
            right = min((p for p in (original.find(c, m.end()) for c in ",.;:!?—") if p >= 0), default=len(original))
            piece = original[left:right].strip()
            return "yes", piece if len(piece) <= 90 else original[max(left, m.start() - 40):m.end() + 40].split(" ", 1)[-1].rsplit(" ", 1)[0].strip()
    return ("likely", "") if re.search(wide, item["text"]) or re.search(wide, menu.norm(item["category"])) else ("silent", "")


def unknown(product):
    """Продукт не встречается ни в одном описании: отфильтровать по нему нельзя."""
    return product not in menu.RESTRICTIONS and not any(menu.stem(product) in m["text"] for m in menu.MENU)


def suitable(exclude, kids, spicy, restaurant=None):
    """Блюда для списка «что есть вегетарианского?», до двух из каждого ресторана."""
    result = {}
    order = {"kids": 0, "main": 1, "soup": 2, "breakfast": 3, "salad": 4}
    for m in sorted(menu.MENU, key=lambda m: (order.get(m["kind"], 9), m["price_kzt"])):
        if restaurant not in (None, m["restaurant"]) or m["mismatch"] or not m["description"] or m["kind"] not in order or (m["kind"] == "kids") != kids:
            continue
        if spicy == "no" and (m["spicy_dish"] or m["spicy_side"]) or menu.conflicts(m, exclude):
            continue
        result.setdefault(m["restaurant"], []).append(m)
    limit = 8 if restaurant else 3 if kids else 2
    return {name: dishes[:limit] for name, dishes in list(result.items())[:5]}
