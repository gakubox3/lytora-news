#!/usr/bin/env python3
"""LYTORA verify.py — 「確かめ」と下書き生成（collect.py の後段）。

collect.py が作った data/articles.json を読み、同じ出来事の記事を
クラスタにまとめ、複数ソースの照合結果と日本語の下書きを
data/drafts.json に書き出す。

設計方針:
- 公開はしない。下書きまで。
- 「真実である」とは断言しない。示すのは確認の度合いだけ。
- Gemini API キー（環境変数 GEMINI_API_KEY）が無い、または API が
  失敗しても、このスクリプトは例外で落ちず、ルール判定だけの
  カードを出して正常終了する（既存の収集・表示には一切影響しない）。
- 依存は Python 標準ライブラリのみ（collect.py と同じ）。
- API 呼び出しは無料枠に収まるよう制限する:
  1回の実行で最大 MAX_CALLS_PER_RUN 回、1日最大 MAX_CALLS_PER_DAY 回。
  照合済みクラスタは drafts.json にキャッシュし、同じ内容では再呼び出ししない。
"""

import hashlib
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

# ============================================================
# 調整用パラメータ（変えたいときはここだけ）
# ============================================================
GEMINI_MODEL = "gemini-2.5-flash"  # 無料枠のある Flash 系モデル。使えなくなったらここを差し替え。（2026-12-02: gemini-2.0-flash は新規キーで 404 になったため変更）
MAX_CALLS_PER_RUN = 8               # 1回の実行での API 呼び出し上限
MAX_CALLS_PER_DAY = 24              # 1日あたりの API 呼び出し上限（無料枠の安全圏）
MAX_DRAFTS = 60                     # drafts.json に載せるカードの上限
CLUSTER_WINDOW_HOURS = 72           # 同じ出来事とみなす公開時刻の幅（収集の保持期間に合わせる）
GEMINI_TIMEOUT = 30                 # API のタイムアウト（秒）

# 一次情報（政府・公的機関）とみなすドメイン。
# ホスト名に ".gov" を含む場合も一次情報として扱う。
PRIMARY_DOMAINS = [
    "gov.uk",
    "europa.eu",
    "government.se",
    "regjeringen.no",
    "government.nl",
    "whitehouse.gov",
    "state.gov",
    "un.org",
    "who.int",
    "worldbank.org",
    "imf.org",
]

# タイトル類似度の計算で無視する英語の一般語（冠詞・前置詞・報道の常套語）
STOPWORDS = {
    "the", "a", "an", "of", "to", "in", "on", "at", "for", "and", "or",
    "is", "are", "was", "were", "be", "been", "with", "by", "from", "as",
    "it", "its", "this", "that", "after", "before", "over", "under",
    "says", "said", "say", "new", "news", "live", "update", "updates",
    "updated", "video", "watch", "amid", "could", "would", "will",
    "has", "have", "had", "not", "but", "one", "two", "first",
}


# ============================================================
# クラスタリング（決定的・AI不要）
# ============================================================
def title_tokens(title):
    """見出しを比較用トークンの集合にする。数字トークンは特徴として残す。"""
    text = re.sub(r"[^a-z0-9]+", " ", (title or "").lower())
    tokens = set()
    for tok in text.split():
        if tok.isdigit():
            if len(tok) >= 2:  # 2桁以上の数字は出来事の特徴になりやすい
                tokens.add(tok)
        elif len(tok) >= 3 and tok not in STOPWORDS:
            tokens.add(tok)
    return tokens


def parse_dt(value):
    try:
        dt = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def similar(tokens_a, tokens_b):
    """見出しトークンの Jaccard 類似度で同じ出来事かどうかを判定する。"""
    if not tokens_a or not tokens_b:
        return False
    inter = tokens_a & tokens_b
    if len(inter) < 2:
        return False
    jaccard = len(inter) / len(tokens_a | tokens_b)
    if jaccard >= 0.34:
        return True
    # 数字（金額・回数・日付など特徴的な数字）を共有する場合は緩めに判定
    shared_numbers = {t for t in inter if t.isdigit()}
    return bool(shared_numbers) and jaccard >= 0.25


def cluster_articles(articles):
    """Union-Find で記事を「同じ出来事」クラスタにまとめる。"""
    n = len(articles)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    tokens = [title_tokens(a.get("title", "")) for a in articles]
    times = [parse_dt(a.get("published_at") or a.get("collected_at")) for a in articles]
    window_seconds = CLUSTER_WINDOW_HOURS * 3600

    for i in range(n):
        for j in range(i + 1, n):
            if times[i] and times[j]:
                if abs((times[i] - times[j]).total_seconds()) > window_seconds:
                    continue
            if similar(tokens[i], tokens[j]):
                union(i, j)

    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(articles[i])
    return list(groups.values())


def is_primary_source(url):
    """記事URLが政府・公的機関の一次情報かどうか。"""
    host = re.sub(r"^https?://", "", url or "").split("/")[0].lower()
    if ".gov" in host or host.endswith(".gov"):
        return True
    return any(host == d or host.endswith("." + d) for d in PRIMARY_DOMAINS)


def rule_labels(members):
    """AIなしで決められるラベル。確認の度合いだけを示す。"""
    labels = []
    sources = {m.get("source", "") for m in members}
    if len(sources) >= 2:
        labels.append("複数社一致")
    else:
        labels.append("単独報道")
    if any(is_primary_source(m.get("url", "")) for m in members):
        labels.append("一次情報あり")
    return labels


def cluster_signature(members):
    ids = sorted(m.get("id", "") for m in members)
    return hashlib.sha256("|".join(ids).encode("utf-8")).hexdigest()[:16]


# ============================================================
# Gemini API（公式 REST: generateContent、キーは x-goog-api-key ヘッダー）
# ============================================================
def test_model(api_key, model):
    """最小のリクエストで、そのモデルが実際に使えるか試す。使えたら True。"""
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        + model
        + ":generateContent"
    )
    body = {
        "contents": [{"parts": [{"text": "OKとだけ答えてください。"}]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 8},
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=GEMINI_TIMEOUT) as response:
            json.loads(response.read().decode("utf-8"))
        print(f"モデル {model} が使えました。")
        return True
    except urllib.error.HTTPError as exc:
        body_txt = ""
        try:
            body_txt = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        print(f"モデル {model} は使えませんでした: HTTP {exc.code}: {body_txt[:200]}")
        return False
    except Exception as exc:
        print(f"モデル {model} の確認でエラー: {str(exc)[:200]}")
        return False


def probe_model(api_key, last_model, calls_left_run, calls_left_day):
    """キーで使えるモデルを探し、(モデル名, 使った呼び出し回数) を返す。

    一覧の取得で1回、候補モデルの実地テストで最大4回まで使う。
    見つからなければ (None, 使った回数)。
    """
    used = 0
    url = "https://generativelanguage.googleapis.com/v1beta/models"
    request = urllib.request.Request(
        url, headers={"x-goog-api-key": api_key}, method="GET"
    )
    try:
        with urllib.request.urlopen(request, timeout=GEMINI_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        used += 1
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        print(f"モデル確認に失敗: HTTP {exc.code}: {body[:400]}")
        return None, used
    except Exception as exc:
        used += 1
        print(f"モデル確認に失敗: {str(exc)[:200]}")
        return None, used
    used += 1
    usable = []
    for m in payload.get("models", []):
        methods = m.get("supportedGenerationMethods", [])
        if "generateContent" in methods:
            usable.append(m.get("name", "").replace("models/", ""))
    print("利用可能なモデル: " + ", ".join(usable)[:300])
    preferred = [
        "gemini-3.5-flash-lite",  # 新規ユーザー向けに Google が案内する現行モデル
        "gemini-flash-lite-latest",
        "gemini-flash-latest",
        "gemini-2.5-flash-lite",
        "gemini-3-flash-preview",
        "gemini-2.5-flash",
        "gemini-2.0-flash",
    ]
    candidates = []
    if last_model:
        candidates.append(last_model)
    for name in preferred:
        if name in usable and name not in candidates:
            candidates.append(name)
    for name in usable:
        if "flash" in name and name not in candidates:
            candidates.append(name)
    budget = min(calls_left_run, calls_left_day)
    tests = 0
    for name in candidates:
        if tests >= 4 or budget - used < 2:
            break
        tests += 1
        used += 1
        if test_model(api_key, name):
            return name, used
    print("実際に使えるモデルが見つかりませんでした。")
    return None, used


def call_gemini(api_key, model, members):
    """1クラスタ分の照合＋下書き生成を1回の呼び出しで行う。

    戻り値: dict（headline_ja / summary_ja / agreed / discrepancies /
    unconfirmed）。失敗したら None。
    """
    lines = []
    for m in members:
        lines.append(
            "- 媒体: {src}\n  見出し: {title}\n  概要: {summary}\n  公開: {date}\n  URL: {url}".format(
                src=m.get("source", ""),
                title=m.get("title", ""),
                summary=(m.get("summary", "") or "")[:400],
                date=m.get("published_at", ""),
                url=m.get("url", ""),
            )
        )
    prompt = (
        "あなたはニュース照合アシスタントです。以下は同じ出来事を報じた複数メディアの見出しと概要です。\n\n"
        + "\n".join(lines)
        + "\n\n次のJSONだけを出力してください（説明文やコードフェンスは付けない）。\n"
        "{\n"
        '  "headline_ja": "日本語の見出し案（入力にない事実を足さない）",\n'
        '  "summary_ja": "何が起きたかの日本語要約3〜5文（入力にない事実を足さない）",\n'
        '  "agreed": ["各社で一致している点", "..."],\n'
        '  "discrepancies": ["食い違い（数字・日時・固有名詞・発言の差）。なければ空配列"],\n'
        '  "unconfirmed": ["まだ確認できていない点", "..."]\n'
        "}\n"
        "注意: 「真実である」「事実と確認された」のような断言は使わないこと。"
        "あくまで報道同士の照合結果として書くこと。"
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
    text = payload["candidates"][0]["content"]["parts"][0]["text"]
    text = text.strip()
    if text.startswith("```"):  # 念のためコードフェンスを外す
        text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text)
    result = json.loads(text)
    return {
        "headline_ja": str(result.get("headline_ja", ""))[:120],
        "summary_ja": str(result.get("summary_ja", ""))[:1200],
        "agreed": [str(x)[:300] for x in result.get("agreed", [])][:8],
        "discrepancies": [str(x)[:300] for x in result.get("discrepancies", [])][:8],
        "unconfirmed": [str(x)[:300] for x in result.get("unconfirmed", [])][:8],
    }


# ============================================================
# メイン
# ============================================================
def load_previous():
    """前回の drafts.json からキャッシュ（照合済み結果）と当日のAPI使用回数を読む。"""
    cache = {}
    usage = {"date": "", "calls": 0}
    if DRAFTS_FILE.exists():
        try:
            old = json.loads(DRAFTS_FILE.read_text(encoding="utf-8"))
            for d in old.get("drafts", []):
                if d.get("signature") and d.get("check_status") == "gemini":
                    cache[d["signature"]] = d
            usage = old.get("api_usage", usage)
        except Exception:
            pass
    return cache, usage


def main():
    if not ARTICLES_FILE.exists():
        print("articles.json が無いため、確かめはスキップします（収集は通常通り）。")
        return
    data = json.loads(ARTICLES_FILE.read_text(encoding="utf-8"))
    articles = data.get("articles", [])
    if not articles:
        print("記事が0件のため、確かめはスキップします。")
        return

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    cache, usage = load_previous()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if usage.get("date") != today:
        usage = {"date": today, "calls": 0}
    calls_left_run = MAX_CALLS_PER_RUN
    calls_left_day = max(0, MAX_CALLS_PER_DAY - int(usage.get("calls", 0)))

    # キーが実際に使えるモデルを先に確認する（確認の呼び出しも回数に数える）
    active_model = None
    if api_key and calls_left_run > 0 and calls_left_day > 0:
        active_model, probe_used = probe_model(
            api_key, usage.get("model"), calls_left_run, calls_left_day
        )
        calls_left_run -= probe_used
        calls_left_day -= probe_used
        usage["calls"] = int(usage.get("calls", 0)) + probe_used
        if active_model:
            usage["model"] = active_model

    clusters = cluster_articles(articles)

    # カード化する対象: 複数ソースのクラスタ＋優先国の単独クラスタ
    targets = []
    for members in clusters:
        sources = {m.get("source", "") for m in members}
        has_priority = any(m.get("priority") for m in members)
        if len(sources) >= 2 or has_priority:
            targets.append(members)

    # 表示・API割当ての優先順: 優先国 → ソース数の多い順 → 新しい順
    # （Pythonの安定ソートを優先度の低いキーから順に適用する）
    targets.sort(key=lambda ms: max((m.get("published_at") or "") for m in ms), reverse=True)
    targets.sort(key=lambda ms: -len({m.get("source", "") for m in ms}))
    targets.sort(key=lambda ms: 0 if any(m.get("priority") for m in ms) else 1)

    drafts = []
    api_calls_made = 0
    for members in targets[:MAX_DRAFTS]:
        members_sorted = sorted(
            members, key=lambda m: m.get("published_at") or "", reverse=True
        )
        signature = cluster_signature(members_sorted)
        labels = rule_labels(members_sorted)
        representative = members_sorted[0]

        draft = {
            "id": signature,
            "signature": signature,
            "labels": labels,
            "check_status": "rule",  # rule=ルール判定のみ / gemini=AI照合済み
            "headline_ja": "",
            "summary_ja": "",
            "check": {"agreed": [], "discrepancies": [], "unconfirmed": []},
            "title": representative.get("title", ""),
            "source_count": len({m.get("source", "") for m in members_sorted}),
            "regions": sorted({m.get("region", "") for m in members_sorted if m.get("region")}),
            "countries": sorted({m.get("country", "") for m in members_sorted if m.get("country")}),
            "priority": any(m.get("priority") for m in members_sorted),
            "latest_at": representative.get("published_at", ""),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "sources": [
                {
                    "source": m.get("source", ""),
                    "title": m.get("title", ""),
                    "url": m.get("url", ""),
                    "published_at": m.get("published_at", ""),
                }
                for m in members_sorted
            ],
        }

        cached = cache.get(signature)
        if cached:
            # 同じクラスタは前回の照合結果を使い回す（APIを呼ばない）
            draft["check_status"] = "gemini"
            draft["headline_ja"] = cached.get("headline_ja", "")
            draft["summary_ja"] = cached.get("summary_ja", "")
            draft["check"] = cached.get("check", draft["check"])
            if "食い違いあり" in cached.get("labels", []):
                draft["labels"] = labels + ["食い違いあり"]
        elif api_key and active_model and calls_left_run > 0 and calls_left_day > 0:
            try:
                result = call_gemini(api_key, active_model, members_sorted)
                calls_left_run -= 1
                calls_left_day -= 1
                api_calls_made += 1
                usage["calls"] = int(usage.get("calls", 0)) + 1
                if result:
                    draft["check_status"] = "gemini"
                    draft["headline_ja"] = result["headline_ja"]
                    draft["summary_ja"] = result["summary_ja"]
                    draft["check"] = {
                        "agreed": result["agreed"],
                        "discrepancies": result["discrepancies"],
                        "unconfirmed": result["unconfirmed"],
                    }
                    if result["discrepancies"]:
                        draft["labels"] = labels + ["食い違いあり"]
            except Exception as exc:
                # APIが失敗しても全体は止めない。ルール判定のカードのまま出す。
                # HTTPエラーの場合は本文（理由が書かれている）もログに出す。
                calls_left_run -= 1
                calls_left_day -= 1
                usage["calls"] = int(usage.get("calls", 0)) + 1
                detail = str(exc)
                if isinstance(exc, urllib.error.HTTPError):
                    try:
                        detail += " / " + exc.read().decode("utf-8", "replace")
                    except Exception:
                        pass
                print(f"Gemini呼び出し失敗（このクラスタはルール判定のみ）: {detail[:400]}")

        drafts.append(draft)

    payload = {
        "project": "LYTORA",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "api_usage": usage,
        "count": len(drafts),
        "drafts": drafts,
        "notice": (
            "これは自動生成の下書きです。公開前に必ず編集確認してください。"
            "ラベルは「確認の度合い」を示すもので、真実であることを断言するものではありません。"
        ),
    }
    DRAFTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    DRAFTS_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"Saved {len(drafts)} verify cards "
        f"(API calls this run: {api_calls_made}, today: {usage['calls']})."
    )


if __name__ == "__main__":
    main()
