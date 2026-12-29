"""Подбор ресторана и набора блюд под число людей, бюджет и ограничения."""
import re
from math import ceil
from statistics import median

from . import menu, schedule

# Что гость просит → рестораны, где это основная кухня (по описаниям кухни в базе).
CUISINES = {
    "asian": ["Wok Point", "Afsona Family", "Friday"],
    "turkish": ["Taksim Fast Food", "Sarqyt", "NAN Cakes&Bakes"],
    "kazakh": ["Sarqyt"],
    "uzbek": ["AFSONA", "Afsona Family"],
    "fastfood": ["Taksim Fast Food", "Friday", "Wok Point"],
    "european": ["NAN Cakes&Bakes", "Traveler's Coffee"],
    "breakfast": ["NAN Cakes&Bakes", "Traveler's Coffee", "Afsona Family"],
    "coffee": ["Traveler's Coffee", "NAN Cakes&Bakes"],
    "dessert": ["Traveler's Coffee", "NAN Cakes&Bakes", "AFSONA"],
    "kids": ["Afsona Family", "NAN Cakes&Bakes", "AFSONA"],
    "family": ["Afsona Family", "AFSONA"],
}
DEFAULT_ORDER = ["Taksim Fast Food", "Wok Point", "AFSONA", "Afsona Family", "NAN Cakes&Bakes", "Friday",
                 "Traveler's Coffee", "Sarqyt"]
COMPANY_ORDER = ["AFSONA", "Taksim Fast Food", "Afsona Family", "Traveler's Coffee", "NAN Cakes&Bakes", "Wok Point",
                 "Sarqyt", "Friday"]
# Фирменные блюда кухни: при прочих равных советуем их.
SIGNATURE = {"asian": "вок|жареный рис|рамен|сомян|фунчоза|ролл|лапш|удон", "kazakh": "бешбармак|куырдак",
             "uzbek": "плов|лагман|манты", "turkish": "донер|дурум|пиде|кебаб|чопшиш|кофте|искандер",
             "fastfood": "бургер|донер|дурум|шницель|ролл"}
COMPANY = 5  # с этого числа людей собираем стол на компанию


def allowed(item, want):
    """Подходит ли блюдо под пожелания гостя."""
    if want.get("spicy") == "no" and (item["spicy_dish"] or item["spicy_side"]):
        return False
    if want.get("spicy") == "yes" and item["kind"] == "main" and want.get("strict_spicy") and not item["spicy_dish"]:
        return False
    return not (want.get("exclude") and menu.conflicts(item, want["exclude"]))


def has_protein(item, protein):
    """«мясо» это говядина, баранина или конина, остальное как в метках блюда."""
    return bool(item["proteins"] & ({"говядина", "баранина", "конина"} if protein == "мясо" else {protein}))


def is_meal(item, want):
    """Блюдо, которым один человек наестся."""
    if want.get("proteins") and not any(has_protein(item, p) for p in want["proteins"]):
        return False
    if item["mismatch"] or (item["serves"] or 1) > 1:
        return False
    if want.get("cuisine") == "breakfast":
        return item["kind"] == "breakfast"
    if want.get("kids_only"):
        return item["kind"] == "kids"
    if item["kind"] == "combo":
        return not want.get("exclude")
    if item["kind"] == "main":
        return (item["weight_g"] or 0) >= 300 and item["weight_g"] < 1300
    if "мясо" in want.get("exclude", []) or "животное" in want.get("exclude", []):
        return item["kind"] in ("soup", "breakfast") or item["kind"] == "salad" and not want.get("no_salad")
    return item["kind"] == "soup" and bool(want.get("exclude"))


def _variety(meals, count, target, want):
    """Берёт разные блюда: цена ближе к цели, белок и категория не повторяются."""
    chosen = []
    pool = list(meals)
    while pool and len(chosen) < count:
        def cost(item):
            points = abs(item["price_kzt"] - target) / max(target, 1)
            points += 0.5 * sum(bool(item["proteins"] & c["proteins"]) for c in chosen)
            points += 0.4 * sum(item["category"] == c["category"] for c in chosen)
            points += 0.8 * (item["kind"] == "salad")  # салат вместо горячего только если больше нечего
            points += 0.4 * (item["kind"] == "breakfast" and want.get("cuisine") != "breakfast")
            points += 0.15 * ("пикант" in item["text"] and want.get("spicy") == "no")
            if re.search(SIGNATURE.get(want.get("cuisine"), "^$"), menu.norm(item["name"])):
                points -= 0.6 + 0.4 * ("бешбармак" in menu.norm(item["name"]) and not chosen)
            if item["category"] == "Турецкая кухня" and want.get("cuisine") != "turkish":
                points += 0.6
            points += 0.6 * (item["spicy_dish"] and not want.get("spicy"))  # не спросили: берём неострое
            if want.get("spicy") == "yes":
                points -= 0.6 * item["spicy_dish"]
            return points, item["id"]
        best = min(pool, key=cost)
        chosen.append(best)
        pool.remove(best)
    return chosen


def diet_size(diet, people):
    """Сколько гостей с этим ограничением. Не сказали: считаем, что примерно треть."""
    return diet.get("n") or max(1, people // 3)


def join(cart):
    """Одно и то же блюдо в двух строках складываем в одну."""
    result = {}
    for i, q in cart:
        result[i] = result.get(i, 0) + q
    return [[i, q] for i, q in result.items()]


def total(cart):
    return sum(menu.BY_ID[i]["price_kzt"] * q for i, q in cart)


def build_set(restaurant, want, shown=()):
    """Набор на want['people'] человек. Возвращает [[id, количество], ...] или None, если не уложиться."""
    people, budget = want.get("people") or 1, want.get("budget")
    items = [m for m in menu.restaurant_items(restaurant) if allowed(m, want) and m["kind"] not in want.get("no_kinds", [])]
    meals = [m for m in items if is_meal(m, want)]
    if want.get("cuisine") in ("dessert", "coffee"):
        words = {"десерт"} if want["cuisine"] == "dessert" else {"коф"}
        meals = [m for m in items if m["tag_stems"] & words]
    meals = [m for m in meals if m["id"] not in shown]
    company = people >= COMPANY
    drink = None
    if want.get("drink"):  # «завтрак и кофе на двоих»: напиток каждому, остальное на еду
        drink = min((m for m in menu.search(want["drink"], restaurant) if m["kind"] == "drink" and allowed(m, want)), key=lambda m: m["price_kzt"], default=None)
        if not drink:
            return None
        budget = budget and budget - drink["price_kzt"] * people
    if budget is not None and budget <= 0:
        return None
    if budget:
        # Каждое блюдо не дороже доли одного человека, поэтому сумма точно не выйдет за бюджет.
        share = budget / people
        limit = share * 0.8 if company else share  # у компании оставляем часть на салаты, хлеб и напитки
        fits = [m for m in meals if m["price_kzt"] <= limit]
        meals, limit = (fits, limit) if fits else ([m for m in meals if m["price_kzt"] <= share], share)
        target = min(limit * 0.9, median([m["price_kzt"] for m in meals]) * 1.3) if meals else 0
    else:
        target = median([m["price_kzt"] for m in meals]) if meals else 0
    if not meals:
        return None
    special, table = [], items
    if want.get("kids_n"):  # детям блюда из детского меню, если оно есть в ресторане
        pool = [m for m in items if m["kind"] == "kids" and not m["mismatch"] and m["id"] not in shown and (not budget or m["price_kzt"] <= share)]
        if pool:
            special.append([min(pool, key=lambda m: abs(m["price_kzt"] - 2500))["id"], want["kids_n"]])
    for diet in want.get("diets") or []:  # «один не ест мясо»: ему отдельное блюдо, остальным любые
        extra = want.get("exclude", []) + diet["exclude"]
        own = {**want, "exclude": extra, "proteins": None}
        pool = [m for m in items if is_meal(m, own) and allowed(m, own) and m["id"] not in shown and (not budget or m["price_kzt"] <= share)]
        pool = [m for m in pool if m["id"] not in [i for i, _ in special]] or pool
        if not pool:
            return None
        special.append([_variety(pool, 1, target, own)[0]["id"], diet_size(diet, people)])
        table = [m for m in table if allowed(m, own)]  # хлеб, напитки и салаты на столе подходят всем
    if special:
        left = people - sum(n for _, n in special)
        if left < 0:
            return None
        chosen = _variety([m for m in meals if m["id"] not in [i for i, _ in special]] or meals, min(left, 3), target, want) if left else []
        cart = join(special + [[m["id"], left // len(chosen) + (n < left % len(chosen))] for n, m in enumerate(chosen)])
        if company:
            cart = join(cart + _table(table, cart, people, budget, want))
        return cart if not budget or total(cart) <= budget else None
    chosen, count = [], min(people, 4 if company else 3)
    if len(want.get("proteins") or []) > 1:  # «он любит мясо, а я рыбу»: по блюду на каждого
        for p in want["proteins"][:count]:
            pool = [m for m in meals if has_protein(m, p) and m not in chosen]
            if not pool:
                return None
            chosen += _variety(pool, 1, target, want)
    chosen += _variety([m for m in meals if m not in chosen], count - len(chosen), target, want)
    cart = [[m["id"], people // len(chosen) + (n < people % len(chosen))] for n, m in enumerate(chosen)]
    if company and budget and len(chosen) < 2:
        cart = _mix([m for m in items if is_meal(m, want) and m["id"] not in shown and m["kind"] not in ("salad", "breakfast")
                     and (want.get("spicy") == "yes" or not m["spicy_dish"])], people, budget) or cart
    if company:
        cart = join(cart + _table(items, cart, people, budget, want))
    return cart + ([[drink["id"], people]] if drink else [])


def _mix(meals, people, budget):
    """Денег впритык: вместо 15 одинаковых порций три недорогих блюда, дешёвого побольше."""
    meals = sorted(meals, key=lambda m: m["price_kzt"])[:3]
    if len(meals) < 2:
        return None
    count = [people // len(meals) + (n < people % len(meals)) for n in range(len(meals))]
    while sum(m["price_kzt"] * q for m, q in zip(meals, count)) > budget * 0.9:  # остальное на хлеб и напитки
        last = max(n for n, q in enumerate(count) if q)
        if last == 0 or count[last] == 1 and last == 1:
            return None
        count[last] -= 1
        count[0] += 1
    return [[m["id"], q] for m, q in zip(meals, count) if q]


def _table(items, cart, people, budget, want):
    """Общий стол для компании: салат, хлеб и напитки, пока хватает бюджета."""
    extra, spent = [], total(cart)
    for kind, per in (("bread", 4), ("drink", 4), ("salad", 3)):
        pool = [m for m in items if m["kind"] == kind and m["price_kzt"] < 5000 and m["description"]
                and (want.get("spicy") == "yes" or not m["spicy_dish"])]
        if kind == "bread":
            pool = [m for m in pool if m["name_stems"] & {"лепешк", "хлебн", "багет", "нан"}
                    and m["price_kzt"] <= 2000] or [m for m in items if "лепешк" in m["name_stems"]]
        if kind == "drink":
            litres = [m for m in pool if (m["volume_ml"] or 0) >= 800]
            pool, per = (litres, per) if litres else (pool, 1)  # литр на четверых или по бутылке каждому
        pool.sort(key=lambda m: m["price_kzt"])
        need = ceil(people / per)
        for amount in range(need, need - 1 if per == 1 else 0, -1):
            # два разных вида, если хватает денег: так стол разнообразнее
            pick = pool[:2] if amount > 1 and kind != "bread" else pool[:1]
            part = [[m["id"], amount // len(pick) + (n < amount % len(pick))] for n, m in enumerate(pick)]
            if part and (not budget or spent + total(part) <= budget):
                extra += part
                spent += total(part)
                break
    return extra


def choose_restaurants(want, moment=None):
    """Рестораны по порядку: сначала подходящая кухня, закрытые не предлагаем."""
    if want.get("restaurant"):
        names = [want["restaurant"]]
    else:
        names = CUISINES.get(want.get("cuisine")) or (
            COMPANY_ORDER if (want.get("people") or 1) >= COMPANY else DEFAULT_ORDER)
    asked = want.get("time")
    if asked and not asked.get("asap"):
        good = [n for n in names if schedule.resolve(asked, n, want.get("method"), None, moment)[1] is None]
        if good:
            return good
    return [n for n in names if schedule.can_order_now(n, moment)]


def cheapest_meal(want, names=None):
    """Самое недорогое сытное блюдо группы: нужно, когда бюджета не хватает."""
    base = {k: v for k, v in want.items() if k in ("spicy", "exclude", "proteins")}
    pool = [m for m in menu.MENU if m["restaurant"] in (names or DEFAULT_ORDER) and m["kind"] == "main"
            and is_meal(m, base) and allowed(m, base)]
    return min(pool, key=lambda m: m["price_kzt"]) if pool else None


# --- Допродажа -------------------------------------------------------------------

# К чему что подходит. Слова ищем в названиях напитков этого же ресторана.
PAIRS = [("плов|лагман|манты|бешбармак|куырдак|самса|шурпа|сорпа", ["чай", "айран", "компот", "морс"]),
         ("донер|дурум|пиде|кебаб|шашлык|кофте", ["айран", "кола", "компот"]),
         ("бургер|пицц|ролл|рис|рамен|чикен", ["кола", "фьюз", "лимонад", "морс"]),
         ("торт|десерт|чизкейк|круассан|завтрак|сырник|омлет|вафл|каша", ["капучино", "чай", "сок", "лимонад"])]


def upsell(cart, want, cost=lambda total: total):
    """Одна подходящая позиция из того же ресторана: напиток, а если он уже есть, десерт или салат."""
    have = [menu.BY_ID[i] for i, _ in cart]
    kinds = {m["kind"] for m in have}
    inside = " ".join(m["text"] if m["kind"] == "combo" else menu.norm(m["name"]) for m in have)
    if any(m["kind"] == "combo" for m in have) and any(w in inside for w in ("кола", "компот", "чай", "айс ти", "морс")):
        kinds.add("drink")
    items = [m for m in menu.restaurant_items(have[0]["restaurant"]) if allowed(m, want) and not m["mismatch"]]
    options = []
    for kind in ("drink", "dessert", "salad", "side"):
        if kind in kinds or kind in want.get("no_kinds", []):
            continue
        pool = sorted((m for m in items if m["kind"] == kind), key=lambda m: m["price_kzt"])
        if kind == "drink":
            liked = []
            for dishes, drinks in PAIRS:
                if any(d in inside for d in dishes.split("|")):
                    liked = [m for w in drinks for m in pool if re.search(rf"\b{w}", menu.norm(m["name"]))]
                    break
            liked = liked or [m for w in ("капучино", "сок", "кола", "компот") for m in pool if re.search(rf"\b{w}", menu.norm(m["name"]))]
            pool = liked + [m for m in pool if m not in liked]
        options += pool
    if want.get("budget"):  # что не входит в бюджет, не предлагаем совсем
        options = [m for m in options if cost(total(cart) + m["price_kzt"]) <= want["budget"]]
    return options[0] if options else None
