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
import time
import json
import hashlib
import logging
import re
import os
from datetime import datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# ═══════════════════════════════════════════════════════════
#  🔧 НАЛАШТУВАННЯ — ЗАПОВНІТЬ ЦЕ ПЕРЕД ЗАПУСКОМ
# ═══════════════════════════════════════════════════════════

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")    # Наприклад: "7412345678:AAHx..."
CHAT_ID = os.getenv("CHAT_ID", "")                  # Наприклад: "123456789"



CONFIG = {
    # Інтервал перевірки в секундах (180 = 3 хвилини)
    "check_interval": 30,

    # Файл для збереження вже відомих оголошень
    "seen_file": "seen_ads.json",

    # Максимум збережених ID
    "max_seen": 3000,

    # Заголовки HTTP (імітуємо браузер)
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
        "url": "https://www.olx.ua/nedvizhimost/kvartiry/prodazha-kvartir/odessa/?currency=UAH&search%5Bprivate_business%5D=private", # https://www.olx.ua/uk/nedvizhimost/kvartiry/prodazha-kvartir/?search[order]=created_at:desc
    },
    {
        "name": "🏠 Продаж будинків",
        "url": "https://www.olx.ua/nedvizhimost/doma/prodazha-domov/odessa/?currency=UAH&search%5Bprivate_business%5D=private", # https://www.olx.ua/uk/nedvizhimost/doma-dachi-kottedzhi/prodazha-domov/?search[order]=created_at:desc
    },
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("olx_bot")

# ─── Визначення типу продавця ───────────────────────────────────────────────

def _iter_nodes(node):
    """Рекурсивно обійти JSON-дерево та повернути всі вкладені dict."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _iter_nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_nodes(item)


def _normalize_id(raw_id: str) -> str:
    return re.sub(r"\D", "", str(raw_id or ""))


def extract_seller_map(soup: BeautifulSoup) -> dict[str, str]:
    """
    Витягує тип продавця з __NEXT_DATA__.
    Повертає мапу по числовому ID: { "1234567890": "бізнес" | "приватна особа" }.
    """
    seller_map: dict[str, str] = {}
    script_tag = soup.find("script", {"id": "__NEXT_DATA__"})
    if not script_tag:
        return seller_map

    try:
        payload = json.loads(script_tag.string or script_tag.get_text())
    except Exception as e:
        log.debug(f"Не вдалося розібрати __NEXT_DATA__: {e}")
        return seller_map

    for node in _iter_nodes(payload):
        raw_id = node.get("id")
        if raw_id is None:
            continue
        ad_id = _normalize_id(raw_id)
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

    return seller_map


def detect_seller_from_card(card) -> str:
    """
    Резервний шлях: шукає ознаки бізнес-акаунта прямо у картці.
    """
    card_text = card.get_text(" ", strip=True).lower()
    card_html = str(card).lower()
    business_signals = [
        "бізнес",
        "бизнес",
        "business",
        "company",
        "агентство",
        "agency",
        "is_business\":true",
        "account_type\":\"business",
        "user-type-badge",
    ]
    if any(signal in card_text or signal in card_html for signal in business_signals):
        return "бізнес"
    return "приватна особа"


# ─── Telegram ───────────────────────────────────────────────────────────────

def send_telegram(token: str, chat_id: str, text: str) -> bool:
    """Надіслати повідомлення у Telegram."""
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
    """Сформувати текст повідомлення для Telegram."""

    seller_type = ad.get("seller_type", "невідомо")
    seller_emoji = "👤" if seller_type == "приватна особа" else "🏢"

    lines = [
        f"<b>{category_name}</b>",
        f"📋 <b>{ad['title']}</b>",
    ]
    if ad.get("price"):
        lines.append(f"💰 {ad['price']}")
    if ad.get("location"):
        lines.append(f"📍 {ad['location']}")
    lines.append(f"{seller_emoji} {seller_type.capitalize()}")
    if ad.get("url"):
        lines.append(f"🔗 <a href=\"{ad['url']}\">Переглянути оголошення</a>")
    lines.append(f"🕐 {datetime.now().strftime('%d.%m.%Y %H:%M')}")
    return "\n".join(lines)

# ─── Парсинг OLX ────────────────────────────────────────────────────────────

def fetch_listings(url: str, headers: dict) -> list[dict]:
    """Завантажити сторінку OLX та повернути список оголошень."""
    try:
        resp = requests.get(url, headers=headers, timeout=20)
        resp.raise_for_status()
    except requests.RequestException as e:
        log.warning(f"Помилка завантаження: {e}")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    listings = []
    seller_map = extract_seller_map(soup)

    cards = soup.select("[data-cy='l-card']")

    for card in cards:
        # ID
        raw_id = card.get("id", "")
        ad_id = _normalize_id(raw_id)
        if not raw_id:
            link_tag = card.select_one("a[href]")
            if link_tag:
                raw_id = hashlib.md5(link_tag["href"].encode()).hexdigest()[:12]
                ad_id = raw_id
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
            # Зазвичай містить «Місто - дата», беремо лише місто
            parts = location_tag.get_text(strip=True).split(" - ")
            location = parts[0].strip() if parts else ""

        # Посилання
        link_tag = card.select_one("a[href]")
        href = link_tag["href"] if link_tag else ""
        if href and not href.startswith("http"):
            href = "https://www.olx.ua" + href

        # Тип продавця: спочатку з JSON, потім fallback по HTML
        if ad_id in seller_map:
            seller_type = seller_map[ad_id]
            source = "JSON"
        else:
            seller_type = detect_seller_from_card(card)
            source = "HTML"
        log.debug(f"[{source}] {title[:35]:35s} -> {seller_type}")

        listings.append({
            "id": raw_id,
            "title": title,
            "price": price,
            "location": location,
            "url": href,
            "seller_type": seller_type,
        })

    return listings

# ─── Збереження стану ───────────────────────────────────────────────────────

def load_seen(path: str) -> set:
    p = Path(path)
    if p.exists():
        try:
            return set(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            pass
    return set()


def save_seen(path: str, seen: set, max_seen: int) -> None:
    items = list(seen)[-max_seen:]
    Path(path).write_text(json.dumps(items), encoding="utf-8")


# ─── Основний цикл ──────────────────────────────────────────────────────────

def check_config() -> bool:
    """Перевірити що токен та chat_id заповнені."""
    if "ВАШ_ТОКЕН" in TELEGRAM_TOKEN or "ВАШ_CHAT" in CHAT_ID:
        log.error("=" * 55)
        log.error("  Заповніть TELEGRAM_TOKEN та CHAT_ID у файлі!")
        log.error("  1. Створіть бота: https://t.me/BotFather")
        log.error("  2. Отримайте chat_id: https://t.me/userinfobot")
        log.error("=" * 55)
        return False
    return True


def main() -> None:
    if not check_config():
        return

    interval   = CONFIG["check_interval"]
    seen_file  = CONFIG["seen_file"]
    seen       = load_seen(seen_file)
    first_run  = len(seen) == 0

    log.info("=" * 55)
    log.info("  OLX → Telegram Сповіщувач запущено")
    log.info(f"  Категорій: {len(CATEGORIES)}")
    log.info(f"  Інтервал: {interval} сек.")
    log.info("=" * 55)

    # Надсилаємо стартове повідомлення
    send_telegram(
        TELEGRAM_TOKEN, CHAT_ID,
        "✅ <b>OLX Сповіщувач запущено!</b>\n"
        + "\n".join(f"• {c['name']}" for c in CATEGORIES)
        + f"\n\n🔄 Перевірка кожні {interval // 60} хв."
    )

    while True:
        log.info(f"Перевірка... ({datetime.now().strftime('%H:%M:%S')})")
        total_new = 0

        for category in CATEGORIES:
            listings = fetch_listings(category["url"], CONFIG["headers"])
            if not listings:
                log.warning(f"[{category['name']}] Оголошень не знайдено.")
                continue

            new_count = 0
            for ad in listings:
                if ad["id"] not in seen:
                    seen.add(ad["id"])
                    if not first_run:
                        msg = format_message(ad, category["name"])
                        ok = send_telegram(TELEGRAM_TOKEN, CHAT_ID, msg)
                        if ok:
                            new_count += 1
                            log.info(f"  ✉️  Надіслано: {ad['title'][:50]}")
                        # Невелика затримка між повідомленнями
                        time.sleep(0.5)

            if not first_run:
                log.info(f"[{category['name']}] знайдено {len(listings)}, нових: {new_count}")
            total_new += new_count

        if first_run:
            log.info(f"Перший запуск: збережено поточний стан. Нові з'являться при наступній перевірці.")
            first_run = False

        save_seen(seen_file, seen, CONFIG["max_seen"])
        log.info(f"Чекаємо {interval} сек. до наступної перевірки...\n")
        time.sleep(interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Зупинено користувачем.")
        
