# Remote access and Telegram alerts

Both are optional. They run on the always-on machine that hosts the dashboard.

## Remote access (free, no domain needed)

How it works:

- `tunnel.py` starts a Cloudflare **quick tunnel** (`cloudflared tunnel --url`), which gives a random `trycloudflare.com` address that changes on every restart.
- It reports the current address to a small **Cloudflare Worker** (`worker/`), so you always open the same `https://inverter.<you>.workers.dev`.
- The Worker asks for a **password** (30-day login cookie) and forwards only page reads (GET). The settings endpoint can't be reached from outside.
- The tunnel points at a small gate in `tunnel.py` that only answers requests carrying the Worker's key, so the raw tunnel address is useless on its own.
- Every 2 minutes `tunnel.py` asks the Worker whether the tunnel still works. After 3 failures (common after the home internet drops) it restarts the tunnel.
- If home goes silent, the Worker shows "Home is offline · last heard X ago".

Setup:

1. Install `cloudflared` on the host.
2. Deploy the Worker:
   ```bash
   cd worker && npm install
   npx wrangler login
   npx wrangler kv namespace create TUNNEL      # put the id in wrangler.toml
   npx wrangler secret put SESSION_KEY           # any long random string
   npx wrangler secret put UPDATE_KEY            # another long random string
   npx wrangler secret put DASH_PASSWORD         # the password you'll type
   npx wrangler deploy
   ```
3. Copy `tunnel.example.json` to `tunnel.json`, fill in the Worker URL and the `UPDATE_KEY` value, then `chmod 600 tunnel.json`.
4. Install `linux/inverter-tunnel.service`.

## Telegram alerts

`notify.py` watches the dashboard and posts to a Telegram channel:

- grid off / back on, with how long it lasted and when it's likely to change next
- battery low (25%) and critical (15%)
- new inverter warnings and battery (BMS) faults, and when they clear
- lost contact with the inverter for over 10 minutes
- a daily summary at 22:00

Setup:

1. In Telegram, create a bot with **@BotFather** and copy its token.
2. Create a channel and add the bot as an admin that can post.
3. Find the channel's chat id (starts with `-100`) and put it in `config.json` as `"telegram_chat_id"`.
4. Save the token alone in a file named `telegram_token` next to `notify.py`, then `chmod 600 telegram_token`.
5. Install `linux/inverter-notify.service`.

**Offline alerts:** `notify.py` can't send anything when home has no power or internet. The Worker covers that: it checks every 10 minutes and posts "Home is offline" / "back online". Give it the same bot with `npx wrangler secret put TELEGRAM_TOKEN` and set `TELEGRAM_CHAT_ID` and `TIMEZONE` in `wrangler.toml`.
