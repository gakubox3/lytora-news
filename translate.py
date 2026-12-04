#!/usr/bin/env python3
"""LYTORA translate.py — 見出しの日本語訳（収集ワークフローの後で別ワークフローから実行）。

data/articles.json の見出しのうち、まだ日本語訳が無いものを Gemini で
まとめて翻訳し、data/translations.json に記事ID→日本語見出しで保存する。
サイト側は translate.js がこのファイルを読み、「日本語／原文」ボタンで
見出しを切り替える（articles.json 本体は書き換えない）。

設計方針:
- 既存ファイルのうち書き換えるのは data/ の生成物だけ。コードや設定は触らない。
- 翻訳するのは見出しだけ（概要は翻訳しない）。公開・投稿はしない。
- Gemini API キーが無い／API が失敗しても例外で落ちず、正常終了する。
- 依存は Python 標準ライブラリのみ。
- API 呼び出しは verify.py と合算で 1日最大 MAX_CALLS_PER_DAY 回に収める:
  drafts.json の api_usage を読み、今日の合計が上限に近い場合は実行しない。
  このスクリプトの使用分は drafts.json の api_usage にも加算する。
- 訳はキャッシュし、同じ記事は二度訳さない。記事が消えたら訳も消す。
"""

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
ARTICLES_FILE = BASE / "data" / "articles.json"
DRAFTS_FILE = BASE / "data" / "drafts.json"
TRANSLATIONS_FILE = BASE / "data" / "translations.json"

# ============================================================
# 調整用パラメータ（変えたいときはここだけ）
# ============================================================
DEFAULT_MODEL = "gemini-3.5-flash-lite"  # drafts.json に前回モデルがあればそちらを優先
MAX_CALLS_PER_RUN = 2          # このスクリプトが1回の実行で使う上限
MAX_CALLS_PER_DAY = 24         # verify.py と合算した1日の上限
RESERVE_FOR_VERIFY = 8         # 今日の使用量がこれを超えたら翻訳は休む（照合分を残す）
BATCH_SIZE = 50                # 1回の呼び出しで訳す見出しの数
GEMINI_TIMEOUT = 60            # API のタイムアウト（秒）

KANA_RE = re.compile(r"[぀-ヿ]")


def is_japanese(text):
    """見出しが既に日本語なら True（翻訳不要）。"""
    return bool(KANA_RE.search(text or ""))


def load_json(path, fallback):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return fallback


def read_usage():
    """今日の API 使用量（verify 合算）を drafts.json と translations.json の両方から読む。"""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    used = 0
    model = None
    for path in (DRAFTS_FILE, TRANSLATIONS_FILE):
        data = load_json(path, {})
        usage = data.get("api_usage", {}) if isinstance(data, dict) else {}
        if usage.get("date") == today:
            used = max(used, int(usage.get("calls", 0)))
        if usage.get("model"):
            model = usage["model"]
    return today, used, model


def add_usage(calls, model):
    """使った回数を drafts.json（あれば）と translations.json の両方に記録する。"""
    if calls <= 0:
        return
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for path in (DRAFTS_FILE, TRANSLATIONS_FILE):
        if not path.exists():
            continue
        data = load_json(path, None)
        if not isinstance(data, dict):
            continue
        usage = data.get("api_usage", {})
        if usage.get("date") != today:
            usage = {"date": today, "calls": 0}
        usage["calls"] = int(usage.get("calls", 0)) + calls
        if model:
            usage["model"] = model
        data["api_usage"] = usage
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def call_gemini_translate(api_key, model, titles):
    """見出しのリストを1回の呼び出しでまとめて翻訳する。

    戻り値: 入力と同じ長さの日本語見出しリスト。失敗したら None。
    """
    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(titles))
    prompt = (
        "次のニュース見出しを日本語に翻訳してください。"
        "固有名詞は一般的な日本語表記にし、事実を足したり変えたりしないこと。"
        "出力はJSON配列だけ（説明文やコードフェンスは付けない）。"
        "入力と同じ順番・同じ個数の文字列配列にすること。\n\n"
        + numbered
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        + model
        + ":generateContent"
    )
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=GEMINI_TIMEOUT) as response:
        payload = json.loads(response.read().decode("utf-8"))
    text = payload["candidates"][0]["content"]["parts"][0]["text"].strip()
    return parse_translations(text, len(titles))


def parse_translations(text, expected):
    """Gemini の応答テキストから翻訳リストを取り出す。個数が合わなければ None。"""
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text)
    result = json.loads(text)
    if not isinstance(result, list) or len(result) != expected:
        return None
    return [str(x)[:200] for x in result]


def main():
    if not ARTICLES_FILE.exists():
        print("articles.json が無いため、翻訳はスキップします。")
        return
    data = load_json(ARTICLES_FILE, {})
    articles = data.get("articles", [])
    if not articles:
        print("記事が0件のため、翻訳はスキップします。")
        return

    # キャッシュ読み込み＋掃除（今ある記事のIDだけ残す）
    old = load_json(TRANSLATIONS_FILE, {})
    cache = old.get("translations", {}) if isinstance(old, dict) else {}
    live_ids = {a.get("id") for a in articles if a.get("id")}
    cache = {k: v for k, v in cache.items() if k in live_ids and v}

    # 翻訳対象: IDがあり、未訳で、見出しが日本語でないもの
    # 優先（priority）→ 新しい順
    targets = [
        a
        for a in articles
        if a.get("id")
        and a["id"] not in cache
        and a.get("title")
        and not is_japanese(a["title"])
    ]
    targets.sort(key=lambda a: a.get("published_at") or "", reverse=True)
    targets.sort(key=lambda a: 0 if a.get("priority") else 1)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    today, used_today, last_model = read_usage()
    model = last_model or DEFAULT_MODEL

    calls_made = 0
    translated = 0
    if targets and api_key and used_today <= MAX_CALLS_PER_DAY - RESERVE_FOR_VERIFY:
        for start in range(0, len(targets), BATCH_SIZE):
            if calls_made >= MAX_CALLS_PER_RUN:
                break
            if used_today + calls_made >= MAX_CALLS_PER_DAY:
                break
            batch = targets[start : start + BATCH_SIZE]
            titles = [a["title"] for a in batch]
            try:
                result = call_gemini_translate(api_key, model, titles)
            except Exception as exc:
                calls_made += 1  # 失敗した呼び出しも回数に数える
                detail = str(exc)
                if isinstance(exc, urllib.error.HTTPError):
                    try:
                        detail += " / " + exc.read().decode("utf-8", "replace")
                    except Exception:
                        pass
                print(f"Gemini翻訳に失敗（今回はここまで）: {detail[:300]}")
                break
            calls_made += 1
            if result is None:
                print("翻訳結果の個数が合わなかったため、このバッチは保存しません。")
                continue
            for article, ja in zip(batch, result):
                if ja:
                    cache[article["id"]] = ja
                    translated += 1
    elif targets and not api_key:
        print("GEMINI_API_KEY が無いため、翻訳はスキップします。")

    add_usage(calls_made, model if calls_made else None)

    payload = {
        "project": "LYTORA",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "api_usage": {"date": today, "calls": used_today + calls_made, "model": model},
        "count": len(cache),
        "translations": cache,
    }
    TRANSLATIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
    TRANSLATIONS_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(
        f"Saved {len(cache)} headline translations "
        f"(new: {translated}, API calls this run: {calls_made}, "
        f"today total: {used_today + calls_made})."
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # 何があってもワークフローは止めない
        print(f"translate.py で予期しないエラー（無視して終了）: {str(exc)[:300]}")
