#!/usr/bin/env python3
"""LYTORA RSS collector: strict publisher allowlist and age/adult-content screening.

Only article URLs on ALLOWED_DOMAINS (or their subdomains) are saved.
Uses Python standard library only; no pip install is required.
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
from datetime import datetime, timezone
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
    "bbci.co.uk",          # BBC公式RSS配信ホスト
    "theguardian.com",
    "aljazeera.com",
    "europa.eu",
    "gov.uk",
    "government.se",
    "regjeringen.no",
    "government.nl",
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


def contains_block_term(*values):
    text = " ".join(str(v or "") for v in values).casefold()
    return any(term.casefold() in text for term in BLOCK_TERMS)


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
        # Check metadata and visible page text. Do not execute page scripts.
        page_text = clean(page)
        if contains_block_term(final_url, page, page_text):
            return False, "Age-restricted/adult-content keyword detected"
        return True, ""
    except Exception as exc:
        return False, "Could not verify article page: " + str(exc)[:160]


def main():
    if not SOURCES_FILE.exists():
        raise FileNotFoundError("sources.json not found")
    config = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    feeds = config.get("regional_feeds", [])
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

            for item in items:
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
                all_articles.append({
                    "id": hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16],
                    "title": title,
                    "summary": summary,
                    "url": canonical,
                    "source": source_name,
                    "publisher": source_name,
                    "region": str(feed.get("region", "")),
                    "country": str(feed.get("country", "")),
                    "published_at": parse_date(pub),
                    "collected_at": datetime.now(timezone.utc).isoformat(),
                })

        except Exception as exc:
            errors.append({
                "source": source_name,
                "error": str(exc)[:200],
            })

    all_articles.sort(
        key=lambda article: article["published_at"] or "",
        reverse=True,
    )
    payload = {
        "project": "LYTORA",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(all_articles),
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
    print(f"Saved {len(all_articles)} allowlisted articles; {len(errors)} feed errors.")


if __name__ == "__main__":
    main()
