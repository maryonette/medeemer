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
import base64
import io
import lzma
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
# The board font (2005_iannnnnGMO) is "all rights reserved", so it's never committed: Actions
# gets it from the BOARD_FONT secret (xz + base64), your PC from fonts/private/ (gitignored).
PRIVATE_FONT = Path(__file__).with_name("fonts") / "private" / "board.ttf"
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


def no_points(user_id, u, me):
    """Why this account can't be on the leaderboard, or None if it's a real person.
    A real person is looked up once and then remembered (u["person"])."""
    listed = {x.strip().lower() for x in os.environ.get("NO_POINTS", "").split(",") if x.strip()}
    if listed & {str(user_id), str(u.get("name", "")).lower()}:
        return "on the NO_POINTS list"
    if user_id == me:
        return "the bot's own account"
    if not u.get("person"):
        r = user_api("GET", f"/users/{user_id}")
        if r is not None and r.status_code == 404:
            return "a webhook"
        if r is not None and r.ok:
            if r.json().get("bot"):
                return "a bot"
            u["person"] = True
    return None


def finalize():
    now = datetime.now(BKK)
    data = load_json(QUESTS_FILE, {"quests": {}, "next_number": 1})
    points = load_json(POINTS_FILE, {"users": {}})
    verified = load_json(REDEEM_STATE_FILE, {}).get("verified", {})
    board_dirty = bool(points["users"]) and ("board_message_id" not in data
                                             or data.get("board_week") != week_key(now)
                                             or data.get("board_style") != board_style())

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

    # Only people keep points: drop webhooks, bots, the bot's own account and NO_POINTS names
    if points["users"]:
        me_r = user_api("GET", "/users/@me")
        me = me_r.json().get("id") if me_r is not None and me_r.ok else None
        for uid, u in list(points["users"].items()):
            why = no_points(uid, u, me)
            if why:
                del points["users"][uid]
                board_dirty = True
                print(f"Removed from the leaderboard: {u.get('name')} ({why})")

    if board_dirty and webhook():
        update_board(data, points, now)
        data["board_week"], data["board_style"] = week_key(now), board_style()
    save_json(POINTS_FILE, points)
    save_json(QUESTS_FILE, data)


# ---------------------------------------------------------------- leaderboard image

_FONTS = {}
_AVATARS = {}      # url -> downloaded RGBA image, or None if the download failed
_GLYPHS = {}       # char -> True if the board font can draw it
THAI_MARKS = set(chr(c) for c in [0x0E31, *range(0x0E34, 0x0E3B), *range(0x0E47, 0x0E4F)])


_PRIVATE = []  # [font bytes or None], loaded once
PRIVATE_SCALE = 1.5  # this font draws small for its size


def _private_font():
    """Bytes of the private board font, or None (then the bundled Loma is used)."""
    if not _PRIVATE:
        data = None
        try:
            secret = "".join(os.environ.get("BOARD_FONT", "").split())
            if secret:
                data = lzma.decompress(base64.b64decode(secret))
            elif PRIVATE_FONT.exists():
                data = PRIVATE_FONT.read_bytes()
            if data:
                from PIL import ImageFont
                ImageFont.truetype(io.BytesIO(data), 20)  # readable?
        except Exception as e:
            print(f"Board font unusable, using the default one: {type(e).__name__}")
            data = None
        _PRIVATE.append(data)
    return _PRIVATE[0]


def _font(size):
    from PIL import ImageFont
    if size not in _FONTS:
        data = _private_font()
        if data:
            _FONTS[size] = ImageFont.truetype(io.BytesIO(data), round(size * PRIVATE_SCALE))
        else:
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


BOARD_STYLE = 3  # raise after changing the look: the posted board is then redrawn on the next run
BOARD = {  # leaderboard colors: storybook clockwork (plum backdrop, red cover, cream paper)
    "bg": (62, 26, 44), "red": (201, 64, 80), "red_dark": (160, 44, 62), "gold": (222, 172, 88),
    "brass": (176, 136, 88), "brass_dark": (134, 98, 62), "blue": (34, 116, 152), "dots": (112, 172, 196),
    "paper": (248, 240, 229), "edge": (255, 251, 244), "tan": (221, 193, 164), "row": (241, 229, 213),
    "ink": (62, 26, 44), "muted": (128, 96, 88), "points": (178, 44, 64), "on_color": (255, 246, 232),
    1: (226, 168, 44), 2: (158, 166, 180), 3: (192, 116, 64),  # medals
}


def board_style():
    """Changes when the look or the font changes, so the posted board gets redrawn once."""
    return f"{BOARD_STYLE}-{'private' if _private_font() else 'default'}"


def draw_board(points, now):
    """Leaderboard PNG: a clockwork storybook frame around a wide THIS WEEK column (top 3 as
    cards with a gear around the avatar, places 4+ as slimmer rows) and a narrow ALL-TIME list.
    Everything is drawn here, so the frame grows with the number of players. Laid out in
    'units' on a 600-unit-wide canvas; shapes are drawn at 4x and shrunk to 2x (1200 px) for
    smooth edges, then avatars and text go on top."""
    import math
    from PIL import Image, ImageDraw
    S, SS, W = 2, 4, 600
    TOP_H, ROW_H, ROW_GAP, TAB_H, SIDE_ROW = 62, 44, 5, 38, 38
    c = BOARD
    X0, X1, GAP = 54, 564, 12                  # content left / right edge
    cw = 298                                   # this week (spotlight)
    sw = X1 - X0 - GAP - cw                    # all time (sidebar)
    RX0, RX1, RY0, BAND = 28, 590, 24, 30      # red cover
    week_rows, all_rows = ranking(points, week_key(now)), ranking(points)

    def col_height(rows):
        return sum((TOP_H if r[0] <= 3 else ROW_H) + ROW_GAP for r in rows) - ROW_GAP if rows else TOP_H

    paper_y = RY0 + BAND + 6                   # cream paper starts under the band and gold strip
    tab_y = paper_y + 66
    body_y = tab_y + TAB_H + 9
    # all-time rows stretch a little to match a taller weekly column
    SIDE_ROW = max(SIDE_ROW, min(48, col_height(week_rows) / max(len(all_rows), 1)))
    side_h = max(len(all_rows), 1) * SIDE_ROW
    foot_y = body_y + max(col_height(week_rows), side_h, 110) + 26
    paper_end = foot_y + 30
    RY1 = paper_end + 6 + BAND
    H = RY1 + 34

    img = Image.new("RGB", (W * SS, round(H * SS)), c["bg"])
    d = ImageDraw.Draw(img)
    later = []  # avatars and text, drawn after shrinking

    def mix(a, b, t):
        return tuple(round(x + (y - x) * t) for x, y in zip(a, b))

    def px(*v):
        return [round(a * SS) for a in v]

    def rect(x0, y0, x1, y1, fill):
        d.rectangle(px(x0, y0, x1, y1), fill=fill)

    def box(x0, y0, x1, y1, r, fill=None, outline=None, width=1):
        d.rounded_rectangle(px(x0, y0, x1, y1), r * SS, fill=fill, outline=outline, width=round(width * SS))

    def disc(cx, cy, r, fill):
        d.ellipse(px(cx - r, cy - r, cx + r, cy + r), fill=fill)

    def gear(cx, cy, r, teeth, fill, hole=0.0, spokes=0, turn=0.0):
        """Gear with outer radius r; hole = inner opening (share of r), see-through."""
        n = math.ceil(r * SS) + 2
        m = Image.new("L", (2 * n, 2 * n), 0)
        g, R, pts = ImageDraw.Draw(m), r * SS, []
        step = 2 * math.pi / teeth
        for i in range(teeth):
            for part, rad in ((-0.30, 0.82), (-0.19, 1.0), (0.19, 1.0), (0.30, 0.82)):
                a = turn + (i + part) * step
                pts.append((n + rad * R * math.cos(a), n + rad * R * math.sin(a)))
        g.polygon(pts, fill=255)
        if hole:
            h = hole * R
            g.ellipse((n - h, n - h, n + h, n + h), fill=0)
            for i in range(spokes):
                a = turn + i * 2 * math.pi / spokes
                g.line((n, n, n + h * 1.05 * math.cos(a), n + h * 1.05 * math.sin(a)), fill=255,
                       width=round(R * 0.13))
            if spokes:
                g.ellipse((n - R * .24, n - R * .24, n + R * .24, n + R * .24), fill=255)
                g.ellipse((n - R * .10, n - R * .10, n + R * .10, n + R * .10), fill=0)
        img.paste(Image.new("RGB", m.size, fill), (round(cx * SS) - n, round(cy * SS) - n), m)

    def sparkle(cx, cy, r, fill):
        pts = []
        for i in range(8):
            a, rad = i * math.pi / 4, r if i % 2 == 0 else r * 0.16
            pts.append(((cx + rad * math.cos(a)) * SS, (cy + rad * math.sin(a)) * SS))
        d.polygon(pts, fill=fill)

    def text(x, y, s, size, fill, anchor="lm"):
        later.append(lambda: out_d.text((x * S, y * S), s, font=_font(round(size * S)), fill=fill, anchor=anchor))

    def length(s, size):
        return _font(round(size * S)).getlength(s) / S

    def name(x, y, s, size, fill, max_w):
        f = _font(round(size * S))
        text(x, y, _fit(_drawable(s, f) or "?", f, max_w * S), size, fill)

    def avatar(cx, cy, size, url, label):
        def paste():
            a = _avatar(url, round(size * S), label)
            out.paste(a, (round((cx - size / 2) * S), round((cy - size / 2) * S)), a)
        later.append(paste)

    # ---- frame, back to front
    gear(34, 34, 33, 14, c["brass"], hole=0.56, spokes=5, turn=0.1)
    gear(132, 20, 19, 10, c["gold"], hole=0.5, spokes=4, turn=0.3)
    gear(24, H * 0.76, 22, 11, c["brass"], hole=0.5, spokes=4)
    # blue page, slightly tilted, showing at the left and bottom
    page = [(13, 92), (300, 84), (570, RY1 + 6), (27, RY1 + 21)]
    d.polygon([(x * SS, y * SS) for x, y in page], fill=c["brass_dark"])
    d.polygon([(x * SS, y * SS) for x, y in [(17, 96), (300, 88), (560, RY1 + 3), (31, RY1 + 17)]], fill=c["blue"])
    y = 104.0
    while y < RY1 + 6:
        disc(22.5 + (y - 96) / (RY1 - 79) * 14, y, 1.5, c["dots"])
        y += 9
    x = 42.0
    while x < 520:
        disc(x, RY1 + 10.5 - (x - 31) / 529 * 14 + 1, 1.5, c["dots"])
        x += 9
    gear(560, RY1 + 1, 30, 13, c["brass"], hole=0.56, spokes=5, turn=0.2)
    gear(36, RY1 + 17, 13, 12, c["gold"], hole=0.55, spokes=5)
    for sx, sy, sr in ((182, 11, 7), (15, 148, 14), (500, RY1 + 20, 10), (590, 13, 6), (90, RY1 + 25, 6)):
        sparkle(sx, sy, sr, mix(c["gold"], c["edge"], 0.45))

    # red cover with a diamond lattice on the two bands
    rect(RX0, RY0, RX1, RY1, c["red_dark"])
    rect(RX0 + 1.5, RY0 + 1.5, RX1 - 1.5, RY1 - 1.5, c["red"])
    lattice, motif = mix(c["red"], c["red_dark"], 0.45), mix(c["red"], c["red_dark"], 0.85)
    for by in (RY0 + 2, RY1 - BAND - 1):
        top, bot, n = by, by + BAND - 1, 14
        step = (RX1 - RX0 - 3) / n
        for i in range(n):
            a, b = RX0 + 1.5 + i * step, RX0 + 1.5 + (i + 1) * step
            d.line(px(a, top, b, bot), fill=lattice, width=round(0.7 * SS))
            d.line(px(a, bot, b, top), fill=lattice, width=round(0.7 * SS))
            mid = ((a + b) / 2, (top + bot) / 2)
            if i % 2:
                gear(*mid, 7, 8, motif, hole=0.4)
            else:
                sparkle(*mid, 6, motif)
    rect(RX0 + 7, paper_y - 6, RX1 - 7, paper_end + 6, c["gold"])
    rect(RX0 + 7, paper_y, RX1 - 7, paper_end, c["edge"])

    # paper with a tan line border, scooped corners and a small gear in each
    bx0, bx1, by0, by1 = RX0 + 15, RX1 - 15, paper_y + 8, paper_end - 8
    rect(bx0, by0, bx1, by1, c["tan"])
    rect(bx0 + 1.6, by0 + 1.6, bx1 - 1.6, by1 - 1.6, c["paper"])
    for cx, cy, a0 in ((bx0, by0, 0), (bx1, by0, 90), (bx1, by1, 180), (bx0, by1, 270)):
        for r in (31, 26):
            d.arc(px(cx - r, cy - r, cx + r, cy + r), a0, a0 + 90, fill=c["tan"],
                  width=round((1.6 if r == 31 else 0.8) * SS))
        k = (1 if cx == bx0 else -1, 1 if cy == by0 else -1)
        gear(cx + k[0] * 12, cy + k[1] * 12, 9, 9, c["tan"], hole=0.55, spokes=3, turn=0.4)

    # title between two short rules
    title, ty = "กระดานผู้ช่วยหาโค้ด", paper_y + 36
    mid = (bx0 + bx1) / 2
    half = length(title, 31) / 2
    text(mid, ty, title, 31, c["ink"], "mm")
    for k in (-1, 1):
        a, b = mid + k * (half + 14), mid + k * (half + 74)
        d.line(px(min(a + k * 5, b), ty, max(a + k * 5, b), ty), fill=c["brass"], width=round(1.4 * SS))
        gear(a, ty, 6, 8, c["brass"], hole=0.4)
        sparkle(b, ty, 5, c["brass"])

    # ---- content
    def tab(x, w, title, size, color):
        box(x, tab_y, x + w, tab_y + TAB_H, 7, fill=color)
        box(x + 3, tab_y + 3, x + w - 3, tab_y + TAB_H - 3, 5, outline=mix(color, c["on_color"], 0.45), width=0.8)
        text(x + w / 2, tab_y + TAB_H / 2 + 1.5, title, size, c["on_color"], "mm")

    def score(right, y, pts, size, unit_size):
        """'12 แต้ม' right-aligned: big number, smaller unit. Returns its width."""
        uw = length("แต้ม", unit_size)
        text(right, y + 1, "แต้ม", unit_size, c["muted"], "rm")
        text(right - uw - 5, y, str(pts), size, c["points"], "rm")
        return length(str(pts), size) + 5 + uw

    def column(x, title, rows):
        tab(x, cw, title, 23, c["red"])
        y = body_y
        if not rows:
            box(x, y, x + cw, y + TOP_H, 8, outline=c["tan"], width=1.5)
            text(x + cw / 2, y + TOP_H / 2, "ยังไม่มีใครได้แต้ม", 21, c["muted"], "mm")
        for place, who, pts, av in rows:
            if place <= 3:
                medal, cy = c[place], y + TOP_H / 2
                box(x, y, x + cw, y + TOP_H, 8, fill=mix(c["paper"], medal, 0.26),
                    outline=mix(c["paper"], medal, 0.75), width=1.3)
                gear(x + 36, cy, 28.5, 16, medal)
                disc(x + 36, cy, 21.5, c["edge"])
                avatar(x + 36, cy, 40, av, who)
                disc(x + 17, cy + 17, 11.5, c["edge"])
                disc(x + 17, cy + 17, 10, mix(medal, c["ink"], 0.35))
                text(x + 17, cy + 17, str(place), 15, c["on_color"], "mm")
                w = score(x + cw - 12, cy, pts, 30, 16)
                name(x + 71, cy, who, 26, c["ink"], cw - 71 - 12 - w - 8)
                y += TOP_H + ROW_GAP
            else:
                cy = y + ROW_H / 2
                box(x, y, x + cw, y + ROW_H, 7, fill=c["row"])
                text(x + 17, cy, str(place), 19, c["muted"], "mm")
                avatar(x + 49, cy, 29, av, who)
                w = score(x + cw - 12, cy, pts, 25, 15)
                name(x + 71, cy, who, 23, c["ink"], cw - 71 - 12 - w - 8)
                y += ROW_H + ROW_GAP

    def sidebar(x, title, rows):
        tab(x, sw, title, 21, c["blue"])
        box(x, body_y, x + sw, body_y + side_h, 8, fill=c["row"])
        if not rows:
            text(x + sw / 2, body_y + SIDE_ROW / 2, "ยังไม่มีใครได้แต้ม", 17, c["muted"], "mm")
        for i, (place, who, pts, av) in enumerate(rows):
            cy = body_y + i * SIDE_ROW + SIDE_ROW / 2
            if i:
                d.line(px(x + 9, cy - SIDE_ROW / 2, x + sw - 9, cy - SIDE_ROW / 2), fill=c["tan"],
                       width=round(0.8 * SS))
            if place <= 3:
                gear(x + 19, cy, 13, 11, c[place])
                disc(x + 19, cy, 9, mix(c[place], c["ink"], 0.35))
                text(x + 19, cy, str(place), 13, c["on_color"], "mm")
            else:
                text(x + 19, cy, str(place), 17, c["muted"], "mm")
            w = length(str(pts), 21)
            text(x + sw - 11, cy, str(pts), 21, c["points"], "rm")
            name(x + 37, cy, who, 19, c["ink"], sw - 37 - 11 - w - 7)

    column(X0, week_label(now), week_rows)
    sidebar(X0 + cw + GAP, "ตลอดกาล", all_rows)
    note, stamp = "ส่งโค้ดที่ใช้ได้เป็นคนแรก รับ +1 แต้ม", f"อัปเดต {now:%d/%m %H:%M}"
    text(mid, foot_y, f"{note}  |  {stamp}", 16, c["muted"], "mm")

    out = img.resize((W * S, round(H * S)), Image.Resampling.LANCZOS)
    out_d = ImageDraw.Draw(out)
    for draw in later:
        draw()
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()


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
