# Gmail to Discord

A Discord bot that posts a message in a channel whenever an email arrives in or is sent from a Gmail account.

- **No open ports.** The bot only makes outgoing connections.
- **Sign in from Discord.** Run `/connect` and the bot walks you through Google sign-in privately. You don't need to generate or copy token files.
- **Quiet when things break.** An outage produces one alert and one "recovered" summary, not hundreds of messages.
- **Read-only.** It only asks for `gmail.readonly` access.

## Setup

You need Docker with Docker Compose, a Google account and a Discord server where you can add bots.

### 1. Google Cloud (once)

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project (or pick an existing one).
2. **APIs & Services → Library**: enable the **Gmail API**.
3. **APIs & Services → OAuth consent screen**: set it up as *External* and add your Gmail address as a test user.
4. **Publish the app** (Publishing status → *In production*). **Don't skip this.** While an app is in *Testing*, Google expires its sign-ins after 7 days and the bot stops working every week. For personal use you don't need Google's verification: when you sign in you'll see an "unverified app" warning, which you can click through (*Advanced → Go to …*).
5. **APIs & Services → Credentials → Create credentials → OAuth client ID**. Choose **Desktop app**, then download the JSON file and rename it to `client_secret.json`.

### 2. Discord bot (once)

1. In the [Discord Developer Portal](https://discord.com/developers/applications), click **New Application** and give it a name.
2. On the **Bot** page, click **Reset Token** and copy the token. Keep it secret: anyone with it controls the bot.
3. On the **OAuth2 → URL Generator** page:
   1. Tick the `bot` and `applications.commands` scopes.
   2. Tick the bot permissions *View Channels*, *Send Messages* and *Embed Links*.
   3. Open the generated URL and add the bot to your server.
4. In Discord, open **User Settings → Advanced** and turn on **Developer Mode**. Then right-click the channel to get its **Channel ID**, and right-click your own name to get your **User ID**.

### 3. Server

```bash
mkdir GmailToDiscord && cd GmailToDiscord
mkdir data
wget https://raw.githubusercontent.com/Rockerkemm/GmailToDiscord/main/docker-compose.yml
wget -O .env https://raw.githubusercontent.com/Rockerkemm/GmailToDiscord/main/.env.example
```

1. Fill in `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID` and `DISCORD_OWNER_ID` in `.env`.
2. Copy `client_secret.json` into the `data/` folder.
3. Start the bot:

```bash
docker compose up -d
docker compose logs -f
```

The bot runs as user ID 1000. If the logs say the data folder isn't writable, run `sudo chown -R 1000:1000 data`.

### 4. Connect Gmail

The channel shows **"Gmail needs authorising"**. Then:

1. Type `/connect` in Discord. Only you can run it, and only you can see the reply.
2. Click **Sign in with Google** and approve access.
3. Your browser lands on a page that **doesn't load** (`http://localhost:1/?...`). That's expected.
4. Copy the whole address from the address bar.
5. Click **Paste result**, paste the address and submit.

You'll get **"Gmail connected as you@gmail.com"**. From then on, new emails appear in the channel. Run `/connect` again whenever you want to sign in again or switch accounts.

## Behaviour

- **Only new mail is posted.** On first start, the bot records the mailbox's current position and posts nothing that already exists.
- **Skipped:** drafts, scheduled messages, spam and trash.
- **If Discord is unreachable,** emails wait in `data/pending.json` and are posted in order once it's back. If more than 10 are waiting, they're posted as **one summary message** ("30 emails arrived while the bot couldn't post") listing up to 25 of them, not as separate messages.
- **Errors are combined** so an outage doesn't flood the channel:
  - Problems that start together, such as the network dropping and Discord becoming unreachable, are reported in **one alert message**. It's posted once a problem has lasted about a minute; sign-in problems are reported straight away.
  - Repeats aren't posted. While a problem continues, there's at most one combined "still failing" reminder an hour.
  - When things work again, **one Recovered message** covers everything that cleared, including how many errors were suppressed.
  - Checks slow down to once every 5 minutes during an outage. Gmail requests time out after 30 seconds, so a dropped connection can't freeze the bot.
- **Gmail rejecting the sign-in or the permission** (HTTP 401, or missing Gmail access) is reported as "Gmail needs authorising — run /connect".
- **After a successful `/connect`**, the channel shows "Gmail connected", "Gmail reconnected" or "Gmail account switched".
- **If the bot was off for more than about a week,** Gmail no longer has the history needed to catch up. The bot posts a notice and carries on from the current mail.

## Configuration (`.env`)

| Variable | Required | Description |
| --- | --- | --- |
| `DISCORD_BOT_TOKEN` | yes | Bot token from the Developer Portal |
| `DISCORD_CHANNEL_ID` | yes | Channel for notifications and alerts |
| `DISCORD_OWNER_ID` | yes | The only user allowed to run `/connect` |
| `CHECK_INTERVAL` | no | Seconds between Gmail checks (default 10) |
| `LOG_LEVEL` | no | `DEBUG`, `INFO` (default), `WARNING` or `ERROR` |

## Files in `data/`

| File | What it is |
| --- | --- |
| `client_secret.json` | Your Google OAuth client (you provide this) |
| `token.json` | Gmail sign-in, created by `/connect`. Keep it private. |
| `state.json` | Where in the mailbox the bot is up to |
| `pending.json` | Emails waiting to be posted |
| `alerts.json` | Problems that are still open |

## Upgrading from the webhook version

1. Replace `docker-compose.yml` with the new one and create `.env` as described above. The bot needs a bot token now; `DISCORD_WEBHOOK_URL` is no longer used.
2. Copy `client_secret.json` into `data/`. You can also move your existing `token.json` into `data/` and skip `/connect`.
3. The old `last_processed.json` and `error_queue.json` aren't used and can be deleted.
4. The old container ran as root, so fix the folder's ownership with `sudo chown -R 1000:1000 data`.

## Development

```bash
pip install -r requirements-dev.txt
pytest
```
