#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Мониторинг свежих заказов Freelancehunt -> Telegram.

Что делает:
  1. Раз в 2 минуты читает RSS Freelancehunt.
  2. Оставляет заказы из категорий "Создание сайта под ключ" и "HTML и CSS верстка".
  3. Выбрасывает заказы со стоп-словами в заголовке/описании.
  4. Присылает новые заказы в Telegram (название, бюджет, описание, ссылка).
  5. Помнит отправленные ID в seen.json.

Запуск:
    python monitor.py              # цикл, проверка каждые 120 секунд
    python monitor.py --once       # одна проверка (cron / GitHub Actions)
    python monitor.py --dry-run    # показать сообщения, не отправляя

Зависимости: только стандартная библиотека Python 3.8+.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

# ----------------------------- настройки -----------------------------------

BASE_DIR = Path(__file__).resolve().parent
SEEN_FILE = BASE_DIR / os.getenv("SEEN_FILE", "seen.json")

# Freelancehunt не отдаёт отдельные RSS для категорий:
# адреса вида /projects/skill/<категория>/<id>.rss возвращают 404.
# Поэтому читаем общую RSS-ленту и фильтруем её по тегам <category>.
# Названия категорий ниже соответствуют разделам Freelancehunt.
RSS_URL = os.getenv("RSS_URL", "https://freelancehunt.com/projects.rss")

CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "120"))  # секунды
MAX_SEEN_IDS = int(os.getenv("MAX_SEEN_IDS", "5000"))

# Первый запуск с пустым seen.json по умолчанию ничего не отправляет,
# а запоминает текущие заказы, чтобы не прислать сразу 15 сообщений.
# Нужны текущие заказы? Запустите с SEND_ON_START=1.
SEND_ON_START = os.getenv("SEND_ON_START", "0").strip().lower() in {
    "1", "true", "yes", "y", "on",
}

TARGET_CATEGORIES = {
    "создание сайта под ключ",
    "html и css верстка",
    "html/css верстка",
    "веб-программирование",
    "дизайн сайтов",
}

# Стоп-слова.
# Латинские токены ищем по границам слова (wp, seo, dns, php...),
# кириллические — по вхождению основы, чтобы ловить падежи
# (доработ / доработка / доработки / доработать).
STOP_WORDS = (
    # латиница и названия технологий
    "wordpress",
    "elementor",
    "shopify",
    "bitrix",
    "bitrix24",
    "opencart",
    "joomla",
    "modx",
    "php",
    "wp",
    "tilda",
    "wix",
    "webflow",
    "figma",
    "seo",
    "dns",
    "pagespeed",
    # кириллица
    "вордпресс",
    "вордпрес",
    "битрикс",
    "тильд",
    "перепечат",
    "копирайт",
    "консультац",
    "редирект",
    "доработ",
    "исправ",
    "менеджер",
    "вебмастер",
    "сопровожд",
    "поддержк",
)

# Figma отсекаем только для дизайна без верстки: если в тексте или
# категории есть признаки верстки, заказ считается подходящим.
FIGMA_WORD = "figma"
LAYOUT_MARKERS = ("верст", "html", "css", "адаптив", "frontend", "фронтенд")
LATIN_TOKEN_RE = re.compile(r"^[a-z0-9]+$")

# Для латиницы заранее собираем regex с границами слова.
# Границы — только по латинским буквам, чтобы ловить PHP8, WP-сайт,
# но не находить wp внутри swp.
LATIN_STOP_PATTERNS = {
    word: re.compile(rf"(?<![a-z]){re.escape(word)}(?![a-z])")
    for word in STOP_WORDS
    if LATIN_TOKEN_RE.fullmatch(word)
}
FIGMA_PATTERN = re.compile(r"(?<![a-z])figma(?![a-z])")

USER_AGENT = "Mozilla/5.0 (compatible; FreelancehuntMonitor/1.0)"
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"

BUDGET_RE = re.compile(
    r"\s+[-–—]\s+(?P<amount>\d[\d\s.,]*)\s*"
    r"(?P<currency>UAH|EUR|USD|PLN|GBP|BYN|KZT|грн\.?|руб\.?|₴|\$|€)\s*$",
    re.IGNORECASE,
)
PROJECT_ID_RE = re.compile(r"/project/[^/]+/(\d+)\.html")
FALLBACK_ID_RE = re.compile(r"/(\d+)\.html")
TAG_RE = re.compile(r"<[^>]{1,200}>")

CURRENCY_MAP = {
    "UAH": "грн",
    "EUR": "€",
    "USD": "$",
    "PLN": "zł",
    "GBP": "£",
    "BYN": "Br",
    "KZT": "₸",
    "ГРН": "грн",
    "ГРН.": "грн",
    "РУБ": "руб",
    "РУБ.": "руб",
}

log = logging.getLogger("freelancehunt-monitor")


def _setup_console() -> None:
    """Чтобы кириллица и эмодзи не ломали вывод в Windows-консоли."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


_setup_console()


# ----------------------------- вспомогательное ------------------------------


def clean_text(value: str) -> str:
    """Убирает HTML-теги и лишние пробелы."""
    if not value:
        return ""
    value = html.unescape(value)
    value = TAG_RE.sub(" ", value)
    return " ".join(value.split())


def parse_title(raw_title: str) -> tuple[str, str]:
    """Freelancehunt дописывает бюджет в конец заголовка: 'Название - 3000UAH'."""
    title = clean_text(raw_title)
    budget = "не указан"
    match = BUDGET_RE.search(title)
    if match:
        currency = match.group("currency").upper()
        budget = f"{match.group('amount').strip()} {CURRENCY_MAP.get(currency, currency)}"
        title = title[: match.start()].strip()
    return title or "Без названия", budget


def extract_project_id(link: str, guid: str = "") -> str | None:
    for value in (link, guid):
        match = PROJECT_ID_RE.search(value) or FALLBACK_ID_RE.search(value)
        if match:
            return match.group(1)
    return None


def _is_layout_task(
    lowered_text: str, categories: list[str] | None = None
) -> bool:
    """Есть ли в заказе признаки верстки (а не только дизайна)."""
    if any(marker in lowered_text for marker in LAYOUT_MARKERS):
        return True
    for category in categories or []:
        lowered_category = category.casefold()
        if (
            "верст" in lowered_category
            or "html" in lowered_category
            or "css" in lowered_category
        ):
            return True
    return False


def find_stop_word(
    text: str, categories: list[str] | None = None
) -> str | None:
    lowered = text.casefold()

    for word in STOP_WORDS:
        if word == FIGMA_WORD:
            continue  # у Figma отдельное правило ниже
        pattern = LATIN_STOP_PATTERNS.get(word)
        if pattern is not None:
            if pattern.search(lowered):
                return word
        elif word in lowered:
            return word

    # Figma пропускаем, только если это чистый дизайн без верстки.
    if FIGMA_PATTERN.search(lowered) and not _is_layout_task(lowered, categories):
        return "figma (дизайн без верстки)"
    return None


def load_credentials() -> tuple[str, str]:
    """Сначала переменные окружения (GitHub Secrets), потом локальный config.py."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id:
        try:
            import config  # локальный файл, добавлен в .gitignore
        except ImportError:
            config = None
        if config is not None:
            token = token or str(getattr(config, "BOT_TOKEN", "")).strip()
            chat_id = chat_id or str(getattr(config, "CHAT_ID", "")).strip()

    return token, chat_id


# ----------------------------- RSS -----------------------------------------


def fetch_items() -> list[dict]:
    request = urllib.request.Request(
        RSS_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()

    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise RuntimeError(f"Не удалось разобрать RSS: {exc}") from exc

    items: list[dict] = []
    for node in root.iter("item"):
        link = (node.findtext("link") or "").strip()
        guid = (node.findtext("guid") or "").strip()
        project_id = extract_project_id(link, guid)
        if not project_id:
            continue

        link = link.split("?", 1)[0]  # убираем utm-метки
        title, budget = parse_title(node.findtext("title") or "")
        description = clean_text(node.findtext("description") or "")
        categories = [
            clean_text(category.text or "")
            for category in node.findall("category")
            if (category.text or "").strip()
        ]

        items.append(
            {
                "id": project_id,
                "title": title,
                "budget": budget,
                "description": description,
                "categories": categories,
                "link": link,
            }
        )
    return items


def is_target_category(item: dict) -> bool:
    categories = {category.casefold() for category in item["categories"]}
    return bool(categories & TARGET_CATEGORIES)


# ----------------------------- Telegram ------------------------------------


def format_message(item: dict) -> str:
    title = html.escape(item["title"])
    budget = html.escape(item["budget"])
    categories = html.escape(", ".join(item["categories"]))

    description = item["description"]
    if len(description) > 900:
        description = description[:897].rstrip() + "…"
    description = html.escape(description)

    lines = [
        "🆕 <b>Новый заказ на Freelancehunt</b>",
        "",
        f"<b>{title}</b>",
        f"💰 <b>Бюджет:</b> {budget}",
    ]
    if categories:
        lines.append(f"🏷 <b>Категории:</b> {categories}")
    if description:
        lines += ["", description]
    lines += [
        "",
        f'🔗 <a href="{html.escape(item["link"], quote=True)}">Открыть проект</a>',
    ]
    return "\n".join(lines)


def telegram_send(token: str, chat_id: str, text: str) -> None:
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    request = urllib.request.Request(
        TELEGRAM_API.format(token=token, method="sendMessage"),
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = json.loads(response.read().decode("utf-8"))
    if not body.get("ok"):
        raise RuntimeError(f"Telegram API вернул ошибку: {body}")


def telegram_send_with_retries(
    token: str, chat_id: str, text: str, attempts: int = 3
) -> None:
    for attempt in range(1, attempts + 1):
        try:
            telegram_send(token, chat_id, text)
            return
        except urllib.error.HTTPError as exc:
            details = exc.read().decode("utf-8", "replace")
            retry_after = 3
            try:
                retry_after = int(json.loads(details)["parameters"]["retry_after"])
            except (ValueError, KeyError, TypeError, json.JSONDecodeError):
                pass

            if exc.code == 429:
                log.warning("Telegram: лимит запросов, ждём %s сек.", retry_after)
                time.sleep(retry_after)
            elif 500 <= exc.code < 600:
                log.warning(
                    "Telegram: временная ошибка %s (попытка %s/%s)",
                    exc.code,
                    attempt,
                    attempts,
                )
                time.sleep(2 ** attempt)
            else:
                raise RuntimeError(
                    f"Telegram HTTP {exc.code}: {details[:500]}"
                ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            log.warning(
                "Telegram: сеть недоступна (%s), попытка %s/%s",
                exc,
                attempt,
                attempts,
            )
            time.sleep(2 ** attempt)
    raise RuntimeError("Не удалось отправить сообщение в Telegram")


# ----------------------------- состояние -----------------------------------


def load_seen() -> list[str]:
    if not SEEN_FILE.exists():
        return []
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Не удалось прочитать %s (%s)", SEEN_FILE, exc)
        return []

    if isinstance(data, dict):
        raw_ids = data.get("seen_ids", [])
    elif isinstance(data, list):
        raw_ids = data
    else:
        raw_ids = []

    if not isinstance(raw_ids, list):
        return []
    return [str(value) for value in raw_ids]


def save_seen(seen_ids: list[str]) -> None:
    unique_ids = list(dict.fromkeys(seen_ids))[-MAX_SEEN_IDS:]
    payload = {
        "initialized": True,
        "seen_ids": unique_ids,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    temporary = SEEN_FILE.with_suffix(SEEN_FILE.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(SEEN_FILE)


def is_first_run() -> bool:
    """Файла нет или он ещё ни разу не сохранялся."""
    if not SEEN_FILE.exists():
        return True
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True

    if isinstance(data, dict):
        if "initialized" in data:
            return not bool(data.get("initialized"))
        return not data.get("seen_ids")
    if isinstance(data, list):
        return not data
    return True


# ----------------------------- основная логика -----------------------------


def run_once(token: str, chat_id: str, dry_run: bool = False) -> None:
    items = fetch_items()
    matched = [item for item in items if is_target_category(item)]
    log.info(
        "В RSS %s заказов, из нужных категорий — %s",
        len(items),
        len(matched),
    )

    seen = load_seen()
    seen_set = set(seen)

    if not dry_run and is_first_run() and not SEND_ON_START:
        seen.extend(item["id"] for item in matched)
        save_seen(seen)
        log.info(
            "Первый запуск: %s текущих заказов запомнены без отправки. "
            "Для отправки текущих запустите с SEND_ON_START=1.",
            len(matched),
        )
        return

    new_items = matched if dry_run else [
        item for item in matched if item["id"] not in seen_set
    ]
    if not new_items:
        log.info("Новых подходящих заказов нет.")
        return

    # В RSS новые заказы идут сверху; отправляем от старых к новым.
    for item in reversed(new_items):
        if not dry_run and item["id"] in seen_set:
            continue

        combined = f"{item['title']}\n{item['description']}"
        stop_word = find_stop_word(combined, item["categories"])
        if stop_word:
            log.info(
                "Пропуск #%s «%s»: стоп-слово «%s»",
                item["id"],
                item["title"],
                stop_word,
            )
            if not dry_run:
                seen.append(item["id"])
                seen_set.add(item["id"])
                save_seen(seen)
            continue

        message = format_message(item)

        if dry_run:
            print()
            print("=" * 72)
            print(message)
            print()
            continue

        try:
            telegram_send_with_retries(token, chat_id, message)
        except Exception:
            log.exception(
                "Не удалось отправить #%s — повторю на следующем цикле",
                item["id"],
            )
            break

        seen.append(item["id"])
        seen_set.add(item["id"])
        save_seen(seen)
        log.info("Отправлен #%s «%s»", item["id"], item["title"])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Мониторинг новых заказов Freelancehunt и отправка в Telegram"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="одна проверка и выход (cron / GitHub Actions)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="показать сообщения, ничего не отправлять и не сохранять",
    )
    return parser.parse_args()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    args = parse_args()

    token, chat_id = load_credentials()
    if not args.dry_run and (not token or not chat_id):
        log.error(
            "Не заданы TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID "
            "(или config.py с BOT_TOKEN и CHAT_ID)."
        )
        return 2

    if args.once:
        run_once(token, chat_id, dry_run=args.dry_run)
        return 0

    log.info("Проверка каждые %s сек. Остановить: Ctrl+C", CHECK_INTERVAL)
    while True:
        started = time.monotonic()
        try:
            run_once(token, chat_id, dry_run=args.dry_run)
        except KeyboardInterrupt:
            raise
        except Exception:
            log.exception("Проверка не удалась, повторю позже")
        elapsed = time.monotonic() - started
        time.sleep(max(1, CHECK_INTERVAL - elapsed))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log.info("Остановлено пользователем.")
