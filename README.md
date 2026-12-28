# Code redeemer

Runs on GitHub Actions, started every 10 minutes by cron-job.org.

1. **fetch job** (`fetcher.py`): reads the stream schedule channel; during each stream's
   time window checks Twitch/YouTube (preview image or frame, pinned message, streamer/mod
   chat) for codes. Confirmed codes go to the redeem job.
2. **redeem job**:
   - `quests.py collect`: TikTok quest cards in the friend channel, ⚔️ takers, turn-ins
   - `redeemer.py`: redeems codes from the Discord code channel, confirmed stream codes and
     quest turn-ins, on every account
   - `quests.py finalize`: awards quest points, updates cards and the leaderboard image

## TikTok quests
TikTok can't be checked automatically, so each TikTok stream in the schedule gets a quest
card in the friend channel. Friends tap ⚔️ to show they're on it and **reply to the card**
with the code. The first person whose code works (test-redeemed on the first account) gets
+1 point. While redeeming is paused, a code counts once 2 people turn in the same one.
Points: monthly + all-time leaderboard image, kept up to date by the bot.
Quest data (`quests.json`, `points.json`) is saved on the **`data` branch**, not on `main`.

## Discord channels (webhooks)
| Secret | Channel | Gets |
|---|---|---|
| `ALERT_WEBHOOK` | Redeem report | Redeem results per code and account, login/rate-limit problems |
| `CODES_WEBHOOK` | Confirmed codes | Confirmed codes, "watch it yourself" notices |
| `MONITOR_WEBHOOK` | Monitor | Every stream check with image, unreadable schedule posts, errors |
| `FRIENDS_WEBHOOK` | Friend group | Working stream codes, TikTok quest cards, leaderboard |

## Other secrets
- `DISCORD_AUTH` (throwaway account, must be in the code, schedule and friend servers)
- `DISCORD_CHANNEL_ID`, `DISCORD_SCHEDULE_CHANNEL_ID`, `FRIENDS_CHANNEL_ID`
- `SITE_COOKIES`: one account per line, `name|__Secure-authjs.session-token=<value>`
- `YT_COOKIES`: cookies.txt from a throwaway Google account (YouTube frame grabs)
- `IGNORE_USERS` (optional), `PAUSE_REDEEM` (variable or secret, `true` = pass-through)

`fonts/Loma-Bold.otf` is from the TLWG Thai fonts (GPL-2+ with font exception).
`quest_card.py <webhook URL> [board]` previews the card designs in a test channel.

Never commit cookies or tokens. State files are git-ignored.
