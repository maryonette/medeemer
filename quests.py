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
AWARDS_FILE = Path(os.environ.get("AWARDS_FILE", "discord_awards.json"))  # from redeemer.py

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

def week_key(now):
    """ISO week in Bangkok time: weeks run Monday 00:00 to Sunday 23:59."""
    return now.astimezone(BKK).strftime("%G-W%V")


def week_label(now):
    start = (now.astimezone(BKK) - timedelta(days=now.astimezone(BKK).weekday())).date()
    end = start + timedelta(days=6)
    return f"สัปดาห์นี้ ({start.day}/{start.month}–{end.day}/{end.month})"


def award(points, author, now):
    u = points["users"].setdefault(author["id"], {"total": 0, "weeks": {}})
    u.update(name=author["name"], avatar=author["avatar"])
    u["total"] += 1
    weeks = u.setdefault("weeks", {})
    weeks[week_key(now)] = weeks.get(week_key(now), 0) + 1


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
    board_dirty = bool(points["users"]) and ("board_message_id" not in data
                                             or data.get("board_week") != week_key(now))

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

    # Working codes from the Discord code channel: +1 for whoever posted the code first
    done = data.setdefault("discord_awarded", [])
    for a in load_json(AWARDS_FILE, []):
        if a["code"].lower() in done:
            continue
        f = a["finder"]
        award(points, {"id": f["id"], "name": name_of(f), "avatar": avatar_of(f)}, now)
        done.append(a["code"].lower())
        board_dirty = True
        print(f"Code channel point: {name_of(f)} for {a['code']}")
    data["discord_awarded"] = done[-1000:]

    if board_dirty and webhook():
        update_board(data, points, now)
        data["board_week"] = week_key(now)
    save_json(POINTS_FILE, points)
    save_json(QUESTS_FILE, data)


# ---------------------------------------------------------------- leaderboard image

_FONTS = {}
_AVATARS = {}      # url -> downloaded RGBA image, or None if the download failed
_GLYPHS = {}       # char -> True if the board font can draw it
THAI_MARKS = set(chr(c) for c in [0x0E31, *range(0x0E34, 0x0E3B), *range(0x0E47, 0x0E4F)])


def _font(size):
    from PIL import ImageFont
    if size not in _FONTS:
        _FONTS[size] = next((ImageFont.truetype(p, size) for p in FONT_CANDIDATES if p and Path(p).exists()),
                            None) or ImageFont.load_default()
    return _FONTS[size]


def _drawable(text, font):
    """Drop characters the font has no glyph for (emoji, fancy letters) so they don't show as boxes."""
    missing = bytes(font.getmask("\U000F0000"))
    out = []
    for ch in text:
        if ch not in _GLYPHS:
            _GLYPHS[ch] = ch.isspace() or bytes(font.getmask(ch)) != missing
        if _GLYPHS[ch]:
            out.append(ch)
    return " ".join("".join(out).split())


def _fit(text, font, max_w):
    """Shorten text with … to fit max_w px, never splitting a Thai vowel/tone mark from its letter."""
    if font.getlength(text) <= max_w:
        return text
    cut = len(text)
    while cut > 1:
        cut -= 1
        while cut > 1 and text[cut] in THAI_MARKS:
            cut -= 1
        short = text[:cut].rstrip() + "…"
        if font.getlength(short) <= max_w:
            return short
    return text[:1] + "…"


def _avatar(url, size, label=""):
    """Round avatar, size px, smooth edge. If the download fails: a solid circle (color from the
    url + label) with the label's first letter."""
    from PIL import Image, ImageDraw, ImageOps
    if url not in _AVATARS:
        try:
            _AVATARS[url] = Image.open(io.BytesIO(requests.get(url, timeout=15).content)).convert("RGBA")
        except Exception:
            _AVATARS[url] = None
    src = _AVATARS[url]
    if src is not None:
        img = ImageOps.fit(src, (size, size), Image.Resampling.LANCZOS)
    else:
        h = hashlib.md5(f"{url}{label}".encode()).digest()
        img = Image.new("RGBA", (size, size), (90 + h[0] % 110, 70 + h[1] % 100, 110 + h[2] % 110, 255))
        letter = next((c for c in _drawable(label, _font(size // 2)) if c.isalnum() and not
                       "\u0e40" <= c <= "\u0e44"), "")
        if letter:
            ImageDraw.Draw(img).text((size / 2, size / 2), letter.upper(), font=_font(size // 2),
                                     fill=(255, 255, 255), anchor="mm")
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    img.putalpha(mask.resize((size, size), Image.Resampling.LANCZOS))
    return img


def ranking(points, week=None, top=10):
    rows = [(u["name"], (u.get("weeks", {}).get(week, 0) if week else u["total"]), u["avatar"])
            for u in points["users"].values()]
    rows = sorted([r for r in rows if r[1] > 0], key=lambda r: (-r[1], r[0].lower()))[:top]
    out, place, last = [], 0, None
    for i, (name, pts, av) in enumerate(rows):
        if pts != last:
            place, last = i + 1, pts
        out.append((place, name, pts, av))
    return out


BOARD = {  # leaderboard colors
    "bg": (30, 22, 42), "row": (40, 30, 56), "card": (46, 35, 64), "border": (155, 89, 182),
    "tab": (73, 45, 93), "tab_text": (214, 188, 240), "name": (246, 242, 252), "name2": (232, 226, 240),
    "muted": (168, 156, 188), "line": (62, 48, 84), "empty": (70, 56, 92),
    "gold": (241, 196, 15), "gold2": (243, 204, 54), "unit": (226, 196, 120), "badge_text": (34, 26, 46),
    1: (241, 196, 15), 2: (199, 205, 212), 3: (214, 138, 64),  # medals
}


def draw_board(points, now):
    """Leaderboard PNG, "spotlight" layout: a wide THIS WEEK column (top 3 as tinted cards
    with a medal ring + badge on the avatar, places 4+ as slimmer rows) and a narrow
    ALL-TIME sidebar list. Laid out in 'units' on a 600-unit-wide canvas and drawn at 2x
    (1200 px) so it stays sharp on phones."""
    from PIL import Image, ImageDraw
    S, W, PAD, GAP = 2, 600, 14, 10
    TOP_H, ROW_H, ROW_GAP, TAB_H, FOOT_H, SIDE_ROW = 60, 44, 5, 38, 38, 38
    c = BOARD
    cw = 340                                   # this week (spotlight)
    sw = W - 2 * PAD - GAP - cw                # all time (sidebar)
    week_rows, all_rows = ranking(points, week_key(now)), ranking(points)

    def col_height(rows):
        return sum((TOP_H if r[0] <= 3 else ROW_H) + ROW_GAP for r in rows) - ROW_GAP if rows else TOP_H

    body_y = PAD + TAB_H + 10
    side_h = max(len(all_rows), 1) * SIDE_ROW
    H = body_y + max(col_height(week_rows), side_h) + 14 + FOOT_H
    img = Image.new("RGB", (W * S, round(H * S)), c["bg"])
    d = ImageDraw.Draw(img)

    def mix(a, b, t):
        return tuple(round(x + (y - x) * t) for x, y in zip(a, b))

    def box(x0, y0, x1, y1, r, **kw):
        if "width" in kw:
            kw["width"] = round(kw["width"] * S)
        d.rounded_rectangle([round(v * S) for v in (x0, y0, x1, y1)], r * S, **kw)

    def text(x, y, s, size, fill, anchor="lm"):
        d.text((x * S, y * S), s, font=_font(round(size * S)), fill=fill, anchor=anchor)

    def length(s, size):
        return _font(round(size * S)).getlength(s) / S

    def name(x, y, s, size, fill, max_w):
        f = _font(round(size * S))
        text(x, y, _fit(_drawable(s, f) or "?", f, max_w * S), size, fill)

    def avatar(cx, cy, size, url, label, ring=None):
        if ring:
            d.ellipse([round(v * S) for v in (cx - size / 2 - 2.5, cy - size / 2 - 2.5,
                                              cx + size / 2 + 2.5, cy + size / 2 + 2.5)], fill=ring)
        a = _avatar(url, round(size * S), label)
        img.paste(a, (round((cx - size / 2) * S), round((cy - size / 2) * S)), a)

    def score(right, y, pts, size, unit_size, fill):
        """'12 แต้ม' right-aligned: big number, smaller unit. Returns its width."""
        uw = length("แต้ม", unit_size)
        text(right, y + 1, "แต้ม", unit_size, c["unit"], "rm")
        text(right - uw - 5, y, str(pts), size, fill, "rm")
        return length(str(pts), size) + 5 + uw

    def column(x, title, rows):
        box(x, PAD, x + cw, PAD + TAB_H, 12, fill=mix(c["bg"], c["gold"], 0.28))
        text(x + 14, PAD + TAB_H / 2, title, 23, c["tab_text"])
        y = body_y
        if not rows:
            box(x, y, x + cw, y + TOP_H, 12, outline=c["empty"], width=1.5)
            text(x + cw / 2, y + TOP_H / 2, "ยังไม่มีใครได้แต้ม", 21, c["muted"], "mm")
        for place, who, pts, av in rows:
            if place <= 3:
                medal, cy = c[place], y + TOP_H / 2
                box(x, y, x + cw, y + TOP_H, 12, fill=mix(c["card"], medal, 0.16))
                box(x, y, x + 5, y + TOP_H, 2.5, fill=medal)
                avatar(x + 38, cy, 42, av, who, ring=medal)
                d.ellipse([round(v * S) for v in (x + 9, cy + 4, x + 33, cy + 28)], fill=medal,
                          outline=c["bg"], width=2 * S)
                text(x + 21, cy + 16, str(place), 16, c["badge_text"], "mm")
                w = score(x + cw - 12, cy, pts, 30, 17, c["gold"])
                name(x + 70, cy, who, 27, c["name"], cw - 70 - 12 - w - 8)
                y += TOP_H + ROW_GAP
            else:
                cy = y + ROW_H / 2
                box(x, y, x + cw, y + ROW_H, 10, fill=c["row"])
                text(x + 18, cy, str(place), 21, c["muted"], "mm")
                avatar(x + 50, cy, 30, av, who)
                w = score(x + cw - 12, cy, pts, 25, 16, c["gold2"])
                name(x + 72, cy, who, 24, c["name2"], cw - 72 - 12 - w - 8)
                y += ROW_H + ROW_GAP

    def sidebar(x, title, rows):
        box(x, PAD, x + sw, PAD + TAB_H, 12, fill=c["tab"])
        text(x + 12, PAD + TAB_H / 2, title, 21, c["tab_text"])
        box(x, body_y, x + sw, body_y + side_h, 12, fill=c["row"])
        if not rows:
            text(x + sw / 2, body_y + SIDE_ROW / 2, "ยังไม่มีใครได้แต้ม", 17, c["muted"], "mm")
        for i, (place, who, pts, av) in enumerate(rows):
            cy = body_y + i * SIDE_ROW + SIDE_ROW / 2
            if place <= 3:
                d.ellipse([round(v * S) for v in (x + 8, cy - 10, x + 28, cy + 10)], fill=c[place])
                text(x + 18, cy, str(place), 13, c["badge_text"], "mm")
            else:
                text(x + 18, cy, str(place), 17, c["muted"], "mm")
            w = length(str(pts), 20)
            text(x + sw - 10, cy, str(pts), 20, c["gold"], "rm")
            name(x + 36, cy, who, 19, c["name2"], sw - 36 - 10 - w - 8)

    column(PAD, week_label(now), week_rows)
    sidebar(PAD + cw + GAP, "ตลอดกาล", all_rows)
    box(1, 1, W - 1, H - 1, 16, outline=c["border"], width=2)
    fy = H - FOOT_H
    d.line([(PAD * S, round(fy * S)), ((W - PAD) * S, round(fy * S))], fill=c["line"], width=S)
    text(PAD + 2, fy + FOOT_H / 2, "ส่งโค้ดที่ใช้ได้เป็นคนแรกในเควส รับ +1 แต้ม", 17, c["muted"])
    text(W - PAD - 2, fy + FOOT_H / 2, f"อัปเดต {now:%d/%m %H:%M}", 17, c["muted"], "rm")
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
        users[str(i)] = {"name": name, "total": total, "weeks": {week_key(now): month},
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
