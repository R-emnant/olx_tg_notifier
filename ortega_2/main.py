#!/usr/bin/env python3
"""
OLX.ua → Telegram Сповіщувач нерухомості
==========================================
Відстежує нові оголошення продажу квартир та будинків на OLX.ua
та надсилає сповіщення у Telegram.

Встановлення:
    pip install requests beautifulsoup4

Налаштування:
    1. Створіть бота через @BotFather у Telegram → отримайте TELEGRAM_TOKEN
    2. Напишіть боту /start → отримайте CHAT_ID через @userinfobot або getUpdates
    3. Заповніть TELEGRAM_TOKEN та CHAT_ID нижче

Запуск:
    python olx_telegram_notifier.py
"""

import re
import time
import json
import hashlib
import logging
import os
from html import escape
from datetime import datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# ═══════════════════════════════════════════════════════════
#  🔧 НАЛАШТУВАННЯ — ЗАПОВНІТЬ ЦЕ ПЕРЕД ЗАПУСКОМ
# ═══════════════════════════════════════════════════════════

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("CHAT_ID", "")

CONFIG = {
    "check_interval": 180,        # Інтервал перевірки в секундах
    "seen_file": "seen_ads.json", # Файл для збереження вже відомих оголошень
    "max_seen": 3000,             # Максимум збережених ID
    "headers": {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8",
    },
}

CATEGORIES = [
    {
        "name": "🏢 Продаж квартир",
        "url": "https://www.olx.ua/uk/nedvizhimost/kvartiry/prodazha-kvartir/?search[order]=created_at:desc",
    },
    {
        "name": "🏠 Продаж будинків",
        "url": "https://www.olx.ua/uk/nedvizhimost/doma/prodazha-domov/?search[order]=created_at:desc",
    },
]

# ═══════════════════════════════════════════════════════════

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("olx_bot")


# ─── Визначення типу продавця ───────────────────────────────────────────────

def _iter_nodes(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _iter_nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_nodes(item)


def extract_seller_map(soup: BeautifulSoup) -> dict:
    """
    OLX вбудовує всі дані сторінки у <script id="__NEXT_DATA__">.
    Витягуємо звідти поле "business" для кожного оголошення.
    Повертає: { "ad_id": "бізнес" | "приватна особа" }
    """
    seller_map = {}
    script_tag = soup.find("script", {"id": "__NEXT_DATA__"})
    if not script_tag:
        log.debug("__NEXT_DATA__ не знайдено")
        return seller_map

    try:
        data = json.loads(script_tag.string or script_tag.get_text())
        for node in _iter_nodes(data):
            raw_id = node.get("id")
            if raw_id is None:
                continue

            ad_id = re.sub(r"\D", "", str(raw_id))
            if not ad_id:
                continue

            user = node.get("user") if isinstance(node.get("user"), dict) else {}
            account_type = str(
                node.get("account_type")
                or user.get("account_type")
                or ""
            ).lower()
            business = node.get("business")
            is_business = node.get("is_business")

            is_business_node = (
                business is True
                or is_business is True
                or account_type in {"business", "company", "agency", "pro"}
            )
            is_private_node = (
                business is False
                or is_business is False
                or account_type in {"private", "individual", "person"}
            )

            if is_business_node:
                seller_map[ad_id] = "бізнес"
            elif is_private_node and seller_map.get(ad_id) != "бізнес":
                seller_map[ad_id] = "приватна особа"

        log.debug(f"seller_map: {len(seller_map)} записів з JSON")
    except Exception as e:
        log.debug(f"Помилка розбору __NEXT_DATA__: {e}")

    return seller_map


def detect_seller_from_card(card) -> str:
    """
    Резервний метод якщо JSON недоступний:
    Шукаємо текстові ознаки бізнес-акаунту прямо у HTML картки.
    """
    card_text = card.get_text(" ", strip=True).lower()
    card_html  = str(card).lower()

    business_signals = [
        "бізнес", "бизнес", "business",
        "агентство", "agency",
        "забудовник", "developer",
        "is_business\":true",
        "account_type\":\"business",
        "user-type-badge",
    ]
    private_signals = [
        "приватна особа",
        "частное лицо",
        "private person",
        "account_type\":\"private",
        "is_business\":false",
    ]
    for signal in business_signals:
        if signal in card_text or signal in card_html:
            return "бізнес"

    for signal in private_signals:
        if signal in card_text or signal in card_html:
            return "приватна особа"

    return "невідомо"


def detect_seller_from_ad_page(url: str, headers: dict) -> str:
    """
    Точніша перевірка на сторінці самого оголошення.
    Викликається лише для карток зі статусом "невідомо".
    """
    if not url:
        return "невідомо"

    try:
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
    except requests.RequestException:
        return "невідомо"

    soup = BeautifulSoup(resp.text, "html.parser")
    page_text = soup.get_text(" ", strip=True).lower()
    page_html = resp.text.lower()

    # 1) Пробуємо JSON сторінки (найнадійніше)
    script_tag = soup.find("script", {"id": "__NEXT_DATA__"})
    if script_tag:
        try:
            data = json.loads(script_tag.string or script_tag.get_text())
            for node in _iter_nodes(data):
                account_type = str(
                    node.get("account_type")
                    or (node.get("user") or {}).get("account_type")
                    or ""
                ).lower()
                business = node.get("business")
                is_business = node.get("is_business")
                if (
                    business is True
                    or is_business is True
                    or account_type in {"business", "company", "agency", "pro"}
                ):
                    return "бізнес"
                if (
                    business is False
                    or is_business is False
                    or account_type in {"private", "individual", "person"}
                ):
                    return "приватна особа"
        except Exception:
            pass

    # 2) Текстові маркери
    if any(s in page_text or s in page_html for s in [
        "бізнес", "бизнес", "business", "агентство", "agency", "компанія", "company",
    ]):
        return "бізнес"
    if any(s in page_text or s in page_html for s in [
        "приватна особа", "частное лицо", "private person",
    ]):
        return "приватна особа"

    return "невідомо"


# ─── Telegram ───────────────────────────────────────────────────────────────

def send_telegram(token: str, chat_id: str, text: str) -> bool:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    try:
        resp = requests.post(url, json=payload, timeout=15)
        data = resp.json()
        if not data.get("ok"):
            log.warning(f"Telegram помилка: {data.get('description')}")
            return False
        return True
    except Exception as e:
        log.warning(f"Telegram запит не вдався: {e}")
        return False


def format_message(ad: dict, category_name: str) -> str:
    seller_type  = ad.get("seller_type", "невідомо")
    seller_emoji = "👤" if seller_type == "приватна особа" else "🏢"
    safe_category = escape(category_name)
    safe_title = escape(ad.get("title", "Без назви"))
    safe_price = escape(ad.get("price", ""))
    safe_location = escape(ad.get("location", ""))
    safe_seller = escape(seller_type.capitalize())
    safe_url = escape(ad.get("url", ""), quote=True)

    lines = [
        f"<b>{safe_category}</b>",
        f"📋 <b>{safe_title}</b>",
    ]
    if safe_price:
        lines.append(f"💰 {safe_price}")
    if safe_location:
        lines.append(f"📍 {safe_location}")
    lines.append(f"{seller_emoji} {safe_seller}")
    if safe_url:
        lines.append(f'🔗 <a href="{safe_url}">Переглянути оголошення</a>')
    lines.append(f"🕐 {datetime.now().strftime('%d.%m.%Y %H:%M')}")
    return "\n".join(lines)


# ─── Парсинг OLX ────────────────────────────────────────────────────────────

def fetch_listings(url: str, headers: dict) -> list:
    try:
        resp = requests.get(url, headers=headers, timeout=20)
        resp.raise_for_status()
    except requests.RequestException as e:
        log.warning(f"Помилка завантаження: {e}")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")

    # Найточніше джерело типу продавця — вбудований JSON
    seller_map = extract_seller_map(soup)

    listings = []
    cards = soup.select("[data-cy='l-card']")

    for card in cards:
        raw_id = card.get("id", "")         # напр. "ad-1234567890"
        numeric_id = re.sub(r"\D", "", raw_id)  # лише цифри → "1234567890"

        if not raw_id:
            link_tag = card.select_one("a[href]")
            if link_tag:
                href_for_id = link_tag["href"]
                href_digits = re.sub(r"\D", "", href_for_id)
                if href_digits:
                    raw_id = f"ad-{href_digits}"
                    numeric_id = href_digits
                else:
                    raw_id = numeric_id = hashlib.md5(
                        href_for_id.encode()
                    ).hexdigest()[:12]
            else:
                continue

        # Заголовок
        title_tag = card.select_one("h4, h6, [data-testid='ad-title']")
        title = title_tag.get_text(strip=True) if title_tag else "Без назви"

        # Ціна
        price_tag = card.select_one("[data-testid='ad-price'], .price")
        price = price_tag.get_text(strip=True) if price_tag else ""

        # Локація
        location_tag = card.select_one("[data-testid='location-date'], .location")
        location = ""
        if location_tag:
            parts = location_tag.get_text(strip=True).split(" - ")
            location = parts[0].strip() if parts else ""

        # Посилання
        link_tag = card.select_one("a[href]")
        href = link_tag["href"] if link_tag else ""
        if href and not href.startswith("http"):
            href = "https://www.olx.ua" + href

        # ── Тип продавця (двоетапне визначення) ──────────────
        if numeric_id in seller_map:
            # Метод 1 (точний): з __NEXT_DATA__ JSON
            seller_type = seller_map[numeric_id]
            source = "JSON"
        else:
            # Метод 2 (резервний): аналіз HTML картки
            seller_type = detect_seller_from_card(card)
            source = "HTML"
            if seller_type == "невідомо":
                seller_type = detect_seller_from_ad_page(href, headers)
                source = "DETAIL"
        log.debug(f"[{source}] {title[:35]:35s} → {seller_type}")
        # ─────────────────────────────────────────────────────

        listings.append({
            "id":          raw_id,
            "title":       title,
            "price":       price,
            "location":    location,
            "url":         href,
            "seller_type": seller_type,
        })

    return listings


# ─── Збереження стану ───────────────────────────────────────────────────────

def load_seen(path: str) -> list:
    p = Path(path)
    if p.exists():
        try:
            raw_items = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw_items, list):
                # Приберемо дублікати, зберігаючи порядок.
                return list(dict.fromkeys(str(item) for item in raw_items))
        except Exception:
            pass
    return []


def save_seen(path: str, seen_order: list, max_seen: int) -> None:
    items = seen_order[-max_seen:]
    Path(path).write_text(json.dumps(items), encoding="utf-8")


# ─── Основний цикл ──────────────────────────────────────────────────────────

def check_config() -> bool:
    if not TELEGRAM_TOKEN or not CHAT_ID:
        log.error("=" * 55)
        log.error("  Задайте TELEGRAM_TOKEN та CHAT_ID через змінні середовища.")
        log.error("  Приклад:")
        log.error("  export TELEGRAM_TOKEN='123456:ABCDEF...'")
        log.error("  export CHAT_ID='123456789'")
        log.error("=" * 55)
        return False
    return True


def main() -> None:
    if not check_config():
        return

    interval  = CONFIG["check_interval"]
    seen_file = CONFIG["seen_file"]
    seen_order = load_seen(seen_file)
    seen = set(seen_order)
    first_run = len(seen_order) == 0

    log.info("=" * 55)
    log.info("  OLX → Telegram Сповіщувач запущено")
    log.info(f"  Категорій: {len(CATEGORIES)}")
    log.info(f"  Інтервал: {interval} сек.")
    log.info("=" * 55)

    send_telegram(
        TELEGRAM_TOKEN, CHAT_ID,
        "✅ <b>OLX Сповіщувач запущено!</b>\n"
        + "\n".join(f"• {c['name']}" for c in CATEGORIES)
        + f"\n\n🔄 Перевірка кожні {interval // 60} хв."
    )

    while True:
        log.info(f"Перевірка... ({datetime.now().strftime('%H:%M:%S')})")

        for category in CATEGORIES:
            listings = fetch_listings(category["url"], CONFIG["headers"])
            if not listings:
                log.warning(f"[{category['name']}] Оголошень не знайдено.")
                continue

            new_count = 0
            for ad in listings:
                if ad["id"] not in seen:
                    seen.add(ad["id"])
                    seen_order.append(ad["id"])
                    if not first_run:
                        if ad.get("seller_type") == "бізнес":
                            log.info(f"  ⏭️  Пропущено (бізнес): {ad['title'][:45]}")
                        elif ad.get("seller_type") != "приватна особа":
                            log.info(
                                f"  ⏭️  Пропущено (невизначено): {ad['title'][:45]}"
                            )
                        else:
                            msg = format_message(ad, category["name"])
                            ok  = send_telegram(TELEGRAM_TOKEN, CHAT_ID, msg)
                            if ok:
                                new_count += 1
                                log.info(
                                    f"  ✉️  [{ad['seller_type']}] "
                                    f"{ad['title'][:45]}"
                                )
                            time.sleep(0.5)

            if not first_run:
                log.info(
                    f"[{category['name']}] "
                    f"знайдено {len(listings)}, нових: {new_count}"
                )

        if first_run:
            log.info("Перший запуск: збережено поточний стан.")
            first_run = False

        if len(seen_order) > CONFIG["max_seen"]:
            seen_order = seen_order[-CONFIG["max_seen"]:]
            seen = set(seen_order)

        save_seen(seen_file, seen_order, CONFIG["max_seen"])
        log.info(f"Чекаємо {interval} сек...\n")
        time.sleep(interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Зупинено користувачем.")
