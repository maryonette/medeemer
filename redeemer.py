"""
TailsTopia code redeemer.

Polls a Discord channel for new messages, treats every word in them as a
candidate code, and redeems each one on https://tailstopia.online/redeem.

Environment variables (set as GitHub Actions secrets or in a .env):
  DISCORD_AUTH        Value for the Authorization header when reading Discord.
                      Bot token:  "Bot <token>"
                      User token: "<token>"   (against Discord ToS - use a throwaway account)
  DISCORD_CHANNEL_ID  ID of the code channel (right-click channel -> Copy Channel ID)
  SITE_COOKIE         Full Cookie header copied from tailstopia.online
                      (DevTools -> Network -> any request -> Request Headers -> cookie)
  ALERT_WEBHOOK       Optional. Discord webhook URL in your own server for results.

State is kept in state.json (last seen message ID, codes waiting, codes tried).

Anti-spam behavior:
  - First run only records the newest post. Old codes are never tried.
  - Posts older than MAX_AGE_HOURS are ignored (e.g. after the bot was down).
  - At most MAX_PER_RUN codes per run; the rest wait for the next run.
  - Random 8-20 s gap between attempts.
  - Any reply it doesn't recognize stops the run (could be a rate-limit message).
"""

import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

SITE = "https://tailstopia.online"
DISCORD_API = "https://discord.com/api/v10"
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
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
    "กรุณาเข้าสู่ระบบก่อน": "not_logged_in",
}

# A candidate code: letters/digits plus a few safe symbols, 4-64 chars.
# Thai letters are allowed since some past codes were in Thai.
CODE_RE = re.compile(r"^[0-9A-Za-z฀-๿_\-]{4,64}$")


def env(name, required=True):
    value = os.environ.get(name, "").strip()
    if required and not value:
        sys.exit(f"Missing environment variable: {name}")
    return value


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"last_message_id": None, "tried": [], "pending": []}


def save_state(state):
    state["tried"] = state["tried"][-2000:]  # keep the file small
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def alert(text):
    print(text)
    hook = env("ALERT_WEBHOOK", required=False)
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

    r = requests.get(url, headers=headers, params=params, timeout=20)
    if r.status_code == 429:
        wait = r.json().get("retry_after", 5)
        print(f"Discord rate limit, waiting {wait}s")
        time.sleep(float(wait) + 0.5)
        r = requests.get(url, headers=headers, params=params, timeout=20)
    if r.status_code in (401, 403):
        alert(f"Discord auth failed ({r.status_code}). Token revoked or no channel access.")
        sys.exit(1)
    r.raise_for_status()
    messages = r.json()
    return sorted(messages, key=lambda m: int(m["id"]))


def extract_codes(text):
    """The channel only carries codes, so every plausible word is a candidate."""
    text = re.sub(r"<[@#:a-z][^>]*>", " ", text)      # mentions, channels, custom emoji
    text = re.sub(r"https?://\S+", " ", text)           # links
    text = re.sub(r"[`*_~|>]", " ", text)               # markdown symbols
    words = re.split(r"[\s,;]+", text)
    codes = []
    for w in words:
        w = w.strip(".:!()[]{}\"'")
        if CODE_RE.match(w) and w not in codes:
            codes.append(w)
    return codes


# ---------------------------------------------------------------- Site

def make_site_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Cookie": env("SITE_COOKIE"),
        "Origin": SITE,
        "Referer": f"{SITE}/redeem",
    })
    return s


def find_action_id(s):
    """The redeemCode action ID changes on every site update, so look it up each run."""
    html = s.get(f"{SITE}/redeem", timeout=20).text
    chunks = sorted(set(re.findall(r"/_next/static/chunks/[\w.\-]+\.js", html)))
    for path in chunks:
        js = s.get(SITE + path, timeout=20).text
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
        timeout=20,
        allow_redirects=False,
    )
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
    first_run = state["last_message_id"] is None

    # 1. Read new posts and queue their codes
    messages = fetch_new_messages(state)
    if messages:
        state["last_message_id"] = messages[-1]["id"]
    if first_run:
        save_state(state)
        alert("TailsTopia redeemer started. Watching for new codes from now on (old posts skipped).")
        return

    queued = {p["code"] for p in state["pending"]}
    for m in messages:
        if age_hours(m["timestamp"]) > MAX_AGE_HOURS:
            continue
        for c in extract_codes(m.get("content", "")):
            if c not in state["tried"] and c not in queued:
                state["pending"].append({"code": c, "posted": m["timestamp"]})
                queued.add(c)

    # Drop queued codes that have gotten too old
    state["pending"] = [p for p in state["pending"] if age_hours(p["posted"]) <= MAX_AGE_HOURS]
    if not state["pending"]:
        print("No new codes.")
        save_state(state)
        return

    # 2. Redeem a few, slowly
    s = make_site_session()
    action_id = find_action_id(s)
    if not action_id:
        save_state(state)
        alert("Could not find the redeemCode action ID. Site changed or login expired.")
        sys.exit(1)

    results = []
    batch = state["pending"][:MAX_PER_RUN]
    for n, item in enumerate(batch):
        if n:
            time.sleep(random.uniform(*GAP_SECONDS))
        code = item["code"]
        status, detail = redeem(s, action_id, code)
        print(f"{code}: {status} {detail}")

        if status in ("error", "unknown", "not_logged_in"):
            # Leave this code queued and stop - don't keep hitting the site
            save_state(state)
            if results:
                alert("TailsTopia redeem results:\n" + "\n".join(results))
            hint = {
                "not_logged_in": "Site says NOT LOGGED IN. Update the SITE_COOKIE secret: "
                                 "__Secure-authjs.session-token=<value>. Redeem this code by hand meanwhile.",
                "error": "Session cookie may have expired.",
            }.get(status, "Unrecognized reply, maybe a rate limit.")
            alert(f"Stopped at `{code}`: {detail}\n{hint}")
            sys.exit(1)

        state["pending"].remove(item)
        state["tried"].append(code)
        results.append(f"`{code}`: {status}" + (f" - {detail}" if status == "success" else ""))

    save_state(state)
    left = len(state["pending"])
    alert("TailsTopia redeem results:\n" + "\n".join(results) + (f"\n({left} more queued for next run)" if left else ""))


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
