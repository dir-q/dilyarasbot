"""Гость хочет убрать блюдо из собранного заказа: «лагман не надо», «без компота», «убери второе», «лағман керек емес».

Здесь только понимание фразы. Сам заказ меняет dialog.py.
Простое «убери лагман» и «замени лагман на манты» dialog.py понимает сам, здесь эти фразы не трогаем.
"""
import re

from . import menu
from .understand import COUNT, KINDS, KZ_ONLY, STOP, canon, protein

WORD_NUM = "|".join(w for w in COUNT if w not in KZ_ONLY)
REMOVE = r"убер\w*|убрать|убир\w*|удал\w*|алып таста\w*|минус"  # эти команды с названием блюда уже понимает cart_edit
REMOVE_MORE = r"исключ\w*|вычерк\w*|выкин\w*|выброс\w*|выбрас\w*|отмени\w*|ошир\w*"
AFTER = r"без|кроме|отказ\w* от|откаж\w* от"  # блюдо стоит только после этих слов
REFUSE = (r"не надо|не ?нуж(?:ен|н)\w*|не (?:по)?нрав\w*|не хо(?:чу|тим|чет|тят|чется)|не буд\w*|не люб\w*|не ем|не едим|не ест|не едят|не клад\w*|не заказыва\w*|не бер\w*|не добавля\w*|ненавижу|фу|лишн\w*|"
          r"керек емес|керег\w* жок|кажет емес|унама\w*|жемей\w*|калама\w*|алмай\w*|болмасын|коспа\w*|салма\w*|не подход\w*|не подойд\w*|ни к чему|не устраива\w*|не очень(?=\W*$)")
DIET = r"без|кроме|не хо(?:чу|тим|чет|тят|чется)|не люб\w*|не ем|не едим|не ест|не едят|жемей\w*"  # с продуктом это ограничение: «без лука», «не ем мясо»
EDGE = r"[,.;!?\n]+|\b(?:но|а|лучше|зато|бирак|одан да)\b|\bи (?=добав|хочу|хотим|давай|лучше)|(?<!не )\b(?=хочу\b|хотим\b|добав\w*|давай\w*)"
SWAP = r"\b(?:замен\w*|поменя\w*)(?: на)?\b|\bорнына\b"
SKIP = r"аллерг|\bвместо\b|\bауыстыр|\bне надо (?:менять|замен)|\bодним|\bтолько салат|питат|порци|\bшт|ограничен|скидк"
ORDER = [r"перв\w+|биринш\w+", r"втор\w+|екинш\w+", r"трет\w+|ушинш\w+", r"четв[её]рт\w+|тортинш\w+", r"пят(?:ое|ый|ую|ая|ого)|бесинш\w+", r"шест(?:ое|ой|ую|ая|ого)|алтынш\w+",
         r"седьм\w+|жетинш\w+", r"восьм(?:ое|ой|ую|ая|ого)|сегизинш\w+", r"девят(?:ое|ый|ую|ая|ого)|тогызынш\w+", r"десят(?:ое|ый|ую|ая|ого)|онынш\w+"]
THIS = r"это|этот|эту|его|ее|её|их|мун\w*|оны|осыны"
KEEP = r"\bостав\w*|\bкалсын|\bкалдыр\w*"
SOME = r"из|них|этого|одно|один|одну|что[- ]то|какое[- ]то|блюдо|позици\w*|бир|тагам\w*|биреу\w*"


def _same(item, word, first=False):
    """Называет ли слово само блюдо, а не его начинку: «манты» для «Манты с тыквой», но не «тыква»."""
    head = menu.words(re.split(r" (?:с|со|из|на|в) ", menu.norm(item["name"]))[0])
    terms = menu.expand(word)
    return bool(terms) and (menu._has({menu.stem(w) for w in (head[:1] if first else head)}, terms) or not first and menu._has(item["tag_stems"], terms))


def named(text, cart, diet=False):
    """Какие блюда заказа названы в куске фразы. diet: рядом стоит «без» или «не ем», тогда продукты не считаем блюдами."""
    ids = []
    for part in re.split(r",|\bи\b|\bили\b|\bжане\b", text):
        kind = next((name for name, rx in KINDS if name != "kids" and re.search(rf"\b(?:{rx})", part)), None)
        if kind and any(m["kind"] == kind for m in cart) and not re.search(r"\b(?:суп|салат)\w* [а-я]{4,}", part):
            ids += [m["id"] for m in cart if m["kind"] == kind]
            continue
        found = [w for w in menu.words(part) if w not in STOP and not w.isdigit() and (menu.dish_word(w) or menu.expand(w) and menu.stem(w) not in menu.TEXT_VOCAB)]
        food = [w for w in found if canon(w) in menu.RESTRICTIONS or protein(w)]
        dish = [w for w in found if w not in food]
        exact, close = [], []
        for m in cart:
            main = any(_same(m, w) for w in dish) if dish else not diet and any(_same(m, w, first=True) for w in food)
            if main and all(menu.match_score(m, [menu.expand(w)]) for w in dish):
                (exact if all(menu.match_score(m, [menu.expand(w)]) for w in food) else close).append(m["id"])
        ids += exact or close  # «манты с мясом» это не «манты с тыквой»
    return list(dict.fromkeys(ids))


def numbers(text, size, digits):
    """«второе», «последнее», «1 и 3» → номера строк заказа. None: номеров в тексте нет."""
    found = [i for i, rx in enumerate(ORDER) if re.search(rf"\b(?:{rx})\b", text)]
    found += [size - 1] if re.search(r"\bпоследн\w+|\bсонгы\w*", text) else []
    found += [int(n) - 1 for n in re.findall(r"\b\d{1,2}\b", text)] if digits else []
    return found or None


# «Двоим не нужны фри»: кому не нужно. Число рядом со словом «на» («плов на двоих») это не они.
GROUPS = [(1, r"одному|один|одна|одной|биреу\w*|бир адам\w*"), (2, r"двоим|двое|двоих|двум|екеу\w*|еки адам\w*"), (3, r"троим|трое|троих|трем|ушеу\w*|уш адам\w*"),
          (4, r"четвер\w+|четырем|тортеу\w*|торт адам\w*"), (5, r"пятер\w+|пятим|бесеу\w*|бес адам\w*"), (6, r"шестер\w+|шестим|алтау\w*|алты адам\w*"),
          (7, r"семер\w+|жетеу\w*|жети адам\w*"), (8, r"восьмер\w+|сегиз адам\w*"), (9, r"девятер\w+|тогыз адам\w*"), (10, r"десятер\w+|он адам\w*")]
FEWER = r"меньше|поменьше|азырак|кем"
ONLY = r"только|лишь|гана|тек"


def how_many(part, people=None):
    """Число в куске фразы: (сколько, это люди?)."""
    if people and re.search(r"\bполовин\w*|\bжартыс\w*", part):
        return people // 2, True
    part = re.sub(r"\bна (?:двоих|троих|четверых|пятерых|\d+ человек\w*)", " ", part)
    for n, rx in GROUPS:
        if re.search(rf"\b(?:{rx})\b", part):
            return n, True
    m = re.search(r"\b(\d{1,2})\b(?! ?(?:₸|тг|тенге|тыс|мын))( ?(?:чел\w*|гост\w*|адам\w*|коллег\w*|дет\w*|из нас|из них))?", part)
    if m:
        return int(m[1]), bool(m[2])
    m = re.search(rf"\b({WORD_NUM})\b", part)
    return (COUNT[m[1]], False) if m else (None, False)


def fewer(text, cart, people=None):
    """«Двоим не нужны фри, а трое не будут есть бургеры» → ("less", [(id, на сколько меньше), ...], остальной текст).

    cart: [(блюдо, количество)]. None: в сообщении нет отказа с числом, тогда фразу разбирает understand.
    """
    clean = re.sub(r"\bпить\b", "напитки", re.sub(r",? ни ", " и ", menu.norm(text)))
    if not cart or "аллерг" in clean:
        return None
    items, count = [m for m, _ in cart], {m["id"]: q for m, q in cart}
    m = next((m for rx in (r"\bвместо (?P<old>[а-я ]+?) (?P<new>(?:на |по )?[а-я]+(?: (?:с|со|из) [а-я]+)?)\W*$", r"\b(?:замен|поменя)\w* (?P<old>.+?) на (?P<new>.+)",
                              r"(?P<old>.+?) (?:замен|поменя)\w* на (?P<new>.+)", r"(?P<old>.+?) орнына (?P<new>.+)") if (m := re.search(rx, clean))), None)
    if m:  # «двоим вместо фри лепешку»: меняем две порции, а не все
        n, persons = how_many(clean, people)
        ids = named(m["old"], items)
        if not (n and persons and ids) or n >= sum(count[i] for i in ids):
            return None
        most = max(ids, key=lambda i: count[i])
        n = min(n, count[most])
        return "less", [(most, n)], f"добавь {n} {m['new']}"
    if re.search(SWAP, clean):
        return None
    minus, others, numbered = {}, [], False
    edges = [0, *(x for m in re.finditer(EDGE, clean) for x in (m.start(), m.end())), len(clean)]
    for a, b in zip(edges, edges[1:]):
        part = clean[a:b]
        refuse = re.search(rf"\b(?:{AFTER}|{REFUSE})\b", part)
        less, only = re.search(rf"\b(?:{FEWER})\b", part), re.search(rf"\b(?:{ONLY})\b", part)
        n, persons = how_many(part, people or max(count.values()))
        if not (refuse or n and (less or only)) or re.search(rf"\b(?:{REMOVE}|{REMOVE_MORE}|добав\w*)\b", part):
            others.append(part)
            continue
        diet = bool(refuse and re.fullmatch(DIET, refuse[0]))
        words = part.replace(refuse[0], " ") if refuse else part
        groups = [ids for piece in re.split(r"\bи\b|\bили\b|\bжане\b", words) if (ids := named(piece, items, diet))]
        if not groups and n and refuse and re.search(r"\bнапит|\bсусын", part):
            return "enough", [], ""
        if not groups:
            others.append(part)
            continue
        for ids in groups:
            total = sum(count[i] for i in ids)
            if n is None:
                drop = total  # «…, а лагман не надо» совсем
            elif only and not refuse:
                drop = max(0, total - n)
            elif persons and all((m["volume_ml"] or 0) >= 800 for m in items if m["id"] in ids):
                drop = max(0, total - -(-max(0, (people or total) - n) // 4))  # литр на четверых
            else:
                drop = n * max(1, total // people) if persons and people else n
            numbered = numbered or n is not None
            for _ in range(min(drop, total)):  # если названо несколько блюд («бургеры»), уменьшаем по очереди то, чего больше
                most = max(ids, key=lambda i: count[i])
                count[most] -= 1
                minus[most] = minus.get(most, 0) + 1
            for i in ids:
                minus.setdefault(i, 0)
    return ("less", list(minus.items()), " ".join(others).strip()) if numbered else None


def understand(text, cart, offer=None, last=None, asked=False):
    """cart: блюда заказа, offer: добавка, которую бот только что предложил, last: последнее добавленное блюдо.

    Возвращает None, если речь не о том, чтобы убрать блюдо, иначе (что делать, номера блюд, остальной текст):
    drop: убрать эти блюда; ask: непонятно какое, надо спросить; absent: такого в заказе нет; refuse: отказ от добавки.
    """
    clean = re.sub(r"\b([а-я]{3,})с[ыи]з\b", lambda m: "без " + m[1] if menu.dish_word(m[1]) else m[0], menu.norm(text))
    if not cart or re.search(SKIP, clean) or re.search(SWAP, clean) and not re.search(rf"\b(?:{REFUSE})\b", clean):
        return None
    everything = [m["id"] for m in cart]

    def by_number(part, digits):
        if re.search(r"вариант|нуска", part):  # «убери второй вариант»: это не номер блюда
            return None
        lines = numbers(part, len(cart), digits)
        if lines is None:
            return None
        good = [everything[i] for i in lines if 0 <= i < len(cart)]
        return ("drop", good, "") if good else ("absent", [], "")

    if asked and len(menu.words(clean)) <= 5:  # ответ на вопрос «Что убрать?»
        ids = named(clean, cart)
        if re.search(r"\bникак\w*|\bничего\b|\bне надо\b|\bнет\b|\bпередумал\w*|\bешкайсы\w*|\bжок\b", clean):
            return "keep", [], ""
        answer = ("drop", ids, "") if ids else by_number(clean, True)
        if answer:
            return answer

    # «Убери все кроме плова», «оставь только плов»
    m = re.search(r"\bвс[её] (?:блюда )?кроме (.+)", clean) or re.search(r"\bостав\w* только (.+)", clean) or re.search(r"\bтолько (.+?) остав", clean)
    keep = named(m[1], cart) if m else []
    if keep:
        return "drop", [i for i in everything if i not in keep], ""

    edges = [0, *(x for m in re.finditer(EDGE, clean) for x in (m.start(), m.end())), len(clean)]
    parts = [clean[a:b] for a, b in zip(edges, edges[1:]) if clean[a:b].strip()]
    command = re.search(rf"\b(?:{REMOVE}|{REMOVE_MORE})\b", clean)
    if command and len(parts) > 1 and not re.search(r"\bдобав|\bкос", clean):
        # «лагман убери, а плов оставь», «убери лагман, плов хороший»: убираем только то, о чём просили
        here = [i for p in parts if re.search(rf"\b(?:{REMOVE}|{REMOVE_MORE})\b", p) for i in named(re.sub(rf"\b(?:{REMOVE}|{REMOVE_MORE})\b", " ", p), cart)]
        praised = [i for p in parts if re.search(KEEP, p) or here and len(menu.words(p)) > 1 and not re.search(rf"\b(?:{REMOVE}|{REMOVE_MORE}|{REFUSE})\b", p) for i in named(p, cart)]
        ids = here or [i for p in parts if not re.search(KEEP, p) for i in named(p, cart)]
        ids = [i for i in ids if i not in praised]
        if praised and ids:
            return "drop", ids, ""
    if command:
        ids = named(clean[:command.start()] + " " + clean[command.end():], cart)
        if ids:
            return ("drop", ids, "") if re.search(rf"\b(?:{REMOVE_MORE})\b", clean) and not re.search(rf"\b(?:{REMOVE}|добав\w*)\b", clean) else None
        rest = [w for w in menu.words(clean[:command.start()] + " " + clean[command.end():]) if w not in ("пожалуйста", "и", "из", "заказа", "мне", "нам", "можно", "давай", "тогда", "номер", "блюдо", "блюда", "тагамды", "тагам")]
        answer = by_number(clean, True) if len(rest) <= 4 else None
        if answer or command[0].startswith("отмени"):
            return answer
        if rest and all(re.fullmatch(r"вс[её]|барин|бари|барлыгын|заказ|корзин\w*", w) for w in rest):
            return "drop", everything, ""
        if all(re.fullmatch(rf"{THIS}|{SOME}", w) for w in rest):
            if len(cart) == 1:
                return "drop", everything, ""
            if last in everything and any(re.fullmatch(THIS, w) for w in rest):
                return "drop", [last], ""
            return "ask", [], ""
        return None

    # «Лагман не надо», «не хочу лагман, хочу манты», «без компота»
    drop, others, absent = [], [], False
    for part in parts:
        m = re.search(rf"\b(?:{AFTER}|{REFUSE})\b", part)
        if not m:
            others.append(part)
            continue
        after, before, diet = part[m.end():], "" if re.fullmatch(AFTER, m[0]) else part[:m.start()], bool(re.fullmatch(DIET, m[0]))
        ids = named(after, cart, diet) or named(before, cart, diet)
        if ids:
            drop += ids
            continue
        if offer and (named(after, [offer], diet) or named(before, [offer], diet)):
            return "refuse", [], ""
        if not offer and not diet:
            answer = by_number(part, False)
            if answer:
                return answer
            if re.search(rf"\b(?:одно|один|одну|что[- ]то|какое[- ]то|бир) (?:из )?(?:блюд\w*|тагам\w*|этого|них)|\b(?:{THIS})(?: блюдо)?\s*$", part[:m.start()].strip() + " " if not after.strip() else after) or re.fullmatch(rf"\s*(?:{THIS})(?: блюдо)?\s*", after):
                return ("drop", everything, "") if len(cart) == 1 else ("ask", [], "")
        absent = absent or not diet and any(menu.dish_word(w) and not canon(w) in menu.RESTRICTIONS and not protein(w) and w not in STOP and not re.match(r"остр|ащы", w) for w in menu.words(after + " " + before))
        others.append(part)
    if drop:
        return "drop", list(dict.fromkeys(drop)), re.sub(SWAP, "добавь", " ".join(others)).strip()  # «лагман лишний, замени на манты»
    return ("refuse" if offer else "absent", [], "") if absent else None
