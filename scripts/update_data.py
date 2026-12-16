#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сборщик данных для сайта новостей Scrap Mechanic.

Что делает:
  1. Забирает официальные новости игры из Steam Web API (ISteamNews).
  2. Переводит заголовки и тексты на русский
     (приоритет: ручные переводы из data/translations.json -> авто-перевод -> оригинал).
  3. Забирает карточку игры (название, описание, обои, скриншоты, жанры)
     из Steam Store API c локализацией l=russian.
  4. Забирает текущий онлайн игры.
  5. Пишет data/news.json и data/game.json.

Никогда не падает: если сеть недоступна, существующие данные сохраняются.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html.parser import HTMLParser

APPID = int(os.environ.get("SM_APPID", "387990"))
TRANSLATE_LIMIT = int(os.environ.get("SM_TRANSLATE_LIMIT", "12"))  # новых постов за прогон
MAX_ITEMS = int(os.environ.get("SM_MAX_ITEMS", "400"))
DEBUG = os.environ.get("SM_DEBUG") == "1"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
NEWS_PATH = os.path.join(DATA_DIR, "news.json")
GAME_PATH = os.path.join(DATA_DIR, "game.json")
TRANSLATIONS_PATH = os.path.join(DATA_DIR, "translations.json")
GAME_OVERRIDES_PATH = os.path.join(DATA_DIR, "game-overrides.json")
STATUS_PATH = os.path.join(DATA_DIR, "status.json")

UA = "Mozilla/5.0 (compatible; ScrapMecanicNowosti/1.0; +https://github.com)"
CLAN_IMAGE_BASE = "https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/clans/"

FEED_LABELS_RU = {
    "steam community announcements": "Объявления сообщества",
    "steam community announcements ": "Объявления сообщества",
    "product update": "Обновление игры",
    "product updates": "Обновление игры",
    "news": "Новости",
    "patch notes": "Список изменений",
}

TAG_RULES = [
    (("hotfix", "patch", "update", "обновлен", "обновление"), "Обновление"),
    (("dev blog", "blog", "дневник", "блог"), "Дневник разработчиков"),
    (("sale", "скидк", "free weekend", "бесплатные выходные"), "Скидки"),
    (("event", "contest", "конкурс", "событ", "ивен"), "Событие"),
    (("survey", "опрос"), "Опрос"),
]


def log(*a):
    print("[update_data]", *a, flush=True)


# --------------------------------------------------------------------------- http


def http_get(url, timeout=40, retries=3, data=None):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as exc:  # noqa: BLE001 - сеть в CI может капризничать
            last = exc
            if DEBUG:
                log("HTTP fail", attempt + 1, url[:120], exc)
            time.sleep(1 + attempt * 2)
    raise last


def get_json(url, **kw):
    return json.loads(http_get(url, **kw).decode("utf-8", "replace"))


# ------------------------------------------------------------------- bbcode -> html


BB_SIMPLE = {
    "b": "b", "i": "i", "u": "u", "s": "s",
    "h1": "h1", "h2": "h2", "h3": "h3", "h4": "h4",
    "quote": "blockquote", "spoiler": "blockquote",
    "center": "center", "c": "code", "p": "p",
    "table": "table", "tr": "tr", "td": "td", "th": "th",
}


# Машинный перевод иногда «переводит» сами теги разметки:
# [p] -> [п], [/p] -> [/р], [h3] -> [час]. Такие артефакты нужно вырезать.
MANGLED_TAG_RE = re.compile(r"\[/?[\u0430-\u044f\u0410-\u042f\u0451\u0401]{1,10}\]")
# Теги с атрибутами, например [p align="start"]
ATTR_OPEN_RE = re.compile(
    r"\[(p|h1|h2|h3|h4|li|ul|ol|tr|td|th|c|center|quote|spoiler|b|i|u|s)"
    r"(?:\s+[^\]]*)?\]", re.I)
ATTR_CLOSE_RE = re.compile(
    r"\[/(p|h1|h2|h3|h4|li|ul|ol|tr|td|th|c|center|quote|spoiler|b|i|u|s)\]", re.I)


def cleanup_marks(text: str) -> str:
    """Убирает из текста мусорные теги, оставшиеся после перевода или разметки Steam."""
    text = MANGLED_TAG_RE.sub("", text)
    text = ATTR_OPEN_RE.sub(r"<\1>", text)
    text = ATTR_CLOSE_RE.sub(r"</\1>", text)
    # Двойные пробелы и пробелы перед знаками препинания — следы вырезанных тегов.
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text


def youtube_block(vid: str) -> str:
    """Превью видео: миниатюра YouTube + красная кнопка воспроизведения."""
    return (
        '<a class="yt" href="https://www.youtube.com/watch?v=%s" target="_blank" '
        'rel="noopener noreferrer" aria-label="Смотреть видео на YouTube">'
        '<img src="https://img.youtube.com/vi/%s/hqdefault.jpg" alt="" loading="lazy" />'
        '<span class="yt_play"></span></a>' % (vid, vid)
    )


# Ссылка-заглушка, которую скрипт создавал раньше (и которую мог оставить перевод).
YT_MARKER_RE = re.compile(
    r'<a[^>]*href="https?://(?:www\.)?(?:youtube\.com/watch\?v=|youtu\.be/)'
    r'([A-Za-z0-9_\-]{6,})[^"]*"[^>]*>\s*Смотреть видео на YouTube\s*</a>',
    re.I | re.S,
)


# Иногда Steam отдаёт тег видео с пустым id — ссылка всё равно никуда не ведёт.
YT_EMPTY_RE = re.compile(
    r'<a[^>]*href="https?://(?:www\.)?(?:youtube\.com/watch\?v=|youtu\.be/)"[^>]*>'
    r'\s*Смотреть видео на YouTube\s*</a>',
    re.I | re.S,
)


def upgrade_youtube(html_text: str) -> str:
    """Текстовые ссылки на видео превращаем в превью с кнопкой воспроизведения."""
    text = html_text or ""
    text = YT_EMPTY_RE.sub("", text)
    return YT_MARKER_RE.sub(lambda m: youtube_block(m.group(1)), text)


def preprocess_bbcode(text: str) -> str:
    """
    Steam отдаёт новости в смешанной разметке: часть — обычный HTML,
    часть — bbcode-подобные теги вида [p], [c], [img src="..."], [/*].
    Приводим всё к единому HTML.
    """
    if "[" not in text:
        return text

    # Картинки кланов Steam: {STEAM_CLAN_IMAGE}/123/abc.png
    text = text.replace("{STEAM_CLAN_IMAGE}/", CLAN_IMAGE_BASE)
    text = text.replace("{STEAM_CLAN_IMAGE}", CLAN_IMAGE_BASE)

    # [img src="..."] и [img]...[/img]
    text = re.sub(r'\[img\s+src=(["\'])(.*?)\1\s*/?\]', r'<img src="\2" />', text, flags=re.I | re.S)
    text = re.sub(r"\[img\s+src=([^\]\s]+)\s*/?\]", r'<img src="\1" />', text, flags=re.I)
    text = re.sub(r"\[img\](.*?)\[/img\]", r'<img src="\1" />', text, flags=re.I | re.S)

    # Ссылки
    text = re.sub(r'\[url=(["\']?)(.*?)\1\](.*?)\[/url\]', r'<a href="\2">\3</a>', text, flags=re.I | re.S)
    text = re.sub(r"\[url\](.*?)\[/url\]", r'<a href="\1">\1</a>', text, flags=re.I | re.S)

    # Видео
    text = re.sub(
        r"\[previewyoutube=([^;\]]+)[^\]]*\](.*?)\[/previewyoutube\]",
        lambda m: youtube_block(m.group(1)) if m.group(1).strip() else "",
        text,
        flags=re.I | re.S,
    )

    # Списки: [list] -> <ul>, [*] -> <li>, [/*] -> </li>
    text = re.sub(r"\[/?olist\]", lambda m: "<ol>" if "[/" not in m.group(0) else "</ol>", text, flags=re.I)
    text = re.sub(r"\[/?list\]", lambda m: "<ul>" if "[/" not in m.group(0) else "</ul>", text, flags=re.I)
    text = re.sub(r"\[/?\*\]", lambda m: "<li>" if "[/" not in m.group(0) else "</li>", text, flags=re.I)

    # Простые парные теги (в том числе с атрибутами: [p align="start"])
    for bb, tag in BB_SIMPLE.items():
        text = re.sub(r"\[%s(?:\s+[^\]]*)?\](.*?)\[/%s\]" % (bb, bb),
                      r"<%s>\1</%s>" % (tag, tag), text, flags=re.I | re.S)

    text = re.sub(r"\[hr\]", "<hr />", text, flags=re.I)

    # Если блоковых тегов нет вообще — сохраняем переносы строк.
    if not re.search(r"<?\[?(p|ul|ol|li|h[1-4]|div)>?\]?", text, flags=re.I):
        text = text.replace("\n", "<br />")

    # Страховка от «висячих» закрывающих тегов, которые никто не открывал.
    text = re.sub(r"\[/[a-z0-9]+\]", "", text, flags=re.I)

    # И напоследок — подчищаем переводческие артефакты вроде [п] и [час].
    text = MANGLED_TAG_RE.sub("", text)
    return text
    return text


# ------------------------------------------------------------------- html sanitizer

ALLOWED_TAGS = {
    "p", "br", "hr", "b", "strong", "i", "em", "u", "s", "strike", "del",
    "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "blockquote", "a", "img",
    "div", "span", "table", "thead", "tbody", "tr", "td", "th", "pre", "code",
    "center", "small", "sup", "sub",
}
VOID_TAGS = {"br", "hr", "img"}
ALLOWED_ATTRS = {
    "a": {"href", "title", "class"},
    "img": {"src", "alt", "title", "width", "height"},
    "span": {"class"},
}


class Sanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.nodes = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag not in ALLOWED_TAGS:
            return
        d = {}
        for k, v in attrs:
            k = k.lower()
            if k in ALLOWED_ATTRS.get(tag, set()):
                d[k] = (v or "").strip()
        if tag == "a":
            d["target"] = "_blank"
            d["rel"] = "noopener noreferrer"
            d["href"] = _force_https(d.get("href", ""))
        if tag == "img":
            d["src"] = _force_https(d.get("src", ""))
            d["loading"] = "lazy"
            d.setdefault("alt", "")
        if tag in VOID_TAGS:
            self.nodes.append({"type": "void", "tag": tag, "attrs": d})
        else:
            self.nodes.append({"type": "start", "tag": tag, "attrs": d})
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        before = len(self.nodes)
        self.handle_starttag(tag, attrs)
        tag = tag.lower()
        if tag not in VOID_TAGS and len(self.nodes) > before:
            if self.stack and self.stack[-1] == tag:
                self.stack.pop()
                self.nodes.append({"type": "end", "tag": tag})

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.stack:
            while self.stack:
                t = self.stack.pop()
                self.nodes.append({"type": "end", "tag": t})
                if t == tag:
                    break

    def handle_data(self, data):
        if data:
            self.nodes.append({"type": "text", "text": data})

    def result(self):
        self.close()
        while self.stack:
            self.nodes.append({"type": "end", "tag": self.stack.pop()})
        return self.nodes


def _force_https(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


def serialize(nodes):
    parts = []
    for n in nodes:
        if n["type"] == "text":
            parts.append(html.escape(n["text"], quote=False))
        elif n["type"] in ("start", "void"):
            attrs = "".join(
                ' %s="%s"' % (k, html.escape(str(v), quote=True))
                for k, v in n["attrs"].items()
                if v not in (None, "")
            )
            tail = " /" if n["type"] == "void" else ""
            parts.append("<%s%s%s>" % (n["tag"], attrs, tail))
        elif n["type"] == "end":
            parts.append("</%s>" % n["tag"])
    return "".join(parts)


def preserve_text_edges(source, translated):
    """Translators strip text nodes; HTML inline boundaries must retain spaces."""
    leading = re.match(r"^\s*", source).group()
    trailing = re.search(r"\s*$", source).group()
    return leading + translated.strip() + trailing


def restore_inline_spacing(source_nodes, translated_nodes):
    # Repair legacy translations only when their structure still matches exactly.
    signature = lambda ns: [(n["type"], n.get("tag")) for n in ns]
    if signature(source_nodes) == signature(translated_nodes):
        for source, target in zip(source_nodes, translated_nodes):
            if source["type"] == "text" and source["text"].strip():
                target["text"] = preserve_text_edges(source["text"], target["text"])
    return translated_nodes


def paragraph_nodes(nodes):
    """Turn root-level blank-line-separated Steam prose into real paragraphs.

    Existing blocks, inline emphasis, links, lists and media remain intact.
    Run BEFORE translation so a provider cannot collapse paragraph boundaries.
    """
    blocks = {"p", "div", "center", "h1", "h2", "h3", "h4", "h5",
              "ul", "ol", "li", "blockquote", "table", "pre"}
    out, pending, stack = [], [], []

    def flush():
        if any(n["type"] != "text" or n["text"].strip() for n in pending):
            out.append({"type": "start", "tag": "p", "attrs": {}})
            out.extend(pending)
            out.append({"type": "end", "tag": "p"})
        pending.clear()

    for node in nodes:
        kind, tag = node["type"], node.get("tag")
        in_block = any(t in blocks for t in stack)
        if kind == "start":
            if tag in blocks and not in_block:
                flush()
            (out if in_block or tag in blocks else pending).append(node)
            stack.append(tag)
        elif kind == "end":
            (out if in_block else pending).append(node)
            if stack:
                stack.pop()
        elif in_block:
            out.append(node)
        elif kind == "void" and tag in {"img", "hr"} and not stack:
            flush()
            out.append(node)
        elif kind == "text" and not stack:
            for part in re.split(r"(\n[ \t\r]*\n(?:[ \t\r]*\n)*)", node["text"]):
                if re.fullmatch(r"\n[ \t\r]*\n(?:[ \t\r]*\n)*", part):
                    flush()
                elif part:
                    pending.append({"type": "text", "text": part})
        else:
            pending.append(node)
    flush()
    return out


URL_RE = re.compile(r"^https?://\S+$")


def postprocess_nodes(nodes):
    """Убирает ссылки без адреса и картинки без src, чтобы на сайте не было пустышек."""
    out = []
    stack = []  # позиции открывающих <a> в out
    for n in nodes:
        if n["type"] == "start" and n["tag"] == "a":
            stack.append((len(out), n))
            out.append(n)
            continue
        if n["type"] == "end" and n["tag"] == "a" and stack:
            pos, start = stack.pop()
            href = start["attrs"].get("href", "")
            if not href:
                inner = "".join(
                    o["text"] for o in out[pos + 1:] if o["type"] == "text"
                ).strip()
                if URL_RE.match(inner):
                    start["attrs"]["href"] = inner
                else:
                    # Ссылка никуда не ведёт — просто убираем тег, текст остаётся.
                    out[pos] = {"type": "drop"}
                    out.append({"type": "drop"})
                    continue
            out.append(n)
            continue
        if n["type"] == "void" and n["tag"] == "img" and not n["attrs"].get("src"):
            continue
        out.append(n)

    return [n for n in out if n["type"] != "drop"]


def sanitize_html(raw: str) -> list:
    p = Sanitizer()
    p.feed(preprocess_bbcode(raw or ""))
    return postprocess_nodes(p.result())


def html_text_preview(nodes, limit=260):
    buf = []

    def walk(ns):
        for n in ns:
            if n["type"] == "text":
                buf.append(n["text"])
    walk(nodes)
    text = re.sub(r"\s+", " ", "".join(buf)).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


# -------------------------------------------------------------------- translators


def _google_translate(text: str) -> str:
    url = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=ru&dt=t"
    body = urllib.parse.urlencode({"q": text}).encode("utf-8")
    raw = http_get(url, retries=2, timeout=15, data=body)
    data = json.loads(raw.decode("utf-8", "replace"))
    return "".join(seg[0] for seg in data[0] if seg and seg[0])


def _mymemory_translate(text: str) -> str:
    url = "https://api.mymemory.translated.net/get?" + urllib.parse.urlencode(
        {"q": text, "langpair": "en|ru"}
    )
    data = get_json(url, retries=2, timeout=15)
    out = (data.get("responseData") or {}).get("translatedText") or ""
    if "MYMEMORY WARNING" in out.upper():
        raise ValueError("mymemory quota")
    return out


def _lingva_translate(text: str) -> str:
    for host in ("lingva.ml", "lingva.pussthecat.org", "lingva.garudalinux.org"):
        try:
            url = "https://%s/api/v1/en/ru/%s" % (host, urllib.parse.quote(text, safe=""))
            data = get_json(url, retries=1, timeout=12)
            if data.get("translation"):
                return data["translation"]
        except Exception:  # noqa: BLE001
            continue
    raise ValueError("lingva unavailable")


PROVIDERS = [
    ("google", _google_translate, 1400),
    ("lingva", _lingva_translate, 900),
    ("mymemory", _mymemory_translate, 480),
]


DEAD_PROVIDERS = set()
PROVIDER_FAILS = {}
TIME_BUDGET = int(os.environ.get("SM_TIME_BUDGET", "900"))
_START = time.time()


def translation_available():
    """Есть ли ещё живой провайдер и не вышли ли мы за лимит времени."""
    if time.time() - _START > TIME_BUDGET:
        return False
    return any(name not in DEAD_PROVIDERS for name, _, _ in PROVIDERS)


def _argos_translate(text: str) -> str:
    """Офлайн-перевод через Argos Translate (включается флагом SM_USE_ARGOS=1)."""
    global _ARGOS
    if "_ARGOS" not in globals() or not globals().get("_ARGOS"):
        import argostranslate.package
        import argostranslate.translate
        argostranslate.package.update_package_index()
        pkgs = argostranslate.package.get_available_packages()
        pkg = next(p for p in pkgs if p.from_code == "en" and p.to_code == "ru")
        argostranslate.package.install_from_path(pkg.download())
        globals()["_ARGOS"] = argostranslate.translate
    return globals()["_ARGOS"].translate(text, "en", "ru")

if os.environ.get("SM_USE_ARGOS") == "1":
    PROVIDERS.append(("argos", _argos_translate, 20000))


def translate_block(text: str):
    """Переводит один блок текста. Возвращает (результат, провайдер) или (None, None)."""
    text = text.strip()
    if not text or len(text) < 2:
        return text, "none"
    for name, fn, max_len in PROVIDERS:
        if name in DEAD_PROVIDERS:
            continue
        if len(text) > max_len:
            continue
        try:
            out = fn(text)
        except Exception as exc:  # noqa: BLE001
            PROVIDER_FAILS[name] = PROVIDER_FAILS.get(name, 0) + 1
            if DEBUG:
                log("провайдер %s ошибся: %s" % (name, exc))
            if PROVIDER_FAILS[name] >= 3:
                DEAD_PROVIDERS.add(name)
                log("провайдер %s отключён после серии ошибок" % name)
            continue
        if out and out.strip() and out.strip() != text:
            PROVIDER_FAILS[name] = 0
            return out.strip(), name
    return None, None


def _translate_one(args):
    idx, text = args
    out, _ = translate_block(text)
    return idx, out


def translate_many(pieces):
    """Переводит список строк, сохраняя порядок и количество. None для неудачных."""
    result = [None] * len(pieces)

    # Склеиваем короткие куски, чтобы уменьшить число запросов.
    groups, cur, cur_len = [], [], 0
    for i, piece in enumerate(pieces):
        text = re.sub(r"\s+", " ", (piece or "").strip())
        if not text:
            result[i] = ""
            continue
        if cur_len + len(text) > 1000:
            groups.append(cur)
            cur, cur_len = [], 0
        cur.append((i, text))
        cur_len += len(text) + 1
    if cur:
        groups.append(cur)

    # Сначала одним запросом на группу — это на порядок быстрее.
    pending = []
    for group in groups:
        if not translation_available():
            break
        joined = "\n".join(t for _, t in group)
        out, _ = translate_block(joined)
        if out is not None:
            lines = out.split("\n")
            if len(lines) == len(group):
                for (i, _), line in zip(group, lines):
                    result[i] = line.strip()
                continue
        pending.extend(group)
        time.sleep(0.12)

    # Что не удалось склеить — переводим по одному, но параллельно.
    if pending and translation_available():
        workers = int(os.environ.get("SM_TRANSLATE_WORKERS", "4"))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for idx, out in pool.map(_translate_one, pending):
                result[idx] = out

    return result


# --------------------------------------------------------------------------- data


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:  # noqa: BLE001
        log("cannot read", path, exc)
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def classify(title: str) -> str:
    low = (title or "").lower()
    for keys, label in TAG_RULES:
        for k in keys:
            if k in low:
                return label
    return "Новость"


def fetch_news():
    """
    Забираем новости из Steam. Если сам Steam недоступен (лимит по IP, блокировка),
    пробуем публичные прокси — иначе обновления встанут, а мы этого не заметим.
    """
    api = (
        "https://api.steampowered.com/ISteamNews/GetNewsForApp/v0002/"
        "?appid=%d&count=60&format=json" % APPID
    )
    enc = urllib.parse.quote(api, safe="")
    sources = [
        api,
        "https://api.allorigins.win/raw?url=" + enc,
        "https://api.codetabs.com/v1/proxy?quest=" + enc,
    ]
    last = None
    for url in sources:
        try:
            data = get_json(url, retries=2, timeout=35)
            items = (data.get("appnews") or {}).get("newsitems") or []
            if items:
                log("новости получены от", url.split("/")[2], "— записей:", len(items))
                return items
            last = ValueError("пустой ответ от %s" % url.split("/")[2])
        except Exception as exc:  # noqa: BLE001
            last = exc
            log("источник не сработал:", url.split("/")[2], exc)
    raise last


def fetch_game():
    url = "https://store.steampowered.com/api/appdetails?appids=%d&l=russian&cc=ru" % APPID
    data = get_json(url)
    block = data.get(str(APPID)) or {}
    if not block.get("success"):
        raise ValueError("appdetails: success=false")
    return block["data"]


def fetch_players():
    url = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/?appid=%d" % APPID
    try:
        return get_json(url, retries=2).get("response", {}).get("player_count")
    except Exception:  # noqa: BLE001
        return None


def build_items(raw_items, old_by_gid, manual_translations):
    items = []
    translated_now = 0
    for raw in raw_items:
        gid = str(raw.get("gid") or "").strip()
        if not gid:
            continue
        ts = int(raw.get("date") or 0)
        nodes_en = sanitize_html(raw.get("contents") or "")
        body_en = serialize(nodes_en)
        title_en = re.sub(r"\s+", " ", (raw.get("title") or "").strip())
        feed = (raw.get("feedlabel") or "").strip()
        feed_ru = FEED_LABELS_RU.get(feed.lower(), feed or "Новости")

        item = {
            "gid": gid,
            "title": title_en,
            "title_en": title_en,
            "body": body_en,
            "body_en": body_en,
            "preview": html_text_preview(nodes_en),
            "date": ts,
            "url": raw.get("url") or "",
            "author": (raw.get("author") or "").strip(),
            "feedlabel": feed,
            "feedlabel_ru": feed_ru,
            "tags": [classify(title_en)],
            "translated": False,
            "source": "steam",
        }

        manual = manual_translations.get(gid) or {}
        old = old_by_gid.get(gid)
        # Ранее переведённый текст можно переиспользовать, если оригинал не менялся.
        reused = bool(old and old.get("translated") and old.get("body")
                      and old.get("body_en") == body_en)

        if manual.get("body"):
            # Ручной перевод тела — самый приоритетный вариант.
            item["body"] = manual["body"]
            item["preview"] = manual.get("preview") or strip_tags_preview(manual["body"])
            item["translated"] = True
            item["translation"] = "manual"
        elif reused:
            restored = restore_inline_spacing(nodes_en, sanitize_html(old["body"]))
            item["body"] = serialize(paragraph_nodes(restored))
            item["preview"] = old.get("preview") or ""
            item["translated"] = True
            item["translation"] = old.get("translation", "auto")
        elif translated_now < TRANSLATE_LIMIT and translation_available():
            translated_now += 1
            nodes = paragraph_nodes(sanitize_html(raw.get("contents") or ""))
            texts = [
                n["text"]
                for n in nodes
                if n["type"] == "text" and n["text"].strip()
            ]
            title_ru, _ = translate_block(title_en)
            if title_ru:
                # Иначе новый пост остаётся с английским заголовком.
                item["title"] = title_ru
            body_ru_parts = translate_many(texts)
            if title_ru or any(body_ru_parts):
                idx = 0
                for n in nodes:
                    if n["type"] == "text" and n["text"].strip():
                        tr = body_ru_parts[idx] if idx < len(body_ru_parts) else None
                        if tr:
                            n["text"] = preserve_text_edges(n["text"], tr)
                        idx += 1
                item["body"] = serialize(nodes)
                item["preview"] = html_text_preview(nodes)
                # A translated title alone is not a translated patch note.
                # Keep retrying partial/failed body translations on the next run;
                # the VK publisher must not announce an English/partial update.
                item["translated"] = bool(title_ru) and len(body_ru_parts) == len(texts) and all(body_ru_parts)
                item["translation"] = "auto"
            log("переведён пост", gid, "->", item["translated"])

        # Заголовок: ручной перевод > ранее переведённый > свежий авто-перевод.
        # Важно: этот блок должен работать и для записей с уже переведённым текстом
        # (reused), иначе заголовок, однажды оставшись английским, таким и останется.
        if manual.get("title"):
            item["title"] = manual["title"]
        elif old and old.get("title") and old["title"] != title_en and old.get("title_en") == title_en:
            item["title"] = old["title"]          # уже переводили раньше — не теряем
        elif item["title"] == title_en and translation_available():
            # Заголовок всё ещё английский (например, перевод сорвался в прошлый раз).
            title_ru, _ = translate_block(title_en)
            if title_ru:
                item["title"] = title_ru

        # Подчищаем артефакты машинного перевода в уже сохранённых текстах
        # (например «переведённые» теги вида [п] или [час]).
        if item["body"]:
            item["body"] = serialize(paragraph_nodes(sanitize_html(upgrade_youtube(cleanup_marks(item["body"])))))

        items.append(item)

    # Старые записи, которых уже нет в выдаче Steam, остаются в архиве.
    fresh = {i["gid"] for i in items}
    for gid, old in old_by_gid.items():
        if gid not in fresh:
            items.append(old)

    items.sort(key=lambda i: i.get("date") or 0, reverse=True)
    return items[:MAX_ITEMS]


def strip_tags_preview(body_html, limit=260):
    text = re.sub(r"<[^>]+>", " ", body_html or "")
    text = re.sub(r"\s+", " ", html.unescape(text)).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    old_news = load_json(NEWS_PATH, {})
    old_by_gid = {i["gid"]: i for i in old_news.get("items", []) if i.get("gid")}
    manual = load_json(TRANSLATIONS_PATH, {}).get("items", {})

    # ---------------------------------------------------------------- новости
    news_error = None
    try:
        items = build_items(fetch_news(), old_by_gid, manual)
        save_json(
            NEWS_PATH,
            {
                "appid": APPID,
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "count": len(items),
                "items": items,
            },
        )
        log("news.json обновлён, записей:", len(items))
        # Всё получилось — убираем файл о прошлой ошибке.
        if os.path.exists(STATUS_PATH):
            os.remove(STATUS_PATH)
    except Exception as exc:  # noqa: BLE001
        news_error = exc
        log("ОШИБКА новостей (оставляю старые данные):", exc)
        # Записываем причину в репозиторий: логи Actions читать неоткуда,
        # а файл видно — по нему понятно, почему обновление встало.
        save_json(STATUS_PATH, {
            "ok": False,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "appid": APPID,
            "error_type": type(exc).__name__,
            "error": str(exc)[:500],
            "archive_items": len(old_by_gid),
            "last_good_update": old_news.get("updated_at"),
        })

    # ------------------------------------------------------------------- игра
    try:
        g = fetch_game()
        players = fetch_players()
        overrides = load_json(GAME_OVERRIDES_PATH, {})
        # Steam не локализует описание Scrap Mechanic — берём ручной перевод,
        # а если его нет — пробуем перевести автоматически.
        short_ru = overrides.get("short_description")
        if not short_ru and translation_available():
            short_ru, _ = translate_block(g.get("short_description") or "")
        about_ru = overrides.get("about") or g.get("about_the_game")
        movies = [
            {"id": m.get("id"), "name": m.get("name"), "thumb": m.get("thumbnail")}
            for m in (g.get("movies") or [])[:6]
        ]
        shots = [s.get("path_full") for s in (g.get("screenshots") or [])[:8]]
        game = {
            "appid": APPID,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "name": g.get("name"),
            "short_description": short_ru or g.get("short_description"),
            "about": about_ru,
            "detailed_description": g.get("detailed_description"),
            "header_image": g.get("header_image"),
            "capsule_image": g.get("capsule_imagev5") or g.get("capsule_image"),
            "background": g.get("background"),
            "developers": g.get("developers") or [],
            "publishers": g.get("publishers") or [],
            "release_date": (g.get("release_date") or {}).get("date"),
            "genres": [x.get("description") for x in (g.get("genres") or [])],
            "categories": [x.get("description") for x in (g.get("categories") or [])[:12]],
            "price": (g.get("price_overview") or {}).get("final_formatted"),
            "is_free": g.get("is_free"),
            "recommendations": (g.get("recommendations") or {}).get("total"),
            "metacritic": (g.get("metacritic") or {}).get("score"),
            "screenshots": shots,
            "movies": movies,
            "players_now": players,
            "website": g.get("website"),
            "supported_languages": g.get("supported_languages"),
            "platforms": g.get("platforms") or {},
        }
        save_json(GAME_PATH, game)
        log("game.json обновлён:", game.get("name"), "| онлайн:", players)
    except Exception as exc:  # noqa: BLE001
        log("ОШИБКА данных об игре (оставляю старые):", exc)

    # Ненулевой код — чтобы прогон стал красным и проблему было видно,
    # а не «успешно, но данные недельной давности».
    return 1 if news_error else 0


if __name__ == "__main__":
    sys.exit(main())
