# Gmail to Discord

A Discord bot that posts a message in a channel whenever an email arrives in or is sent from a Gmail account.

## Requirements

- Docker with Docker Compose
- A Google account
- A Discord server where you can add bots

## Setup

### 1. Google Cloud

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project or pick an existing one.
2. Go to **APIs & Services → Library** and enable the **Gmail API**.
3. Go to **APIs & Services → OAuth consent screen** and set it up as *External*.
4. Set the publishing status to **In production**. While an app is in *Testing*, Google ends its sign-ins after 7 days. Personal use doesn't need Google's verification; you can click through the "unverified app" warning when signing in (*Advanced → Go to …*).
5. Go to **APIs & Services → Credentials → Create credentials → OAuth client ID** and choose **Desktop app**. Download the JSON file. You'll upload it to the bot in Discord in step 4.

### 2. Discord bot

1. In the [Discord Developer Portal](https://discord.com/developers/applications), click **New Application** and give it a name.
2. On the **Bot** page, click **Reset Token** and copy the token. Keep it secret.
3. On the **OAuth2 → URL Generator** page:
   1. Select the `bot` and `applications.commands` scopes.
   2. Select the bot permissions *View Channels*, *Send Messages* and *Embed Links*.
   3. Open the generated URL and add the bot to your server.
4. In Discord, open **User Settings → Advanced** and turn on **Developer Mode**. Right-click the notification channel and choose **Copy Channel ID**.

### 3. Server

```bash
mkdir GmailToDiscord && cd GmailToDiscord
mkdir data
wget https://raw.githubusercontent.com/Rockerkemm/GmailToDiscord/main/docker-compose.yml
wget -O .env https://raw.githubusercontent.com/Rockerkemm/GmailToDiscord/main/.env.example
```

1. Fill in `DISCORD_BOT_TOKEN` and `DISCORD_CHANNEL_ID` in `.env`.
2. Start the bot:

```bash
docker compose up -d
```

The bot runs as user ID 1000. If the logs say the data folder isn't writable, run `sudo chown -R 1000:1000 data`.

### 4. Connect Gmail

Once the bot is running, it posts "Gmail needs authorising" in the channel.

1. Type `/connect` in Discord. In the **client_secret** option, attach the JSON file you downloaded from Google Cloud. Only you can see the bot's reply.
2. Click **Sign in with Google** and approve access.
3. The browser opens a page that doesn't load (`http://localhost:47615/?...`). This is expected.
4. Copy the whole address from the address bar.
5. Click **Paste result**, paste the address and submit.

The bot replies "Gmail connected as you@gmail.com". New emails then appear in the channel.

The client file only has to be attached the first time. After that, run `/connect` on its own to sign in again or switch to a different Gmail account. Attach a new file only to replace it, for example after creating a new Google Cloud client. The link from `/connect` expires after 10 minutes.

## Commands

| Command | What it does |
| --- | --- |
| `/connect [client_secret]` | Sign in to Gmail, or sign in again. Attach `client_secret.json` the first time, or to replace it. |
| `/status` | Shows the connected account, whether the bot is running or paused, the last successful check, emails waiting and any open problems. |
| `/pause` | Holds new email notifications. The bot keeps following the mailbox, so nothing is missed. |
| `/resume` | Posts the held emails (as one summary if there are more than 10) and carries on as normal. |
| `/disconnect` | Signs the bot out of Gmail and revokes its access at Google. The client file is kept, so `/connect` signs in again. |
| `/reset` | After a confirmation button: signs out and deletes the client file, the bot's place in the mailbox, waiting emails and open alerts. |
| `/help` | Explains what the bot does and lists the commands. |

Replies to commands are only visible to the person who ran them. Commands that change something also post a notice in the channel naming who ran them. A pause lasts until `/resume`, including across restarts.

### Who can use the commands

By default, only members with the **Manage Server** permission (including administrators) can see and run the commands. To allow another role, such as Moderator, go to **Server Settings → Integrations → (the bot)** and add the role to the commands it should use.

## How it works

### Notifications

- The bot checks Gmail for new messages every 10 seconds and posts each one with its sender or recipient, subject and time.
- Only mail that arrives after the first connection is posted. Existing mail is never posted.
- Drafts, scheduled messages, spam and trash are skipped.
- If Discord can't be reached, emails are kept and posted in order once it's back. If more than 10 are waiting, they're posted as one summary message listing up to 25 of them.

### Alerts

Problems are reported in the same channel, kept to a minimum:

- A problem is reported once it has lasted about a minute. Sign-in problems are reported straight away.
- Problems that start together are reported in a single message.
- Repeats aren't posted. While a problem continues, there's at most one reminder an hour.
- When things work again, a single "Recovered" message lists what cleared and how many errors were suppressed.
- During an outage the bot checks less often, up to once every 5 minutes, then returns to normal.

### Messages you may see

| Message | Meaning |
| --- | --- |
| Gmail needs authorising | No sign-in yet, or Google rejected it. Run `/connect`. |
| Gmail connected / reconnected / account switched | A `/connect` succeeded. Names who ran it. |
| Google client file updated | Someone attached a new `client_secret.json` to `/connect`. |
| Notifications paused / resumed | Someone ran `/pause` or `/resume`. |
| Gmail disconnected | Someone ran `/disconnect`. Run `/connect` to sign in again. |
| Bot reset | Someone ran `/reset`. Run `/connect` with a client file to set it up again. |
| Can't reach Gmail | Network problem between the server and Google. |
| Gmail API error / rate limit | Google returned an error; the bot keeps retrying. |
| Can't post to Discord | Emails are being kept until Discord works again. |
| Gmail position reset | The bot was offline for more than about a week, so mail from that time wasn't posted. |
| Email notification dropped | Discord rejected a single notification. |

## Configuration

Settings go in `.env`:

| Variable | Required | Description |
| --- | --- | --- |
| `DISCORD_BOT_TOKEN` | Yes | Bot token from the Developer Portal |
| `DISCORD_CHANNEL_ID` | Yes | Channel for notifications and alerts |
| `CHECK_INTERVAL` | No | Seconds between Gmail checks (default `10`) |
| `LOG_LEVEL` | No | `DEBUG`, `INFO` (default), `WARNING` or `ERROR` |

## Data folder

Everything the bot stores is in `data/`:

| File | Contents |
| --- | --- |
| `client_secret.json` | Google OAuth client, uploaded with `/connect` |
| `token.json` | Gmail sign-in, created by `/connect`. Keep it private. |
| `state.json` | The bot's position in the mailbox, and whether it's paused |
| `pending.json` | Emails waiting to be posted |
| `alerts.json` | Problems that are still open |
| `commands.json` | Lets the bot skip re-registering unchanged slash commands at startup |

## Useful commands

```bash
docker compose logs -f     # follow the logs
docker compose restart     # restart the bot
docker compose pull && docker compose up -d   # update to the latest image
```
