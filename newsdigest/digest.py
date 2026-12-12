"""マーケットニュースの一次仕分け（ブリーフィングの下ごしらえ）

RSS から見出しを集め、GROQ_API_KEY があれば Groq の LLM で
資産別（金・BTC・米株・ドル・原油）に強気/弱気/中立を仕分けて要約する。
キーが無い・Groq が失敗した場合は見出し一覧だけを書く（それでも役に立つ）。

価格・水準は LLM に書かせない。ここに出る数値は見出しの原文にあるものだけ。
出力: news/latest.md と news/YYYY-MM-DD_HHMM.md
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

FEEDS = {
    "CNBC Markets": "https://www.cnbc.com/id/15839069/device/rss/rss.html",
    "CNBC Economy": "https://www.cnbc.com/id/20910258/device/rss/rss.html",
    "MarketWatch Pulse": "https://feeds.content.dowjones.io/public/rss/mw_marketpulse",
    "Cointelegraph": "https://cointelegraph.com/rss",
    "Investing.com Commodities": "https://www.investing.com/rss/news_11.rss",
    "Investing.com Forex": "https://www.investing.com/rss/news_1.rss",
    "Investing.com Stocks": "https://www.investing.com/rss/news_25.rss",
    "Investing.com Economy": "https://www.investing.com/rss/news_14.rss",
}
UA = "Mozilla/5.0 (news-digest; +https://github.com/ryotaozawa1010-commits/affiliate-fr)"
MAX_PER_FEED = 15
LOOKBACK_HOURS = int(os.environ.get("LOOKBACK_HOURS", "30"))
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
# 上から順に、Groq で今使えるものを選ぶ（モデルは予告なく廃止されるため）
PREFERRED_MODELS = [
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-120b",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "openai/gpt-oss-20b",
    "llama-3.1-8b-instant",
]
GROQ_MODEL = os.environ.get("GROQ_MODEL") or ""
OUT_DIR = Path(os.environ.get("NEWS_OUT_DIR", "news"))
KEEP_FILES = 30


def _text(el, tag):
    found = el.find(tag)
    if found is None:
        # Atom 名前空間つき
        found = el.find("{http://www.w3.org/2005/Atom}" + tag)
    return (found.text or "").strip() if found is not None else ""


def parse_feed(xml_bytes: bytes, source: str) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    items = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    out = []
    for it in items[:MAX_PER_FEED]:
        title = html.unescape(re.sub(r"\s+", " ", _text(it, "title")))
        if not title:
            continue
        link = _text(it, "link")
        if not link:
            le = it.find("{http://www.w3.org/2005/Atom}link")
            link = le.get("href", "") if le is not None else ""
        raw_date = _text(it, "pubDate") or _text(it, "updated") or _text(it, "published")
        when = None
        if raw_date:
            try:
                when = parsedate_to_datetime(raw_date)
            except (TypeError, ValueError):
                try:
                    when = dt.datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                except ValueError:
                    when = None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        out.append({"source": source, "title": title, "link": link, "time": when})
    return out


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def collect(now: dt.datetime) -> tuple[list[dict], list[str]]:
    items, failed = [], []
    cutoff = now - dt.timedelta(hours=LOOKBACK_HOURS)
    for name, url in FEEDS.items():
        try:
            got = parse_feed(fetch(url), name)
        except Exception as e:  # 1本落ちても続ける
            failed.append(f"{name}（{type(e).__name__}）")
            continue
        items += [i for i in got if i["time"] is None or i["time"] >= cutoff]
    seen, uniq = set(), []
    for i in sorted(items, key=lambda x: x["time"] or now, reverse=True):
        key = re.sub(r"[^a-z0-9]", "", i["title"].lower())[:80]
        if key in seen:
            continue
        seen.add(key)
        uniq.append(i)
    return uniq, failed


PROMPT = """You are a markets news triage assistant. Below are numbered headlines (UTC times).
Classify impact for each asset: GOLD, BTC, SPX (US equities), USD (dollar index), OIL.
Rules:
- Use ONLY the headlines. Never invent prices, levels, percentages or events.
- Any number you write must appear verbatim in a cited headline.
- Cite headline numbers like [3].
- Output Japanese, concise, Markdown only, in exactly this structure:

### 総合（3行以内）
### 資産別
- 金: 強気/弱気/中立/材料なし — 理由1行 [番号]
- BTC: ...
- 米株: ...
- ドル: ...
- 原油: ...
### 注目テーマ（最大5つ）
- テーマ — 1行 [番号]
### 要確認（真偽・数値を一次ソースで確かめるべき見出し、最大3つ）
- [番号] 理由

Headlines:
"""


def _groq_request(url: str, key: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def pick_models(key: str) -> list[str]:
    """使える候補を優先順に返す。一覧が取れなければ固定の順で試す。"""
    first = [GROQ_MODEL] if GROQ_MODEL else []
    try:
        ids = {m.get("id") for m in _groq_request(GROQ_MODELS_URL, key).get("data", [])}
    except Exception:
        return first + PREFERRED_MODELS
    avail = [m for m in PREFERRED_MODELS if m in ids]
    if not avail:  # 知らない名前しか無ければ、テキスト用らしいものを1つ
        avail = sorted(i for i in ids if i and not re.search(r"whisper|tts|guard|vision|prompt", i))[:1]
    return first + [m for m in avail if m not in first]


def _describe_http_error(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        try:
            detail = e.read().decode("utf-8", "replace")
            detail = json.loads(detail).get("error", {}).get("message", detail)
        except Exception:
            detail = ""
        detail = re.sub(r"gsk_[A-Za-z0-9]+", "gsk_***", str(detail))[:160]
        return f"HTTP {e.code} {detail}".strip()
    return type(e).__name__


def groq_summary(items: list[dict], key: str) -> tuple[str, str]:
    lines = []
    for n, i in enumerate(items[:80], 1):
        t = i["time"].strftime("%m-%d %H:%M") if i["time"] else "--"
        lines.append(f"[{n}] {t} {i['source']}: {i['title']}")
    errors = []
    for model in pick_models(key)[:3]:
        body = {
            "model": model,
            "temperature": 0.1,
            "max_tokens": 1200,
            "messages": [{"role": "user", "content": PROMPT + "\n".join(lines)}],
        }
        if "gpt-oss" in model:  # 考える分で出力枠を使い切らないように
            body["reasoning_effort"] = "low"
            body["max_tokens"] = 2500
        try:
            data = _groq_request(GROQ_URL, key, body)
            text = (data["choices"][0]["message"].get("content") or "").strip()
            if not text:
                raise ValueError("空の応答")
            return text, model
        except Exception as e:
            msg = _describe_http_error(e)
            errors.append(f"{model}: {msg}")
            print(f"Groq 失敗 {model}: {msg}", file=sys.stderr)
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                break  # キーの問題なら別モデルでも同じ
    raise RuntimeError(" / ".join(errors) or "候補モデルなし")


def build_markdown(items, failed, summary, summary_note, now) -> str:
    paris = now.astimezone(dt.timezone(dt.timedelta(hours=1)))  # 目安表示（冬時間）
    out = [
        f"# ニュース一次仕分け {now:%Y-%m-%d %H:%M} UTC",
        "",
        f"- 生成: {now:%Y-%m-%d %H:%M} UTC（パリ目安 {paris:%H:%M}）／対象: 直近{LOOKBACK_HOURS}時間・{len(items)}本",
        f"- 要約: {summary_note}",
        "- ⚠️ 価格・水準の出典にしないこと。数値は必ずデータ取得手順のソースで取り直す。",
    ]
    if failed:
        out.append(f"- 取得失敗: {', '.join(failed)}")
    out += ["", "## LLM要約", "", summary or "（なし）", "", "## 見出し一覧（新しい順）", ""]
    for n, i in enumerate(items[:80], 1):
        t = i["time"].strftime("%m-%d %H:%M") if i["time"] else "--"
        out.append(f"{n}. {t} [{i['source']}] {i['title']} — {i['link']}")
    return "\n".join(out) + "\n"


def prune(out_dir: Path) -> None:
    dated = sorted(p for p in out_dir.glob("20*.md"))
    for p in dated[:-KEEP_FILES]:
        p.unlink()


def main() -> int:
    now = dt.datetime.now(dt.timezone.utc)
    items, failed = collect(now)
    if not items:
        print("見出しを1本も取れませんでした", file=sys.stderr)
        return 1
    key = os.environ.get("GROQ_API_KEY", "").strip()
    summary, note = "", "GROQ_API_KEY 未設定のため見出しのみ"
    if key:
        try:
            summary, used = groq_summary(items, key)
            note = f"Groq {used}"
        except Exception as e:
            note = f"Groq 失敗（{e}）のため見出しのみ"
    md = build_markdown(items, failed, summary, note, now)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "latest.md").write_text(md, encoding="utf-8")
    (OUT_DIR / f"{now:%Y-%m-%d_%H%M}.md").write_text(md, encoding="utf-8")
    prune(OUT_DIR)
    print(f"{len(items)}本 / {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
