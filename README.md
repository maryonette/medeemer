# TailsTopia code redeemer

Runs on GitHub Actions, started every 10 minutes by cron-job.org.

1. **fetch job** (`fetcher.py`): reads the stream schedule channel; during each stream's
   time window checks Twitch/YouTube (preview image or frame, pinned message, streamer/mod
   chat) for codes. Confirmed codes go to the redeem job.
2. **redeem job** (`redeemer.py`): redeems codes from the Discord code channel and the
   confirmed stream codes, on every account.

## Discord channels (webhooks)
| Secret | Channel | Gets |
|---|---|---|
| `ALERT_WEBHOOK` | Redeem report | Redeem results per code and account, login/rate-limit problems |
| `CODES_WEBHOOK` | Confirmed codes | Confirmed codes, possible (unconfirmed) codes, "watch it yourself" notices (TikTok, screen not visible) |
| `MONITOR_WEBHOOK` | Monitor | Every stream check with image, unreadable schedule posts, errors |

## Other secrets
- `DISCORD_AUTH`, `DISCORD_CHANNEL_ID`, `DISCORD_SCHEDULE_CHANNEL_ID`
- `SITE_COOKIES`: one account per line, `name|__Secure-authjs.session-token=<value>`
  (falls back to `SITE_COOKIE` as a single account named `main`)
- `YT_COOKIES`: cookies.txt from a throwaway Google account (YouTube frame grabs)

Never commit cookies or tokens. State files are git-ignored.
