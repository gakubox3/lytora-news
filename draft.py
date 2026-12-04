#!/usr/bin/env python3
"""LYTORA draft.py — 確かめカードから「記事の型」の下書きを自動生成する。

data/drafts.json の AI照合済みカードのうち上位のものについて、Gemini で
「型」の下書き（事実と構成だけ。意見・感想・熱は入れない）を作り、
data/article-drafts.json に貯める。サイト側は drafts.js が
「記事の下書き」タブに表示する。公開はしない（仕上げと公開は書き手の仕事）。

設計方針:
- 自動生成は「型」まで。事実にないことは書かせない。
- Gemini API キーが無い／API が失敗しても例外で落ちず、正常終了する。
- 依存は Python 標準ライブラリのみ。
- API 呼び出しは verify.py・translate.py と合算で 1日最大
  MAX_CALLS_PER_DAY 回に収める（drafts.json の api_usage で共有）。
  下書きは後順位なので、その日の使用量が多いときは自動で休む。
- 生成済みカードはキャッシュし、同じカードは二度生成しない。
"""

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
DRAFTS_FILE = BASE / "data" / "drafts.json"
TRANSLATIONS_FILE = BASE / "data" / "translations.json"
ARTICLE_DRAFTS_FILE = BASE / "data" / "article-drafts.json"

# ============================================================
# 調整用パラメータ（変えたいときはここだけ）
# ============================================================
DEFAULT_MODEL = "gemini-3.5-flash-lite"  # drafts.json に前回モデルがあればそちらを優先
MAX_CALLS_PER_RUN = 2          # このスクリプトが1回の実行で使う上限
MAX_DRAFTS_PER_DAY = 3         # 1日に作る下書きの上限
MAX_CALLS_PER_DAY = 24         # verify・translate と合算した1日の上限
START_IF_USED_UNDER = 17       # 今日の使用量がこれ未満のときだけ始める
KEEP_DRAFTS = 30               # article-drafts.json に残す下書きの上限
GEMINI_TIMEOUT = 60            # API のタイムアウト（秒）


def load_json(path, fallback):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return fallback


def read_usage():
    """今日の API 使用量（全スクリプト合算）を各ファイルの api_usage から読む。"""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    used = 0
    model = None
    for path in (DRAFTS_FILE, TRANSLATIONS_FILE, ARTICLE_DRAFTS_FILE):
        data = load_json(path, {})
        usage = data.get("api_usage", {}) if isinstance(data, dict) else {}
        if usage.get("date") == today:
            used = max(used, int(usage.get("calls", 0)))
        if usage.get("model"):
            model = usage["model"]
    return today, used, model


def add_usage(calls, model):
    """使った回数を drafts.json と article-drafts.json の api_usage に記録する。"""
    if calls <= 0:
        return
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for path in (DRAFTS_FILE, ARTICLE_DRAFTS_FILE):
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


def call_gemini_draft(api_key, model, card):
    """1枚の確かめカードから「型」の下書きを1回の呼び出しで生成する。

    戻り値: dict（title / body）。失敗したら None。
    """
    check = card.get("check", {}) or {}
    lines = [
        "見出し案: " + (card.get("headline_ja") or card.get("title", "")),
        "要約: " + (card.get("summary_ja") or ""),
        "各社で一致している点:",
    ]
    lines += ["- " + x for x in check.get("agreed", [])]
    lines.append("食い違い:")
    lines += ["- " + x for x in check.get("discrepancies", [])]
    lines.append("まだ確認できていない点:")
    lines += ["- " + x for x in check.get("unconfirmed", [])]
    lines.append("報道した媒体: " + "、".join(
        s.get("source", "") for s in card.get("sources", [])
    ))
    prompt = (
        "あなたはニュース記事の「型」を作る助手です。以下の素材（複数メディアの照合結果）だけを使い、"
        "日本語の記事の下書きを作ってください。\n\n"
        + "\n".join(lines)
        + "\n\n条件:\n"
        "- 素材にない事実を足さない。数字・固有名詞は素材の通りに。\n"
        "- 意見・感想・評価は書かない（書き手が後から入れる）。やさしい言葉で、事実を順に並べる。\n"
        "- 構成: タイトル1行／導入2〜3文／本文は見出し2〜3個と各2〜4文／最後に"
        "「日本の暮らしへの跳ね返り」という見出しで、素材から言える範囲の事実だけを書く"
        "（言えることがなければ「素材内に関連情報なし」とだけ書く）。\n"
        "- 全体で700字程度。\n"
        "出力はJSONだけ（説明文やコードフェンスは付けない）:\n"
        '{"title": "タイトル", "body": "本文全体（見出しは「## 」で始め、改行は\\n）"}'
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.3,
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
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text)
    result = json.loads(text)
    title = str(result.get("title", ""))[:120]
    body_text = str(result.get("body", ""))[:4000]
    if not title or not body_text:
        return None
    return {"title": title, "body": body_text}


def main():
    cards_data = load_json(DRAFTS_FILE, {})
    cards = cards_data.get("drafts", [])
    if not cards:
        print("確かめカードが無いため、下書き生成はスキップします。")
        return

    old = load_json(ARTICLE_DRAFTS_FILE, {})
    made = old.get("drafts", []) if isinstance(old, dict) else []
    made_ids = {d.get("card_id") for d in made}

    today, used_today, last_model = read_usage()
    model = last_model or DEFAULT_MODEL
    made_today = sum(
        1 for d in made if (d.get("created_at") or "").startswith(today)
    )

    # 対象: AI照合済みで、まだ下書きが無いカード
    # 優先（priority）→ ソース数の多い順 → 新しい順
    targets = [
        c
        for c in cards
        if c.get("check_status") == "gemini"
        and c.get("signature")
        and c["signature"] not in made_ids
        and (c.get("headline_ja") or c.get("title"))
    ]
    targets.sort(key=lambda c: c.get("latest_at") or "", reverse=True)
    targets.sort(key=lambda c: -(c.get("source_count") or 0))
    targets.sort(key=lambda c: 0 if c.get("priority") else 1)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    calls_made = 0
    created = 0
    if (
        targets
        and api_key
        and used_today < START_IF_USED_UNDER
        and made_today < MAX_DRAFTS_PER_DAY
    ):
        for card in targets:
            if calls_made >= MAX_CALLS_PER_RUN:
                break
            if made_today + created >= MAX_DRAFTS_PER_DAY:
                break
            if used_today + calls_made >= MAX_CALLS_PER_DAY:
                break
            try:
                result = call_gemini_draft(api_key, model, card)
            except Exception as exc:
                calls_made += 1  # 失敗した呼び出しも回数に数える
                detail = str(exc)
                if isinstance(exc, urllib.error.HTTPError):
                    try:
                        detail += " / " + exc.read().decode("utf-8", "replace")
                    except Exception:
                        pass
                print(f"Gemini下書き生成に失敗（今回はここまで）: {detail[:300]}")
                break
            calls_made += 1
            if result is None:
                print("下書きの形式が合わなかったため、このカードは保存しません。")
                continue
            made.append(
                {
                    "card_id": card["signature"],
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "card_headline": card.get("headline_ja") or card.get("title", ""),
                    "countries": card.get("countries", []),
                    "title": result["title"],
                    "body": result["body"],
                }
            )
            created += 1
    elif targets and not api_key:
        print("GEMINI_API_KEY が無いため、下書き生成はスキップします。")

    add_usage(calls_made, model if calls_made else None)

    made.sort(key=lambda d: d.get("created_at") or "", reverse=True)
    payload = {
        "project": "LYTORA",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "api_usage": {
            "date": today,
            "calls": used_today + calls_made,
            "model": model,
        },
        "count": len(made[:KEEP_DRAFTS]),
        "drafts": made[:KEEP_DRAFTS],
        "notice": (
            "これは自動生成した「型」の下書きです。事実と構成だけで、"
            "意見や感想は入っていません。仕上げと公開は書き手が行ってください。"
        ),
    }
    ARTICLE_DRAFTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    ARTICLE_DRAFTS_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"Saved {payload['count']} article drafts "
        f"(new: {created}, API calls this run: {calls_made}, "
        f"today total: {used_today + calls_made})."
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # 何があってもワークフローは止めない
        print(f"draft.py で予期しないエラー（無視して終了）: {str(exc)[:300]}")
