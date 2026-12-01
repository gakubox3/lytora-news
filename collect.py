#!/usr/bin/env python3
"""LYTORA RSS collector: strict publisher allowlist and age/adult-content screening.

Only article URLs on ALLOWED_DOMAINS (or their subdomains) are saved.
Uses Python standard library only; no pip install is required.

Revision (2026-11-29): priority-country support.
- Reads "priority_countries" from sources.json.
- Detects a priority country in each article's title/summary and fills
  the "country" field, setting "priority": true.
- Priority-country articles are placed first in the output
  (newest first within each group), so the front page can show
  minor-country news ahead of general world news.
Everything else (allowlist, screening, output fields) is unchanged.
"""

import hashlib
import html
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
SOURCES_FILE = BASE / "sources.json"
OUT = BASE / "data" / "articles.json"

# ============================================================
# 許可ドメイン一覧：追加・削除はここだけ編集してください。
# bbci.co.uk は BBC公式RSSフィードの配信ドメインです。
# ============================================================
ALLOWED_DOMAINS = [
    "reuters.com",
    "apnews.com",
    "bbc.com",
    "bbc.co.uk",           # BBC記事ページのドメイン（RSSのリンク先）
    "bbci.co.uk",          # BBC公式RSS配信ホスト
    "theguardian.com",
    "aljazeera.com",
    "europa.eu",
    "gov.uk",
    "government.se",
    "regjeringen.no",
    "government.nl",
    "latimes.com",
    "chron.com",
    "seattletimes.com",
    "startribune.com",
    "inquirer.com",
    "denverpost.com",
    "oregonlive.com",
    "stltoday.com",
    "cleveland.com",
    "tampabay.com",
    "nola.com",
    "reviewjournal.com",
    "staradvertiser.com",
    "adn.com",
    "sacbee.com",
    "sltrib.com",
    "kansascity.com",
    "nj.com",
    "masslive.com",
    "al.com",
    "syracuse.com",
    "mlive.com",
    "richmond.com",
    "tulsaworld.com",
    "omaha.com",
    "buffalonews.com",
    "postandcourier.com",
    "abqjournal.com",
    "statesman.com",
    "tucson.com",
    "bangordailynews.com",
    "vtdigger.org",
    "madison.com",
    "missoulian.com",
    "pilotonline.com",
    "trib.com",
    "inforum.com",
    "bismarcktribune.com",
    "arkansasonline.com",
    "pressherald.com",
]

# 年齢制限・アダルト・賭博関連の明示語句（URL/見出し/概要/本文を検査）
BLOCK_TERMS = [
    "18+", "18 plus", "over 18", "18 and over",
    "adults only", "adult content", "adult-only",
    "age restricted", "age-restricted", "age verification",
    "porn", "pornography", "xxx", "sexually explicit",
    "アダルト", "成人向け", "18歳以上", "年齢制限",
    "ギャンブル", "カジノ", "賭博", "ポルノ",
]

# 記事ページ本文の検査用：年齢制限・アダルト系のみ。
# 賭博系の語は広告・ナビ等にも出るため、ページ全体の検査には使わない
# （URL・見出し・概要の検査には引き続き BLOCK_TERMS 全部を使う）。
PAGE_BLOCK_TERMS = [
    "18+", "18 plus", "over 18", "18 and over",
    "adults only", "adult content", "adult-only",
    "age restricted", "age-restricted", "age verification",
    "porn", "pornography", "xxx", "sexually explicit",
    "アダルト", "成人向け", "18歳以上", "年齢制限", "ポルノ",
]

# ============================================================
# 優先国（マイナー国）の検出用キーワード。
# sources.json の priority_countries と対応させてください。
# 国名（英語・日本語）を見出し・概要から探します。
# ============================================================
COUNTRY_ALIASES = {
    "Namibia": ["Namibia", "ナミビア"],
    "Mongolia": ["Mongolia", "モンゴル"],
    "Moldova": ["Moldova", "モルドバ"],
    "Oman": ["Oman", "オマーン"],
    "Bhutan": ["Bhutan", "ブータン"],
    "Rwanda": ["Rwanda", "ルワンダ"],
    "Uruguay": ["Uruguay", "ウルグアイ"],
    "Fiji": ["Fiji", "フィジー"],
    "Senegal": ["Senegal", "セネガル"],
    "Laos": ["Laos", "ラオス"],
    "Botswana": ["Botswana", "ボツワナ"],
    "Georgia": ["Georgia", "ジョージア"],
    "Armenia": ["Armenia", "アルメニア"],
    "Kyrgyzstan": ["Kyrgyzstan", "キルギス"],
    "Tajikistan": ["Tajikistan", "タジキスタン"],
    "Papua New Guinea": ["Papua New Guinea", "パプアニューギニア"],
    "Paraguay": ["Paraguay", "パラグアイ"],
    "Suriname": ["Suriname", "スリナム"],
    "Mauritania": ["Mauritania", "モーリタニア"],
    "Timor-Leste": ["Timor-Leste", "Timor Leste", "East Timor", "東ティモール"],
    # --- 追加分（2026-11-29）：各地域のマイナー国 ---
    "Zambia": ["Zambia", "ザンビア"],
    "Zimbabwe": ["Zimbabwe", "ジンバブエ"],
    "Malawi": ["Malawi", "マラウイ"],
    "Mozambique": ["Mozambique", "モザンビーク"],
    "Angola": ["Angola", "アンゴラ"],
    "Uganda": ["Uganda", "ウガンダ"],
    "Cameroon": ["Cameroon", "カメルーン"],
    "Mali": ["Mali", "マリ"],
    "Niger": ["Niger", "ニジェール"],
    "Madagascar": ["Madagascar", "マダガスカル"],
    "Sierra Leone": ["Sierra Leone", "シエラレオネ"],
    "Nepal": ["Nepal", "ネパール"],
    "Sri Lanka": ["Sri Lanka", "スリランカ"],
    "Cambodia": ["Cambodia", "カンボジア"],
    "Maldives": ["Maldives", "モルディブ"],
    "Brunei": ["Brunei", "ブルネイ"],
    "Albania": ["Albania", "アルバニア"],
    "North Macedonia": ["North Macedonia", "北マケドニア"],
    "Montenegro": ["Montenegro", "モンテネグロ"],
    "Kosovo": ["Kosovo", "コソボ"],
    "Iceland": ["Iceland", "アイスランド"],
    "Estonia": ["Estonia", "エストニア"],
    "Latvia": ["Latvia", "ラトビア"],
    "Lithuania": ["Lithuania", "リトアニア"],
    "Malta": ["Malta", "マルタ"],
    "Bolivia": ["Bolivia", "ボリビア"],
    "Ecuador": ["Ecuador", "エクアドル"],
    "Guatemala": ["Guatemala", "グアテマラ"],
    "Honduras": ["Honduras", "ホンジュラス"],
    "Nicaragua": ["Nicaragua", "ニカラグア"],
    "Guyana": ["Guyana", "ガイアナ"],
    "Solomon Islands": ["Solomon Islands", "ソロモン諸島"],
    "Vanuatu": ["Vanuatu", "バヌアツ"],
    "Samoa": ["Samoa", "サモア"],
    "Tonga": ["Tonga", "トンガ"],
    "Palau": ["Palau", "パラオ"],
    "Yemen": ["Yemen", "イエメン"],
    "Jordan": ["Jordan", "ヨルダン"],
    "Lebanon": ["Lebanon", "レバノン"],
    "Uzbekistan": ["Uzbekistan", "ウズベキスタン"],
    "Azerbaijan": ["Azerbaijan", "アゼルバイジャン"],
}

USER_AGENT = "LYTORA-NewsCollector/1.0 (+https://github.com/gakubox3/lytora-news)"
TIMEOUT_SECONDS = 15
MAX_ARTICLE_BYTES = 350_000


def clean(value):
    value = html.unescape(value or "")
    value = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value)
    value = re.sub(r"(?s)<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def host_from_url(url):
    try:
        parsed = urllib.parse.urlparse((url or "").strip())
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            return None
        if parsed.username or parsed.password:
            return None
        host = parsed.hostname.rstrip(".").lower()
        try:
            ipaddress.ip_address(host)
            return None
        except ValueError:
            return host
    except (ValueError, TypeError):
        return None


def is_allowed_url(url):
    host = host_from_url(url)
    if not host:
        return False
    return any(host == domain or host.endswith("." + domain)
               for domain in ALLOWED_DOMAINS)


def contains_block_term(*values, terms=None):
    text = " ".join(str(v or "") for v in values).casefold()
    return any(term.casefold() in text for term in (terms or BLOCK_TERMS))


def detect_priority_country(priority_countries, *values):
    """Return the first priority country named in the given texts, else ""."""
    text = " ".join(str(v or "") for v in values)
    if not text:
        return ""
    for country in priority_countries:
        aliases = COUNTRY_ALIASES.get(country, [country])
        for alias in aliases:
            if alias.isascii():
                pattern = r"(?<![A-Za-z])" + re.escape(alias) + r"(?![A-Za-z])"
                if re.search(pattern, text, flags=re.IGNORECASE):
                    return country
            elif alias in text:
                return country
    return ""


def fetch(url, max_bytes=None):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, text/xml, text/html;q=0.9, */*;q=0.5",
        },
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        final_url = response.geturl()
        if not is_allowed_url(final_url):
            raise ValueError("Redirected to a domain outside ALLOWED_DOMAINS")
        content_type = response.headers.get("Content-Type", "").lower()
        data = response.read(max_bytes or 2_000_000)
        return final_url, content_type, data


def node_text(node, names):
    for name in names:
        element = node.find(name)
        if element is not None:
            if element.text:
                return clean(element.text)
            # Handle RSS description encoded as nested markup/CDATA.
            if list(element):
                return clean(ET.tostring(element, encoding="unicode"))
    return ""


def entry_link(item):
    link = node_text(item, ["link"])
    if link:
        return link
    atom_link = item.find("{http://www.w3.org/2005/Atom}link")
    if atom_link is not None:
        return atom_link.attrib.get("href", "")
    return ""


def parse_date(value):
    if not value:
        return ""
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        except Exception:
            return ""


def article_is_safe(url):
    """Fail closed: reject non-allowlisted, unreachable, or restricted pages."""
    if not is_allowed_url(url):
        return False, "Article URL is outside ALLOWED_DOMAINS"
    try:
        final_url, content_type, data = fetch(url, MAX_ARTICLE_BYTES)
        if not is_allowed_url(final_url):
            return False, "Article redirected outside ALLOWED_DOMAINS"
        if "html" not in content_type and not data.lstrip().lower().startswith(
            (b"<!doctype html", b"<html", b"<")
        ):
            return False, "Could not verify HTML age/restriction notices"
        page = data.decode("utf-8", errors="ignore")
        # スクリプト・スタイル内は検査対象から外す（'xxxxxxxxxxxx' のような
        # コード片が 'xxx' に誤反応するため）。表示される本文だけを検査する。
        visible_page = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page)
        page_text = clean(visible_page)
        if contains_block_term(final_url, visible_page, page_text, terms=PAGE_BLOCK_TERMS):
            return False, "Age-restricted/adult-content keyword detected"
        return True, ""
    except Exception as exc:
        return False, "Could not verify article page: " + str(exc)[:160]


RETENTION_DAYS = 3
MAX_ARTICLES = 400
MAX_ITEMS_PER_FEED = 12  # 1フィードあたり先頭12件まで（新しい順前提）。物量の多い大手紙フィードで実行時間が膨らむのを防ぐ。
CAP_US = 150  # アメリカ地方紙の上限
CAP_OTHER = 250  # それ以外（世界＋優先国）の上限。優先国の記事は上限内でも優先的に残す。


def merge_recent(new_articles, out_path, days=RETENTION_DAYS, cap_us=CAP_US, cap_other=CAP_OTHER):
    """Merge freshly collected articles with recent ones from the last run.

    An older article is kept while its collected_at is within `days` days,
    so the site covers the last few days instead of only the current feed
    snapshot. Fresh copies win on URL duplicates. Caps are split by group:
    US regional papers (region == "アメリカ") are capped at `cap_us`, all
    other articles at `cap_other`, and within the other group priority-
    country articles are kept first so they are not crowded out.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    merged = {}
    if out_path.exists():
        try:
            old = json.loads(out_path.read_text(encoding="utf-8"))
            for article in old.get("articles", []):
                try:
                    collected = datetime.fromisoformat(article.get("collected_at", ""))
                except (TypeError, ValueError):
                    continue
                if collected >= cutoff and article.get("url"):
                    merged[article["url"]] = article
        except Exception:
            pass
    for article in new_articles:
        merged[article["url"]] = article
    result = sorted(
        merged.values(),
        key=lambda a: a.get("published_at") or "",
        reverse=True,
    )
    us = [a for a in result if a.get("region") == "アメリカ"][:cap_us]
    others_all = [a for a in result if a.get("region") != "アメリカ"]
    others = sorted(others_all, key=lambda a: 0 if a.get("priority") else 1)[:cap_other]
    return sorted(
        us + others,
        key=lambda a: a.get("published_at") or "",
        reverse=True,
    )


def main():
    if not SOURCES_FILE.exists():
        raise FileNotFoundError("sources.json not found")
    config = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    feeds = config.get("regional_feeds", [])
    priority_countries = [str(c).strip() for c in config.get("priority_countries", []) if str(c).strip()]
    all_articles = []
    errors = []
    seen = set()

    for feed in feeds:
        feed_url = str(feed.get("url", "")).strip()
        source_name = str(feed.get("name", "Unknown source"))
        if not is_allowed_url(feed_url):
            errors.append({
                "source": source_name,
                "error": "Feed domain is not in ALLOWED_DOMAINS",
            })
            continue

        try:
            final_feed_url, _, raw = fetch(feed_url)
            root = ET.fromstring(raw)
            items = root.findall(".//item")
            if not items:
                ns = {"a": "http://www.w3.org/2005/Atom"}
                items = root.findall(".//a:entry", ns)

            for item in items[:MAX_ITEMS_PER_FEED]:
                title = node_text(item, [
                    "title", "{http://www.w3.org/2005/Atom}title"
                ])
                summary = node_text(item, [
                    "description",
                    "{http://www.w3.org/2005/Atom}summary",
                    "{http://www.w3.org/2005/Atom}content",
                ])[:700]
                link = entry_link(item).strip()
                if not title or not link:
                    continue
                if not is_allowed_url(link):
                    continue
                if contains_block_term(link, title, summary):
                    continue

                safe, reason = article_is_safe(link)
                if not safe:
                    continue

                canonical = urllib.parse.urldefrag(link)[0]
                if canonical in seen:
                    continue
                seen.add(canonical)

                pub = node_text(item, [
                    "pubDate", "published", "updated",
                    "{http://www.w3.org/2005/Atom}published",
                    "{http://www.w3.org/2005/Atom}updated",
                ])

                country = str(feed.get("country", "")).strip()
                if not country:
                    country = detect_priority_country(priority_countries, title, summary)
                is_priority = country in priority_countries

                all_articles.append({
                    "id": hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16],
                    "title": title,
                    "summary": summary,
                    "url": canonical,
                    "source": source_name,
                    "publisher": source_name,
                    "region": str(feed.get("region", "")),
                    "country": country,
                    "priority": is_priority,
                    "published_at": parse_date(pub),
                    "collected_at": datetime.now(timezone.utc).isoformat(),
                })

        except Exception as exc:
            errors.append({
                "source": source_name,
                "error": str(exc)[:200],
            })

    # Keep recent articles from the previous run (last few days).
    all_articles = merge_recent(all_articles, OUT)

    # Newest first, then a stable pass so priority-country articles lead.
    all_articles.sort(
        key=lambda article: article["published_at"] or "",
        reverse=True,
    )
    all_articles.sort(key=lambda article: 0 if article["priority"] else 1)

    priority_count = sum(1 for article in all_articles if article["priority"])

    payload = {
        "project": "LYTORA",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(all_articles),
        "priority_count": priority_count,
        "articles": all_articles,
        "source_errors": errors,
        "notice": (
            "許可ドメインのRSSから見出し・短い概要・リンクを取得しています。"
            "年齢制限・アダルト関連の語句を検査し、確認できないページは除外します。"
            "記事本文の転載ではありません。公開前に編集確認してください。"
        ),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {len(all_articles)} allowlisted articles "
          f"({priority_count} priority-country); {len(errors)} feed errors.")


if __name__ == "__main__":
    main()
