#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ثبت ساعتی قیمت دلار، طلا، سکه، تتر و یورو در یک سند گوگل.

منبع: پیش‌نمایش عمومی کانال‌های تلگرام (https://t.me/s/<channel>) — بدون نیاز به
حساب تلگرام، بدون سرور و بدون هزینه. اگر پیش‌نمایش وب در دسترس نبود، از پل RSS
(https://tg.i-c-a.su/rss/<channel>) استفاده می‌شود.

اجرا:
    python fetch_prices.py            # می‌خواند، در سند می‌نویسد و آرشیو می‌سازد
    python fetch_prices.py --dry-run  # فقط می‌خواند و بخش آماده را چاپ می‌کند
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

try:
    from zoneinfo import ZoneInfo

    TEHRAN = ZoneInfo("Asia/Tehran")
except Exception:  # noqa: BLE001 — بدون بستهٔ tzdata (ویندوز)
    TEHRAN = timezone(timedelta(hours=3, minutes=30), "Iran")

UTC = timezone.utc

# پستی که قدیمی‌تر از این باشد در سرتیتر «⚠ پست قدیمی» می‌گیرد
STALE_AFTER = timedelta(hours=2)

GOLD_CHANNEL = "se_pz"
EUR_CHANNEL = "eurPrice"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "fa,en;q=0.8",
}

ROOT = Path(__file__).resolve().parent
ARCHIVE = ROOT / "archive" / "prices.csv"

PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
ARABIC_DIGITS = "٠١٢٣٤٥٦٧٨٩"
DIGIT_MAP = {ord(p): str(i) for i, p in enumerate(PERSIAN_DIGITS)}
DIGIT_MAP.update({ord(a): str(i) for i, a in enumerate(ARABIC_DIGITS)})


# ---------------------------------------------------------------- helpers ---
def to_ascii_digits(text: str) -> str:
    return text.translate(DIGIT_MAP)


def to_persian_digits(text: str) -> str:
    return "".join(PERSIAN_DIGITS[int(ch)] if ch.isdigit() else ch for ch in text)


def num(value: str | None) -> str | None:
    """'۲۹۳,۵۰۰' -> '293,500' (comma kept for readability)."""
    if not value:
        return None
    value = to_ascii_digits(value).strip().replace("،", ",").replace("٬", ",")
    value = re.sub(r"[^\d.,]", "", value).strip(".,")
    return value or None


def jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Gregorian -> Jalali (the standard jalaali algorithm)."""
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        365 * gy
        + (gy2 + 3) // 4
        - (gy2 + 99) // 100
        + (gy2 + 399) // 400
        - 80
        + gd
        + g_d_m[gm - 1]
    )
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + days // 31
        jd = 1 + days % 31
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + (days - 186) % 30
    return jy, jm, jd


def jalali_label(dt: datetime) -> str:
    local = dt.astimezone(TEHRAN)
    jy, jm, jd = jalali(local.year, local.month, local.day)
    return f"{jy:04d}/{jm:02d}/{jd:02d}"


# ------------------------------------------------------------------ fetch ---
def _posts_from_html(html: str, channel: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    posts: list[dict] = []
    for wrap in soup.select("div.tgme_widget_message"):
        post_id = wrap.get("data-post", "")
        text_el = wrap.select_one(".tgme_widget_message_text")
        if not text_el:
            continue
        time_el = wrap.select_one("time[datetime]")
        raw_time = time_el.get("datetime") if time_el else None
        try:
            when = datetime.fromisoformat(raw_time) if raw_time else None
        except ValueError:
            when = None
        text = text_el.get_text("\n", strip=True)
        posts.append(
            {
                "id": post_id,
                "link": f"https://t.me/{post_id}" if post_id else "",
                "when": when,
                "text": text,
            }
        )
    return posts


def _posts_from_rss(xml_text: str, channel: str) -> list[dict]:
    from xml.etree import ElementTree as ET

    root = ET.fromstring(xml_text)
    posts = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        desc = (item.findtext("description") or "").strip()
        text = re.sub(r"<[^>]+>", "\n", desc)
        text = BeautifulSoup(text, "html.parser").get_text("\n", strip=True)
        when = None
        if pub:
            try:
                when = datetime.strptime(pub, "%a, %d %b %Y %H:%M:%S %z")
            except ValueError:
                when = None
        posts.append({"id": link, "link": link, "when": when, "text": text})
    return posts


def fetch_posts(channel: str) -> list[dict]:
    """Newest first. Tries the public web preview, then the RSS bridge."""
    errors = []
    url = f"https://t.me/s/{channel}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        if r.status_code == 200 and "tgme_widget_message" in r.text:
            posts = _posts_from_html(r.text, channel)
            if posts:
                return list(reversed(posts))
        errors.append(f"web preview HTTP {r.status_code}")
    except requests.RequestException as exc:
        errors.append(f"web preview: {exc}")

    for attempt in range(2):
        try:
            r = requests.get(
                f"https://tg.i-c-a.su/rss/{channel}", headers=HEADERS, timeout=40
            )
            if r.status_code == 200 and "<rss" in r.text:
                posts = _posts_from_rss(r.text, channel)
                if posts:
                    return posts
            errors.append(f"rss bridge HTTP {r.status_code}: {r.text[:120]}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"rss bridge: {exc}")
        time.sleep(5)
    raise RuntimeError(f"{channel}: " + " | ".join(errors))


# ---------------------------------------------------------------- parsing ---
def parse_gold_post(text: str) -> dict:
    flat = re.sub(r"\s+", " ", to_ascii_digits(text)).replace("\u200c", "")
    out: dict = {}

    # دلار فردایی تهران: خرید / فروش / معامله
    for m in re.finditer("دلار فردایی تهران|دلار تهران", flat):
        window = flat[m.end(): m.end() + 60]
        price = re.search(r"([\d][\d,]{2,})", window)
        if not price:
            continue
        label = re.search(r"(خرید|فروش|معامله)", window)
        if not label:
            continue
        key = {"خرید": "buy", "فروش": "sell", "معامله": "deal"}[label.group(1)]
        out.setdefault(key, price.group(1))

    def grab(pattern: str) -> str | None:
        m = re.search(pattern, flat)
        return num(m.group(1)) if m else None

    out["gold_gram"] = grab(r"#?طلا[_ ]?گرمی[^\d]{0,12}([\d,]+)")
    out["melted"] = grab(r"#?آبشده[^\d]{0,16}([\d,]+)")

    coin = re.search(r"سکه[^\d]{0,25}?([\d]{1,3}(?:,\d{3}){2,})", flat)
    if coin:
        out["coin"] = num(coin.group(1))
        around = flat[max(0, coin.start() - 30): coin.start()]
        if "حواله" in around:
            out["coin_label"] = "حواله"
        elif "فردایی" in around:
            out["coin_label"] = "فردایی"
        elif "نقدی" in around:
            out["coin_label"] = "نقدی"
        else:
            out["coin_label"] = ""

    out["ounce"] = grab(r"انس[^\d]{0,12}([\d.,]+)")
    out["silver"] = grab(r"نقره[^\d]{0,12}([\d.,]+)")
    out["usdt"] = grab(r"تتر[^\d]{0,12}([\d,]+)")
    return out


def parse_eur_post(text: str) -> str | None:
    flat = to_ascii_digits(text)
    m = re.search(r"([\d][\d,]{3,})", flat)
    return num(m.group(1)) if m else None


def euro_from_tgju() -> str | None:
    """یورو بازار آزاد از tgju، اگر کانال یورو در دسترس نبود (ریال -> تومان)."""
    try:
        r = requests.get(
            "https://call1.tgju.org/ajax.json",
            headers=HEADERS,
            timeout=25,
        )
        r.raise_for_status()
        rial = r.json()["current"]["price_eur"]["p"]
        toman = round(float(str(rial).replace(",", "")) / 10)
        return f"{toman:,}"
    except Exception:  # noqa: BLE001
        return None


def has_prices(parsed: dict) -> bool:
    return bool(parsed.get("buy") or parsed.get("gold_gram"))


# ------------------------------------------------------------------ build ---
def build_section(
    now_local: datetime, gold: dict, eur: str | None, source: dict, eur_note: str = ""
) -> tuple[str, str, str]:
    """متن ساده (بدون مارک‌داون) + آدرس و متن لینک منبع را برمی‌گرداند.

    فرمت‌دهی واقعی (Heading و لینک) بعداً در append_to_doc اعمال می‌شود.
    """
    clock = to_persian_digits(now_local.strftime("%H:%M"))

    when = source.get("when")
    post_clock, stale = "", False
    if when:
        post_local = when.astimezone(TEHRAN)
        post_clock = to_persian_digits(post_local.strftime("%H:%M"))
        stale = (now_local - post_local) > STALE_AFTER

    header = f"{jalali_label(now_local)} — ساعت {clock}"
    if post_clock:
        header += f" (پست ساعت {post_clock})"
    if stale:
        header += " ⚠ پست قدیمی"
    lines = [header, ""]

    dollar = []
    if gold.get("buy"):
        dollar.append(f"خرید {gold['buy']}")
    if gold.get("sell"):
        dollar.append(f"فروش {gold['sell']}")
    if gold.get("deal"):
        dollar.append(f"معامله {gold['deal']}")
    lines.append("- دلار فردایی تهران: " + (" · ".join(dollar) + " تومان" if dollar else "—"))

    lines.append(f"- طلای گرمی: {gold['gold_gram']} تومان" if gold.get("gold_gram") else "- طلای گرمی: —")
    lines.append(f"- آبشده نقدی: {gold['melted']} تومان" if gold.get("melted") else "- آبشده نقدی: —")

    if gold.get("coin"):
        label = f"{gold['coin_label']} " if gold.get("coin_label") else ""
        lines.append(f"- سکه: {label}{gold['coin']} تومان")
    else:
        lines.append("- سکه: —")

    market = []
    if gold.get("ounce"):
        market.append(f"انس جهانی {gold['ounce']} دلار")
    if gold.get("silver"):
        market.append(f"نقره {gold['silver']} دلار")
    lines.append("- " + " · ".join(market) if market else "- انس و نقره: —")

    lines.append(f"- تتر: {gold['usdt']} تومان" if gold.get("usdt") else "- تتر: —")

    if eur:
        lines.append(f"- یورو: {eur} تومان{eur_note}")
    else:
        lines.append("- یورو: در دسترس نبود")

    link = source.get("link", "")
    link_text = ""
    if link:
        link_text = f"{GOLD_CHANNEL} — پست ساعت {post_clock or '—'}"
        lines.append("")
        lines.append(f"منبع: {link_text}")

    return "\n".join(lines) + "\n", link, link_text


# ------------------------------------------------------------------ store ---
def google_service():
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        return None
    info = json.loads(raw)
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/documents"]
    )
    return build("docs", "v1", credentials=creds, cache_discovery=False)


def doc_text(doc: dict) -> str:
    chunks = []

    def walk(content):
        for el in content:
            if "paragraph" in el:
                for pe in el["paragraph"].get("elements", []):
                    chunks.append(pe.get("textRun", {}).get("content", ""))
            elif "table" in el:
                for row in el["table"].get("tableRows", []):
                    for cell in row.get("tableCells", []):
                        walk(cell.get("content", []))
            elif "tableOfContents" in el:
                walk(el["tableOfContents"].get("content", []))

    walk(doc.get("body", {}).get("content", []))
    return "".join(chunks)


def same_hour_already_in_doc(existing_text: str, header_line: str) -> bool:
    """اگر همان تاریخ و همان ساعت قبلاً ثبت شده باشد، اجرای دوباره را متوقف می‌کند."""
    normalized_existing = to_ascii_digits(existing_text)
    normalized_header = to_ascii_digits(header_line)
    match = re.match(
        r"^(\\d{4}/\\d{2}/\\d{2})\\s+—\\s+ساعت\\s+(\\d{2}):",
        normalized_header,
    )
    if not match:
        return header_line in existing_text

    date_part, hour_part = match.groups()
    pattern = (
        rf"^{re.escape(date_part)}\\s+—\\s+ساعت\\s+"
        rf"{re.escape(hour_part)}:"
    )
    return re.search(pattern, normalized_existing, flags=re.MULTILINE) is not None


def append_to_doc(section: str, header_line: str, link: str = "", link_text: str = "") -> str:
    service = google_service()
    if service is None:
        return "no-credentials"
    doc_id = os.environ.get("GOOGLE_DOC_ID", "").strip()
    if not doc_id:
        raise RuntimeError("GOOGLE_DOC_ID تنظیم نشده است.")

    doc = service.documents().get(documentId=doc_id).execute()
    if same_hour_already_in_doc(doc_text(doc), header_line):
        return "already-there"

    end_index = doc["body"]["content"][-1]["endIndex"] - 1
    text = "\n" + section
    start = end_index + 1                      # اولین کاراکتر بخش (بعد از \n ابتدایی)
    end = end_index + len(text)
    head_end = start + len(header_line) + 1    # شامل \n پایان سرتیتر

    requests_ = [
        {"insertText": {"location": {"index": end_index}, "text": text}},
        # پاک‌کردن استایل ارثی از بخش قبلی
        {
            "updateParagraphStyle": {
                "range": {"startIndex": start, "endIndex": end},
                "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                "fields": "namedStyleType",
            }
        },
        {
            "updateTextStyle": {
                "range": {"startIndex": start, "endIndex": end},
                "textStyle": {},
                "fields": "bold,link",
            }
        },
        # سرتیتر واقعی
        {
            "updateParagraphStyle": {
                "range": {"startIndex": start, "endIndex": head_end},
                "paragraphStyle": {"namedStyleType": "HEADING_3"},
                "fields": "namedStyleType",
            }
        },
    ]

    idx = text.find(link_text) if (link and link_text) else -1
    if idx >= 0:
        requests_.append(
            {
                "updateTextStyle": {
                    "range": {
                        "startIndex": end_index + idx,
                        "endIndex": end_index + idx + len(link_text),
                    },
                    "textStyle": {"link": {"url": link}},
                    "fields": "link",
                }
            }
        )

    service.documents().batchUpdate(
        documentId=doc_id, body={"requests": requests_}
    ).execute()
    return "written"


def save_archive(row: dict) -> None:
    ARCHIVE.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "run_local", "jalali_date", "time", "dollar_buy", "dollar_sell", "dollar_deal",
        "gold_gram", "melted", "coin", "coin_label", "ounce", "silver", "usdt", "eur", "source",
    ]
    new_file = not ARCHIVE.exists()
    with ARCHIVE.open("a", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        if new_file:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in fields})


# ------------------------------------------------------------------- main ---
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="فقط چاپ کن، جایی ننویس")
    args = ap.parse_args()

    now_local = datetime.now(TEHRAN)

    gold_source = None
    gold_prices: dict = {}
    gold_posts = fetch_posts(GOLD_CHANNEL)
    for post in gold_posts:
        parsed = parse_gold_post(post["text"])
        if has_prices(parsed):
            gold_prices, gold_source = parsed, post
            break
    if not gold_source:
        print("::error::هیچ پست قیمتی تازه‌ای در کانال طلا و دلار پیدا نشد.")
        return 1

    eur = None
    eur_note = ""
    eur_error = ""
    try:
        for post in fetch_posts(EUR_CHANNEL):
            value = parse_eur_post(post["text"])
            if value:
                eur = value
                break
        if eur is None:
            eur_error = "پست یورو خالی بود"
    except Exception as exc:  # noqa: BLE001
        eur_error = str(exc)
    if eur is None:
        eur = euro_from_tgju()
        if eur:
            eur_note = " (منبع جایگزین: tgju)"

    section, link, link_text = build_section(now_local, gold_prices, eur, gold_source, eur_note)
    header_line = section.splitlines()[0]
    print(section)
    if eur_error:
        print(f"::warning::یورو خوانده نشد: {eur_error}")

    if args.dry_run:
        return 0

    try:
        status = append_to_doc(section, header_line, link, link_text)
    except Exception as exc:  # noqa: BLE001
        print(f"::error::نوشتن در سند گوگل انجام نشد: {exc}")
        status = "failed"

    save_archive(
        {
            "run_local": now_local.strftime("%Y-%m-%d %H:%M"),
            "jalali_date": jalali_label(now_local),
            "time": now_local.strftime("%H:%M"),
            "dollar_buy": gold_prices.get("buy", ""),
            "dollar_sell": gold_prices.get("sell", ""),
            "dollar_deal": gold_prices.get("deal", ""),
            "gold_gram": gold_prices.get("gold_gram", ""),
            "melted": gold_prices.get("melted", ""),
            "coin": gold_prices.get("coin", ""),
            "coin_label": gold_prices.get("coin_label", ""),
            "ounce": gold_prices.get("ounce", ""),
            "silver": gold_prices.get("silver", ""),
            "usdt": gold_prices.get("usdt", ""),
            "eur": eur or "",
            "source": gold_source.get("link", ""),
        }
    )

    if status == "no-credentials":
        print(
            "::warning::سند به‌روزرسانی نشد: کلید گوگل (GOOGLE_SERVICE_ACCOUNT_JSON) "
            "در Secrets مخزن تنظیم نشده است. قیمت‌ها فقط در archive/prices.csv ذخیره شد."
        )
        summary = (
            "### سند به‌روزرسانی نشد\n"
            "کلید سرویس گوگل تنظیم نشده است. راه‌اندازی را در README ببین؛ "
            "تا آن موقع قیمت‌ها فقط در `archive/prices.csv` ذخیره می‌شوند.\n"
        )
    elif status == "already-there":
        print("این ساعت قبلاً در سند ثبت شده بود؛ دوباره نوشته نشد.")
        summary = "### این ساعت قبلاً ثبت شده بود\n"
    elif status == "written":
        print("بخش جدید در سند گوگل نوشته شد.")
        summary = "### ثبت شد\n" + header_line + "\n"
    else:
        return 1

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(summary + "\n" + section + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
