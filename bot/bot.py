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

GRID_OPEN = '<div class="grid" id="grid">'
MAX_SIDE = 1600
COLOR_THRESHOLD = 9  # средняя «цветность» пикселя; у ч/б фото сайта ≤ 7, у цветных ≥ 10

# слово в подписи → (категория на сайте, подпись на фото)
CATEGORIES = [
    (("студия", "студ", "studio"), "studio", "Студия"),
    (("beauty", "бьюти", "портрет"), "beauty", "Beauty"),
    (("образ", "editorial"), "editorial", "Образ"),
    (("street", "стрит", "улица", "город"), "street", "Street"),
    (("пары", "пара", "couple", "love", "лав"), "couple", "Пары"),
    (("беременность", "беременная", "ожидание", "maternity"), "maternity", "Беременность"),
]
COLOR_WORDS = ("цвет", "цветное", "color", "colour")
BW_WORDS = ("чб", "ч/б", "bw", "монохром")

HELP = (
    "Привет! Я добавляю фото в портфолио на сайте.\n\n"
    "📷 Пришлите фото (лучше файлом — так качество выше) и в подписи "
    "напишите категорию:\n"
    "студия · beauty · образ · street · пары · беременность\n\n"
    "Цветное фото или ч/б, я определю сам. Можно прислать сразу несколько фото "
    "альбомом с одной подписью.\n\n"
    "Команды:\n"
    "/list — последние добавленные фото\n"
    "/undo — убрать последнее добавленное фото\n"
    "/delete имя — убрать фото по имени из /list\n"
    "/allow ID — дать доступ ещё одному человеку\n\n"
    "Я проверяю сообщения раз в несколько минут, поэтому отвечаю не сразу. "
    "После ответа фото появится на сайте примерно через 2 минуты."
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


def reply(chat_id, text):
    try:
        api("sendMessage", chat_id=chat_id, text=text)
    except Exception as e:  # ответ не должен ронять обработку
        print("sendMessage failed:", e, file=sys.stderr)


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


def parse_caption(text):
    words = re.findall(r"[\w/]+", (text or "").lower())
    cats, label = [], None
    for keys, cat, lab in CATEGORIES:
        if any(w.startswith(k) or w == k for w in words for k in keys):
            cats.append(cat)
            label = label or lab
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
    alt = html.escape(f"Фото: {label}" if label else "Фото из портфолио")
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


def process(updates):
    """Обрабатывает пачку обновлений. Возвращает (были ли изменения, ответы)."""
    log = load_log()
    changed = False
    replies = []  # (chat_id, text)
    album_caption = {}  # media_group_id → подпись первого фото альбома
    for u in updates:
        m = u.get("message") or {}
        if m.get("media_group_id") and m.get("caption"):
            album_caption[m["media_group_id"]] = m["caption"]

    owners = load_owners()
    added_by_chat = {}
    for u in updates:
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
            replies.append((chat_id, "Готово, теперь вы владелец бота — только вы можете добавлять фото.\n"
                                     "Чтобы дать доступ ещё кому-то, пусть этот человек напишет боту, "
                                     "а вы отправьте /allow и его ID."))
        if uid not in ALLOWED and uid not in owners:
            replies.append((chat_id, f"У вас нет доступа к этому боту.\nВаш Telegram ID: {uid}\n"
                                     "Перешлите этот ID владельцу бота — он сможет дать доступ командой /allow."))
            continue

        fid = photo_file_id(m)

        if fid:
            caption = m.get("caption") or album_caption.get(m.get("media_group_id"), "")
            cats, label, force = parse_caption(caption)
            name = time.strftime("tg-%Y%m%d-%H%M%S", time.gmtime(m["date"])) + f"-{m['message_id']}"
            try:
                im = save_photo(download(fid), name)
            except Exception as e:
                replies.append((chat_id, f"Не получилось обработать фото: {e}"))
                continue
            colored = force == "color" or (force is None and is_color(im))
            if colored and "color" not in cats:
                cats.append("color")
            add_to_grid(name, cats, label, *im.size)
            log.append({"name": name, "cats": cats, "label": label, "date": m["date"]})
            changed = True
            added_by_chat.setdefault(chat_id, []).append((name, label, colored))
        elif text.startswith("/allow"):
            new = text.split(maxsplit=1)[1].strip() if len(text.split()) > 1 else ""
            if not new.isdigit():
                replies.append((chat_id, "Напишите так: /allow 123456789 (ID человек получит, написав боту)."))
            elif new in owners or new in ALLOWED:
                replies.append((chat_id, "У этого человека уже есть доступ."))
            else:
                owners.append(new)
                save_owners(owners)
                changed = True
                replies.append((chat_id, f"Дала доступ пользователю {new}."))
        elif text.startswith(("/start", "/help")):
            replies.append((chat_id, HELP))
        elif text.startswith("/list"):
            last = log[-10:]
            if not last:
                replies.append((chat_id, "Через бота пока ничего не добавлено."))
            else:
                lines = [f"{e['name']} — {e.get('label') or 'без категории'}" for e in reversed(last)]
                replies.append((chat_id, "Последние фото (сверху — новые):\n" + "\n".join(lines)
                                + "\n\nУдалить: /delete имя"))
        elif text.startswith("/undo"):
            if not log:
                replies.append((chat_id, "Нечего убирать: через бота ещё ничего не добавлено."))
            else:
                e = log.pop()
                remove_from_grid(e["name"])
                changed = True
                replies.append((chat_id, f"Убрала фото {e['name']}. С сайта оно пропадёт через пару минут."))
        elif text.startswith("/delete"):
            name = text.split(maxsplit=1)[1].strip() if len(text.split()) > 1 else ""
            if not re.fullmatch(r"tg-[\w-]+", name):
                replies.append((chat_id, "Напишите так: /delete имя (имя можно взять из /list)."))
            elif remove_from_grid(name):
                log = [e for e in log if e["name"] != name]
                changed = True
                replies.append((chat_id, f"Убрала фото {name}. С сайта оно пропадёт через пару минут."))
            else:
                replies.append((chat_id, f"Фото {name} на сайте не нашла."))
        elif text:
            replies.append((chat_id, "Пришлите фото с подписью-категорией или /help — что я умею."))

    for chat_id, items in added_by_chat.items():
        lines = []
        for name, label, colored in items:
            lines.append(f"• {label or 'без категории — только во «Все»'}, {'цвет' if colored else 'ч/б'} ({name})")
        n = len(items)
        replies.append((chat_id, f"Добавила {n} фото:\n" + "\n".join(lines)
                        + "\n\nНа сайте появится примерно через 2 минуты. Убрать последнее: /undo"))

    if changed:
        save_log(log)
    return changed, replies


def main():
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN не задан — пропускаю.")
        return
    updates = api("getUpdates", timeout=0, allowed_updates='["message"]')
    if not updates:
        print("Новых сообщений нет.")
        return
    changed, replies = process(updates)
    state = {"changed": changed, "offset": updates[-1]["update_id"] + 1,
             "replies": [{"chat_id": c, "text": t} for c, t in replies]}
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
        reply(r["chat_id"], r["text"])


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "finish":
        finish(sys.argv[2])
    else:
        main()
