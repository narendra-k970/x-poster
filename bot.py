"""Automated topic-based X (Twitter) poster using Gemini + X API v2."""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import random
import re
import sys
import time
from typing import Any
from urllib.parse import quote_plus
import xml.etree.ElementTree as ET

from dotenv import load_dotenv
import requests
import tweepy

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "topics.json"
HISTORY_PATH = BASE_DIR / "history.json"
MAX_TWEET_LEN = 280
MAX_HISTORY_ITEMS = 300
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load topic and style configuration from JSON."""
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not data.get("topics"):
        raise ValueError("'topics' list in topics.json cannot be empty.")
    return data


def load_history(path: Path = HISTORY_PATH) -> list[dict[str, Any]]:
    """Load recent tweet history to prevent duplicates."""
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save_history(history: list[dict[str, Any]], path: Path = HISTORY_PATH) -> None:
    """Persist the most recent MAX_HISTORY_ITEMS tweets."""
    trimmed = history[-MAX_HISTORY_ITEMS:]
    with path.open("w", encoding="utf-8") as f:
        json.dump(trimmed, f, ensure_ascii=False, indent=2)


def clean_tweet_text(text: str, include_links: bool) -> str:
    """Normalize whitespace, strip wrapping quotes, and remove URLs if disabled."""
    cleaned = text.strip()
    if (cleaned.startswith('"') and cleaned.endswith('"')) or (
        cleaned.startswith("'") and cleaned.endswith("'")
    ):
        cleaned = cleaned[1:-1].strip()

    if not include_links:
        # Remove URLs so X API charges standard text-post rate ($0.015) instead of link rate ($0.20).
        cleaned = re.sub(r"https?://\S+", "", cleaned).strip()

    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

    # Ensure mobile-friendly paragraph spacing even if the model returned one block
    if "\n\n" not in cleaned:
        sentences = [s.strip() for s in re.split(r"(?<=[।?!])\s+", cleaned) if s.strip()]
        if len(sentences) >= 2:
            cleaned = "\n\n".join(sentences)

    return cleaned


STOPWORDS = {
    "है", "हैं", "था", "थे", "थी", "का", "की", "के", "में", "से", "को", "पर", "और",
    "नहीं", "एक", "यह", "वह", "लिए", "साथ", "किया", "कहा", "दिया", "बोले", "आज",
    "अब", "भी", "तो", "ही", "जो", "इस", "उस", "कर", "रहा", "रही", "रहे", "गया",
    "गई", "गए", "हो", "होगा", "होगी", "होते", "अपनी", "अपने", "क्यों", "क्या", "कैसे",
    "जब", "तब", "तक", "बाद", "पहले", "बीच", "खिलाफ", "लेकर", "बयान", "खबर",
    "the", "and", "for", "with", "from", "that", "this", "says", "said", "amid",
    "over", "into", "after", "before", "about", "what", "when", "will", "are",
    "dainik", "bhaskar", "amar", "ujala", "hindustan", "jagran", "outlook",
    "hindi", "news", "live", "updates", "india", "today", "ndtv", "aaj", "tak",
    "abp", "zee", "times", "express", "hindu", "ani", "pti",
}


BILINGUAL_ALIASES = {
    "delimitation": "परिसीमन",
    "commission": "आयोग",
    "congress": "कांग्रेस",
    "akhilesh": "अखिलेश",
    "samajwadi": "समाजवादी",
    "election": "चुनाव",
    "alliance": "गठबंधन",
    "punjab": "पंजाब",
    "kashmir": "कश्मीर",
    "parliament": "संसद",
    "masood": "मसूद",
    "naseeruddin": "नसीरुद्दीन",
}


def extract_keywords(text: str) -> set[str]:
    """Extract meaningful Hindi/English keywords for story-level deduplication."""
    # Strip trailing " - News Source" from Google News RSS titles
    core = re.sub(r"\s+-\s+[^-]+$", "", text).lower()
    tokens = re.findall(r"[\w\u0900-\u097F]{3,}", core)
    normalized = {BILINGUAL_ALIASES.get(t, t) for t in tokens}
    return {t for t in normalized if t not in STOPWORDS}


def is_similar_to_recent(headline: str, recent_keyword_sets: list[set[str]]) -> bool:
    """Return True if headline covers the same story as any recent tweet/headline."""
    kw = extract_keywords(headline)
    if not kw:
        return False
    for prev_kw in recent_keyword_sets:
        if not prev_kw:
            continue
        overlap = len(kw & prev_kw)
        if overlap >= 2 or (len(kw) > 0 and overlap / len(kw) >= 0.30):
            return True
    return False


def is_fresh_pub_date(pub_date_str: str, max_age_hours: int = 18) -> bool:
    """Return True if RSS item was published within the last max_age_hours."""
    if not pub_date_str:
        return True
    try:
        dt = parsedate_to_datetime(pub_date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - dt.astimezone(timezone.utc)
        return age <= timedelta(hours=max_age_hours)
    except Exception:
        return True


def fetch_todays_news(
    config: dict[str, Any],
    history: list[dict[str, Any]],
) -> dict[str, str] | None:
    """Fetch a fresh, non-repeating same-day headline from Google News RSS."""
    queries = config.get("news_queries") or []
    if not queries:
        return None

    recent_topics = {
        item.get("topic", "") for item in history[-4:] if item.get("topic")
    }
    recent_headlines = {
        item.get("headline", "").strip() for item in history[-150:] if item.get("headline")
    }
    recent_keyword_sets = [
        extract_keywords(f"{item.get('headline', '')} {item.get('text', '')}")
        for item in history[-60:]
    ]

    # Expand by weight, but put recently unused categories first so topics rotate naturally
    fresh_queries = [q for q in queries if (q.get("label") or q.get("query") or "") not in recent_topics]
    used_queries = [q for q in queries if (q.get("label") or q.get("query") or "") in recent_topics]

    weighted_fresh: list[dict[str, Any]] = []
    for q in fresh_queries:
        weighted_fresh.extend([q] * max(1, int(q.get("weight", 1))))
    random.shuffle(weighted_fresh)

    weighted_used: list[dict[str, Any]] = []
    for q in used_queries:
        weighted_used.extend([q] * max(1, int(q.get("weight", 1))))
    random.shuffle(weighted_used)

    ordered_queries = weighted_fresh + weighted_used

    seen_labels: set[str] = set()
    for q in ordered_queries:
        label = q.get("label") or q.get("query") or q.get("rss_url", "News")
        if label in seen_labels:
            continue
        seen_labels.add(label)

        if q.get("rss_url"):
            rss_url = q["rss_url"]
        else:
            encoded_q = quote_plus(q["query"])
            hl = q.get("hl", "en-IN")
            gl = q.get("gl", "IN")
            ceid = q.get("ceid", "IN:en")
            rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl={hl}&gl={gl}&ceid={ceid}"

        try:
            resp = requests.get(rss_url, timeout=15)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
        except Exception as exc:
            print(f"[WARN] News RSS fetch failed for '{label}': {exc}", file=sys.stderr)
            continue

        items = root.findall("./channel/item")
        fresh_items: list[dict[str, str]] = []
        ht_ns = "{https://trends.google.com/trending/rss}"
        for item in items[:30]:
            title = (item.findtext("title") or "").strip()
            trend_news = (item.findtext(f"{ht_ns}news_item/{ht_ns}news_item_title") or "").strip()
            if trend_news and trend_news not in title:
                title = f"{title}: {trend_news}"
            raw_desc = (item.findtext("description") or "").strip()
            clean_desc = re.sub(r"<[^>]+>", " ", raw_desc)
            clean_desc = re.sub(r"\s+", " ", clean_desc).strip()[:280]
            pub_date = (item.findtext("pubDate") or "").strip()
            if not title or title in recent_headlines:
                continue
            if not is_fresh_pub_date(pub_date, max_age_hours=18):
                continue
            if is_similar_to_recent(title, recent_keyword_sets):
                continue
            fresh_items.append({"label": label, "title": title, "summary": clean_desc, "pub_date": pub_date})

        if fresh_items:
            return random.choice(fresh_items[:15])

    return None


def pick_available_flash_model(api_key: str) -> str | None:
    """Query Gemini ListModels to find an available text-generation flash model."""
    excluded_keywords = ("tts", "image", "audio", "robotics", "computer-use", "embedding", "veo", "imagen", "live")
    try:
        resp = requests.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            params={"key": api_key},
            timeout=15,
        )
        if not resp.ok:
            return None
        models = resp.json().get("models") or []
        flash_candidates: list[str] = []
        any_candidates: list[str] = []
        for m in models:
            methods = m.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = (m.get("name") or "").removeprefix("models/")
            lower_name = name.lower()
            if not name or any(bad in lower_name for bad in excluded_keywords):
                continue
            if "flash" in lower_name:
                flash_candidates.append(name)
            elif "gemini" in lower_name:
                any_candidates.append(name)

        # Prefer clean stable/latest flash models (e.g., gemini-3-flash, gemini-2.5-flash-lite, gemini-2.0-flash)
        flash_candidates.sort(key=lambda n: ("preview" in n or "exp" in n, n))
        if flash_candidates:
            return flash_candidates[0]
        if any_candidates:
            return any_candidates[0]
    except Exception:
        return None
    return None


def generate_tweet(
    config: dict[str, Any],
    history: list[dict[str, Any]],
    api_key: str,
    model: str,
    topic_override: str | None = None,
) -> tuple[str, str, str]:
    """Generate a unique <=280 char tweet for a chosen topic/news using Gemini."""
    topics: list[str] = config["topics"]
    styles: list[str] = config.get("styles") or ["short punchy observation"]
    language: str = config.get("language", "English")
    tone: str = config.get("tone", "engaging and insightful")
    max_hashtags: int = int(config.get("max_hashtags", 1))
    include_links: bool = bool(config.get("include_links", False))
    use_live_news: bool = bool(config.get("use_live_news", False))
    political_lean: str = config.get("political_lean", "")
    min_chars: int = int(config.get("min_chars", 150))
    max_chars: int = int(config.get("max_chars", MAX_TWEET_LEN))

    news_item = None
    if use_live_news and not topic_override:
        news_item = fetch_todays_news(config, history)

    topic = topic_override or (news_item["label"] if news_item else random.choice(topics))
    style = random.choice(styles)

    recent_texts = [item.get("text", "") for item in history[-15:] if item.get("text")]
    recent_block = (
        "\n".join(f"- {t}" for t in recent_texts)
        if recent_texts
        else "(none yet)"
    )

    link_rule = (
        "Do NOT include any URLs or links."
        if not include_links
        else "You may include a relevant placeholder or reference if needed."
    )
    hashtag_rule = (
        f"Use at most {max_hashtags} relevant hashtags (or 0 if it reads better)."
        if max_hashtags > 0
        else "Do NOT use any hashtags."
    )

    news_block = ""
    headline_title = ""
    if news_item:
        headline_title = news_item["title"]
        summary_line = f"- Summary: {news_item['summary']}\n" if news_item.get("summary") else ""
        news_block = (
            f"Today's Live News Headline (use this exact context, do not invent fake facts):\n"
            f"- Headline: {headline_title}\n"
            f"{summary_line}"
            f"- Published: {news_item['pub_date']}\n\n"
        )

    lean_block = f"Perspective: {political_lean}\n" if political_lean else ""

    today_str = datetime.now().strftime("%d %B %Y")
    prompt = (
        f"Write ONE original, high-engagement X (Twitter) post as a real Indian citizen/observer — NOT as a news reporter.\n"
        f"Today's Date: {today_str}\n"
        f"Topic: {topic}\n"
        f"Style: {style}\n"
        f"Language: {language}\n"
        f"Tone: {tone}\n"
        f"{lean_block}\n"
        f"{news_block}"
        f"Rules:\n"
        f"- Focus strictly on ONE single topic or angle — NEVER repeat a story already covered in recent posts below.\n"
        f"- ALWAYS name the REAL leader, party, place, or specific issue from the headline right in the first line. NEVER use vague placeholders like 'नेता जी', 'एक नेता', 'कुछ लोग', or 'इस मामले' — the reader must immediately know WHO and WHAT you are talking about.\n"
        f"- If the news is an interview, podcast, or journalist show (e.g. a reporter asking a leader or voter a question), write it in a crisp Q&A dialogue format (पत्रकार [नाम]: सवाल... / जवाब: ...) using the actual topic/answer — never write vague filler like 'माहौल PDA वाला लग रहा है'.\n"
        f"- Give your take real 'धार' (sharpness & clarity): connect the exact fact/statement to a strong, relatable point of view.\n"
        f"- Sound 100% HUMAN: write like a real person typing their genuine reaction on their phone — NEVER use robotic AI Hindi cliches like 'सवाल यह उठता है', 'जनता सब देख रही है', 'आखिरकार लोकतंत्र में', 'यह समय की मांग है'.\n"
        f"- Do NOT write like a dry news bulletin, but DO keep the specific name and context clear (e.g. instead of 'नेता जी ने सही कहा', write the leader's actual name and what they said).\n"
        f"- NEVER write anything negative, critical, or mocking against Samajwadi Party (SP) or Akhilesh Yadav. If a rival leader criticizes SP, counter it logically from a pro-SP/pro-public angle — never validate the attack.\n"
        f"- NEVER force 'Akhilesh Yadav', 'SP', or 'PDA' into unrelated news (like administration, festivals, or other states).\n"
        f"- STRICT DATE RULE: Today's date is {today_str}. NEVER wish or mention Independence Day, Republic Day, or any festival unless {today_str} actually IS that exact day.\n"
        f"- Even if the news headline is in English, write the entire tweet in natural, spoken Hindi (Devanagari) without stuffing unnecessary English words.\n"
        f"- Ensure 100% correct Hindi grammar, gender agreement (का/की/के, रहा/रही), and accurate matras.\n"
        f"- Length: Keep it crisp and punchy ({min_chars} to {max_chars - 20} characters, strictly <= {max_chars} chars) — 2 to 3 short spaced paragraphs (blank line between each) so people actually read and engage.\n"
        f"- When natural, end with a sharp closing thought or short question to invite replies.\n"
        f"- Keep it respectful and safe (no abusive words, hate speech, or fabricated facts).\n"
        f"- No wrapping quotation marks, no 'Here is a tweet:' intro.\n"
        f"- {hashtag_rule}\n"
        f"- {link_rule}\n"
        f"- Avoid repeating topics, stories, or phrasing from these recent posts:\n{recent_block}\n"
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.8, "maxOutputTokens": 450},
    }

    last_valid_candidate = ""
    for attempt in range(3):
        resp = requests.post(
            url,
            params={"key": api_key},
            json=payload,
            timeout=30,
        )
        if resp.status_code == 404:
            fallback_model = pick_available_flash_model(api_key)
            if fallback_model and fallback_model != model:
                print(f"[INFO] Model '{model}' returned 404; switching to '{fallback_model}'.")
                model = fallback_model
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                resp = requests.post(
                    url,
                    params={"key": api_key},
                    json=payload,
                    timeout=30,
                )
        if not resp.ok:
            raise RuntimeError(
                f"Gemini API error {resp.status_code} for model '{model}': {resp.text}"
            )
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini returned no candidates: {data}")

        parts = candidates[0].get("content", {}).get("parts", [])
        raw_text = "".join(p.get("text", "") for p in parts)
        tweet = clean_tweet_text(raw_text, include_links=include_links)

        if 10 <= len(tweet) <= max_chars and tweet not in recent_texts:
            return tweet, topic, headline_title
        if len(tweet) >= 10 and tweet not in recent_texts:
            last_valid_candidate = tweet

        # Nudge temperature and ask for shorter output on retry
        payload["generationConfig"]["temperature"] = 0.7 + attempt * 0.1
        payload["contents"][0]["parts"][0]["text"] = (
            prompt + f"\nIMPORTANT: Previous draft was {len(tweet)} chars. Make it SHORTER, strictly under {max_chars} chars."
        )

    if last_valid_candidate:
        trimmed = last_valid_candidate[: max_chars - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
        if trimmed:
            return trimmed, topic, headline_title

    raise RuntimeError(f"Failed to generate a valid <={max_chars} char unique tweet after 3 attempts.")


def refresh_oauth2_token(client_id: str, client_secret: str, refresh_token: str) -> tuple[str, str]:
    """Exchange an X OAuth 2.0 refresh token for a new access_token and refresh_token."""
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if client_secret:
        token_b64 = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token_b64}"

    resp = requests.post(
        "https://api.x.com/2/oauth2/token",
        headers=headers,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
        timeout=20,
    )
    if not resp.ok:
        raise RuntimeError(f"X OAuth 2.0 token refresh failed ({resp.status_code}): {resp.text}")
    data = resp.json()
    new_access = data.get("access_token", "")
    new_refresh = data.get("refresh_token", refresh_token)
    if not new_access:
        raise RuntimeError(f"X OAuth 2.0 response missing access_token: {data}")
    return new_access, new_refresh


def update_env_refresh_token(new_refresh_token: str, env_path: Path = BASE_DIR / ".env") -> None:
    """Persist rotated X_REFRESH_TOKEN back to local .env if present."""
    if not env_path.exists():
        return
    lines = env_path.read_text(encoding="utf-8").splitlines()
    updated = False
    new_lines: list[str] = []
    for line in lines:
        if line.startswith("X_REFRESH_TOKEN="):
            new_lines.append(f"X_REFRESH_TOKEN={new_refresh_token}")
            updated = True
        else:
            new_lines.append(line)
    if not updated:
        new_lines.append(f"X_REFRESH_TOKEN={new_refresh_token}")
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def post_to_x(tweet_text: str) -> str:
    """Post a tweet via X API v2 using OAuth 2.0 (preferred) or OAuth 1.0a."""
    import os

    client_id = os.getenv("X_CLIENT_ID", "").strip()
    client_secret = os.getenv("X_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("X_REFRESH_TOKEN", "").strip()
    oauth2_access = os.getenv("X_OAUTH2_ACCESS_TOKEN", "").strip()

    if client_id and refresh_token:
        access_token, new_refresh = refresh_oauth2_token(client_id, client_secret, refresh_token)
        os.environ["X_REFRESH_TOKEN"] = new_refresh
        update_env_refresh_token(new_refresh)
        # Write rotated token for optional CI secret update (never logged)
        ci_token_file = os.getenv("GITHUB_ENV")
        if ci_token_file:
            with open(ci_token_file, "a", encoding="utf-8") as f:
                f.write(f"NEW_X_REFRESH_TOKEN={new_refresh}\n")

        resp = requests.post(
            "https://api.x.com/2/tweets",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"text": tweet_text},
            timeout=20,
        )
        if not resp.ok:
            raise RuntimeError(f"X API v2 post failed ({resp.status_code}): {resp.text}")
        return str(resp.json()["data"]["id"])

    if oauth2_access:
        resp = requests.post(
            "https://api.x.com/2/tweets",
            headers={"Authorization": f"Bearer {oauth2_access}"},
            json={"text": tweet_text},
            timeout=20,
        )
        if not resp.ok:
            raise RuntimeError(f"X API v2 post failed ({resp.status_code}): {resp.text}")
        return str(resp.json()["data"]["id"])

    # Legacy OAuth 1.0a fallback (for apps created before Dec 1, 2026)
    required = ["X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET"]
    missing = [
        k for k in required
        if not os.getenv(k) or os.getenv(k, "").startswith("your_")
    ]
    if missing:
        raise EnvironmentError(
            "Missing X credentials. Set X_CLIENT_ID, X_CLIENT_SECRET, and X_REFRESH_TOKEN "
            "(for OAuth 2.0) in .env."
        )

    client = tweepy.Client(
        consumer_key=os.environ["X_API_KEY"],
        consumer_secret=os.environ["X_API_SECRET"],
        access_token=os.environ["X_ACCESS_TOKEN"],
        access_token_secret=os.environ["X_ACCESS_TOKEN_SECRET"],
    )
    response = client.create_tweet(text=tweet_text)
    tweet_id = str(response.data["id"])
    return tweet_id


def run_once(
    dry_run: bool = False,
    topic_override: str | None = None,
) -> None:
    """Generate one tweet and optionally post it to X."""
    import os

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not gemini_key or gemini_key == "your_gemini_api_key_here":
        raise EnvironmentError(
            "GEMINI_API_KEY is missing or still set to placeholder in .env. "
            "Please paste your real Gemini API key (starts with AIza...) in .env and save it."
        )
    gemini_model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL

    config = load_config()
    history = load_history()

    tweet_text, chosen_topic, headline_title = generate_tweet(
        config=config,
        history=history,
        api_key=gemini_key,
        model=gemini_model,
        topic_override=topic_override,
    )

    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [bot-v2] Topic: {chosen_topic}")
    if headline_title:
        print(f"News Source Headline: {headline_title}")
    print(f"Tweet ({len(tweet_text)} chars):\n{tweet_text}\n")

    if dry_run:
        print("[DRY RUN] Not posted to X.")
        return

    tweet_id = post_to_x(tweet_text)
    print(f"Posted successfully! Tweet ID: {tweet_id}")

    history.append(
        {
            "id": tweet_id,
            "topic": chosen_topic,
            "headline": headline_title,
            "text": tweet_text,
            "posted_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    save_history(history)


def main() -> int:
    load_dotenv(BASE_DIR / ".env")

    parser = argparse.ArgumentParser(description="Automated topic-based X (Twitter) poster.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate tweet and print it without posting to X.",
    )
    parser.add_argument(
        "--topic",
        type=str,
        default=None,
        help="Override random topic selection for this run.",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Keep running continuously at fixed intervals during active hours.",
    )
    parser.add_argument(
        "--interval-minutes",
        type=float,
        default=30.0,
        help="Minutes between posts in --loop mode (default: 30 -> 2 tweets/hour).",
    )
    parser.add_argument(
        "--start-hour",
        type=int,
        default=7,
        help="Local start hour (0-23) for --loop mode (default: 7 for 7:00 AM).",
    )
    parser.add_argument(
        "--end-hour",
        type=int,
        default=21,
        help="Local end hour (0-23) for --loop mode (default: 21 for 9:00 PM).",
    )
    args = parser.parse_args()

    if not args.loop:
        run_once(dry_run=args.dry_run, topic_override=args.topic)
        return 0

    print(
        f"Starting loop mode: ~1 tweet every {args.interval_minutes} minutes "
        f"between {args.start_hour:02d}:00 and {args.end_hour:02d}:00 (Ctrl+C to stop)."
    )
    while True:
        now = datetime.now()
        if not (args.start_hour <= now.hour < args.end_hour):
            print(
                f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] Outside active hours "
                f"({args.start_hour:02d}:00-{args.end_hour:02d}:00). Checking again in 10 minutes..."
            )
            time.sleep(600)
            continue

        try:
            run_once(dry_run=args.dry_run, topic_override=args.topic)
        except Exception as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)

        # Add +/- 2 minutes jitter so posting times look natural
        jitter_sec = random.uniform(-120, 120)
        sleep_sec = max(60.0, args.interval_minutes * 60.0 + jitter_sec)
        print(f"Sleeping {sleep_sec / 60:.1f} minutes until next post...\n")
        time.sleep(sleep_sec)


if __name__ == "__main__":
    raise SystemExit(main())
