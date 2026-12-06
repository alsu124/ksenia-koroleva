#!/usr/bin/env python3
"""Telegram-бот для добавления фото в портфолио сайта.

Запускается по расписанию из GitHub Actions (.github/workflows/bot.yml):
забирает новые сообщения у Telegram, сохраняет фото в img/, вставляет их
в сетку портфолио в index.html и отвечает в чат. Коммит и публикацию делает
сам workflow.

Переменные окружения:
  TELEGRAM_BOT_TOKEN    — токен бота от @BotFather
  TELEGRAM_ALLOWED_IDS  — ID пользователей Telegram через запятую,
                          которым разрешено управлять сайтом
  SITE_DIR              — папка сайта (по умолчанию — корень репозитория)
  CHANGES_FILE          — куда записать флаг «были изменения» (для workflow)
"""
import html
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED = {s.strip() for s in os.environ.get("TELEGRAM_ALLOWED_IDS", "").split(",") if s.strip()}
SITE = os.environ.get("SITE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = os.path.join(SITE, "index.html")
IMG_DIR = os.path.join(SITE, "img")
LOG = os.path.join(SITE, "bot", "added.json")
OWNERS = os.path.join(SITE, "bot", "owners.json")
CATS_FILE = os.path.join(SITE, "bot", "categories.json")

GRID_OPEN = '<div class="grid" id="grid">'
MAX_SIDE = 1600
COLOR_THRESHOLD = 9  # средняя «цветность» пикселя; у ч/б фото сайта ≤ 7, у цветных ≥ 10

# Категории портфолио. Хранятся в bot/categories.json, новые создаются из бота.
# slug — фильтр на сайте, label — кнопка и подпись, words — слова для подписи к фото.
DEFAULT_CATEGORIES = [
    {"slug": "studio", "label": "Студия", "words": ["студия", "студ", "studio"]},
    {"slug": "beauty", "label": "Beauty", "words": ["beauty", "бьюти", "портрет"]},
    {"slug": "editorial", "label": "Образ", "words": ["образ", "editorial"]},
    {"slug": "street", "label": "Street", "words": ["street", "стрит", "улица", "город"]},
    {"slug": "couple", "label": "Пары", "words": ["пары", "пара", "couple", "love", "лав"]},
    {"slug": "maternity", "label": "Беременность", "words": ["беременность", "беременная", "ожидание", "maternity"]},
]
CATS = []  # загружается в process()
COLOR_WORDS = ("цвет", "цветное", "color", "colour")
BW_WORDS = ("чб", "ч/б", "bw", "монохром")

HELP = (
    "Я добавляю фото в портфолио на сайте kkorollevaa.ru.\n\n"
    "1. Нажмите кнопку категории внизу.\n"
    "2. Пришлите фото — по одному или сразу несколько. Лучше файлом, так выше качество.\n\n"
    "Цветное фото или ч/б, я определю сам. Категорию можно написать и в подписи к фото.\n\n"
    "➕ Новая категория — добавить свою категорию, она сразу появится фильтром на сайте\n"
    "🗂 Категории — список категорий, можно удалить ненужную\n"
    "📋 Последние фото — список с кнопками, чтобы убрать любое фото\n"
    "↩️ Убрать последнее — убрать последнее добавленное\n"
    "💰 Цены — посмотреть и изменить цены на сайте\n"
    "/allow ID — дать доступ ещё одному человеку\n\n"
    "Обычно отвечаю за несколько секунд."
)


# ---------- Telegram ----------

def api(method, **params):
    data = urllib.parse.urlencode(params).encode() if params else None
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=int(params.get("timeout", 0)) + 30) as r:
        res = json.load(r)
    if not res.get("ok"):
        raise RuntimeError(f"{method}: {res}")
    return res["result"]


def download(file_id):
    path = api("getFile", file_id=file_id)["file_path"]
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=120) as r:
        return r.read()


# ---------- сайт ----------

def load_log():
    try:
        with open(LOG, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def save_log(log):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=1)


def load_owners():
    try:
        with open(OWNERS, encoding="utf-8") as f:
            return [str(x) for x in json.load(f)]
    except FileNotFoundError:
        return []


def save_owners(ids):
    with open(OWNERS, "w", encoding="utf-8") as f:
        json.dump(ids, f)


def load_categories():
    try:
        with open(CATS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return [dict(c) for c in DEFAULT_CATEGORIES]


def save_categories(cats):
    with open(CATS_FILE, "w", encoding="utf-8") as f:
        json.dump(cats, f, ensure_ascii=False, indent=1)


TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    "a b v g d e e zh z i y k l m n o p r s t u f h ts ch sh sch _ y _ e yu ya".split()))
TRANSLIT["ъ"] = TRANSLIT["ь"] = ""


def make_slug(label, taken):
    base = "".join(TRANSLIT.get(ch, ch) for ch in label.lower())
    base = re.sub(r"[^a-z0-9]+", "-", base.replace("-", " ")).strip("-") or "cat"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    return slug


def add_filter(slug, label):
    with open(INDEX, encoding="utf-8") as f:
        s = f.read()
    btn = f'<button data-f="{slug}">{html.escape(label)}</button>'
    anchor = '<button data-f="color">'
    if anchor in s:
        s = s.replace(anchor, btn + "\n      " + anchor, 1)
    else:
        s = s.replace('<div class="filters rv" id="filters">', '<div class="filters rv" id="filters">\n      ' + btn, 1)
    with open(INDEX, "w", encoding="utf-8") as f:
        f.write(s)


def remove_filter(slug, label):
    """Убирает фильтр с сайта; фото остаются во «Все» и других своих категориях."""
    with open(INDEX, encoding="utf-8") as f:
        s = f.read()
    s = re.sub(r'\n\s*<button data-f="' + re.escape(slug) + r'">[^<]*</button>', "", s, count=1)
    count = 0

    def fix(m):
        nonlocal count
        fig = m.group(0)
        cats = re.search(r'data-c="([^"]*)"', fig).group(1).split()
        if slug not in cats:
            return fig
        count += 1
        cats = [c for c in cats if c != slug]
        fig = fig.replace(m.group(1), " ".join(cats), 1)
        return fig.replace(f"<figcaption>{html.escape(label)}</figcaption>", "")

    s = re.sub(r'<figure data-c="([^"]*)"[^>]*>.*?</figure>', fix, s, flags=re.S)
    with open(INDEX, "w", encoding="utf-8") as f:
        f.write(s)
    return count


def parse_caption(text):
    words = re.findall(r"[\w/]+", (text or "").lower())
    cats, label = [], None
    for c in CATS:
        keys = set(c.get("words", [])) | {c["label"].lower()}
        if any(w.startswith(k) or w == k for w in words for k in keys):
            cats.append(c["slug"])
            label = label or c["label"]
    force = "color" if any(w in COLOR_WORDS for w in words) else "bw" if any(w in BW_WORDS for w in words) else None
    return cats, label, force


def is_color(im):
    small = im.copy()
    small.thumbnail((200, 200))
    px = small.tobytes()
    total = 0
    for i in range(0, len(px), 3):
        r, g, b = px[i], px[i + 1], px[i + 2]
        total += max(r, g, b) - min(r, g, b)
    return total / (len(px) / 3) > COLOR_THRESHOLD


def save_photo(raw, name):
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    os.makedirs(IMG_DIR, exist_ok=True)
    im.save(os.path.join(IMG_DIR, f"{name}.webp"), "WEBP", quality=80, method=6)
    return im


def add_to_grid(name, cats, label, w, h):
    with open(INDEX, encoding="utf-8") as f:
        s = f.read()
    if GRID_OPEN not in s:
        raise RuntimeError("в index.html не найдена сетка портфолио")
    alt = html.escape(f"{label} — фотограф Ксения Королева, Казань" if label else "Фотосессия в Казани — фотограф Ксения Королева")
    cap = f"<figcaption>{html.escape(label)}</figcaption>" if label else ""
    fig = (f'\n      <figure data-c="{" ".join(cats + ["all"])}" data-bot="{name}">'
           f'<img src="img/{name}.webp" alt="{alt}" loading="lazy" width="{w}" height="{h}">{cap}</figure>')
    s = s.replace(GRID_OPEN, GRID_OPEN + fig, 1)
    with open(INDEX, "w", encoding="utf-8") as f:
        f.write(s)


def remove_from_grid(name):
    with open(INDEX, encoding="utf-8") as f:
        s = f.read()
    s2 = re.sub(r'\n\s*<figure[^>]*data-bot="' + re.escape(name) + r'"[^>]*>.*?</figure>', "", s, count=1, flags=re.S)
    if s2 == s:
        return False
    with open(INDEX, "w", encoding="utf-8") as f:
        f.write(s2)
    try:
        os.remove(os.path.join(IMG_DIR, f"{name}.webp"))
    except FileNotFoundError:
        pass
    return True


# ---------- цены ----------

# Цены на сайте размечены атрибутом data-price="ключ". Одна цена может стоять
# в нескольких местах (карточка, «Дополнительно», «Условия») — меняются все сразу.
PRICES = [
    ("studio", "Студия, 1 час"),
    ("street30", "Street, 30 минут"),
    ("street60", "Street, 1 час"),
    ("couple", "Парная / семейная, 1 час"),
    ("wedding", "Свадьба, 1 час"),
    ("video", "Видео с монтажом"),
    ("video_wed", "Видео к свадьбе"),
    ("prepay", "Предоплата"),
    ("prepay_wed", "Предоплата за свадьбу"),
    ("urgent", "Срочная отдача"),
    ("retouch", "Доп. ретушь, за фото"),
    ("makeup", "Макияж + укладка"),
    ("makeup_only", "Только макияж"),
    ("studio_rent", "Аренда студии, 1 час"),
    ("gift_photo", "Сертификат на съёмку"),
    ("course", "Онлайн-обучение"),
]
PRICE_LABELS = dict(PRICES)
# цены, которые попадают в карточку для Яндекса и Google (schema.org)
LD_OFFERS = {
    "studio": "Индивидуальная фотосессия в студии, 1 час",
    "street30": "Street-фотосессия, 30 минут",
    "couple": "Парная или семейная фотосессия, 1 час",
    "wedding": "Свадебная съёмка, 1 час",
}
PRICE_RANGE_KEYS = ("studio", "street30", "street60", "couple", "wedding")


def read_prices(s=None):
    if s is None:
        with open(INDEX, encoding="utf-8") as f:
            s = f.read()
    out = {}
    for key, _ in PRICES:
        m = re.search(r'data-price="' + key + r'"[^>]*>([^<]*)<', s)
        if m:
            out[key] = html.unescape(m.group(1)).strip()
    return out


def fmt_rub(n):
    return f"{n:,}".replace(",", " ")


def parse_price(text):
    """«12000», «от 15 000», «1500-3000 руб» → «12 000 ₽», «от 15 000 ₽», «1 500–3 000 ₽». None — не понял."""
    t = text.lower().replace("\u00a0", " ").strip()
    prefix = ""
    if t.startswith("от "):
        prefix, t = "от ", t[3:]
    t = re.sub(r"(₽|руб\.?|рублей|р\.?)\s*$", "", t).strip()
    m = re.fullmatch(r"(\d[\d ]*)(?:\s*[-–—]\s*(\d[\d ]*))?", t)
    if not m:
        return None
    nums = [int(x.replace(" ", "")) for x in m.groups() if x]
    if any(n < 1 or n > 10_000_000 for n in nums) or (len(nums) == 2 and nums[0] >= nums[1]):
        return None
    return prefix + "–".join(fmt_rub(n) for n in nums) + " ₽"


def first_number(value):
    m = re.search(r"\d[\d ]*", value or "")
    return int(m.group(0).replace(" ", "")) if m else None


def sync_structured_data(s):
    """Обновляет цены и вопросы-ответы в разметке schema.org под текущий текст сайта."""
    prices = read_prices(s)
    faq = []
    for q, a in re.findall(r'<summary>(.*?)</summary><div class="ans"><p>(.*?)</p>', s, flags=re.S):
        faq.append((html.unescape(re.sub(r"<[^>]+>", "", q)), html.unescape(re.sub(r"<[^>]+>", "", a))))

    def fix(m):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            return m.group(0)
        kind = data.get("@type")
        if kind == "ProfessionalService":
            names = {v: k for k, v in LD_OFFERS.items()}
            for offer in data.get("hasOfferCatalog", {}).get("itemListElement", []):
                key = names.get(offer.get("name"))
                n = first_number(prices.get(key)) if key else None
                if n:
                    offer["price"] = str(n)
            nums = [first_number(prices.get(k)) for k in PRICE_RANGE_KEYS]
            nums = [n for n in nums if n]
            if nums:
                data["priceRange"] = f"{min(nums)}–{max(nums)} ₽"
        elif kind == "Course":
            n = first_number(prices.get("course"))
            if n and isinstance(data.get("offers"), dict):
                data["offers"]["price"] = str(n)
        elif kind == "FAQPage" and faq:
            data["mainEntity"] = [{"@type": "Question", "name": q,
                                   "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in faq]
        else:
            return m.group(0)
        return '<script type="application/ld+json">' + json.dumps(data, ensure_ascii=False) + "</script>"

    return re.sub(r'<script type="application/ld\+json">(.*?)</script>', fix, s, flags=re.S)


def set_price(key, value):
    """Меняет цену во всех местах сайта. Возвращает, сколько мест изменено."""
    with open(INDEX, encoding="utf-8") as f:
        s = f.read()
    s, n = re.subn(r'(data-price="' + key + r'"[^>]*>)[^<]*(<)',
                   lambda m: m.group(1) + html.escape(value) + m.group(2), s)
    if n:
        s = sync_structured_data(s)
        with open(INDEX, "w", encoding="utf-8") as f:
            f.write(s)
    return n


def prices_markup(prices):
    return {"inline_keyboard": [[{"text": f"{label} — {prices[key]}", "callback_data": f"price:{key}"}]
                                for key, label in PRICES if key in prices]}


# ---------- обработка ----------

def photo_file_id(msg):
    if msg.get("photo"):
        return msg["photo"][-1]["file_id"]  # самый большой размер
    doc = msg.get("document") or {}
    if (doc.get("mime_type") or "").startswith("image/"):
        return doc["file_id"]
    return None


# ---------- кнопки ----------

BTN_LIST = "📋 Последние фото"
BTN_UNDO = "↩️ Убрать последнее"
BTN_HELP = "❓ Помощь"
BTN_NOCAT = "Без категории"
BTN_NEWCAT = "➕ Новая категория"
BTN_CATS = "🗂 Категории"
BTN_CANCEL = "Отмена"
BTN_PRICES = "💰 Цены"
ACTION_BUTTONS = {BTN_LIST, BTN_UNDO, BTN_HELP, BTN_NOCAT, BTN_NEWCAT, BTN_CATS, BTN_CANCEL, BTN_PRICES}


def keyboard():
    labels = [c["label"] for c in CATS]
    rows = [[{"text": t} for t in labels[i:i + 3]] for i in range(0, len(labels), 3)]
    rows += [
        [{"text": BTN_NEWCAT}, {"text": BTN_CATS}],
        [{"text": BTN_LIST}, {"text": BTN_UNDO}],
        [{"text": BTN_PRICES}, {"text": BTN_NOCAT}, {"text": BTN_HELP}],
    ]
    return {"keyboard": rows, "resize_keyboard": True, "is_persistent": True,
            "input_field_placeholder": "Выберите категорию и пришлите фото"}


CANCEL_KB = {"keyboard": [[{"text": BTN_CANCEL}]], "resize_keyboard": True}

COMMANDS = [
    {"command": "start", "description": "Показать меню"},
    {"command": "list", "description": "Последние добавленные фото"},
    {"command": "undo", "description": "Убрать последнее фото"},
    {"command": "prices", "description": "Посмотреть и изменить цены"},
    {"command": "help", "description": "Как пользоваться"},
]

SESSION = os.path.join(SITE, "bot", "session.json")


def load_session():
    try:
        with open(SESSION, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_session(sess):
    with open(SESSION, "w", encoding="utf-8") as f:
        json.dump(sess, f, ensure_ascii=False)


def pretty(name):
    """tg-20261206-074512-15 → «6 дек, 10:45» (время московское)."""
    m = re.match(r"tg-(\d{4})(\d\d)(\d\d)-(\d\d)(\d\d)", name)
    if not m:
        return name
    months = "янв фев мар апр мая июн июл авг сен окт ноя дек".split()
    y, mo, d, hh, mi = map(int, m.groups())
    t = time.gmtime(time.mktime((y, mo, d, hh, mi, 0, 0, 0, 0)) - time.timezone + 3 * 3600)
    return f"{t.tm_mday} {months[t.tm_mon - 1]}, {t.tm_hour:02d}:{t.tm_min:02d}"


def list_markup(entries):
    rows = [[{"text": f"🗑 {e.get('label') or 'Без категории'} · {pretty(e['name'])}",
              "callback_data": f"del:{e['name']}"}] for e in entries]
    return {"inline_keyboard": rows}


# ---------- обработка ----------

def process(updates):
    """Обрабатывает пачку обновлений. Возвращает (были ли изменения, ответы)."""
    global CATS
    CATS = load_categories()
    log = load_log()
    owners = load_owners()
    sess = load_session()
    sess_before = json.dumps(sess, sort_keys=True)
    changed = False
    replies = []  # dict(chat_id, text[, reply_markup])

    def say(chat_id, text, markup=None):
        r = {"chat_id": chat_id, "text": text, "reply_markup": markup or keyboard()}
        replies.append(r)

    def remove(name):
        nonlocal log, changed
        if remove_from_grid(name):
            log = [e for e in log if e["name"] != name]
            changed = True
            return True
        return False

    album_caption = {}  # media_group_id → подпись первого фото альбома
    for u in updates:
        m = u.get("message") or {}
        if m.get("media_group_id") and m.get("caption"):
            album_caption[m["media_group_id"]] = m["caption"]

    added_by_chat = {}
    for u in updates:
        # нажатие на кнопку «удалить» под списком
        cq = u.get("callback_query")
        if cq:
            uid = str(cq["from"]["id"])
            chat_id = (cq.get("message") or {}).get("chat", {}).get("id", cq["from"]["id"])
            try:
                api("answerCallbackQuery", callback_query_id=cq["id"])
            except Exception:
                pass  # кнопку могли нажать давно — Telegram уже не ждёт ответа
            if uid not in ALLOWED and uid not in owners:
                continue
            data = cq.get("data") or ""
            if data.startswith("delcat:") or data.startswith("delcat!:"):
                slug = data.split(":", 1)[1]
                cat = next((c for c in CATS if c["slug"] == slug), None)
                if not cat:
                    say(chat_id, "Такой категории уже нет.")
                elif data.startswith("delcat:"):
                    say(chat_id, f"Удалить категорию «{cat['label']}»? Фото с сайта не пропадут, "
                                 "просто останутся во «Все» без этого фильтра.",
                        {"inline_keyboard": [[{"text": "Да, удалить", "callback_data": f"delcat!:{slug}"}]]})
                else:
                    n = remove_filter(slug, cat["label"])
                    CATS[:] = [c for c in CATS if c["slug"] != slug]
                    save_categories(CATS)
                    for k in [k for k, v in sess.items() if v == cat["label"]]:
                        sess.pop(k)
                    changed = True
                    say(chat_id, f"Категория «{cat['label']}» удалена. Фото в ней было: {n}, они остались во «Все».")
                continue
            if data.startswith("price:"):
                key = data[6:]
                current = read_prices().get(key)
                if key not in PRICE_LABELS or current is None:
                    say(chat_id, "Этой цены на сайте не нашла.")
                else:
                    sess["price:" + uid] = key
                    say(chat_id, f"{PRICE_LABELS[key]}. Сейчас на сайте: {current}\n\n"
                                 "Напишите новую цену, например: 12000, от 15000 или 1500-3000.", CANCEL_KB)
                continue
            if data.startswith("del:"):
                name = data[4:]
                if remove(name):
                    say(chat_id, f"Убрала фото от {pretty(name)}. С сайта оно пропадёт через пару минут.")
                else:
                    say(chat_id, "Этого фото на сайте уже нет.")
            continue

        m = u.get("message")
        if not m:
            continue
        chat_id = m["chat"]["id"]
        uid = str((m.get("from") or {}).get("id", ""))
        text = (m.get("text") or "").strip()

        # первый, кто напишет боту /start, становится его владельцем
        if not ALLOWED and not owners and uid and text.startswith("/start"):
            owners = [uid]
            save_owners(owners)
            changed = True
            say(chat_id, "Готово, теперь вы владелец бота: только вы можете добавлять фото.\n"
                         "Дать доступ ещё кому-то: человек пишет боту, а вы отправляете /allow и его ID.")
        if uid not in ALLOWED and uid not in owners:
            replies.append({"chat_id": chat_id, "reply_markup": {"remove_keyboard": True},
                            "text": f"У вас нет доступа к этому боту.\nВаш Telegram ID: {uid}\n"
                                    "Перешлите этот ID владельцу бота — он сможет дать доступ командой /allow."})
            continue

        fid = photo_file_id(m)
        await_key = "await:" + uid
        price_key = sess.pop("price:" + uid, None)
        if price_key and not fid:
            if text == BTN_CANCEL or not text or text.startswith("/") or text in ACTION_BUTTONS:
                say(chat_id, "Хорошо, цену не меняю.")
                if text == BTN_CANCEL or not text:
                    continue
            else:
                value = parse_price(text)
                if not value:
                    sess["price:" + uid] = price_key
                    say(chat_id, "Не поняла цену. Напишите только число, например: 12000, "
                                 "от 15000 или 1500-3000. Или нажмите «Отмена».", CANCEL_KB)
                    continue
                n = set_price(price_key, value)
                if n:
                    changed = True
                    where = "" if n == 1 else f" (обновила во всех местах сайта: {n})"
                    say(chat_id, f"Готово: {PRICE_LABELS[price_key]} — {value}{where}.\n"
                                 "На сайте появится примерно через 2 минуты.")
                else:
                    say(chat_id, "Не нашла эту цену на сайте, ничего не изменила.")
                continue
        if sess.get(await_key) and not fid:
            sess.pop(await_key)
            name = re.sub(r"\s+", " ", text).strip()
            if name == BTN_CANCEL or not name or name.startswith("/"):
                say(chat_id, "Хорошо, новую категорию не создаю.")
                continue
            if len(name) > 30 or name in ACTION_BUTTONS:
                say(chat_id, "Название должно быть короче 30 символов. Нажмите «➕ Новая категория» ещё раз.")
                continue
            if any(c["label"].lower() == name.lower() for c in CATS):
                sess[uid] = next(c["label"] for c in CATS if c["label"].lower() == name.lower())
                say(chat_id, f"Категория «{name}» уже есть — выбрала её. Присылайте фото.")
                continue
            slug = make_slug(name, {c["slug"] for c in CATS} | {"all", "color"})
            CATS.append({"slug": slug, "label": name, "words": [name.lower()]})
            save_categories(CATS)
            add_filter(slug, name)
            sess[uid] = name
            changed = True
            say(chat_id, f"Готово: категория «{name}» создана и появится фильтром на сайте через пару минут.\n"
                         "Она уже выбрана — присылайте фото.")
            continue
        if fid:
            caption = m.get("caption") or album_caption.get(m.get("media_group_id"), "")
            cats, label, force = parse_caption(caption)
            chosen = next((c for c in CATS if c["label"] == sess.get(uid)), None)
            if not cats and chosen:  # категория, выбранная кнопкой
                cats, label = [chosen["slug"]], chosen["label"]
            name = time.strftime("tg-%Y%m%d-%H%M%S", time.gmtime(m["date"])) + f"-{m['message_id']}"
            try:
                im = save_photo(download(fid), name)
            except Exception as e:
                say(chat_id, f"Не получилось обработать фото: {e}")
                continue
            colored = force == "color" or (force is None and is_color(im))
            if colored and "color" not in cats:
                cats.append("color")
            add_to_grid(name, cats, label, *im.size)
            log.append({"name": name, "cats": cats, "label": label, "date": m["date"]})
            changed = True
            added_by_chat.setdefault(chat_id, []).append((name, label, colored))
        elif text == BTN_NEWCAT:
            sess[await_key] = True
            say(chat_id, "Как назвать новую категорию? Напишите название, например: Семья.", CANCEL_KB)
        elif text == BTN_CATS:
            say(chat_id, "Категории на сайте. Нажмите, чтобы удалить ненужную:",
                {"inline_keyboard": [[{"text": f"✖️ {c['label']}", "callback_data": f"delcat:{c['slug']}"}]
                                     for c in CATS]})
        elif text == BTN_PRICES or text.startswith("/prices"):
            prices = read_prices()
            if not prices:
                say(chat_id, "Не нашла цен на сайте.")
            else:
                say(chat_id, "Цены на сайте. Нажмите на цену, чтобы её изменить:", prices_markup(prices))
        elif text == BTN_CANCEL:
            say(chat_id, "Хорошо.")
        elif any(c["label"] == text for c in CATS):
            sess[uid] = text
            say(chat_id, f"Категория «{text}». Присылайте фото — можно сразу несколько.\n"
                         "Лучше файлом, так выше качество.")
        elif text == BTN_NOCAT:
            sess.pop(uid, None)
            say(chat_id, "Категория сброшена: новые фото попадут только во «Все».")
        elif text.startswith("/allow"):
            new = text.split(maxsplit=1)[1].strip() if len(text.split()) > 1 else ""
            if not new.isdigit():
                say(chat_id, "Напишите так: /allow 123456789 (ID человек получит, написав боту).")
            elif new in owners or new in ALLOWED:
                say(chat_id, "У этого человека уже есть доступ.")
            else:
                owners.append(new)
                save_owners(owners)
                changed = True
                say(chat_id, f"Дала доступ пользователю {new}.")
        elif text.startswith(("/start", "/help")) or text == BTN_HELP:
            say(chat_id, HELP)
        elif text.startswith("/list") or text == BTN_LIST:
            last = list(reversed(log[-10:]))
            if not last:
                say(chat_id, "Через бота пока ничего не добавлено.")
            else:
                say(chat_id, "Последние фото, сверху новые. Нажмите на фото, чтобы убрать его с сайта:",
                    list_markup(last))
        elif text.startswith("/undo") or text == BTN_UNDO:
            if not log:
                say(chat_id, "Нечего убирать: через бота ещё ничего не добавлено.")
            else:
                name = log[-1]["name"]
                remove(name)
                say(chat_id, f"Убрала фото от {pretty(name)}. С сайта оно пропадёт через пару минут.")
        elif text.startswith("/delete"):
            name = text.split(maxsplit=1)[1].strip() if len(text.split()) > 1 else ""
            if not name.startswith("tg-"):
                name = "tg-" + name
            if not re.fullmatch(r"tg-[\w-]+", name):
                say(chat_id, "Напишите так: /delete имя или выберите фото в «📋 Последние фото».")
            elif remove(name):
                say(chat_id, f"Убрала фото от {pretty(name)}. С сайта оно пропадёт через пару минут.")
            else:
                say(chat_id, f"Фото {name[3:]} на сайте не нашла.")
        elif text:
            say(chat_id, "Выберите категорию кнопкой внизу и пришлите фото. «❓ Помощь» — что я умею.")

    for chat_id, items in added_by_chat.items():
        lines = [f"• {label or 'без категории, только во «Все»'}, {'цвет' if colored else 'ч/б'}"
                 for name, label, colored in items]
        say(chat_id, f"Добавила {len(items)} фото:\n" + "\n".join(lines)
            + "\n\nНа сайте появится примерно через 2 минуты.")

    if changed:
        save_log(log)
    if json.dumps(sess, sort_keys=True) != sess_before:
        save_session(sess)
        changed = True
    return changed, replies


def main():
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN не задан — пропускаю.")
        return
    updates = api("getUpdates", timeout=0, allowed_updates='["message","callback_query"]')
    if not updates:
        print("Новых сообщений нет.")
        return
    try:
        api("setMyCommands", commands=json.dumps(COMMANDS, ensure_ascii=False))
    except Exception as e:
        print("setMyCommands failed:", e, file=sys.stderr)
    changed, replies = process(updates)
    state = {"changed": changed, "offset": updates[-1]["update_id"] + 1, "replies": replies}
    out = os.environ.get("CHANGES_FILE") or os.path.join(SITE, "bot", ".state.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    print(f"Обновлений: {len(updates)}, изменения на сайте: {changed}")


def finish(state_file):
    """Вызывается после успешного коммита: подтверждает сообщения и отправляет ответы."""
    with open(state_file, encoding="utf-8") as f:
        state = json.load(f)
    api("getUpdates", offset=state["offset"], timeout=0)
    for r in state["replies"]:
        params = {"chat_id": r["chat_id"], "text": r["text"]}
        if r.get("reply_markup"):
            params["reply_markup"] = json.dumps(r["reply_markup"], ensure_ascii=False)
        try:
            api("sendMessage", **params)
        except Exception as e:
            print("sendMessage failed:", e, file=sys.stderr)


# ---------- постоянная работа ----------

def git(*args, check=True):
    import subprocess
    r = subprocess.run(["git", "-C", SITE, *args], capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r


def publish():
    """Коммитит изменения, отправляет на GitHub и запускает публикацию сайта."""
    import subprocess
    git("add", "-A", "--", "index.html", "img", "bot")
    if not git("diff", "--cached", "--quiet", check=False).returncode:
        return
    files = git("diff", "--cached", "--name-only").stdout.split()
    site_changed = any(f == "index.html" or f.startswith("img/") for f in files)
    git("commit", "-q", "-m", "Изменения из Telegram-бота" if site_changed else "Бот: служебные данные")
    for attempt in range(5):
        if git("push", "-q", "origin", "HEAD:main", check=False).returncode == 0:
            break
        git("pull", "-q", "--rebase", "origin", "main", check=False)
        time.sleep(2 * (attempt + 1))
    else:
        raise RuntimeError("не получилось отправить изменения на GitHub")
    if not site_changed:
        return
    # коммит от GITHUB_TOKEN сам публикацию не запускает — запускаем её явно
    for attempt in range(3):
        try:
            if subprocess.run(["gh", "workflow", "run", "pages.yml", "--ref", "main"]).returncode == 0:
                break
        except FileNotFoundError:
            print("gh не установлен — публикацию не запускаю", file=sys.stderr)
            break
        time.sleep(10)


def send(replies):
    for r in replies:
        params = {"chat_id": r["chat_id"], "text": r["text"]}
        if r.get("reply_markup"):
            params["reply_markup"] = json.dumps(r["reply_markup"], ensure_ascii=False)
        for attempt in range(3):
            try:
                api("sendMessage", **params)
                break
            except Exception as e:
                print("sendMessage failed:", e, file=sys.stderr)
                time.sleep(3)


def serve(seconds):
    """Работает без перерыва заданное время: ждёт сообщения и отвечает сразу.

    Сообщения подтверждаются у Telegram только после того, как изменения
    отправлены на GitHub, — если запуск прервётся, они обработаются заново.
    """
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN не задан — пропускаю.")
        return
    try:
        api("setMyCommands", commands=json.dumps(COMMANDS, ensure_ascii=False))
    except Exception as e:
        print("setMyCommands failed:", e, file=sys.stderr)
    end = time.time() + seconds
    offset = None
    errors = 0
    while time.time() < end:
        try:
            params = {"timeout": 50, "allowed_updates": '["message","callback_query"]'}
            if offset is not None:
                params["offset"] = offset
            updates = api("getUpdates", **params)
            if not updates:
                errors = 0
                continue
            git("pull", "-q", "--rebase", "origin", "main", check=False)  # свежая версия сайта
            changed, replies = process(updates)
            if changed:
                publish()
            offset = updates[-1]["update_id"] + 1
            send(replies)
            print(time.strftime("%H:%M:%S"), f"обновлений: {len(updates)}, изменения: {changed}", flush=True)
            errors = 0
        except Exception as e:
            errors += 1
            print("ошибка:", e, file=sys.stderr, flush=True)
            # откатываемся к версии на GitHub: сообщения не подтверждены и обработаются заново
            git("fetch", "-q", "origin", "main", check=False)
            git("reset", "-q", "--hard", "origin/main", check=False)
            git("clean", "-fq", "--", "img", check=False)
            time.sleep(min(60, 5 * errors))
    if offset is not None:
        try:
            api("getUpdates", offset=offset, timeout=0)  # подтверждаем последние сообщения
        except Exception:
            pass


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "finish":
        finish(sys.argv[2])
    elif len(sys.argv) > 1 and sys.argv[1] == "serve":
        serve(int(sys.argv[2]) if len(sys.argv) > 2 else 5 * 3600)
    else:
        main()
