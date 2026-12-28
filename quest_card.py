"""
TikTok quest card (prototype).

Builds the Discord embed for a TikTok-stream quest in each state, and posts/edits it
through a webhook. The bot will later use build_embed() + post_card()/edit_card().

Preview in your own channel:
    pip install requests
    python quest_card.py https://discord.com/api/webhooks/XXXX/YYYY          (quest cards)
    python quest_card.py https://discord.com/api/webhooks/XXXX/YYYY board    (leaderboard)

It posts one quest card and walks it through OPEN -> LIVE -> DONE (a few seconds
apart, by editing the same message), then posts a second card that ENDS with no code.
"""

import sys
import time
from datetime import datetime, timedelta, timezone

import requests

BKK = timezone(timedelta(hours=7))

QUEST_DETAIL = "เนื่องจากแอดมินเนตได้หนีหน้าที่ จึงอยากขอความช่วยเหลือในการหาโค้ด"

STATES = {
    #         color      title prefix         status text
    "open":  (0xF1C40F, "📜 เควส",              "เปิดรับ · เจอโค้ดแล้วตอบกลับที่ข้อความนี้"),
    "live":  (0xE74C3C, "🔴 เควส · กำลังไลฟ์",   "กำลังไลฟ์ · เจอโค้ดแล้วตอบกลับที่ข้อความนี้"),
    "checking": (0xE67E22, "⏳ เควส · กำลังตรวจโค้ด", "ไลฟ์จบแล้ว · กำลังตรวจสอบโค้ดที่ส่งมา"),
    "done":  (0x2ECC71, "✅ เควสสำเร็จ",         "สำเร็จ · ขอบคุณที่ช่วยกันนะ! เท่านี้พี่เนตก็สามารถหลับได้อย่างหมดห่วงแล้วล่ะ"),
    "ended": (0x95A5A6, "⌛ เควสจบแล้ว",         "จบแล้ว · ไม่มีใครเจอโค้ด"),
}


def build_embed(quest, state):
    """quest: dict with number, handle, start, end (datetimes), takers (names who
    reacted ⚔️), and for 'done': finder, code, points. Returns a Discord embed dict.
    Accepting (⚔️) only shows who's on it; anyone can turn in a code, and only the
    first person to turn in a working code gets points."""
    color, prefix, status = STATES[state]
    active = state in ("open", "live")
    link = f"https://www.tiktok.com/{quest['handle']}/live"
    detail = {"name": "📝 รายละเอียดเควส", "value": QUEST_DETAIL, "inline": False}
    where_when = [
        {"name": "📺 สตรีม", "value": f"TikTok · [{quest['handle']}]({link})", "inline": True},
        {"name": "🕘 เวลา", "value": f"{quest['start']:%d/%m %H:%M}–{quest['end']:%H:%M} น.", "inline": True},
    ]
    reward = {"name": "🎁 รางวัล", "value": "คนแรกที่ส่งโค้ดที่ใช้ได้ +1 แต้ม", "inline": False}
    takers = quest.get("takers") or []
    if takers:
        taker_field = [{"name": f"⚔️ ผู้รับเควส ({len(takers)})", "value": _names(takers), "inline": False}]
    elif active:
        taker_field = [{"name": "⚔️ ผู้รับเควส", "value": "ยังไม่มี · กด ⚔️ ด้านล่างเพื่อรับเควส", "inline": False}]
    else:
        taker_field = []

    if active:
        # Story first, then where/when side by side, reward, who's on it
        description = ("กด ⚔️ ด้านล่างเพื่อรับเควส\n"
                       "เจอโค้ดแล้ว? **กดตอบกลับ (Reply) ที่ข้อความนี้** แล้วพิมพ์โค้ดได้เลย")
        fields = [detail, *where_when, reward, *taker_field]
    else:
        # Quest is over: the result goes on top, the (now old) story moves to the bottom
        fields = [*where_when, *taker_field, reward, detail]
        if state == "done":
            description = f"เจอโดย **{quest['finder']}** (+{quest['points']} แต้ม)"  # thank-you stays in the footer
            fields.insert(0, {"name": "🔑 โค้ด", "value": f"```\n{quest['code']}\n```", "inline": False})
        elif state == "checking":
            description = "ไลฟ์จบแล้ว กำลังตรวจสอบโค้ดที่ส่งมา รอสักครู่นะ"
        else:
            description = "ไลฟ์จบแล้ว ยังไม่มีใครส่งโค้ดมา"
    return {
        "title": f"{prefix} · {quest['handle']}",
        "url": link,
        "description": description,
        "color": color,
        "fields": fields,
        "footer": {"text": f"เควส #{quest['number']} · {status}"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _names(names, limit=1024):
    """Comma list that fits a field value (1024 chars); the rest become '+N'."""
    shown = []
    for i, n in enumerate(names):
        more = f" +{len(names) - i - 1}" if i < len(names) - 1 else ""
        if len(", ".join(shown + [n])) + len(more) > limit:
            return ", ".join(shown) + f" +{len(names) - i}"
        shown.append(n)
    return ", ".join(shown)


THAI_MONTHS = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.",
               "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]
MEDALS = ["🥇", "🥈", "🥉"]


def _ranking(points, top=10):
    """{name: points} -> ranked lines; same points share a place."""
    rows = sorted(points.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:top]
    lines, place, last = [], 0, None
    for i, (name, pts) in enumerate(rows):
        if pts != last:
            place, last = i + 1, pts
        mark = MEDALS[place - 1] if place <= 3 else f"`{place:>2}.`"
        lines.append(f"{mark} **{name}** · {pts} แต้ม")
    return "\n".join(lines) or "ยังไม่มีใครได้แต้ม"


def build_leaderboard(month_points, all_points, when=None):
    """Leaderboard embed: this month + all time, top 10 each."""
    when = when or datetime.now(BKK)
    month = f"{THAI_MONTHS[when.month - 1]} {when.year}"
    return {
        "title": "🏆 กระดานผู้ช่วยหาโค้ด",
        "description": "ส่งโค้ดที่ใช้ได้เป็นคนแรกในเควส รับ +1 แต้ม\nขอบคุณทุกคนที่ช่วยพี่เนตหาโค้ดนะ!",
        "color": 0x9B59B6,
        "fields": [
            {"name": f"📅 เดือนนี้ ({month})", "value": _ranking(month_points), "inline": True},
            {"name": "🌟 ตลอดกาล", "value": _ranking(all_points), "inline": True},
        ],
        "footer": {"text": "อัปเดตล่าสุด"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def post_card(webhook, embed):
    """Post a new card; returns the message ID (needed to edit it later)."""
    r = requests.post(webhook, params={"wait": "true"}, json={"embeds": [embed]}, timeout=20)
    r.raise_for_status()
    return r.json()["id"]


def edit_card(webhook, message_id, embed):
    """Replace the card's embed in place (same message)."""
    r = requests.patch(f"{webhook}/messages/{message_id}", json={"embeds": [embed]}, timeout=20)
    r.raise_for_status()


def demo_board(hook):
    month = {"Pippy": 4, "Nam": 2, "Mild": 2}
    total = {"Pippy": 11, "Nam": 9, "Mild": 4, "Ploy": 3, "Boss": 1}
    print("Posting leaderboard...")
    mid = post_card(hook, build_leaderboard(month, total))
    time.sleep(6)
    print("Editing it: Nam turns in a code (+1)")
    month["Nam"] += 1
    total["Nam"] += 1
    edit_card(hook, mid, build_leaderboard(month, total))
    print("Done. Check the channel.")


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3) or "discord.com/api/webhooks/" not in sys.argv[1]:
        sys.exit("Usage: python quest_card.py <discord webhook URL> [board]")
    hook = sys.argv[1].split("?")[0].rstrip("/")
    if len(sys.argv) == 3 and sys.argv[2] == "board":
        demo_board(hook)
        sys.exit()
    now = datetime.now(BKK)
    q = {"number": 1, "handle": "@jaijai.live", "start": now, "end": now + timedelta(hours=3),
         "finder": "Pippy", "code": "JAIJAI2026", "points": 1, "takers": []}

    print("Posting quest card (OPEN)...")
    mid = post_card(hook, build_embed(q, "open"))
    for state, takers in (("live", ["Pippy", "Nam"]), ("done", ["Pippy", "Nam", "Mild"])):
        time.sleep(6)
        q["takers"] = takers
        print(f"Editing it -> {state.upper()} (takers: {', '.join(takers)})")
        edit_card(hook, mid, build_embed(q, state))

    time.sleep(3)
    q2 = dict(q, number=2, handle="@zonelndy", takers=[])
    print("Posting a second card that ENDS with no code...")
    mid2 = post_card(hook, build_embed(q2, "open"))
    time.sleep(6)
    edit_card(hook, mid2, build_embed(q2, "ended"))
    print("Done. Check the channel.")
