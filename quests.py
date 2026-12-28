"""
TikTok quests for the friend channel.

TikTok streams can't be checked automatically, so each TikTok stream in the schedule
becomes a quest card in the friend channel. Friends tap ⚔️ to show they're on it and
reply to the card with the code. The first person whose code works gets +1 point;
points show on a leaderboard image the bot keeps up to date.

Runs inside the redeem job, twice:
    python quests.py collect    before the redeemer: post new cards, read ⚔️ takers and
                                replies, hand turn-ins to the redeemer to test-redeem
    python quests.py finalize   after the redeemer: read the site's answers, award the
                                point, update cards and the leaderboard

While redeeming is paused (PAUSE_REDEEM=true) codes can't be test-redeemed, so a code
counts once 2 different people turn in the same one; the first of them gets the point.

Environment:
  DISCORD_AUTH                 throwaway account token (must be in the friend server)
  DISCORD_SCHEDULE_CHANNEL_ID  stream schedule channel
  FRIENDS_CHANNEL_ID           the friend channel (where the cards are)
  FRIENDS_WEBHOOK              webhook for the friend channel
  PAUSE_REDEEM                 "true" = paused (see above)
  QUEST_DATA_DIR               folder for quests.json / points.json (default: data)
"""

import hashlib
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests

import fetcher as F
import quest_card as QC

BKK = timezone(timedelta(hours=7))
API = "https://discord.com/api/v10"
DATA_DIR = Path(os.environ.get("QUEST_DATA_DIR", "data"))
QUESTS_FILE = DATA_DIR / "quests.json"
POINTS_FILE = DATA_DIR / "points.json"
NEW_CODES_FILE = Path(os.environ.get("NEW_CODES_FILE", "new_codes.json"))
REDEEM_STATE_FILE = Path(os.environ.get("REDEEM_STATE_FILE", "state.json"))

SWORD, CHECK, CROSS = "⚔️", "✅", "❌"
GRACE = timedelta(minutes=30)          # replies still count this long after the window
MAX_TRIES_PER_PERSON = 3               # turn-ins per person per quest (limits failed redeems)
OK = ("success", "already_used")
CODE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{4,20}(?![A-Za-z0-9])")
NOT_CODES = {"tiktok", "twitch", "youtube", "live", "code", "codes", "link", "found", "here",
             "this", "that", "thanks", "lol", "haha", "555", "5555"}
FONT_CANDIDATES = [
    os.environ.get("QUEST_FONT", ""),
    str(Path(__file__).with_name("fonts") / "Loma-Bold.otf"),
    "/usr/share/fonts/opentype/tlwg/Loma-Bold.otf",
    "/usr/share/fonts/truetype/tlwg/Loma-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


# ---------------------------------------------------------------- helpers

def env(name):
    return os.environ.get(name, "").strip()


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def paused():
    return env("PAUSE_REDEEM").lower() in ("true", "1", "yes", "on")


def user_api(method, path, **kw):
    """Discord API as the throwaway account. Retries on rate limits and slow answers."""
    for attempt in range(3):
        try:
            r = requests.request(method, API + path, timeout=30,
                                 headers={"Authorization": env("DISCORD_AUTH"),
                                          "User-Agent": F.USER_AGENT}, **kw)
        except requests.RequestException as e:
            print(f"Discord {method} {path} failed: {e.__class__.__name__}")
            time.sleep(3)
            continue
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        return r
    return None


def webhook():
    return env("FRIENDS_WEBHOOK").split("?")[0].rstrip("/")


def react(message_id, emoji):
    user_api("PUT", f"/channels/{env('FRIENDS_CHANNEL_ID')}/messages/{message_id}/reactions/"
                    f"{quote(emoji)}/@me")


def name_of(u):
    return u.get("global_name") or u.get("username") or "?"


def avatar_of(u):
    if u.get("avatar"):
        return f"https://cdn.discordapp.com/avatars/{u['id']}/{u['avatar']}.png?size=128"
    return f"https://cdn.discordapp.com/embed/avatars/{(int(u['id']) >> 22) % 6}.png"


def dt(s):
    return datetime.fromisoformat(s)


# ---------------------------------------------------------------- cards

def card_embed(q):
    view = {"number": q["number"], "handle": q["handle"], "start": dt(q["start"]), "end": dt(q["end"]),
            "takers": q.get("takers", []), "points": 1}
    if q["state"] == "done":
        view.update(finder=q["finder"]["name"], code=q["code"])
    e = QC.build_embed(view, q["state"])
    if q["state"] == "done":
        e["thumbnail"] = {"url": q["finder"]["avatar"]}
    return e


def sync_card(q):
    """Edit the card if what it shows changed (ignoring the timestamp)."""
    e = card_embed(q)
    sig = hashlib.md5(json.dumps({k: v for k, v in e.items() if k != "timestamp"},
                                 ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if sig == q.get("shown") or not q.get("message_id"):
        return
    r = requests.patch(f"{webhook()}/messages/{q['message_id']}", json={"embeds": [e]}, timeout=20)
    if r.status_code == 404:
        print(f"Quest #{q['number']}: card was deleted; quest dropped")
        q["state"] = "lost"
        return
    if r.ok:
        q["shown"] = sig


def post_card(q):
    r = requests.post(webhook(), params={"wait": "true"}, json={"embeds": [card_embed(q)]}, timeout=20)
    r.raise_for_status()
    q["message_id"] = r.json()["id"]
    react(q["message_id"], SWORD)  # so friends only have to tap it


# ---------------------------------------------------------------- collect

def schedule_quests(messages, now):
    """TikTok streams in the schedule whose window hasn't passed yet."""
    found = {}
    for m in messages:
        text = m.get("content", "")
        posted = datetime.fromisoformat(m["timestamp"].replace("Z", "+00:00"))
        window = F.parse_schedule(text, posted)
        if not window or window[1] + GRACE < now:
            continue
        for u in re.findall(r"https?://\S+", text):
            h = re.search(r"tiktok\.com/(@[\w.\-]+)", u)
            if h:
                key = f"tiktok:{h.group(1).lower()}:{window[0].isoformat()}"
                found[key] = {"key": key, "handle": h.group(1), "start": window[0].isoformat(),
                              "end": window[1].isoformat()}
    return list(found.values())


def code_in_reply(text):
    for w in CODE_RE.findall(text or ""):
        if re.search(r"[A-Za-z]", w) and w.lower() not in NOT_CODES and w.upper() not in F.STOPWORDS:
            return w
    return None


def read_replies(data, me):
    """New replies to quest cards in the friend channel -> turn-ins on their quests."""
    by_card = {q["message_id"]: q for q in data["quests"].values()
               if q.get("message_id") and q["state"] in ("open", "live", "checking")}
    if not by_card:
        return
    after = data.get("last_reply_id") or min(by_card, key=int)
    while True:
        r = user_api("GET", f"/channels/{env('FRIENDS_CHANNEL_ID')}/messages",
                     params={"after": after, "limit": 100})
        if r is None or not r.ok:
            print(f"Couldn't read the friend channel: {r.status_code if r is not None else 'no answer'}")
            return
        batch = sorted(r.json(), key=lambda m: int(m["id"]))
        for m in batch:
            after = data["last_reply_id"] = m["id"]
            ref = (m.get("message_reference") or {}).get("message_id")
            q = by_card.get(ref)
            a = m.get("author") or {}
            if not q or m.get("webhook_id") or a.get("bot") or a.get("id") == me:
                continue
            code = code_in_reply(m.get("content"))
            if not code:
                continue
            mine = [s for s in q["subs"] if s["author"]["id"] == a["id"]]
            if len(mine) >= MAX_TRIES_PER_PERSON or any(s["code"] == code for s in mine):
                continue
            q["subs"].append({"reply_id": m["id"], "code": code, "status": "pending",
                              "author": {"id": a["id"], "name": name_of(a), "avatar": avatar_of(a)}})
            print(f"Quest #{q['number']}: {name_of(a)} turned in {code}")
        if len(batch) < 100:
            return


def read_takers(q, me):
    r = user_api("GET", f"/channels/{env('FRIENDS_CHANNEL_ID')}/messages/{q['message_id']}"
                        f"/reactions/{quote(SWORD)}", params={"limit": 100})
    if r is not None and r.ok:
        q["takers"] = [name_of(u) for u in r.json() if u.get("id") != me]


def collect():
    now = datetime.now(BKK)
    data = load_json(QUESTS_FILE, {"quests": {}, "next_number": 1})
    me_r = user_api("GET", "/users/@me")
    me = me_r.json().get("id") if me_r is not None and me_r.ok else None

    # 1. New quest cards for TikTok streams in the schedule
    messages = F.fetch_schedule_messages()
    for s in schedule_quests(messages or [], now):
        if s["key"] in data["quests"]:
            continue
        q = dict(s, number=data["next_number"], state="live" if now >= dt(s["start"]) else "open",
                 takers=[], subs=[])
        try:
            post_card(q)
        except requests.RequestException as e:
            print(f"Couldn't post quest card for {s['handle']}: {e}")
            continue
        data["quests"][s["key"]] = q
        data["next_number"] += 1
        print(f"Quest #{q['number']} posted: {q['handle']}")

    # 2. Takers, turn-ins, and time-based state
    read_replies(data, me)
    queue = load_json(NEW_CODES_FILE, [])
    for q in data["quests"].values():
        if q["state"] not in ("open", "live", "checking"):
            continue
        read_takers(q, me)
        if q["state"] == "open" and now >= dt(q["start"]):
            q["state"] = "live"
        # Hand turn-ins to the redeemer for a test redeem (not possible while paused)
        if not paused():
            for sub in q["subs"]:
                if sub["status"] == "pending" and not any(x["code"] == sub["code"] for x in queue):
                    queue.append({"code": sub["code"], "found_at": now.isoformat(), "verify": True,
                                  "source": f"tiktok {q['handle']}", "kind": "verify (quest)",
                                  "quest": q["key"]})
        sync_card(q)
    if queue:
        save_json(NEW_CODES_FILE, queue)
    save_json(QUESTS_FILE, data)


# ---------------------------------------------------------------- finalize

def award(points, author, now):
    u = points["users"].setdefault(author["id"], {"total": 0, "months": {}})
    u.update(name=author["name"], avatar=author["avatar"])
    u["total"] += 1
    month = now.strftime("%Y-%m")
    u["months"][month] = u["months"].get(month, 0) + 1


def resolve(q, verified, now):
    """Decide the quest's winner from the site's answers (or 2 matching turn-ins while
    paused). Returns the winning turn-in or None."""
    subs = sorted(q["subs"], key=lambda s: int(s["reply_id"]))
    if paused():
        by_code = {}
        for s in subs:
            if s["status"] == "pending":
                by_code.setdefault(s["code"].lower(), []).append(s)
        for group in by_code.values():
            if len({s["author"]["id"] for s in group}) >= 2:
                return group[0]
        return None
    for s in subs:
        if s["status"] != "pending":
            continue
        answer = verified.get(s["code"])
        if answer in OK:
            return s
        if answer:
            s["status"] = "rejected"
            react(s["reply_id"], CROSS)
        else:
            return None  # an earlier turn-in hasn't been checked yet: keep the order fair
    return None


def finalize():
    now = datetime.now(BKK)
    data = load_json(QUESTS_FILE, {"quests": {}, "next_number": 1})
    points = load_json(POINTS_FILE, {"users": {}})
    verified = load_json(REDEEM_STATE_FILE, {}).get("verified", {})
    board_dirty = "board_message_id" not in data and bool(points["users"])

    for q in data["quests"].values():
        if q["state"] not in ("open", "live", "checking"):
            continue
        win = resolve(q, verified, now)
        if win:
            q.update(state="done", finder=win["author"], code=win["code"])
            for s in q["subs"]:
                if s is win:
                    s["status"] = "won"
                elif s["status"] == "pending" and s["code"].lower() == win["code"].lower():
                    s["status"] = "same"
            react(win["reply_id"], CHECK)
            award(points, win["author"], now)
            board_dirty = True
            print(f"Quest #{q['number']} done: {win['author']['name']} with {win['code']}")
        elif now > dt(q["end"]) + GRACE:
            pending = [s for s in q["subs"] if s["status"] == "pending"]
            stuck = now > dt(q["end"]) + timedelta(hours=24)  # never left waiting forever
            q["state"] = "checking" if pending and not paused() and not stuck else "ended"
        sync_card(q)

    if board_dirty and webhook():
        update_board(data, points, now)
    save_json(POINTS_FILE, points)
    save_json(QUESTS_FILE, data)


# ---------------------------------------------------------------- leaderboard image

def _font(size):
    from PIL import ImageFont
    for path in FONT_CANDIDATES:
        if path and Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _avatar(url, size, cache={}):
    from PIL import Image, ImageDraw
    if url not in cache:
        try:
            cache[url] = Image.open(io.BytesIO(requests.get(url, timeout=15).content)).convert("RGBA")
        except Exception:
            cache[url] = Image.new("RGBA", (size, size), (120, 100, 140, 255))
    img = cache[url].resize((size, size))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    img.putalpha(mask)
    return img


def ranking(points, month=None, top=10):
    rows = [(u["name"], (u["months"].get(month, 0) if month else u["total"]), u["avatar"])
            for u in points["users"].values()]
    rows = sorted([r for r in rows if r[1] > 0], key=lambda r: (-r[1], r[0].lower()))[:top]
    out, place, last = [], 0, None
    for i, (name, pts, av) in enumerate(rows):
        if pts != last:
            place, last = i + 1, pts
        out.append((place, name, pts, av))
    return out


def draw_board(points, now):
    """Two-column leaderboard (this month / all time) as a PNG."""
    from PIL import Image, ImageDraw
    W, ROW, PAD = 760, 64, 24
    month_rows = ranking(points, now.strftime("%Y-%m"))
    all_rows = ranking(points)
    H = PAD + 104 + max(len(month_rows), len(all_rows), 1) * ROW + 50
    img = Image.new("RGB", (W, H), (32, 24, 44))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, W - 1, H - 1), 22, outline=(155, 89, 182), width=4)
    d.text((PAD, PAD), "กระดานผู้ช่วยหาโค้ด", font=_font(34), fill=(240, 220, 255))
    medal = {1: (241, 196, 15), 2: (189, 195, 199), 3: (205, 127, 50)}
    f_head, f_name, f_pts, f_small = _font(22), _font(26), _font(24), _font(16)

    def column(x, title, rows):
        d.text((x, PAD + 66), title, font=f_head, fill=(200, 170, 230))
        if not rows:
            d.text((x, PAD + 120), "ยังไม่มีใครได้แต้ม", font=f_name, fill=(170, 160, 185))
        for i, (place, name, pts, av) in enumerate(rows):
            y = PAD + 104 + i * ROW
            if place <= 3:
                d.ellipse((x, y + 12, x + 30, y + 42), fill=medal[place])
                d.text((x + 15, y + 27), str(place), font=f_small, fill=(40, 30, 50), anchor="mm")
            else:
                d.text((x + 15, y + 27), f"{place}.", font=f_pts, fill=(170, 160, 185), anchor="mm")
            a = _avatar(av, 46)
            img.paste(a, (x + 40, y + 4), a)
            shown = name if len(name) <= 14 else name[:13] + "…"
            d.text((x + 96, y + 27), shown, font=f_name, fill="white", anchor="lm")
            d.text((x + 340, y + 27), f"{pts} แต้ม", font=f_pts, fill=(241, 196, 15), anchor="rm")

    month_label = f"{QC.THAI_MONTHS[now.month - 1]} {now.year}"
    column(PAD, f"เดือนนี้ ({month_label})", month_rows)
    column(W // 2 + 6, "ตลอดกาล", all_rows)
    d.line((W // 2 - 6, PAD + 66, W // 2 - 6, H - 50), fill=(80, 60, 100), width=2)
    d.text((PAD, H - 34), f"ส่งโค้ดที่ใช้ได้เป็นคนแรกในเควส รับ +1 แต้ม · อัปเดต {now:%d/%m %H:%M}",
           font=f_small, fill=(160, 150, 175))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def update_board(data, points, now):
    png = draw_board(points, now)
    embed = {"title": "🏆 กระดานผู้ช่วยหาโค้ด", "color": 0x9B59B6,
             "description": "ขอบคุณทุกคนที่ช่วยพี่เนตหาโค้ดนะ!",
             "image": {"url": "attachment://board.png"},
             "footer": {"text": "อัปเดตล่าสุด"}, "timestamp": datetime.now(timezone.utc).isoformat()}
    form = {"payload_json": json.dumps({"embeds": [embed], "attachments": [{"id": 0, "filename": "board.png"}]},
                                       ensure_ascii=False)}
    files = {"files[0]": ("board.png", png, "image/png")}
    mid = data.get("board_message_id")
    if mid:
        r = requests.patch(f"{webhook()}/messages/{mid}", data=form, files=files, timeout=30)
        if r.ok:
            return
        print(f"Leaderboard edit failed ({r.status_code}); posting a new one")
    r = requests.post(webhook(), params={"wait": "true"}, data=form, files=files, timeout=30)
    if r.ok:
        data["board_message_id"] = r.json()["id"]
    else:
        print(f"Leaderboard post failed: {r.status_code} {r.text[:200]}")


# ---------------------------------------------------------------- preview

def preview(hook_url):
    """Post sample quest cards + a sample leaderboard image to a TEST channel's webhook,
    exactly as the bot draws them. Nothing is saved; no Discord account needed."""
    os.environ["FRIENDS_WEBHOOK"] = hook_url
    now = datetime.now(BKK)
    q = {"number": 1, "key": "preview", "handle": "@jaijai.live", "start": now.isoformat(),
         "end": (now + timedelta(hours=3)).isoformat(), "state": "open", "takers": [], "subs": []}
    print("Quest card: open...")
    r = requests.post(webhook(), params={"wait": "true"}, json={"embeds": [card_embed(q)]}, timeout=20)
    r.raise_for_status()
    q["message_id"] = r.json()["id"]
    for state, takers in (("live", ["Pippy", "Nam"]), ("checking", ["Pippy", "Nam", "Mild"]),
                          ("done", ["Pippy", "Nam", "Mild"])):
        time.sleep(5)
        q.update(state=state, takers=takers)
        if state == "done":
            q.update(finder={"id": "1", "name": "Pippy",
                             "avatar": "https://cdn.discordapp.com/embed/avatars/1.png"}, code="JAIJAI2026")
        print(f"  -> {state}")
        sync_card(q)
    time.sleep(3)
    print("Leaderboard image...")
    users = {}
    for i, (name, month, total) in enumerate([("Pippy", 4, 11), ("Nam", 3, 9), ("Mild", 2, 4),
                                              ("Ploy", 0, 3), ("Boss", 1, 1)]):
        users[str(i)] = {"name": name, "total": total, "months": {now.strftime("%Y-%m"): month},
                         "avatar": f"https://cdn.discordapp.com/embed/avatars/{i % 6}.png"}
    update_board({}, {"users": users}, now)
    print("Done. Check the test channel.")


# ---------------------------------------------------------------- main

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "preview":
        preview(sys.argv[2].split("?")[0].rstrip("/"))
        sys.exit()
    if not (webhook() and env("FRIENDS_CHANNEL_ID") and env("DISCORD_AUTH")):
        print("Quests off: FRIENDS_WEBHOOK, FRIENDS_CHANNEL_ID and DISCORD_AUTH are all needed.")
        sys.exit(0)
    step = sys.argv[1] if len(sys.argv) > 1 else ""
    if step == "collect":
        collect()
    elif step == "finalize":
        finalize()
    else:
        sys.exit("Usage: python quests.py collect|finalize")
