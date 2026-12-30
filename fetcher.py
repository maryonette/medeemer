"""
TailsTopia stream code fetcher (separate from the redeemer).

Reads a Discord channel where stream links and times are posted, and while a
stream's time window is active, grabs the platform's live preview image and
reads codes from it with Tesseract. Found codes are sent to the alert webhook
and appended to found_codes.json. It does NOT redeem anything.

Platforms: Twitch (live preview image + pinned chat message),
YouTube (live thumbnail). TikTok skipped.

Environment variables:
  DISCORD_AUTH                 Same as the redeemer (reads Discord)
  DISCORD_SCHEDULE_CHANNEL_ID  Channel where stream links + times are posted
  CODES_WEBHOOK                Discord webhook for the confirmed-codes channel: confirmed codes,
                               possible (unconfirmed) codes, and "watch this stream yourself"
                               notices (TikTok, screen not visible). Falls back to ALERT_WEBHOOK.
  MONITOR_WEBHOOK              Discord webhook for the monitor channel: every check (preview
                               image + what was read), warnings and errors.
  ALERT_WEBHOOK                Fallback for the two above (the redeem report channel)
  FRIENDS_WEBHOOK              Friend group channel: TikTok lives get a "someone watch it" note
                               (codes are posted there by the redeemer once they work)

Confirmed codes are also written to new_codes.json, which the workflow hands to the
redeemer job (it redeems them on every account).

Logs: every check saves the image and the raw text from each color filter to
fetch_logs/ (image files + log.jsonl). The workflow uploads that folder as a
run artifact so it can be reviewed later to improve recognition.

Usage:
  python fetcher.py --plan     Only prints active=true/false (for the workflow)
  python fetcher.py            Full check
"""

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

BKK = timezone(timedelta(hours=7))
DISCORD_API = "https://discord.com/api/v10"
STATE_FILE = Path(os.environ.get("FETCH_STATE_FILE", "fetch_state.json"))
FOUND_FILE = Path(os.environ.get("FOUND_FILE", "found_codes.json"))
NEW_CODES_FILE = Path(os.environ.get("NEW_CODES_FILE", "new_codes.json"))  # handed to the redeemer
REDEEM_STATE_FILE = Path(os.environ.get("REDEEM_STATE_FILE", "state.json"))  # redeemer's memory (read only)
NOTICE_HOURS = 12   # schedule posts older than this don't get "can't read" / TikTok notices
LOG_DIR = Path(os.environ.get("FETCH_LOG_DIR", "fetch_logs"))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

START_EARLY = timedelta(minutes=5)    # start checking a bit before the posted time
END_LATE = timedelta(minutes=30)      # keep checking a bit after the posted end
MAX_GUESSES_PER_STREAM = 2            # unlabeled codes alerted per stream, at most
GUESS_MIN_CONF = 0.75   # unlabeled words below this reader confidence are never sent anywhere
                        # (Thai text misread as Latin, e.g. a player name -> "BLUCUHENSLM", reads ~0.6)
GUESS_CHECKS = int(os.environ.get("GUESS_CHECKS", "3"))  # checks in a row an unlabeled word must appear
QUICK_MIN_CONF = 0.70                 # reader confidence needed to quick-confirm in the same run
QUICK_READS = 2                       # fresh frames grabbed to quick-confirm
QUICK_GAP = 20                        # seconds between those frames

# Words that show up in all caps on overlays/game UI and are never codes
STOPWORDS = {
    "LIVE", "MANA", "SCORE", "TIME", "PING", "FPS", "MENU", "ITEM", "GUILD", "QUEST",
    "SKILL", "SYSTEM", "NETWORK", "ADVANCEMODE", "TAILSTOPIA", "TAILS", "TOPIA", "CODE",
    "LEVEL", "SUBSCRIBE", "FOLLOW", "DONATE", "TWITCH", "YOUTUBE", "TIKTOK", "CHAT",
    "ONLINE", "OFFLINE", "PLAYER", "PARTY", "BOSS", "STAGE", "ROUND", "READY", "START",
}
# Stream overlay words (counters etc.). A word containing one is never a code,
# even with a stray misread letter ("WDEATH" from "DEATH : 3").
OVERLAY_WORDS = {
    "DEATH", "DEATHS", "KILL", "KILLS", "WINS", "LOSE", "LOSS", "TIMER", "COUNT", "SCORE",
    "ROUND", "WAVE", "STAGE", "LEVEL", "FOLLOW", "DONATE", "GOAL",
}
COUNTER_RE = re.compile(r"([A-Za-z]{3,})\s*[:：]\s*\d+")   # "DEATH : 3", "Kill: 12"

# "<label> : CODE". Label = Thai "code" (OCR often misreads it, e.g. "เคด"),
# English "code", or "tailstopia". Any short Thai word before a colon counts too.
LABEL_RE = re.compile(
    r"(?:[\u0E00-\u0E7F]{1,6}\s*[:：;.]|(?:code|c0de|tails\s*topia|ta[il1]{2}st[o0]p[il1]a)\s*[:：;.\-=]*)"
    r"\s*([A-Z0-9]{4,20})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Game UI stats like ATK61, CHA132, LV68, FPS60 - never codes
UI_STAT_RE = re.compile(r"^(?:ATK|DEF|AGI|VIT|INT|CHA|TAL|LCK|LV|LVL|HP|MP|SP|EXP|FPS|PING|SPD)\d+$")
TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z0-9]{5,16}(?![A-Za-z0-9])")


# ---------------------------------------------------------------- helpers

def env(name, required=True):
    v = os.environ.get(name, "").strip()
    if required and not v:
        sys.exit(f"Missing environment variable: {name}")
    return v


def load_json(path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _post(text, *env_names):
    print(text)
    hook = next((env(n, required=False) for n in env_names if env(n, required=False)), None)
    if hook:
        try:
            r = requests.post(hook, json={"content": text[:1900]}, timeout=15)
            if r.status_code >= 300:
                print(f"Alert failed: HTTP {r.status_code}")
        except requests.RequestException as e:
            print(f"Alert failed: {e}")


def alert(text):
    """Warnings and errors -> monitor channel."""
    _post(text, "MONITOR_WEBHOOK", "ALERT_WEBHOOK")


def codes_alert(text):
    """Codes and things you should act on -> confirmed-codes channel."""
    _post(text, "CODES_WEBHOOK", "ALERT_WEBHOOK")


def codes_line(icon, what, tag, how):
    """Confirmed-codes channel format:  🎁 CODE · twitch name (how) · 22:31"""
    codes_alert(f"{icon} {what} · {tag} ({how}) · {datetime.now(BKK):%H:%M}")


def monitor(text, image_bytes=None, filename="preview.jpg"):
    """Post to the monitor channel, with the preview image attached if given."""
    hook = env("MONITOR_WEBHOOK", required=False)
    if not hook:
        return
    try:
        payload = {"content": text[:1900]}
        if image_bytes:
            r = requests.post(hook, data={"payload_json": json.dumps(payload)},
                              files={"files[0]": (filename, image_bytes, "image/jpeg")}, timeout=30)
        else:
            r = requests.post(hook, json=payload, timeout=15)
        if r.status_code >= 300:
            print(f"Monitor post failed: HTTP {r.status_code}")
    except requests.RequestException as e:
        print(f"Monitor post failed: {e}")


LAST_CHECK = {}  # stream key -> this run's check record (for the waiting-streams summary)


def log_check(record, image_bytes=None):
    """Append one check to fetch_logs/log.jsonl and save its image next to it."""
    LAST_CHECK[record["key"]] = record
    LOG_DIR.mkdir(exist_ok=True)
    if image_bytes:
        name = f"{record['platform']}_{record['id']}_{datetime.now(BKK):%Y%m%d_%H%M%S}.jpg"
        (LOG_DIR / name).write_bytes(image_bytes)
        record["image_file"] = name
    with open(LOG_DIR / "log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def update_summary(waiting, state, now):
    """One message at the bottom of the monitor channel listing streams still waiting for a
    code. Reposted (old one deleted) every run while any are waiting; when none are left
    it becomes a single "none waiting" message that stays until the next stream starts."""
    hook = env("MONITOR_WEBHOOK", required=False)
    if not hook:
        return
    old = state.get("_summary") or {}
    if not waiting and old.get("empty"):
        return  # already says nothing is waiting
    if waiting:
        lines = []
        for s, st in waiting:
            rec = LAST_CHECK.get(s["key"]) or {}
            if now < s["start"]:
                how = "not started yet"
            elif not rec:
                how = "waiting for first check"
            elif rec.get("status") == "offline":
                how = "not live yet"
            elif st.get("verifying"):
                how = f"testing {len(st['verifying'])} guess(es)"
            elif rec.get("decision") == "no screen":
                how = "live, can't see screen"
            else:
                how = "live, no code yet"
            lines.append(f"• **{label(dict(s, channel=st.get('channel')))}** ({s['platform'].replace('youtube', 'YouTube').replace('twitch', 'Twitch')})"
                         f" · {s['start']:%H:%M}–{s['end']:%H:%M} · {how} · [open]({s['url']})")
        embed = {"title": f"⏳ Streams waiting for a code ({len(waiting)})",
                 "description": "\n".join(lines)[:4000], "color": 0xE67E22,
                 "footer": {"text": f"Updated {now:%d/%m %H:%M}"}}
    else:
        embed = {"title": "✅ No streams waiting for a code", "color": 0x2ECC71,
                 "footer": {"text": f"Updated {now:%d/%m %H:%M}"}}
    try:
        if old.get("id"):
            requests.delete(f"{hook}/messages/{old['id']}", timeout=15)
        r = requests.post(hook, params={"wait": "true"}, json={"embeds": [embed]}, timeout=15)
        if r.ok:
            state["_summary"] = {"id": r.json()["id"], "empty": not waiting}
        else:
            print(f"Summary post failed: HTTP {r.status_code}")
            state.pop("_summary", None)
    except (requests.RequestException, ValueError, KeyError) as e:
        print(f"Summary post failed: {e}")


# ---------------------------------------------------------------- schedule

def fetch_schedule_messages():
    """Schedule posts, or None if Discord didn't answer (after one retry)."""
    r = None
    for attempt in (1, 2):
        try:
            r = requests.get(
                f"{DISCORD_API}/channels/{env('DISCORD_SCHEDULE_CHANNEL_ID')}/messages",
                headers={"Authorization": env("DISCORD_AUTH"), "User-Agent": USER_AGENT},
                params={"limit": 30},
                timeout=30,
            )
            break
        except requests.RequestException as e:
            print(f"Discord read failed (try {attempt}): {e.__class__.__name__}")
            if attempt == 2:
                return None
            time.sleep(5)
    if r.status_code in (401, 403):
        alert(f"Fetcher: Discord auth failed ({r.status_code}) on the schedule channel.")
        sys.exit(1)
    r.raise_for_status()
    return r.json()


def platform_of(url):
    u = url.lower()
    if "twitch.tv/" in u:
        m = re.search(r"twitch\.tv/([a-z0-9_]+)", u)
        return ("twitch", m.group(1)) if m else (None, None)
    if "youtube.com" in u or "youtu.be" in u:
        m = (re.search(r"youtube\.com/live/([\w-]{11})", url)
             or re.search(r"[?&]v=([\w-]{11})", url)
             or re.search(r"youtu\.be/([\w-]{11})", url))
        if m:
            return ("youtube", m.group(1))
        # Channel link (no video): resolved to the current live video at check time
        c = (re.search(r"youtube\.com/(@[\w.\-]+)", url)
             or re.search(r"youtube\.com/(channel/UC[\w-]{22})", url)
             or re.search(r"youtube\.com/((?:c|user)/[\w.\-]+)", url))
        return ("youtube", c.group(1)) if c else (None, None)
    if "tiktok.com" in u:
        return ("tiktok", None)
    return (None, None)


def parse_schedule(text, posted_at):
    """Return (start, end) datetimes in Bangkok time, or None.

    Handles: 23/11/2569 (Thai year), 22/11/26, no date (use post date),
    14.00 - 18.00, 21:10 - 00:30, 22.15-1.15 น, end past midnight.
    """
    t = re.search(r"(\d{1,2})[.:](\d{2})\s*(?:-|–|—|~|ถึง|to)\s*(\d{1,2})[.:](\d{2})", text)
    if not t:
        return None
    sh, sm, eh, em = map(int, t.groups())

    d = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b", text)
    if d:
        day, month, year = map(int, d.groups())
        if year > 2400:
            year -= 543          # Thai Buddhist year
        elif year < 100:
            year += 2000
        try:
            base = datetime(year, month, day, tzinfo=BKK)
        except ValueError:
            return None
    else:
        p = posted_at.astimezone(BKK)
        base = datetime(p.year, p.month, p.day, tzinfo=BKK)

    try:
        start = base.replace(hour=sh % 24, minute=sm)
        end = base.replace(hour=eh % 24, minute=em)
    except ValueError:
        return None
    if end <= start:
        end += timedelta(days=1)  # runs past midnight
    if not d and end < posted_at.astimezone(BKK):
        start += timedelta(days=1)  # posted after the time already passed: means tomorrow
        end += timedelta(days=1)
    return start, end


def is_channel_ref(ident):
    return bool(ident) and (ident.startswith("@") or "/" in ident)


def youtube_cookie_dict():
    """Cookies from the YT_COOKIES secret (Netscape cookies.txt) as a dict, plus consent cookies."""
    jar = {"SOCS": "CAI", "CONSENT": "YES+"}
    for line in os.environ.get("YT_COOKIES", "").splitlines():
        f = line.strip().split("\t")
        if len(f) >= 7 and not line.startswith("#") and "youtube" in f[0]:
            jar[f[5]] = f[6]
    return jar


def resolve_youtube_live(ref):
    """Channel (@handle, channel/UC..., c/name) -> (video ID of its current live stream, reason).
    1) the channel's /live page (with the YouTube cookies), 2) yt-dlp as a fallback."""
    url = f"https://www.youtube.com/{ref}/live"
    reason = ""
    try:
        r = requests.get(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
                         cookies=youtube_cookie_dict(), timeout=20)
        canon = re.search(r'<link rel="canonical" href="[^"]*watch\?v=([\w-]{11})', r.text)
        if r.status_code == 200 and canon and '"isLive":true' in r.text:
            return canon.group(1), "live page"
        if "consent." in r.url or "google.com/sorry" in r.url:
            reason = f"page: blocked ({r.url.split('?')[0]})"
        elif r.status_code != 200:
            reason = f"page: HTTP {r.status_code}"
        else:
            reason = "page: no live video"
    except requests.RequestException as e:
        reason = f"page: {e.__class__.__name__}"

    # Fallback: yt-dlp understands channel /live links
    cmd = ["yt-dlp", "--print", "id", "--no-warnings", "--skip-download"]
    cookie_file = None
    if os.environ.get("YT_COOKIES", "").strip():
        cookie_file = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
        cookie_file.write(os.environ["YT_COOKIES"].strip() + "\n")
        cookie_file.close()
        cmd += ["--cookies", cookie_file.name]
    try:
        y = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=90)
        vid = y.stdout.strip().splitlines()[0] if y.stdout.strip() else ""
        if re.fullmatch(r"[\w-]{11}", vid):
            return vid, "yt-dlp"
        err = (y.stderr.strip().splitlines() or ["no output"])[-1]
        reason += f"; yt-dlp: {err[:140]}"
    except FileNotFoundError:
        reason += "; yt-dlp not installed"
    except subprocess.TimeoutExpired:
        reason += "; yt-dlp timed out"
    finally:
        if cookie_file:
            os.unlink(cookie_file.name)
    return None, reason


def build_streams(messages):
    streams = []
    for m in messages:
        text = m.get("content", "")
        posted = datetime.fromisoformat(m["timestamp"].replace("Z", "+00:00"))
        window = parse_schedule(text, posted)
        if not window:
            continue
        links = [(url, *platform_of(url)) for url in re.findall(r"https?://\S+", text)]
        has_video = any(p == "youtube" and not is_channel_ref(i) for _, p, i in links)
        for url, platform, ident in links:
            if platform == "youtube" and is_channel_ref(ident) and has_video:
                continue  # same post also has the video link; don't check it twice
            if platform in ("twitch", "youtube"):
                key = f"{platform}:{ident}:{window[0].isoformat()}"
                streams.append({"key": key, "platform": platform, "id": ident,
                                "url": url, "start": window[0], "end": window[1],
                                "posted_at": posted.astimezone(BKK),
                                "posted_by": (m.get("author") or {}).get("username", "?")})
    # de-duplicate (same stream posted twice)
    return list({s["key"]: s for s in streams}.values())


def schedule_notices(messages, state, now):
    """Notify once per schedule post about things the bot can't handle:
    TikTok streams (watch yourself), posts with stream links but no readable time,
    and links it doesn't understand."""
    notified = state.setdefault("_notified", [])
    for m in messages:
        posted = datetime.fromisoformat(m["timestamp"].replace("Z", "+00:00"))
        if now - posted > timedelta(hours=NOTICE_HOURS):
            continue
        text = m.get("content", "")
        urls = re.findall(r"https?://\S+", text)
        if not urls:
            continue
        who = (m.get("author") or {}).get("username", "?")
        when = f"{posted.astimezone(BKK):%d/%m %H:%M}"
        window = parse_schedule(text, posted)
        links = [(u, *platform_of(u)) for u in urls]
        known = [l for l in links if l[1] in ("twitch", "youtube", "tiktok")]

        def once(kind, send, msg):
            key = f"{m['id']}:{kind}"
            if key not in notified:
                notified.append(key)
                send(msg)

        for u, platform, _ in links:
            if platform == "tiktok":
                win = f"{window[0]:%d/%m %H:%M}-{window[1]:%H:%M}" if window else "time not readable"
                handle = (re.search(r"tiktok\.com/(@[\w.\-]+)", u) or [None, "?"])[1]
                def tiktok_notice(_msg, handle=handle, win=win):
                    codes_alert(f"👀 TikTok {handle} · can't check automatically, watch it yourself · {win}")
                    # The friend channel gets a quest card for this stream instead (quests.py)
                once(f"tiktok:{u}", tiktok_notice, "")
        if known and not window:
            once("notime", alert, f"Couldn't read a time in schedule post by {who} ({when}), "
                                   f"so it's skipped:\n> {text[:300]}")
        for u, platform, _ in links:
            if platform is None:
                once(f"unknown:{u}", alert, f"Link not supported in schedule post by {who} ({when}): {u}")
    del notified[:-300]


def active_streams(streams, now):
    return [s for s in streams if s["start"] - START_EARLY <= now <= s["end"] + END_LATE]


# ---------------------------------------------------------------- images

def get_image(s):
    """Return (image bytes, status). status: 'ok', 'offline'."""
    sess = requests.Session()
    sess.headers["User-Agent"] = USER_AGENT
    bust = int(time.time())
    if s["platform"] == "twitch":
        url = f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{s['id']}-1280x720.jpg?t={bust}"
        r = sess.get(url, timeout=20)
        if r.status_code != 200 or "404_preview" in r.url:
            return None, "offline"
        return r.content, "ok"

    # YouTube live thumbnail; try sizes from biggest
    for size in ("maxresdefault", "sddefault", "hqdefault"):
        live = sess.get(f"https://i.ytimg.com/vi/{s['id']}/{size}_live.jpg?t={bust}", timeout=20)
        if live.status_code != 200 or len(live.content) < 2000:
            continue
        # A custom thumbnail makes the "_live" image identical to the normal one:
        # it's a poster, not the stream. Grab a real frame instead.
        plain = sess.get(f"https://i.ytimg.com/vi/{s['id']}/{size}.jpg?t={bust}", timeout=20)
        if plain.status_code == 200 and plain.content == live.content:
            frame, err = grab_youtube_frame(s["id"])
            if frame:
                return frame, "ok (frame, custom thumbnail)"
            return None, f"no screen (custom thumbnail, frame grab failed: {err})"
        return live.content, "ok"
    return None, "offline"


def grab_frame(s):
    """One fresh frame from the live stream (Twitch or YouTube). Returns (bytes, error)."""
    if s["platform"] == "twitch":
        return grab_youtube_frame(None, url=f"https://www.twitch.tv/{s['id']}")
    return grab_youtube_frame(s["id"])


def grab_youtube_frame(video_id, url=None):
    """One real frame, trying other yt-dlp options when YouTube fails (YouTube only):
    1) normal, 2) other YouTube player clients, 3) without cookies.
    Returns (bytes, error); the error lists every try."""
    if url is not None:  # Twitch: one try
        return _grab_once(None, url=url)
    tries = [("normal", [], True),
             ("other clients", ["--extractor-args", "youtube:player_client=tv,web_safari,mweb"], True),
             ("no cookies", [], False)]
    errors = []
    for name, extra, with_cookies in tries:
        frame, err = _grab_once(video_id, extra=extra, with_cookies=with_cookies,
                                timeout=120 if not errors else 75)
        if frame:
            return frame, None
        errors.append(f"{name}: {err}")
        if "not a bot" in (err or "") and not with_cookies:
            break
    return None, " | ".join(errors)


def _grab_once(video_id, url=None, extra=(), with_cookies=True, timeout=120):
    """One real frame from a live stream (YouTube, or Twitch when url is given).
    yt-dlp downloads the live stream itself (it handles the headers, cookies and live
    details) and pipes it into ffmpeg, which keeps the first frame; then the download
    is stopped. Returns (bytes, error).
    If YT_COOKIES is set (cookies.txt from a throwaway Google account) it's passed to
    yt-dlp for YouTube, to get past YouTube's "confirm you're not a bot" check."""
    page = url or f"https://www.youtube.com/watch?v={video_id}"
    cookies = os.environ.get("YT_COOKIES", "").strip() if (url is None and with_cookies) else ""
    cookie_file = None
    tag = ""
    if cookies:
        cookie_file = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
        cookie_file.write(cookies + "\n")
        cookie_file.close()
        n = len([l for l in cookies.splitlines() if l.strip() and not l.startswith("#")])
        tag = f"[cookies: {n} lines] "
    elif url is None and with_cookies:
        tag = "[no cookies] "
    ytdlp = ["yt-dlp", "-q", "--no-warnings", "--no-part", "--hls-use-mpegts",
             "-f", "best[height<=720]/best/bestvideo[height<=720]/bestvideo", "-o", "-"]
    if cookie_file:
        ytdlp += ["--cookies", cookie_file.name]
    ytdlp += list(extra)
    yt = None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "frame.jpg")
            yt = subprocess.Popen(ytdlp + [page], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                f = subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-i", "pipe:0",
                     "-frames:v", "1", "-q:v", "2", out],
                    stdin=yt.stdout, capture_output=False, stderr=subprocess.PIPE,
                    text=True, timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                return None, f"{tag}timed out ({timeout} s) waiting for the first frame"
            finally:
                yt.kill()
            if os.path.exists(out) and os.path.getsize(out) > 0:
                return Path(out).read_bytes(), None
            err = yt.stderr.read().decode(errors="replace").strip().splitlines()
            fe = (f.stderr or "").strip().splitlines()
            msg = (err[-1] if err else "") or (fe[-1] if fe else "no frame")
            return None, tag + msg[:120]
    except FileNotFoundError as e:
        return None, f"tool missing: {e.filename}"
    finally:
        if yt and yt.poll() is None:
            yt.kill()
        if cookie_file:
            os.unlink(cookie_file.name)


# ---------------------------------------------------------------- Twitch pins

TWITCH_GQL = "https://gql.twitch.tv/gql"
TWITCH_WEB_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # Twitch website's public client ID
PIN_QUERY = """{ user(login:"%s"){ channel{ pinnedChatMessages(first:5){ edges{ node{
  id startsAt endsAt pinnedMessage{ content{ text } sender{ login } } } } } } } }"""


def get_twitch_pins(login):
    """Return list of pinned chat message texts (unofficial Twitch website API)."""
    r = requests.post(
        TWITCH_GQL,
        headers={"Client-ID": TWITCH_WEB_CLIENT_ID, "User-Agent": USER_AGENT,
                 "Content-Type": "text/plain"},
        data=json.dumps({"query": PIN_QUERY % login}),
        timeout=20,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("errors"):
        raise RuntimeError(f"Twitch pin query error: {j['errors'][:1]}")
    edges = ((((j.get("data") or {}).get("user") or {}).get("channel") or {})
             .get("pinnedChatMessages") or {}).get("edges") or []
    pins = []
    for e in edges:
        pm = (e.get("node") or {}).get("pinnedMessage") or {}
        text = (pm.get("content") or {}).get("text")
        if text:
            pins.append(text)
    return pins


def get_youtube_chat(video_id):
    """Return (pinned banner texts, [(role, text)] recent messages from the streamer or mods).
    Reads the starting data of YouTube's live chat page; no login needed."""
    r = requests.get(
        f"https://www.youtube.com/live_chat?v={video_id}",
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        cookies={"SOCS": "CAI", "CONSENT": "YES+"},  # skip the EU consent page
        timeout=20,
    )
    r.raise_for_status()
    m = re.search(r'(?:window\["ytInitialData"\]|var ytInitialData)\s*=\s*(\{.+?\});\s*</script>', r.text, re.S)
    if not m:
        raise RuntimeError("live chat data not found (chat off, or YouTube blocked the request)")
    data = json.loads(m.group(1))

    def runs_text(o):
        out = []
        def walk(x):
            if isinstance(x, dict):
                if isinstance(x.get("runs"), list):
                    out.append("".join(rr.get("text", "") for rr in x["runs"]))
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
        walk(o)
        return " ".join(t for t in out if t)

    banners, msgs = [], []
    def walk(x):
        if isinstance(x, dict):
            if "liveChatBannerRenderer" in x:
                t = runs_text(x["liveChatBannerRenderer"].get("contents"))
                if t:
                    banners.append(t)
            if "liveChatTextMessageRenderer" in x:
                m2 = x["liveChatTextMessageRenderer"]
                badges = {((b.get("liveChatAuthorBadgeRenderer") or {}).get("icon") or {}).get("iconType")
                          for b in m2.get("authorBadges", [])}
                role = "owner" if "OWNER" in badges else "mod" if "MODERATOR" in badges else None
                if role:
                    msgs.append((role, runs_text(m2.get("message"))))
                return  # don't also count this message's text as anything else
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(data)
    return list(dict.fromkeys(banners)), msgs


def codes_from_text(text):
    """Codes from typed text (pins). Labeled first; otherwise any all-caps word with a letter."""
    labeled = [m.group(1) for m in LABEL_RE.finditer(text)
               if ok_labeled(m.group(1))]
    others = [t for t in TOKEN_RE.findall(text)
              if t not in STOPWORDS and not t.isdigit() and t not in labeled]
    return labeled + others


# ---------------------------------------------------------------- OCR

def masks(img):
    """Yield black-text-on-white images, one per color filter.
    Codes have shown up in white and yellow; 'bright' and 'dark' catch other colors."""
    from PIL import Image, ImageOps
    import numpy as np

    rgb = img.convert("RGB")
    rgb = rgb.resize((rgb.width * 2, rgb.height * 2), Image.LANCZOS)
    a = np.asarray(rgb).astype(int)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mx, mn = a.max(axis=2), a.min(axis=2)

    filters = {
        "white": (mn > 185) & (mx - mn < 45),
        "yellow": (r > 170) & (g > 140) & (b < 130) & (r - b > 70),
        "bright": mx > 215,
        "dark": mx < 50,
    }
    for name, mask in filters.items():
        out = np.where(mask, 0, 255).astype("uint8")   # text black, rest white
        yield name, Image.fromarray(out)
    yield "gray", ImageOps.autocontrast(rgb.convert("L"))


BIG_TEXT = 0.035          # letters+digits words taller than this share of the image count as labeled
BIG_TEXT_LETTERS = 0.06   # all-letter words (e.g. NDYZLSHM) need to be this big; UI text is ~2-3%
_RAPID = None


def rapid_words(image_bytes):
    """Neural text reader (RapidOCR). Much better than Tesseract on stream fonts,
    but English/Chinese only. Returns [(text, height in px, confidence, (x0, y0, x1, y1))]."""
    global _RAPID
    if _RAPID is None:
        from rapidocr_onnxruntime import RapidOCR
        _RAPID = RapidOCR()
    result, _ = _RAPID(image_bytes)
    out = []
    for box, text, conf in result or []:
        xs, ys = [pt[0] for pt in box], [pt[1] for pt in box]
        out.append((text, max(ys) - min(ys), float(conf), (min(xs), min(ys), max(xs), max(ys))))
    return out



def edit_distance(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def ok_labeled(code):
    """A code right after a label (โค้ด : / code: / tailstopia:) may be any case
    (e.g. "lonelymiso30"); it just needs a letter, 4+ chars and not a common word."""
    return (len(code) >= 4 and re.search(r"[A-Za-z]", code) is not None
            and code.upper() not in STOPWORDS)


def is_code_like(tok):
    return bool(re.search(r"\d", tok) and re.search(r"[A-Z]", tok))


def streamer_names(s):
    """Name parts of the streamer (from the channel link), used to fix misread codes:
    twitch naffy_epr -> ["naffy", "epr"], youtube @ryzel199x -> ["ryzel"], "lonelymiso"."""
    ident = s.get("name") or s["id"]
    if s["platform"] == "youtube" and not ident.startswith("@"):
        return []  # a bare video ID has no name in it
    parts = re.split(r"[^a-z]+", ident.lower().lstrip("@").split("/")[-1])
    return [p for p in parts if len(p) >= 4]


def fix_with_names(code, names):
    """Codes often contain the streamer's name. If part of the code is within 2 letters
    of a name (lookalike misreads like l->T, o->0), replace that part with the exact name.
    "Tonelymis030" + "lonelymiso" -> "lonelymiso30". Returns the code, fixed or not."""
    for name in sorted(names, key=len, reverse=True):
        n = len(name)
        if n > len(code):
            continue
        best = None
        for i in range(len(code) - n + 1):
            d = edit_distance(code[i:i + n].lower(), name)
            if best is None or d < best[0]:
                best = (d, i)
        d, i = best
        if 0 < d <= max(1, n // 4):
            window = code[i:i + n]
            letters = [ch for ch in window if ch.isalpha()]
            upper = sum(ch.isupper() for ch in letters) > len(letters) / 2
            # Same letter: keep its case. Misread spot: follow the window's usual case.
            fixed = "".join(o if o.lower() == c else (c.upper() if upper else c)
                            for o, c in zip(window, name))
            return code[:i] + fixed + code[i + n:]
    return code


def ocr(image_bytes, names=()):
    """Return (labeled codes, other all-caps tokens, raw text per reader).

    RapidOCR reads the words (accurate spelling). Tesseract with Thai runs on
    color-filtered copies only to spot labels like "โค้ด :" / "code:" / "tailstopia:";
    a labeled code takes RapidOCR's closest spelling."""
    from PIL import Image

    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    raw = {}

    # 1. RapidOCR: the words
    words = rapid_words(image_bytes)
    raw["rapid"] = [f"{t} ({c:.2f})" for t, _, c, _ in words]
    tokens, heights, conf, boxes = set(), {}, {}, {}
    for text, height, c, box in words:
        for tok in TOKEN_RE.findall(text):
            if tok in STOPWORDS or tok.isdigit() or UI_STAT_RE.match(tok):
                continue
            tokens.add(tok)
            heights[tok] = max(heights.get(tok, 0), height)
            conf[tok] = max(conf.get(tok, 0), c)
            boxes.setdefault(tok, box)
    # Big "label : code" text (RapidOCR can't read the Thai label, e.g. "Tnn:lonelymiso30").
    # Only big text (>= 5% of the height): chat lines are ~2-3%.
    rapid_labeled, any_case = [], {}
    for text, height, c, box in words:
        for w in re.findall(r"[A-Za-z0-9]{4,20}", text):
            any_case.setdefault(w, c)
        m = re.match(r"^\W*[^\s:：]{0,5}\s*[:：]\s*([A-Za-z0-9]{4,20})\s*$", text)
        if m and height / img.height >= 0.05 and ok_labeled(m.group(1)) and not m.group(1).isdigit():
            rapid_labeled.append(m.group(1))
            conf[m.group(1)] = max(conf.get(m.group(1), 0), c)
    raw["rapid_labeled"] = rapid_labeled
    raw["conf"] = conf

    # 2. Tesseract (Thai + English): the labels
    tess_labeled = []
    with tempfile.TemporaryDirectory() as tmp:
        for name, im in masks(img):
            path = os.path.join(tmp, f"{name}.png")
            im.save(path)
            text = subprocess.run(
                ["tesseract", path, "-", "--psm", "11", "-l", "tha+eng"],
                capture_output=True, text=True, timeout=60,
            ).stdout
            raw[name] = text
            for m in LABEL_RE.finditer(text):
                code = m.group(1)
                if ok_labeled(code) and code not in tess_labeled:
                    tess_labeled.append(code)

    # 3. Labeled codes, spelled the way RapidOCR read them when there's a close match
    labeled = list(rapid_labeled)
    for code in tess_labeled:
        candidates = set(tokens) | set(any_case)
        close = sorted(candidates, key=lambda t: edit_distance(code.lower(), t.lower()))
        best = (close[0] if close and edit_distance(code.lower(), close[0].lower()) <= max(2, len(code) // 3)
                else code)
        if best not in labeled:
            labeled.append(best)
        if best in any_case:
            conf[best] = max(conf.get(best, 0), any_case[best])

    # 4. Big text counts as labeled: letters+digits at BIG_TEXT, all letters at BIG_TEXT_LETTERS
    for tok, h in heights.items():
        share = h / img.height
        big = (share >= BIG_TEXT and is_code_like(tok)) or (share >= BIG_TEXT_LETTERS and tok.isalpha())
        if big and 6 <= len(tok) <= 16 and tok not in labeled:
            labeled.append(tok)
            raw.setdefault("big_text", []).append(tok)

    # Not codes: overlay words and counters ("DEATH : 3"), including misreads of them
    counters = {m.group(1).upper() for t, _, _, _ in words for m in COUNTER_RE.finditer(t)}
    raw["counters"] = sorted(counters)

    def overlay(tok):
        t = tok.upper()
        return (any(w in t for w in OVERLAY_WORDS)
                or any(c in t or edit_distance(t, c) <= 1 for c in counters))
    labeled = [c for c in labeled if not overlay(c)]
    tokens = {t for t in tokens if not overlay(t)}
    raw["tess_labeled"] = [c for c in tess_labeled if not overlay(c)]

    # Fix lookalike misreads using the streamer's name ("Tonelymis030" -> "lonelymiso30")
    if names:
        fixes = {c: fix_with_names(c, names) for c in set(labeled) | tokens}
        fixes = {a: b for a, b in fixes.items() if a != b}
        if fixes:
            raw["name_fixes"] = fixes
            labeled = list(dict.fromkeys(fixes.get(c, c) for c in labeled))
            tokens = {fixes.get(t, t) for t in tokens}
            for a, b in fixes.items():
                conf[b] = max(conf.get(b, 0), conf.get(a, 0))

    # drop partial reads that are inside a longer read ("NXD343" inside "JWNXD343")
    tokens = {t for t in tokens if not any(t != o and t in o for o in tokens)}
    labeled = [c for c in labeled if not any(c != o and c in o for o in labeled)]
    return labeled, tokens, raw


# ---------------------------------------------------------------- main

def stream_info(s):
    """One line: when the schedule was posted and the stream's time window (Bangkok time)."""
    return (f"Posted {s['posted_at']:%d/%m %H:%M} by {s['posted_by']} | "
            f"window {s['start']:%d/%m %H:%M}-{s['end']:%H:%M}")


def youtube_channel_name(video_id):
    """Channel display name for a YouTube video (oEmbed, no key needed), or None."""
    try:
        r = requests.get("https://www.youtube.com/oembed", timeout=15,
                         params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"})
        if r.ok:
            return (r.json().get("author_name") or "").strip() or None
    except (requests.RequestException, ValueError):
        pass
    return None


def label(s):
    """Name shown to people: Twitch login, YouTube channel name (not a video ID or URL)."""
    if s["platform"] == "youtube":
        return s.get("channel") or s.get("name") or s["id"]
    return s["id"]


def record_found(code, s, kind, confirmed=False, verify=False):
    if confirmed or verify:
        queue = load_json(NEW_CODES_FILE, [])
        queue.append({"code": code, "found_at": datetime.now(BKK).isoformat(),
                      "source": f"{s['platform']} {label(s)}", "kind": kind, "verify": verify})
        save_json(NEW_CODES_FILE, queue)
    found = load_json(FOUND_FILE, [])
    found.append({"code": code, "stream": s["url"], "platform": s["platform"],
                  "kind": kind, "found_at": datetime.now(BKK).isoformat(),
                  "schedule_posted_at": s["posted_at"].isoformat(),
                  "schedule_posted_by": s["posted_by"],
                  "window_start": s["start"].isoformat(), "window_end": s["end"].isoformat()})
    save_json(FOUND_FILE, found[-500:])


def read_matches(code, labeled, tokens):
    """True if a read contains this code (allowing one wrong character)."""
    return any(t == code or (len(t) == len(code) and edit_distance(t, code) <= 1)
               for t in list(labeled) + list(tokens))


def quick_confirm(s, code):
    """Grab a few fresh frames ~QUICK_GAP s apart and re-read them.
    Returns (confirmed, notes). Confirmed = at least one fresh frame agrees
    and none shows a different labeled code."""
    notes, agree, fresh = [], 0, 0
    for i in range(QUICK_READS):
        time.sleep(QUICK_GAP)
        frame, err = grab_frame(s)
        if not frame:
            notes.append(f"frame {i + 1}: {err}")
            continue
        fresh += 1
        lab, tok, _ = ocr(frame, streamer_names(s))
        if read_matches(code, lab, tok):
            agree += 1
            notes.append(f"frame {i + 1}: same")
        elif lab:
            notes.append(f"frame {i + 1}: DIFFERENT {lab[0]}")
            return False, notes
        else:
            notes.append(f"frame {i + 1}: not seen")
    return (fresh > 0 and agree >= 1), notes


def weak_label(code, raw):
    """True if the code only counts as labeled because it's big, has no digits and no
    real label (โค้ด:/code:/tailstopia:) was read next to it."""
    return code.isalpha() and code not in raw.get("tess_labeled", [])


def send_to_verify(code, s, st, how):
    """Unconfirmed code: let the redeemer test it on one account. If the site accepts it
    (success / already used) the redeemer posts it as confirmed and redeems everywhere.
    Returns True if sent."""
    verifying, rejected = st.setdefault("verifying", []), st.setdefault("rejected", [])
    if code in verifying or code in rejected or len(verifying) >= MAX_GUESSES_PER_STREAM:
        return False
    verifying.append(code)
    record_found(code, s, f"verify ({how})", verify=True)
    return True


def verification_results(st):
    """Read what the redeemer found for codes this stream sent to verify (previous runs).
    Returns the confirmed code, or None. Rejected codes are remembered and not sent again."""
    verified = load_json(REDEEM_STATE_FILE, {}).get("verified", {})
    for code in list(st.get("verifying", [])):
        result = verified.get(code)
        if result in ("success", "already_used"):
            return code
        if result:
            st["verifying"].remove(code)
            st.setdefault("rejected", []).append(code)
    return None


def check_stream(s, st):
    rec = {"time": datetime.now(BKK).isoformat(timespec="seconds"), "key": s["key"],
           "platform": s["platform"], "id": s["id"], "url": s["url"],
           "schedule_posted_at": s["posted_at"].isoformat(timespec="seconds"),
           "schedule_posted_by": s["posted_by"],
           "window_start": s["start"].isoformat(), "window_end": s["end"].isoformat()}
    if st.get("channel"):
        s = dict(s, channel=st["channel"])
    tag = f"{s['platform']} {label(s)}"

    confirmed = verification_results(st)
    if confirmed:
        st["done"] = True  # one code per streamer: it was real, stop checking this stream
        rec["decision"] = f"{confirmed} confirmed by redeem; stream done"
        log_check(rec)
        monitor(f"**{tag}** {datetime.now(BKK):%H:%M}\nDecision: {rec['decision']}")
        return
    # Codes still waiting for an answer (e.g. redeeming was paused): hand them over again.
    # The redeemer ignores ones it already answered or already posted.
    for code in st.get("verifying", []):
        queue = load_json(NEW_CODES_FILE, [])
        if not any(q["code"] == code for q in queue):
            queue.append({"code": code, "found_at": datetime.now(BKK).isoformat(),
                          "source": f"{s['platform']} {label(s)}", "kind": "verify (resent)", "verify": True})
            save_json(NEW_CODES_FILE, queue)

    if s["platform"] == "youtube" and is_channel_ref(s["id"]):
        vid, how = resolve_youtube_live(s["id"])
        rec["resolved_video"], rec["resolve"] = vid, how
        if not vid:
            rec["status"] = "offline"
            print(f"{s['key']}: channel live video not found ({how})")
            log_check(rec)
            # Tell the monitor once per stream, so this doesn't fail silently
            if not st.get("resolve_noted") and datetime.now(BKK) >= s["start"] + timedelta(minutes=15):
                st["resolve_noted"] = True
                alert(f"youtube {s['id']}: couldn't find a live video for this channel 15+ min into "
                      f"its window ({how}). Check it yourself.")
            return
        st["video_id"] = vid
        s = dict(s, id=vid, name=s["id"])  # the rest works on the video; keep the channel name

    if s["platform"] == "youtube" and not st.get("channel"):
        name = youtube_channel_name(s["id"])
        if name:
            st["channel"] = name
            s = dict(s, channel=name)
    tag = f"{s['platform']} {label(s)}"

    img, status = get_image(s)
    rec["status"] = status
    if status == "offline":
        print(f"{s['key']}: offline / not started")
        log_check(rec)
        return

    # Pinned message (typed by the streamer, more reliable than reading the image).
    # YouTube also: labeled codes typed in chat by the streamer or a mod count the same.
    pin_codes, chat_guesses, code_source = [], [], {}
    try:
        if s["platform"] == "twitch":
            pins = get_twitch_pins(s["id"])
        else:
            pins, staff_msgs = get_youtube_chat(s["id"])
            rec["staff_chat"] = [f"{role}: {t}" for role, t in staff_msgs]
            for _, t in staff_msgs:
                labeled_only = [m.group(1) for m in LABEL_RE.finditer(t)
                                if ok_labeled(m.group(1))]
                for c in labeled_only:
                    if c not in pin_codes:
                        pin_codes.append(c)
                        code_source[c] = "streamer/mod chat"
                chat_guesses += [c for c in codes_from_text(t)
                                 if c not in labeled_only and c not in chat_guesses
                                 and len(c) >= 6 and re.search(r"[A-Z]", c)]
        rec["pins"] = pins
        for p in pins:
            for c in codes_from_text(p):
                code_source[c] = "pinned message"  # pin wins as the source
                if c not in pin_codes:
                    pin_codes.insert(0, c)
        rec["pin_codes"] = pin_codes
    except Exception as e:
        rec["pin_error"] = repr(e)
        print(f"{s['key']}: pin/chat check failed {e!r}")

    # Unlabeled code-like words typed by the streamer/mod in YouTube chat: test by redeeming
    for c in chat_guesses:
        if c not in pin_codes and send_to_verify(c, s, st, "streamer/mod chat"):
            rec.setdefault("sent_to_verify", []).append(c)

    if img is None and not pin_codes:
        # Can't see the screen (custom thumbnail and frame grab failed) and nothing in pins/chat
        rec["decision"] = "no screen"
        log_check(rec)
        if not st.get("no_screen_alerted"):
            st["no_screen_alerted"] = True
            codes_line("👀", "can't see screen, watch it yourself", tag, "pins and chat still checked")
        monitor(f"**{tag}** {datetime.now(BKK):%H:%M}\n{stream_info(s)}\n"
                f"Pinned: {' / '.join(rec.get('pins', [])) or '-'}\n"
                f"Screen: {status}\nDecision: nothing")
        return

    # A code in the pin is typed by the streamer: treat it as confirmed right away.
    # No screen reading, no confirmation checks; the stream is done.
    if pin_codes and not st.get("found_code"):
        code = pin_codes[0]
        st["found_code"], st["done"] = code, True
        src = code_source.get(code, "pinned message")
        record_found(code, s, f"{src} (confirmed)", confirmed=True)
        rec["decision"] = f"{src} code {code} (confirmed, stream done)"
        log_check(rec, img)
        codes_line("🎁", code, tag, f"{'pinned' if src == 'pinned message' else src}, confirmed")
        monitor(f"**{tag}** {datetime.now(BKK):%H:%M}\n{stream_info(s)}\n"
                f"Pinned: {' / '.join(rec.get('pins', []))}\n"
                f"Decision: {rec['decision']}", img, rec.get("image_file", "preview.jpg"))
        return

    if img is None:  # no screen to read (custom thumbnail, frame grab failed)
        rec["decision"] = "no screen"
        log_check(rec)
        return

    digest = hashlib.md5(img).hexdigest()
    rec["hash"] = digest
    same_image = st.get("last_hash") == digest
    if same_image and not pin_codes:
        st["same_count"] = st.get("same_count", 0) + 1
        rec["status"] = f"unchanged x{st['same_count']}"
        log_check(rec)
        if st["same_count"] >= 3 and not st.get("stale_alerted"):
            st["stale_alerted"] = True
            codes_line("👀", "screen image stuck, watch it yourself", tag, "same image 3 checks")
        return
    if not same_image:
        st["last_hash"], st["same_count"] = digest, 0

    labeled, tokens, raw = [], set(), {}
    t0 = time.time()
    if not same_image:  # skip reading an image we already read
        labeled, tokens, raw = ocr(img, streamer_names(s))
    rec.update({"image_labeled": labeled, "tokens": sorted(tokens), "raw": raw,
                "ocr_seconds": round(time.time() - t0, 1)})
    # Pin codes count as labeled (the streamer typed them), and come first
    labeled = pin_codes + [c for c in labeled if c not in pin_codes]
    rec["labeled"] = labeled
    print(f"{s['key']}: pin={pin_codes} image={rec['image_labeled']} tokens={sorted(tokens)}")

    decision = "nothing"
    conf = raw.get("conf", {})
    if labeled:
        code = labeled[0]
        c = conf.get(code, 0.5)
        prev = st.get("candidate")
        if prev and read_matches(prev, [code], []) and weak_label(code, raw):
            if send_to_verify(code, s, st, "screen, big text, no label"):
                decision = f"{code} seen 2 scans but no label: sent to verify by redeeming"
        elif prev and read_matches(prev, [code], []):
            # Read the same in two scans in a row: confirmed
            st["done"] = True
            record_found(code, s, "screen (2 scans)", confirmed=True)
            decision = f"code {code} confirmed by 2 scans"
            codes_line("🎁", code, tag, "screen, confirmed by 2 scans")
        elif c >= QUICK_MIN_CONF:
            # Looks solid: re-check with fresh frames right now instead of waiting
            ok, notes = quick_confirm(s, code)
            rec["quick_confirm"] = notes
            if ok and weak_label(code, raw):
                # Big all-letter text with no label: could be an overlay word. Test it once.
                if send_to_verify(code, s, st, "screen, big text, no label"):
                    decision = f"{code} steady on screen but no label: sent to verify by redeeming"
                elif code in st.get("rejected", []):
                    decision = f"{code}: site said it's not a valid code (rejected earlier)"
                else:
                    decision = f"{code}: handed to the redeemer, waiting for its answer"
            elif ok:
                st["done"] = True
                record_found(code, s, "screen (quick confirm)", confirmed=True)
                decision = f"code {code} confirmed by quick re-reads ({'; '.join(notes)})"
                codes_line("🎁", code, tag, "screen, confirmed")
            else:
                st["candidate"] = code
                decision = f"candidate {code}, quick confirm failed ({'; '.join(notes)}); waiting for next scan"
        else:
            # Low confidence: assume it isn't out yet / misread; look again next scan
            st["candidate"] = code
            decision = f"low confidence {code} ({c:.2f}); waiting for next scan"
    else:
        # No label: only trust a word seen in GUESS_CHECKS checks in a row
        if not same_image:
            prev = st.get("token_streak", {})
            st["token_streak"] = {t: prev.get(t, 0) + 1 for t in tokens}
        streak = st.get("token_streak", {})
        ready = [t for t, n in streak.items()
                 if n >= GUESS_CHECKS and len(t) >= 6 and conf.get(t, 0) >= GUESS_MIN_CONF]
        for tok in sorted(ready, key=lambda t: (-streak[t], -len(t))):
            if send_to_verify(tok, s, st, f"screen, no label, seen {streak[tok]}x"):
                decision = f"sent {tok} to verify by redeeming"

    if rec.get("sent_to_verify") and decision == "nothing":
        decision = f"sent {', '.join(rec['sent_to_verify'])} (streamer/mod chat) to verify by redeeming"
    rec["decision"] = decision
    rec["token_streak"] = st.get("token_streak", {})
    log_check(rec, img)
    streak = st.get("token_streak", {})
    tok_list = ", ".join(f"{t} ({streak.get(t, 0)}/{GUESS_CHECKS})"
                         for t in sorted(tokens, key=lambda t: -streak.get(t, 0))[:15]) or "-"
    monitor(f"**{tag}** {datetime.now(BKK):%H:%M}\n"
            f"{stream_info(s)}\n"
            f"Pinned: {' / '.join(rec.get('pins', [])) or '-'}\n"
            f"Screen: {status}\n"
            f"Labeled: {', '.join(labeled) or '-'}\n"
            f"Other caps text: {tok_list}\n"
            f"Decision: {decision}", img, rec.get("image_file", "preview.jpg"))


def main():
    plan_only = "--plan" in sys.argv
    now = datetime.now(BKK)
    messages = fetch_schedule_messages()
    if messages is None:
        # Discord didn't answer: skip this run and leave saved progress untouched
        print("Skipping this run: couldn't read the schedule channel.")
        if plan_only and os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write("active=false\n")
        return
    streams = build_streams(messages)
    state = load_json(STATE_FILE, {})
    schedule_notices(messages, state, now)
    todo = [s for s in active_streams(streams, now) if not state.get(s["key"], {}).get("done")]

    if plan_only:
        if not todo:
            update_summary([], state, now)  # last stream finished: say nothing is waiting
        save_json(STATE_FILE, state)  # keeps the "already notified" list
        active = "true" if todo else "false"
        print(f"active={active} ({len(todo)} stream(s))")
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a") as f:
                f.write(f"active={active}\n")
        return

    for s in todo:
        try:
            check_stream(s, state.setdefault(s["key"], {}))
        except Exception as e:  # one bad stream shouldn't stop the others
            print(f"{s['key']}: error {e!r}")

    waiting = [(s, state[s["key"]]) for s in todo if not state[s["key"]].get("done")]
    update_summary(waiting, state, now)

    # forget streams that ended over a day ago
    cutoff = now - timedelta(days=1)
    keep = {s["key"] for s in streams if s["end"] > cutoff} | {"_notified", "_summary"}
    state = {k: v for k, v in state.items() if k in keep}
    save_json(STATE_FILE, state)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        import traceback
        tb = traceback.format_exc()
        print(tb)
        alert(f"Fetcher crashed:\n```{tb[-1500:]}```")
        sys.exit(1)
