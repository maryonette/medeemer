"""
TailsTopia code redeemer.

Polls a Discord channel for new messages, treats every word in them as a
candidate code, and redeems each one on the site's /redeem page (SITE_URL),
on every account. Also redeems confirmed stream codes handed over by the fetcher
(new_codes.json, downloaded by the workflow).

Environment variables (set as GitHub Actions secrets or in a .env):
  DISCORD_AUTH        Value for the Authorization header when reading Discord.
                      Bot token:  "Bot <token>"
                      User token: "<token>"   (against Discord ToS - use a throwaway account)
  DISCORD_CHANNEL_ID  ID of the code channel (right-click channel -> Copy Channel ID)
  SITE_COOKIES        One account per line:  name|__Secure-authjs.session-token=<value>
                      Codes are redeemed on each account, in this order.
  SITE_COOKIE         Used only if SITE_COOKIES is empty: a single account called "main".
  ALERT_WEBHOOK       Optional. Discord webhook for the redeem report channel.
  PAUSE_REDEEM        "true" = pass-through mode: nothing is redeemed. Confirmed stream codes
                      go straight to the friend group channel; Discord code-channel posts
                      are skipped (not queued for later).
  IGNORE_USERS        Optional. Posts in the code channel from these Discord users are
                      skipped. Comma-separated usernames, display names or user IDs.
                      Webhook posts are always skipped.
  FRIENDS_WEBHOOK     Optional. Friend group channel: each STREAM code that worked on at
                      least one account (success or already used) is posted there once.
                      Codes from the Discord code channel are not reposted.

State is kept in state.json (last seen message ID, codes waiting, codes tried).

Anti-spam behavior:
  - First run only records the newest post. Old codes are never tried.
  - Posts older than MAX_AGE_HOURS are ignored (e.g. after the bot was down).
  - At most MAX_PER_RUN codes per run; the rest wait for the next run.
  - Random 8-20 s gap between every attempt (also between accounts).
  - Any reply it doesn't recognize stops the run (could be a rate-limit message).
  - A logged-out account: codes are skipped for it (not queued). One alert when it
    logs out, one when it works again. It gets one test attempt per run with codes.
  - An account with a request error is skipped for the rest of the run; its codes
    stay queued and are retried next run.
"""

import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# The site moved from tailstopia.online in Dec 2026; set SITE_URL (variable or secret) if it moves again
SITE = (os.environ.get("SITE_URL") or "https://tailstopia.12tails-th.com").rstrip("/")
DISCORD_API = "https://discord.com/api/v10"
BKK = timezone(timedelta(hours=7))
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
STREAM_CODES_FILE = Path(os.environ.get("STREAM_CODES_FILE", "new_codes.json"))
# First poster of a working code-channel code gets a leaderboard point (quests.py finalize adds it)
AWARDS_FILE = Path(os.environ.get("AWARDS_FILE", "discord_awards.json"))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "3"))
MAX_AGE_HOURS = float(os.environ.get("MAX_AGE_HOURS", "48"))
GAP_SECONDS = (8, 20)

# Known server replies (message field of the action result)
MESSAGES = {
    "คุณใช้โค้ดนี้ไปแล้ว": "already_used",
    "โค้ดนี้หมดอายุแล้ว": "expired",
    "กรุณากรอกโค้ดให้ถูกต้อง": "invalid",
    "โค้ดไม่ถูกต้องหรือถูกปิดใช้งาน": "invalid",   # invalid or disabled
    "กรุณาเข้าสู่ระบบก่อน": "not_logged_in",
}

# A candidate code: letters/digits plus a few safe symbols, 4-64 chars.
# Thai letters are allowed since some past codes were in Thai.
# Common words that are never codes (lowercase)
NOT_CODES = {
    "tiktok", "twitch", "youtube", "live", "code", "codes", "link", "watch", "stream",
    "possible", "confirmed", "screen", "pinned", "chat", "discord", "redeem",
    "โค้ด", "โค๊ด", "ไลฟ์", "สตรีม",
}

CODE_RE = re.compile(r"^[0-9A-Za-z฀-๿_\-]{4,64}$")


def env(name, required=True):
    value = os.environ.get(name, "").strip()
    if required and not value:
        sys.exit(f"Missing environment variable: {name}")
    return value


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"last_message_id": None, "tried": {}, "pending": []}


def save_state(state):
    if len(state.get("verified", {})) > 300:
        state["verified"] = dict(list(state["verified"].items())[-300:])
    for name in state["tried"]:
        state["tried"][name] = state["tried"][name][-2000:]  # keep the file small
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def alert(text, hook_env="ALERT_WEBHOOK"):
    print(text)
    hook = env(hook_env, required=False)
    if hook:
        try:
            r = requests.post(hook, json={"content": text[:1900]}, timeout=15)
            if r.status_code >= 300:
                print(f"Alert failed: HTTP {r.status_code} {r.text[:200]}")
        except requests.RequestException as e:
            print(f"Alert failed: {e}")


# ---------------------------------------------------------------- Discord

def fetch_new_messages(state):
    """Return new messages (oldest first). On first run, look at the last 20 only."""
    headers = {"Authorization": env("DISCORD_AUTH"), "User-Agent": USER_AGENT}
    url = f"{DISCORD_API}/channels/{env('DISCORD_CHANNEL_ID')}/messages"
    params = {"limit": 50}
    if state["last_message_id"]:
        params["after"] = state["last_message_id"]
    else:
        params["limit"] = 1  # first run: just find the newest post

    r = None
    for attempt in (1, 2):
        try:
            r = requests.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException as e:
            # Discord slow or down: try once more, then skip Discord this run.
            # Nothing is lost: the same posts are read next run (last seen post unchanged).
            print(f"Discord read failed (try {attempt}): {e.__class__.__name__}")
            if attempt == 2:
                print("Skipping the Discord code channel this run.")
                return []
            time.sleep(5)
            continue
        if r.status_code == 429:
            wait = r.json().get("retry_after", 5)
            print(f"Discord rate limit, waiting {wait}s")
            time.sleep(float(wait) + 0.5)
            continue
        break
    if r.status_code in (401, 403):
        alert(f"Discord auth failed ({r.status_code}). Token revoked or no channel access.")
        sys.exit(1)
    r.raise_for_status()
    messages = r.json()
    return sorted(messages, key=lambda m: int(m["id"]))


def is_ignored(message):
    """True for webhook posts (never read), or if the post's author is on the
    IGNORE_USERS list (username, display name or ID)."""
    if message.get("webhook_id"):
        return True
    ignore = {x.strip().lower() for x in env("IGNORE_USERS", required=False).split(",") if x.strip()}
    if not ignore:
        return False
    a = message.get("author") or {}
    names = {str(a.get(k, "")).lower() for k in ("id", "username", "global_name")}
    return bool(ignore & names)


def extract_codes(text):
    """The channel only carries codes, so every plausible word is a candidate."""
    text = re.sub(r"<[@#:a-z][^>]*>", " ", text)      # mentions, channels, custom emoji
    text = re.sub(r"https?://\S+", " ", text)           # links
    text = re.sub(r"[`*_~|>]", " ", text)               # markdown symbols
    words = re.split(r"[\s,;]+", text)
    codes = []
    for w in words:
        w = w.strip(".:!()[]{}\"'")
        if CODE_RE.match(w) and w.lower() not in NOT_CODES and w not in codes:
            codes.append(w)
    return codes


# ---------------------------------------------------------------- Site

def load_accounts():
    """[(name, cookie)] from SITE_COOKIES (name|cookie per line), else SITE_COOKIE as 'main'."""
    accounts = []
    for line in env("SITE_COOKIES", required=False).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, cookie = line.split("|", 1) if "|" in line else (f"account{len(accounts) + 1}", line)
        accounts.append((name.strip(), cookie.strip()))
    if not accounts:
        accounts = [("main", env("SITE_COOKIE"))]
    return accounts


def make_site_session(cookie):
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Cookie": cookie,
        "Origin": SITE,
        "Referer": f"{SITE}/redeem",
    })
    return s


def get_page(s, url, tries=2):
    """GET with a long timeout and one retry; the site is slow at times."""
    for i in range(tries):
        try:
            return s.get(url, timeout=45).text
        except requests.RequestException:
            if i == tries - 1:
                raise
            time.sleep(15)


def find_action_id(s):
    """The redeemCode action ID changes on every site update, so look it up each run."""
    html = get_page(s, f"{SITE}/redeem")
    chunks = sorted(set(re.findall(r"/_next/static/chunks/[\w.\-]+\.js", html)))
    for path in chunks:
        js = get_page(s, SITE + path)
        m = re.search(r'createServerReference\)\("([0-9a-f]+)"[^)]*"redeemCode"', js)
        if m:
            return m.group(1)
    return None


def redeem(s, action_id, code):
    files = {
        "_1_code": (None, code),
        "0": (None, '[null,"$K1"]'),
    }
    r = s.post(
        f"{SITE}/redeem",
        headers={"Next-Action": action_id, "Accept": "text/x-component"},
        files=files,
        timeout=45,
        allow_redirects=False,
    )
    if 300 <= r.status_code < 400:  # r.is_redirect is False when the Location header is missing
        where = r.headers.get("location", "")
        # A redirect to a sign-in page means this account's session cookie is dead
        if re.search(r"login|signin|sign-in|/auth", where, re.I):
            return "not_logged_in", f"HTTP {r.status_code} to {where}"
        if not where:  # say what the page was, to tell a login page from a site/proxy page
            title = re.search(r"<title[^>]*>(.*?)</title>", r.text or "", re.I | re.S)
            hints = [h for h in ("login", "signin", "cloudflare", "maintenance") if h in (r.text or "").lower()]
            where = f"(no location; page title {title.group(1).strip()[:80]!r}" if title else "(no location"
            where += f"; mentions {', '.join(hints)})" if hints else ")"
        if where.startswith("http") and not where.startswith(SITE):
            return "error", (f"HTTP {r.status_code} to {where} — the site moved. Set the SITE_URL "
                             f"variable to {where.split('/redeem')[0]} and log in there for fresh cookies")
        return "error", f"HTTP {r.status_code} to {where}"
    if r.status_code != 200 or "text/x-component" not in r.headers.get("content-type", ""):
        return "error", f"HTTP {r.status_code}, content-type {r.headers.get('content-type')}"

    r.encoding = "utf-8"
    raw = r.text
    for line in raw.splitlines():
        if not line.startswith("1:"):
            continue
        try:
            result = json.loads(line[2:])
        except json.JSONDecodeError:
            return "unknown", raw[:800]
        if not isinstance(result, dict):
            return "unknown", raw[:800]
        if result.get("ok") is True:
            # Known shape: {"ok":true,"acacia":null,"jil":null,"item":true,"delivery":{"status":"DELIVERED"}}
            parts = []
            if result.get("item"):
                parts.append("item")
            if result.get("acacia"):
                parts.append(f"+{result['acacia']} Acacia")
            if result.get("jil"):
                parts.append(f"+{result['jil']} Jil")
            delivery = (result.get("delivery") or {}).get("status", "?")
            summary = ", ".join(parts) or "reward"
            if delivery != "DELIVERED":
                return "success", f"{summary} - delivery {delivery}! Check the site, may need 'resend'. Raw: {raw[:500]}"
            return "success", f"{summary}, delivered to mailbox"
        msg = str(result.get("message", ""))
        status = MESSAGES.get(msg)
        return (status, msg) if status else ("unknown", raw[:800])
    return "unknown", raw[:800]


# ---------------------------------------------------------------- Main

def age_hours(iso_ts):
    posted = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - posted).total_seconds() / 3600


def main():
    state = load_state()
    state.setdefault("pending", [])
    accounts = load_accounts()
    names = [n for n, _ in accounts]

    # Old single-account state: its tried list belongs to the first account
    if isinstance(state.get("tried"), list):
        state["tried"] = {names[0]: state["tried"]}
    for n in names:
        state["tried"].setdefault(n, [])
    state.setdefault("logged_out", [])
    state.setdefault("friends_sent", [])
    state.setdefault("verified", {})   # code -> first site answer, for codes the fetcher asked to verify
    state["pending"] = [p for p in state["pending"] if p["code"].lower() not in NOT_CODES]
    if not state.get("cleanup_v1"):
        # One-time: drop words picked up from the bot's own notes before webhook posts
        # were skipped (plain lowercase English, no digits, e.g. "check", "yourself")
        state["pending"] = [p for p in state["pending"] if not re.fullmatch(r"[a-z]+", p["code"])]
        state["cleanup_v1"] = True
    for item in state["pending"]:
        item.setdefault("done", {})
        item.setdefault("source", "discord")

    def tried_everywhere(code):
        return all(code in state["tried"][n] for n in names)

    queued = {p["code"] for p in state["pending"]}

    pause = env("PAUSE_REDEEM", required=False)
    print(f"PAUSE_REDEEM setting received: {pause!r}")
    state.setdefault("verified", {})
    if pause.lower() in ("true", "1", "yes", "on"):
        pass_through(state)
        return

    # 1. Read new posts in the Discord code channel
    first_run = state["last_message_id"] is None
    messages = fetch_new_messages(state)
    if messages:
        state["last_message_id"] = messages[-1]["id"]
    if first_run:
        alert("TailsTopia redeemer started. Watching for new codes from now on (old posts skipped).")
    else:
        # Codes a webhook/bot/ignored account showed first: nobody earns a point by repeating them
        no_credit = state.setdefault("no_credit", [])
        for m in messages:
            a = m.get("author") or {}
            if is_ignored(m) or a.get("bot"):
                text = " ".join([m.get("content", "")] + [f"{e.get('title') or ''} {e.get('description') or ''}"
                                                          for e in m.get("embeds") or []])
                no_credit += [c.lower() for c in extract_codes(text)]
            if age_hours(m["timestamp"]) > MAX_AGE_HOURS or is_ignored(m):
                continue
            for c in extract_codes(m.get("content", "")):
                if not tried_everywhere(c) and c not in queued:
                    finder = {k: a.get(k) for k in ("id", "username", "global_name", "avatar")}
                    if c.lower() in no_credit:
                        finder = {}
                    state["pending"].append({"code": c, "posted": m["timestamp"], "source": "discord",
                                             "done": {}, "finder": finder if a.get("id") else None,
                                             "msg_id": m["id"]})
                    queued.add(c)
        state["no_credit"] = no_credit[-1000:]

    # 2. Confirmed stream codes from the fetcher
    if STREAM_CODES_FILE.exists():
        for f in json.loads(STREAM_CODES_FILE.read_text(encoding="utf-8")):
            c = f["code"]
            if f.get("verify") and c in state["verified"]:
                continue  # already answered (resent by the fetcher)
            if not tried_everywhere(c) and c not in queued:
                state["pending"].append({"code": c, "posted": f["found_at"], "source": f.get("source", "stream"),
                                         "kind": f.get("kind", ""), "verify": bool(f.get("verify")),
                                         "quest": f.get("quest"), "done": {}})
                queued.add(c)

    # Drop queued codes that have gotten too old
    state["pending"] = [p for p in state["pending"] if age_hours(p["posted"]) <= MAX_AGE_HOURS]
    if not state["pending"]:
        print("No new codes.")
        save_state(state)
        return

    # 3. Redeem a few codes, on each account, slowly
    sessions = {n: make_site_session(c) for n, c in accounts}
    try:
        action_id = find_action_id(sessions[names[0]])
    except requests.RequestException as e:
        # Site down or not answering: keep every code queued, alert once per outage
        down = state.get("site_down_since")
        if not down:
            state["site_down_since"] = datetime.now(timezone.utc).isoformat()
            alert(f"⚠️ {SITE} is not answering ({type(e).__name__}). Codes stay queued and are retried "
                  f"every run. You'll get one more message when it works again.")
        save_state(state)
        print(f"Site not answering: {e}")
        return
    if state.pop("site_down_since", None):
        alert(f"✅ {SITE} answers again. Redeeming queued codes now.")
    if not action_id:
        save_state(state)
        alert("Could not find the redeemCode action ID. Site changed or the first account's login expired.")
        sys.exit(1)

    broken = {}       # account -> reason; skipped for the rest of this run
    results = []
    attempts = 0
    for item in list(state["pending"][:MAX_PER_RUN]):
        code = item["code"]
        parts = []
        for n in names:
            if broken.get(n) == "not_logged_in":
                item["done"][n] = "skipped (not logged in)"  # not queued for later
                parts.append((n, "not_logged_in", ""))
                continue
            if n in item["done"] or n in broken:
                continue
            if code in state["tried"][n]:
                item["done"][n] = "tried before"
                continue
            if attempts:
                time.sleep(random.uniform(*GAP_SECONDS))
            attempts += 1
            try:
                status, detail = redeem(sessions[n], action_id, code)
            except requests.RequestException as e:
                status, detail = "error", f"{type(e).__name__}, site did not answer"
            print(f"{code} [{n}]: {status} {detail}")

            if status == "unknown":
                # Could be a rate limit: stop everything, keep the code queued
                save_state(state)
                report(results + ([format_result(code, item["source"], parts)] if parts else []), state)
                alert(f"Stopped at `{code}` on account `{n}`: {detail}\nUnrecognized reply, maybe a rate limit.")
                sys.exit(1)
            if status == "not_logged_in":
                # Not queued for this account: the code is skipped for it, not retried later
                broken[n] = status
                item["done"][n] = "skipped (not logged in)"
                parts.append((n, status, detail))
                if n not in state["logged_out"]:  # alert once, until it works again
                    state["logged_out"].append(n)
                    alert(f"⚠️ Account `{n}` is NOT LOGGED IN. Codes are skipped for it until you update its "
                          f"line in SITE_COOKIES ({n}|__Secure-authjs.session-token=<value>).")
                continue
            if status == "error":
                broken[n] = status
                alert(f"⚠️ Account `{n}`: request failed ({detail}). Its codes stay queued and are retried next run.")
                parts.append((n, status, detail))
                continue
            if n in state["logged_out"]:
                state["logged_out"].remove(n)
                alert(f"✅ Account `{n}` is logged in again.")

            item["done"][n] = status
            # Remember the site's answer for every code (quests and the fetcher read this).
            # A working answer is never overwritten by a later failure.
            if state["verified"].get(code) not in ("success", "already_used"):
                state["verified"][code] = status
            state["tried"][n].append(code)
            parts.append((n, status, detail))

            if item.get("verify"):
                # First real answer for an unconfirmed code decides if it's a code at all
                state["verified"][code] = status
                item["verify"] = False
                if status in ("success", "already_used"):
                    how = item.get("kind", "").replace("verify (", "").rstrip(")") or "unconfirmed"
                    alert(f"🎁 {code} · {item['source']} ({how}, confirmed by redeem) · "
                          f"{datetime.now(BKK):%H:%M}", hook_env="CODES_WEBHOOK")
                else:
                    # Not a code: don't try it on the other accounts
                    for other in names:
                        item["done"].setdefault(other, "not a code")
                    break

        share_with_friends(item, state)
        award_finder(item)
        if all(n in item["done"] for n in names):
            state["pending"].remove(item)
        if parts:
            results.append(format_result(code, item["source"], parts))

    save_state(state)
    report(results, state)
    if len(broken) == len(names):
        sys.exit(1)


def award_finder(item):
    """Code-channel code that works (success / already used on any account): its first poster
    earns a point. Handed to quests.py through AWARDS_FILE, once per code."""
    if not item.get("finder") or item.get("awarded"):
        return
    if not any(v in ("success", "already_used") for v in item["done"].values()):
        return
    item["awarded"] = True
    awards = json.loads(AWARDS_FILE.read_text(encoding="utf-8")) if AWARDS_FILE.exists() else []
    awards.append({"code": item["code"], "finder": item["finder"],
                   "at": datetime.now(timezone.utc).isoformat()})
    AWARDS_FILE.write_text(json.dumps(awards, ensure_ascii=False), encoding="utf-8")
    print(f"point: {item['code']} first posted by {item['finder'].get('username')}")
    if item.get("msg_id"):
        react_ok(item["msg_id"])


def react_ok(message_id):
    """✅ on the code-channel post, so the poster sees their code worked."""
    try:
        r = requests.put(f"{DISCORD_API}/channels/{env('DISCORD_CHANNEL_ID')}/messages/{message_id}"
                         f"/reactions/%E2%9C%85/@me",
                         headers={"Authorization": env("DISCORD_AUTH"), "User-Agent": USER_AGENT},
                         timeout=15)
        if r.status_code >= 300:
            # 403 = the account may not add reactions in that channel
            print(f"Reaction failed: HTTP {r.status_code} {r.text[:120]}")
    except requests.RequestException as e:
        print(f"Reaction failed: {e}")


def share_with_friends(item, state):
    """Post a code to the friend group once it's known to work:
    success or 'already used' on at least one account. Never expired/invalid ones."""
    if item.get("quest"):
        return  # quest codes are shown on the quest card itself
    code = item["code"]
    if item.get("source", "discord") == "discord":
        return  # codes from the Discord code channel aren't reposted; stream codes only
    if code in state["friends_sent"]:
        return
    if not any(v in ("success", "already_used") for v in item["done"].values()):
        return
    post_to_friends(code, item.get("source", "discord"), state)


PLATFORM_NAMES = {"youtube": "YouTube", "twitch": "Twitch", "tiktok": "TikTok"}


def post_to_friends(code, src, state):
    """Post a code to the friend group channel once: plain code as the message text,
    plus a box with the code in a code block and where it came from."""
    if code in state["friends_sent"]:
        return
    where = "Discord" if src == "discord" else (
        f"{src.split(' ', 1)[1]} ({PLATFORM_NAMES.get(src.split(' ', 1)[0], src.split(' ', 1)[0].capitalize())})" if " " in src else src)
    # Message text = the code only, so "Copy Text" copies just the code.
    # Where it came from goes in a small embed underneath (not copied).
    print(f"friends: {code} · {where}")
    hook = env("FRIENDS_WEBHOOK", required=False)
    if not hook:
        print("FRIENDS_WEBHOOK not set, friend post skipped")
        return
    # Both ways to copy: message text = plain code (Copy Text gives just the code),
    # box underneath = the code in a code block + where it came from.
    body = {"content": code,
            "embeds": [{"description": f"```\n{code}\n```\n{where}", "color": 0xF5A623}]}
    problem = None
    for attempt in range(2):
        try:
            r = requests.post(hook, json=body, timeout=15)
        except requests.RequestException as e:
            problem = type(e).__name__
            continue
        if r.ok:
            state["friends_sent"] = (state["friends_sent"] + [code])[-500:]
            return
        problem = f"HTTP {r.status_code}: {r.text[:200]}"
        if r.status_code == 429 and attempt == 0:  # Discord rate limit: wait as told, try once more
            try:
                time.sleep(min(float(r.json().get("retry_after", 2)), 10))
            except ValueError:
                time.sleep(2)
            continue
        break
    # requests doesn't raise on 4xx/5xx, so a deleted/bad webhook used to fail silently
    print(f"Friends post failed: {problem}")
    alert(f"⚠️ Could not post `{code}` to the friend channel ({problem}). Post it by hand; "
          f"if it says 404/401, the FRIENDS_WEBHOOK URL is wrong or the webhook was deleted.")


MARKS = {
    "success": "✅", "already_used": "⚪", "expired": "⏰", "invalid": "❌",
    "not_logged_in": "⚠️", "error": "⚠️",
}
NOTES = {
    "already_used": "already used", "expired": "expired", "invalid": "invalid",
    "not_logged_in": "not logged in", "error": "error",
}


def format_result(code, source, parts):
    """Two lines per code:
         **R9F8BQ22** · twitch jiyuina
         ✅ main  ✅ Pippy  ⚪ alt2 (already used)
    Logged-out accounts are left out. Returns None (code not reported) unless
    at least 1 account succeeded or at least 2 failed."""
    parts = [p for p in parts if p[1] != "not_logged_in"]
    successes = sum(1 for p in parts if p[1] == "success")
    if successes < 1 and len(parts) - successes < 2:
        return None
    marks = []
    for name, status, detail in parts:
        note = NOTES.get(status, "")
        if status == "success" and "delivery" in detail:  # reward not delivered: say so
            note = detail.split(" Raw:")[0]
        marks.append(f"{MARKS.get(status, '❔')} {name}" + (f" ({note})" if note else ""))
    return f"**{code}** · {source}\n" + "  ".join(marks)


def pass_through(state):
    """Paused: redeem nothing. Stream codes go straight to the friend group, including
    ones the fetcher would normally test by redeeming (unlabeled codes): with redeeming
    paused there's no way to test them, so they're passed through untested.
    Discord code-channel posts are read past, so nothing piles up for when it resumes."""
    messages = fetch_new_messages(state)
    if messages:
        state["last_message_id"] = messages[-1]["id"]
    if STREAM_CODES_FILE.exists():
        for f in json.loads(STREAM_CODES_FILE.read_text(encoding="utf-8")):
            if f.get("quest"):
                continue  # quest turn-ins can't be checked while paused; quests.py handles them
            if f.get("verify") and state["verified"].get(f["code"]) not in (None, "success", "already_used"):
                continue  # the site already said it's not a code
            post_to_friends(f["code"], f.get("source", "stream"), state)
    print("Redeeming paused (PAUSE_REDEEM=true): pass-through only.")
    save_state(state)


def report(results, state):
    results = [r for r in results if r]
    if not results:
        return
    left = len(state["pending"])
    alert("\n\n".join(results) + (f"\n\n{left} code(s) still queued" if left else ""))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        import traceback
        tb = traceback.format_exc()
        print(tb)
        alert(f"Redeemer crashed:\n```{tb[-1500:]}```")
        sys.exit(1)
