#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
grok_auto_task.py  v2.0
Architecture: Grok (pure search, per-account) + Kimi (analyse & summarise)

Phase 1 – Tiered scan:
  All 100 accounts searched individually (from:account, limit=10, mode=Latest).
  Collect 3 newest posts + 1 metadata row per account.
  Auto-classify accounts into S / A / B / inactive.

Phase 2 – Differential collection + report:
  S-tier (~5-8):  10 posts + thread_fetch for likes >5000
  A-tier (~20-25): 5 posts, qt field for retweets
  B-tier (rest):   reuse Phase 1 data (3 posts)
  Kimi (kimi-k2.5) generates the daily report.
  Push to Feishu.
"""
from __future__ import annotations
import os
import re
import json
import time
import base64
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

import requests
from requests.exceptions import ConnectionError, Timeout
from playwright.sync_api import sync_playwright, Page, BrowserContext

# ── Environment variables ─────────────────────────────────────────────────────
KIMI_API_KEY       = os.getenv("KIMI_API_KEY", "")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
GROK_COOKIES_JSON  = os.getenv("SUPER_GROK_COOKIES", "")
PAT_FOR_SECRETS    = os.getenv("PAT_FOR_SECRETS", "")
GITHUB_REPOSITORY  = os.getenv("GITHUB_REPOSITORY", "")

# ── Global timeout tracking ───────────────────────────────────────────────────
_START_TIME     = time.time()
PHASE1_DEADLINE = 20 * 60   # 20 min
GLOBAL_DEADLINE = 45 * 60   # 45 min

DEBUG_DIR = Path("debug_outputs")
DEBUG_DIR.mkdir(exist_ok=True)

# ── 100 accounts – ordered high-value first ───────────────────────────────────
ALL_ACCOUNTS = [
    "elonmusk", "sama", "karpathy", "demishassabis", "darioamodei",
    "OpenAI", "AnthropicAI", "GoogleDeepMind", "xAI", "AIatMeta",
    "GoogleAI", "MSFTResearch", "IlyaSutskever", "gregbrockman",
    "GaryMarcus", "rowancheung", "clmcleod", "bindureddy",
    "dotey", "oran_ge", "vista8", "imxiaohu", "Sxsyer",
    "K_O_D_A_D_A", "tualatrix", "linyunqiu", "garywong", "web3buidl",
    "AI_Era", "AIGC_News", "jiangjiang", "hw_star", "mranti", "nishuang",
    "a16z", "ycombinator", "lightspeedvp", "sequoia", "foundersfund",
    "eladgil", "pmarca", "bchesky", "chamath", "paulg",
    "TheInformation", "TechCrunch", "verge", "WIRED", "Scobleizer", "bentossell",
    "HuggingFace", "MistralAI", "Perplexity_AI", "GroqInc", "Cohere",
    "TogetherCompute", "runwayml", "Midjourney", "StabilityAI", "Scale_AI",
    "CerebrasSystems", "tenstorrent", "weights_biases", "langchainai", "llama_index",
    "supabase", "vllm_project", "huggingface_hub",
    "nvidia", "AMD", "Intel", "SKhynix", "tsmc",
    "magicleap", "NathieVR", "PalmerLuckey", "ID_AA_Carmack", "boz",
    "rabovitz", "htcvive", "XREAL_Global", "RayBan", "MetaQuestVR", "PatrickMoorhead",
    "jeffdean", "chrmanning", "hardmaru", "goodfellow_ian", "feifeili",
    "_akhaliq", "promptengineer", "AI_News_Tech", "siliconvalley", "aithread",
    "aibreakdown", "aiexplained", "aipubcast", "lexfridman", "hubermanlab", "swyx",
]

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def elapsed() -> float:
    return time.time() - _START_TIME


def get_feishu_webhooks() -> list:
    urls = []
    for suffix in ["", "_1", "_2", "_3"]:
        url = os.getenv(f"FEISHU_WEBHOOK_URL{suffix}", "")
        if url:
            urls.append(url)
    return urls


def get_dates() -> tuple:
    tz = timezone(timedelta(hours=8))
    today = datetime.now(tz)
    yesterday = today - timedelta(days=1)
    return today.strftime("%Y-%m-%d"), yesterday.strftime("%Y-%m-%d")


def parse_count(s: str) -> int:
    """Parse '1.2K', '5M', '10', '' → int."""
    if not s:
        return 0
    s = s.strip().replace(",", "")
    try:
        if s.upper().endswith("K"):
            return int(float(s[:-1]) * 1_000)
        if s.upper().endswith("M"):
            return int(float(s[:-1]) * 1_000_000)
        if s.upper().endswith("B"):
            return int(float(s[:-1]) * 1_000_000_000)
        return int(float(s))
    except Exception:
        return 0

# ─────────────────────────────────────────────────────────────────────────────
# Session / Cookie management
# ─────────────────────────────────────────────────────────────────────────────

def prepare_session_file() -> bool:
    """Returns True if storage-state format, False if raw cookie-editor format."""
    if not GROK_COOKIES_JSON:
        print("[Session] ⚠️ SUPER_GROK_COOKIES not configured", flush=True)
        return False
    try:
        data = json.loads(GROK_COOKIES_JSON)
        if isinstance(data, dict) and "cookies" in data:
            with open("session_state.json", "w", encoding="utf-8") as f:
                json.dump(data, f)
            print("[Session] ✅ Playwright storage-state format (renewed)", flush=True)
            return True
        else:
            print(f"[Session] ✅ Cookie-Editor array format ({len(data)} entries)", flush=True)
            return False
    except Exception as e:
        print(f"[Session] ❌ Parse failed: {e}", flush=True)
        return False


def load_raw_cookies(context: BrowserContext):
    try:
        cookies = json.loads(GROK_COOKIES_JSON)
        formatted = []
        for c in cookies:
            cookie = {
                "name":   c.get("name", ""),
                "value":  c.get("value", ""),
                "domain": c.get("domain", ".x.com"),
                "path":   c.get("path", "/"),
            }
            if "httpOnly" in c:
                cookie["httpOnly"] = c["httpOnly"]
            if "secure" in c:
                cookie["secure"] = c["secure"]
            ss = c.get("sameSite", "")
            if ss in ("Strict", "Lax", "None"):
                cookie["sameSite"] = ss
            formatted.append(cookie)
        context.add_cookies(formatted)
        print(f"[Session] ✅ Injected {len(formatted)} cookies", flush=True)
    except Exception as e:
        print(f"[Session] ❌ Cookie injection failed: {e}", flush=True)


def save_and_renew_session(context: BrowserContext):
    try:
        context.storage_state(path="session_state.json")
        print("[Session] ✅ Storage state saved locally", flush=True)
    except Exception as e:
        print(f"[Session] ❌ Save storage state failed: {e}", flush=True)
        return

    if not PAT_FOR_SECRETS or not GITHUB_REPOSITORY:
        print("[Session] ⚠️ PAT_FOR_SECRETS or GITHUB_REPOSITORY not configured, skip renewal", flush=True)
        return

    try:
        from nacl import encoding, public as nacl_public

        with open("session_state.json", "r", encoding="utf-8") as f:
            state_str = f.read()

        headers = {
            "Authorization": f"token {PAT_FOR_SECRETS}",
            "Accept": "application/vnd.github.v3+json",
        }
        key_resp = requests.get(
            f"https://api.github.com/repos/{GITHUB_REPOSITORY}/actions/secrets/public-key",
            headers=headers, timeout=30,
        )
        key_resp.raise_for_status()
        key_data = key_resp.json()

        pub_key = nacl_public.PublicKey(key_data["key"].encode(), encoding.Base64Encoder())
        sealed  = nacl_public.SealedBox(pub_key).encrypt(state_str.encode())
        enc_b64 = base64.b64encode(sealed).decode()

        put_resp = requests.put(
            f"https://api.github.com/repos/{GITHUB_REPOSITORY}/actions/secrets/SUPER_GROK_COOKIES",
            headers=headers,
            json={"encrypted_value": enc_b64, "key_id": key_data["key_id"]},
            timeout=30,
        )
        put_resp.raise_for_status()
        print("[Session] ✅ GitHub Secret SUPER_GROK_COOKIES auto-renewed", flush=True)

    except ImportError:
        print("[Session] ⚠️ PyNaCl not installed, skip renewal", flush=True)
    except Exception as e:
        print(f"[Session] ❌ Secret renewal failed: {e}", flush=True)


def check_cookie_expiry():
    if not GROK_COOKIES_JSON:
        return
    try:
        data = json.loads(GROK_COOKIES_JSON)
        if not isinstance(data, list):
            return
        for c in data:
            if c.get("name") == "auth_token" and c.get("expirationDate"):
                exp = datetime.fromtimestamp(c["expirationDate"], tz=timezone.utc)
                days_left = (exp - datetime.now(timezone.utc)).days
                if days_left <= 5:
                    msg = (f"⚠️ Grok Cookie expires in {days_left} days, "
                           f"please update SUPER_GROK_COOKIES!")
                    print(f"[Cookie] {msg}", flush=True)
                    for url in get_feishu_webhooks():
                        try:
                            requests.post(url,
                                          json={"msg_type": "text", "content": {"text": msg}},
                                          timeout=15)
                        except Exception:
                            pass
    except Exception:
        pass

# ─────────────────────────────────────────────────────────────────────────────
# Playwright scraping
# ─────────────────────────────────────────────────────────────────────────────

def grok_search_account(page: Page, account: str, limit: int = 10) -> list[dict]:
    """Search X posts from a specific account via x.com/search (Latest tab)."""
    posts = []
    encoded_query = requests.utils.quote(f"from:{account}")
    try:
        page.goto(
            f"https://x.com/search?q={encoded_query}&src=typed_query&f=live",
            timeout=40000,
            wait_until="domcontentloaded",
        )
        for _ in range(10):
            time.sleep(1.5)
            if page.query_selector('article[data-testid="tweet"]'):
                break
        posts = _extract_posts_from_page(page, account, limit)
    except Exception as e:
        print(f"[Grok] ❌ Search failed for @{account}: {e}", flush=True)
    return posts


def _extract_posts_from_page(page: Page, account: str, limit: int) -> list[dict]:
    posts = []
    tweet_els = page.query_selector_all('article[data-testid="tweet"]')
    if not tweet_els:
        tweet_els = page.query_selector_all("article")

    for el in tweet_els[:limit]:
        try:
            text_el  = el.query_selector('[data-testid="tweetText"]')
            text     = text_el.inner_text() if text_el else ""

            like_el  = el.query_selector('[data-testid="like"] span')
            likes    = parse_count(like_el.inner_text() if like_el else "0")

            rt_el    = el.query_selector('[data-testid="retweet"] span')
            rts      = parse_count(rt_el.inner_text() if rt_el else "0")

            reply_el = el.query_selector('[data-testid="reply"] span')
            replies  = parse_count(reply_el.inner_text() if reply_el else "0")

            time_el   = el.query_selector("time")
            timestamp = time_el.get_attribute("datetime") if time_el else ""

            link_el = el.query_selector('a[href*="/status/"]')
            url = ""
            if link_el:
                href = link_el.get_attribute("href") or ""
                url  = f"https://x.com{href}" if href.startswith("/") else href

            if text or url:
                posts.append({
                    "account":   account,
                    "text":      text[:600],
                    "likes":     likes,
                    "retweets":  rts,
                    "replies":   replies,
                    "timestamp": timestamp,
                    "url":       url,
                })
        except Exception:
            continue
    return posts


def fetch_thread(page: Page, tweet_url: str) -> str:
    """Fetch thread context for a high-engagement tweet."""
    try:
        page.goto(tweet_url, timeout=30000, wait_until="domcontentloaded")
        time.sleep(2)
        thread_els = page.query_selector_all('article[data-testid="tweet"]')
        texts = []
        for el in thread_els[:5]:
            te = el.query_selector('[data-testid="tweetText"]')
            if te:
                texts.append(te.inner_text()[:300])
        return "\n---\n".join(texts)
    except Exception as e:
        print(f"[Thread] ❌ {tweet_url}: {e}", flush=True)
        return ""

# ─────────────────────────────────────────────────────────────────────────────
# Tier classification
# ─────────────────────────────────────────────────────────────────────────────

def classify_account(posts: list[dict], today_str: str) -> str:
    """
    S : avg_likes > 3000 OR max_likes > 10000
    A : avg_likes > 300  OR max_likes > 2000
    B : has recent posts but low engagement
    inactive: no posts in last 3 days
    """
    if not posts:
        return "inactive"

    today = datetime.strptime(today_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    recent = []
    for p in posts:
        ts = p.get("timestamp", "")
        if not ts:
            recent.append(p)
            continue
        try:
            post_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if (today - post_dt).days <= 3:
                recent.append(p)
        except Exception:
            recent.append(p)

    if not recent:
        return "inactive"

    likes_list = [p.get("likes", 0) for p in recent]
    avg_likes  = sum(likes_list) / len(likes_list)
    max_likes  = max(likes_list)

    if avg_likes > 3000 or max_likes > 10000:
        return "S"
    if avg_likes > 300 or max_likes > 2000:
        return "A"
    return "B"

# ─────────────────────────────────────────────────────────────────────────────
# Phase 1 – scan all accounts
# ─────────────────────────────────────────────────────────────────────────────

def phase1_scan(page: Page) -> tuple[dict, dict]:
    today_str, _ = get_dates()
    tier_map: dict[str, str]        = {}
    data_map: dict[str, list[dict]] = {}

    print(f"\n[Phase1] Scanning {len(ALL_ACCOUNTS)} accounts …", flush=True)

    for i, account in enumerate(ALL_ACCOUNTS):
        if elapsed() > PHASE1_DEADLINE:
            print(f"[Phase1] ⏰ Deadline hit at {i}/{len(ALL_ACCOUNTS)}, stopping early", flush=True)
            for remaining in ALL_ACCOUNTS[i:]:
                tier_map.setdefault(remaining, "B")
                data_map.setdefault(remaining, [])
            break

        print(f"[Phase1] ({i+1:03d}/{len(ALL_ACCOUNTS)}) @{account}", flush=True)
        posts = grok_search_account(page, account, limit=3)
        tier  = classify_account(posts, today_str)

        tier_map[account] = tier
        data_map[account] = posts
        time.sleep(0.8)

    counts = {t: sum(1 for v in tier_map.values() if v == t) for t in ("S", "A", "B", "inactive")}
    print(f"[Phase1] Done. S={counts['S']} A={counts['A']} B={counts['B']} inactive={counts['inactive']}", flush=True)
    return tier_map, data_map

# ─────────────────────────────────────────────────────────────────────────────
# Phase 2 – differential collection
# ─────────────────────────────────────────────────────────────────────────────

def phase2_collect(page: Page, tier_map: dict, data_map: dict) -> list[dict]:
    all_posts: list[dict] = []

    s_accounts = [a for a, t in tier_map.items() if t == "S"]
    a_accounts = [a for a, t in tier_map.items() if t == "A"]
    b_accounts = [a for a, t in tier_map.items() if t in ("B", "inactive")]

    print(f"\n[Phase2] S={len(s_accounts)} A={len(a_accounts)} B/inactive={len(b_accounts)}", flush=True)

    # S-tier: 10 posts + thread fetch for high-engagement
    for account in s_accounts:
        if elapsed() > GLOBAL_DEADLINE:
            print("[Phase2] ⏰ Global deadline, stopping S-tier", flush=True)
            break
        print(f"[Phase2][S] @{account}", flush=True)
        posts = grok_search_account(page, account, limit=10)
        for p in posts:
            p["tier"] = "S"
            if p.get("likes", 0) > 5000 and p.get("url"):
                p["thread"] = fetch_thread(page, p["url"])
        all_posts.extend(posts)
        time.sleep(1.0)

    # A-tier: 5 posts
    for account in a_accounts:
        if elapsed() > GLOBAL_DEADLINE:
            print("[Phase2] ⏰ Global deadline, stopping A-tier", flush=True)
            break
        print(f"[Phase2][A] @{account}", flush=True)
        posts = grok_search_account(page, account, limit=5)
        for p in posts:
            p["tier"] = "A"
            p.setdefault("qt", "")
        all_posts.extend(posts)
        time.sleep(0.8)

    # B/inactive: reuse Phase 1 data
    for account in b_accounts:
        for p in data_map.get(account, []):
            p["tier"] = tier_map.get(account, "B")
        all_posts.extend(data_map.get(account, []))

    print(f"[Phase2] Total posts collected: {len(all_posts)}", flush=True)
    return all_posts

# ─────────────────────────────────────────────────────────────────────────────
# LLM helpers
# ─────────────────────────────────────────────────────────────────────────────

def _get_proxies_from_env() -> Optional[dict]:
    proxy_url = (os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
                 or os.getenv("HTTP_PROXY") or os.getenv("http_proxy"))
    return {"https": proxy_url, "http": proxy_url} if proxy_url else None


def _get_openrouter_endpoints() -> list:
    env_eps = os.getenv("OPENROUTER_ENDPOINTS")
    if env_eps:
        return [e.strip() for e in env_eps.split(",") if e.strip()]
    return [
        "https://openrouter.ai/api/v1/chat/completions",
        "https://api.openrouter.ai/v1/chat/completions",
    ]


def _build_llm_prompt(combined_jsonl: str, today_str: str) -> str:
    return f"""你是一位资深AI科技分析师，专门撰写每日AI行业动态简报。

今日日期：{today_str}

以下是从X（推特）收集到的AI领域核心人物和机构今日最新推文数据（JSONL格式，每行一条）：

{combined_jsonl}

请基于以上数据，生成《AI吃瓜日报》。报告要求：
1. 按影响力和话题热度排序，S级账号优先
2. 覆盖：技术突破、产品发布、行业动态、观点争论
3. 中文撰写，面向中文AI从业者和爱好者
4. 结构：
   - 📌 今日头条（1-3条最重要新闻）
   - 🔥 热点话题（按话题聚合，每个话题含3-5条推文摘要）
   - 💡 观点集锦（有价值的个人观点）
   - 📊 数据统计（今日最高互动Top5）

请严格按以下分隔符格式输出三个部分：

===FEISHU_START===
[完整飞书日报，Markdown格式]
===FEISHU_END===

===WECHAT_START===
[微信版，纯文本，2000字以内，适合移动端]
===WECHAT_END===

===SUMMARY_START===
[3句话英文摘要，用于日志记录]
===SUMMARY_END===
"""


def _parse_llm_result(result: str) -> tuple[str, str, str, str]:
    """
    Parse LLM output into (full_result, feishu_content, wechat_content, summary).
    Falls back to full result if delimiters not found.
    """
    def _extract(text: str, start_tag: str, end_tag: str) -> str:
        try:
            start = text.index(start_tag) + len(start_tag)
            end   = text.index(end_tag, start)
            return text[start:end].strip()
        except ValueError:
            return ""

    feishu  = _extract(result, "===FEISHU_START===",  "===FEISHU_END===")
    wechat  = _extract(result, "===WECHAT_START===",  "===WECHAT_END===")
    summary = _extract(result, "===SUMMARY_START===", "===SUMMARY_END===")

    # Fallback: if no delimiters found, treat entire result as feishu content
    if not feishu:
        feishu = result

    return result, feishu, wechat, summary


def llm_call_kimi(combined_jsonl: str, today_str: str) -> tuple[str, str, str, str]:
    if not KIMI_API_KEY:
        print("[LLM/Kimi] ⚠️ KIMI_API_KEY not configured", flush=True)
        return "", "", "", ""

    max_data_chars = 200_000
    data   = combined_jsonl[:max_data_chars]
    prompt = _build_llm_prompt(data, today_str)

    try:
        env_temp    = os.getenv("KIMI_TEMPERATURE")
        temperature = float(env_temp) if env_temp else 1.0
    except Exception:
        temperature = 1.0

    for attempt in range(1, 4):
        try:
            print(f"[LLM/Kimi] Calling kimi-k2.5 (attempt {attempt}/3, temp={temperature})", flush=True)
            resp = requests.post(
                "https://api.moonshot.cn/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {KIMI_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model":       "kimi-k2.5",
                    "messages":    [{"role": "user", "content": prompt}],
                    "temperature": temperature,
                    "max_tokens":  16000,
                },
                timeout=300,
            )
            resp.raise_for_status()
            result = resp.json()["choices"][0]["message"]["content"].strip()
            print("[LLM/Kimi] ✅ Success", flush=True)
            return _parse_llm_result(result)
        except Exception as e:
            print(f"[LLM/Kimi] attempt {attempt} failed: {e}", flush=True)
            if attempt < 3:
                time.sleep(2 ** attempt)

    print("[LLM/Kimi] ❌ All attempts failed", flush=True)
    return "", "", "", ""


def llm_call_claude(combined_jsonl: str, today_str: str) -> tuple[str, str, str, str]:
    if not OPENROUTER_API_KEY:
        print("[LLM/Claude] ⚠️ OPENROUTER_API_KEY not configured", flush=True)
        return "", "", "", ""

    max_data_chars = 200_000
    data      = combined_jsonl[:max_data_chars]
    prompt    = _build_llm_prompt(data, today_str)
    proxies   = _get_proxies_from_env()
    endpoints = _get_openrouter_endpoints()

    for ep in endpoints:
        print(f"[LLM/Claude] Trying endpoint: {ep}", flush=True)
        network_err = False
        for attempt in range(1, 4):
            try:
                print(f"[LLM/Claude] POST (attempt {attempt}/3)", flush=True)
                resp = requests.post(
                    ep,
                    headers={
                        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                        "Content-Type":  "application/json",
                        "HTTP-Referer":  "https://github.com/PrinskiNG/X_AI_GitHub",
                        "X-Title":       "AI吃瓜日报",
                    },
                    json={
                        "model":       os.getenv("OPENROUTER_MODEL", "anthropic/claude-3-5-sonnet"),
                        "messages":    [{"role": "user", "content": prompt}],
                        "temperature": 0.7,
                        "max_tokens":  16000,
                    },
                    timeout=300,
                    proxies=proxies,
                )
                resp.raise_for_status()
                result = resp.json()["choices"][0]["message"]["content"].strip()
                print("[LLM/Claude] ✅ Success", flush=True)
                return _parse_llm_result(result)
            except Exception as e:
                print(f"[LLM/Claude] attempt {attempt} at {ep} failed: {e}", flush=True)
                if attempt < 3:
                    time.sleep((2 ** attempt) + 0.5)
                else:
                    if isinstance(e, (ConnectionError, Timeout)) or "NameResolutionError" in str(e):
                        print(f"[LLM/Claude] Network/DNS error on {ep}, trying next endpoint", flush=True)
                        network_err = True
        if network_err:
            continue

    print("[LLM/Claude] ❌ All endpoints/attempts failed", flush=True)
    return "", "", "", ""


def llm_call_with_fallback(combined_jsonl: str, today_str: str) -> tuple[str, str, str, str]:
    """Try Kimi first, fall back to Claude if Kimi fails."""
    print("\n[LLM] Trying Kimi …", flush=True)
    result = llm_call_kimi(combined_jsonl, today_str)
    if result[0]:
        return result

    print("[LLM] Kimi failed, falling back to Claude …", flush=True)
    result = llm_call_claude(combined_jsonl, today_str)
    if result[0]:
        return result

    print("[LLM] ❌ Both LLMs failed", flush=True)
    return "", "", "", ""

# ─────────────────────────────────────────────────────────────────────────────
# Feishu push
# ─────────────────────────────────────────────────────────────────────────────

def push_to_feishu(content: str, title: str = "AI吃瓜日报"):
    webhooks = get_feishu_webhooks()
    if not webhooks:
        print("[Feishu] ⚠️ No webhook URLs configured", flush=True)
        return

    # Split long content into chunks ≤ 4000 chars (Feishu limit)
    chunk_size = 4000
    chunks = [content[i:i + chunk_size] for i in range(0, len(content), chunk_size)]

    for i, chunk in enumerate(chunks):
        header = f"**{title}**" + (f"（{i+1}/{len(chunks)}）" if len(chunks) > 1 else "")
        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": title}},
                "elements": [{"tag": "markdown", "content": f"{header}\n\n{chunk}"}],
            },
        }
        for url in webhooks:
            try:
                resp = requests.post(url, json=payload, timeout=30)
                resp.raise_for_status()
                print(f"[Feishu] ✅ Chunk {i+1}/{len(chunks)} sent", flush=True)
            except Exception as e:
                print(f"[Feishu] ❌ Send failed: {e}", flush=True)
                # Fallback to plain text
                try:
                    requests.post(
                        url,
                        json={"msg_type": "text", "content": {"text": f"{header}\n\n{chunk}"}},
                        timeout=30,
                    )
                except Exception:
                    pass
        if i < len(chunks) - 1:
            time.sleep(1)

# ─────────────────────────────────────────────────────────────────────────────
# Save outputs
# ─────────────────────────────────────────────────────────────────────────────

def save_outputs(all_posts: list[dict], tier_map: dict,
                 full_result: str, feishu: str, wechat: str, summary: str,
                 today_str: str):
    # Raw posts JSONL
    posts_path = DEBUG_DIR / "posts.jsonl"
    with open(posts_path, "w", encoding="utf-8") as f:
        for p in all_posts:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")

    # Tier map
    tier_path = DEBUG_DIR / "tier_map.json"
    with open(tier_path, "w", encoding="utf-8") as f:
        json.dump(tier_map, f, ensure_ascii=False, indent=2)

    # Full LLM output
    if full_result:
        (DEBUG_DIR / "llm_full_output.txt").write_text(full_result, encoding="utf-8")

    # Feishu markdown
    if feishu:
        (DEBUG_DIR / f"report_feishu_{today_str}.md").write_text(feishu, encoding="utf-8")

    # WeChat text
    if wechat:
        (DEBUG_DIR / f"report_wechat_{today_str}.txt").write_text(wechat, encoding="utf-8")

    # Summary JSON
    summary_data = {
        "date":         today_str,
        "total_posts":  len(all_posts),
        "tier_counts":  {t: sum(1 for v in tier_map.values() if v == t)
                         for t in ("S", "A", "B", "inactive")},
        "llm_summary":  summary,
        "feishu_chars": len(feishu),
        "wechat_chars": len(wechat),
        "elapsed_min":  round(elapsed() / 60, 1),
    }
    (DEBUG_DIR / "summary.json").write_text(
        json.dumps(summary_data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[Save] ✅ Outputs written to {DEBUG_DIR}/", flush=True)

# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def main():
    today_str, yesterday_str = get_dates()
    print(f"\n{'='*60}", flush=True)
    print(f"  AI吃瓜日报  |  {today_str}  |  v2.0", flush=True)
    print(f"{'='*60}\n", flush=True)

    check_cookie_expiry()

    if not GROK_COOKIES_JSON:
        print("[Main] ❌ SUPER_GROK_COOKIES is not set. Cannot proceed.", flush=True)
        # Push error notice to Feishu
        for url in get_feishu_webhooks():
            try:
                requests.post(url,
                              json={"msg_type": "text",
                                    "content": {"text": f"❌ {today_str} 日报失败：SUPER_GROK_COOKIES 未配置"}},
                              timeout=15)
            except Exception:
                pass
        return

    is_storage_state = prepare_session_file()

    tier_map: dict  = {}
    data_map: dict  = {}
    all_posts: list = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ],
        )

        context_kwargs = {
            "viewport": {"width": 1280, "height": 800},
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            "locale": "en-US",
        }

        if is_storage_state:
            context = browser.new_context(storage_state="session_state.json", **context_kwargs)
        else:
            context = browser.new_context(**context_kwargs)
            load_raw_cookies(context)

        page = context.new_page()

        # Verify login
        try:
            page.goto("https://x.com/home", timeout=30000, wait_until="domcontentloaded")
            time.sleep(3)
            if "login" in page.url.lower() or page.query_selector('[data-testid="loginButton"]'):
                print("[Main] ❌ Not logged in – cookie may be expired", flush=True)
                for url in get_feishu_webhooks():
                    try:
                        requests.post(url,
                                      json={"msg_type": "text",
                                            "content": {"text": f"❌ {today_str} 日报失败：Cookie 已失效，请更新 SUPER_GROK_COOKIES"}},
                                      timeout=15)
                    except Exception:
                        pass
                context.close()
                browser.close()
                return
            print("[Main] ✅ Login verified", flush=True)
        except Exception as e:
            print(f"[Main] ⚠️ Login check failed: {e}", flush=True)

        # Phase 1
        tier_map, data_map = phase1_scan(page)

        # Phase 2
        all_posts = phase2_collect(page, tier_map, data_map)

        # Save session
        save_and_renew_session(context)

        context.close()
        browser.close()

    # Build JSONL for LLM
    combined_jsonl = "\n".join(
        json.dumps(p, ensure_ascii=False) for p in all_posts
    )

    # LLM report
    full_result, feishu, wechat, summary = llm_call_with_fallback(combined_jsonl, today_str)

    # Save everything
    save_outputs(all_posts, tier_map, full_result, feishu, wechat, summary, today_str)

    # Push to Feishu
    if feishu:
        push_to_feishu(feishu, title=f"AI吃瓜日报 {today_str}")
    else:
        print("[Main] ⚠️ No report content to push", flush=True)
        for url in get_feishu_webhooks():
            try:
                requests.post(url,
                              json={"msg_type": "text",
                                    "content": {"text": f"⚠️ {today_str} 日报：LLM 未返回有效内容，共采集 {len(all_posts)} 条推文"}},
                              timeout=15)
            except Exception:
                pass

    print(f"\n[Main] ✅ Done in {elapsed()/60:.1f} min | posts={len(all_posts)}", flush=True)


if __name__ == "__main__":
    main()
