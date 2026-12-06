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
    "/allow ID — дать доступ ещё одному человеку\n\n"
    "Я проверяю сообщения раз в несколько минут, поэтому отвечаю не сразу."
)


# ---------- Telegram ----------

def api(method, **params):
    data = urllib.parse.urlencode(params).encode() if params else None
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=60) as r:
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
ACTION_BUTTONS = {BTN_LIST, BTN_UNDO, BTN_HELP, BTN_NOCAT, BTN_NEWCAT, BTN_CATS, BTN_CANCEL}


def keyboard():
    labels = [c["label"] for c in CATS]
    rows = [[{"text": t} for t in labels[i:i + 3]] for i in range(0, len(labels), 3)]
    rows += [
        [{"text": BTN_NEWCAT}, {"text": BTN_CATS}],
        [{"text": BTN_LIST}, {"text": BTN_UNDO}],
        [{"text": BTN_NOCAT}, {"text": BTN_HELP}],
    ]
    return {"keyboard": rows, "resize_keyboard": True, "is_persistent": True,
            "input_field_placeholder": "Выберите категорию и пришлите фото"}


CANCEL_KB = {"keyboard": [[{"text": BTN_CANCEL}]], "resize_keyboard": True}

COMMANDS = [
    {"command": "start", "description": "Показать меню"},
    {"command": "list", "description": "Последние добавленные фото"},
    {"command": "undo", "description": "Убрать последнее фото"},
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


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "finish":
        finish(sys.argv[2])
    else:
        main()
