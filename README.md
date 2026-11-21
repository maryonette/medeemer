# TailsTopia code redeemer

Reads new posts in a Discord code channel every 10 minutes (GitHub Actions) and redeems each code on https://tailstopia.online/redeem.

## Setup
1. Push this repo to a **private** GitHub repo.
2. Settings -> Secrets and variables -> Actions -> New repository secret:
   - `SITE_COOKIE` - full `cookie` request header from DevTools on tailstopia.online
   - `DISCORD_CHANNEL_ID` - right-click channel -> Copy Channel ID (Developer Mode on)
   - `DISCORD_AUTH` - throwaway account token (no "Bot " prefix), or `Bot <token>` for a real bot
   - `ALERT_WEBHOOK` (optional) - Discord webhook URL for result messages
3. Actions tab -> "Redeem TailsTopia codes" -> Run workflow, to test.

## Run locally
```
pip install -r requirements.txt
set SITE_COOKIE=...   (PowerShell: $env:SITE_COOKIE="...")
python redeemer.py
```

Never commit cookies or tokens. `state.json` and `.env` are git-ignored.
