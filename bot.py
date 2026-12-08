"""Gmail to Discord bot: posts new Gmail messages to a channel.

Run with:  python bot.py   (configuration comes from environment variables; see .env.example)
"""

import asyncio
import logging
import os
import signal
import sys

import discord
from discord import app_commands

from alerts import Alerter
from auth import FLOW_TTL, MAX_CLIENT_SECRET_BYTES, AuthFlowError, AuthManager
from config import Config, ConfigError, load_config
from gmail_watcher import GmailWatcher

log = logging.getLogger("bot")

INSTRUCTIONS = (
    "1. Click **Sign in with Google** and approve read access to Gmail.\n"
    "2. Your browser ends up on a page that **won't load** (`localhost:1`). That's expected.\n"
    "3. Copy the **whole address** from the browser's address bar.\n"
    "4. Click **Paste result** below and paste it in.\n\n"
    "The link works for 10 minutes. Only you can see this message."
)


class PasteModal(discord.ui.Modal, title="Finish connecting Gmail"):
    response = discord.ui.TextInput(
        label="Address from your browser's address bar",
        style=discord.TextStyle.paragraph,
        placeholder="http://localhost:1/?state=...&code=...",
        max_length=4000,
    )

    def __init__(self, bot: "GmailBot"):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await asyncio.to_thread(self.bot.auth.finish_flow, interaction.user.id, self.response.value)
        except AuthFlowError as e:
            await interaction.followup.send(f"❌ {e}", ephemeral=True)
            return
        try:
            email = await self.bot.watcher.handle_connected(actor=interaction.user.mention)
        except Exception as e:
            log.exception("Signed in, but reading the mailbox failed")
            await interaction.followup.send(
                f"⚠️ Signed in, but the bot couldn't read the mailbox yet: `{e}`. It will keep retrying.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"✅ Gmail connected as **{email}**. New emails will be posted in <#{self.bot.cfg.channel_id}>.",
            ephemeral=True,
        )


class ConnectView(discord.ui.View):
    def __init__(self, bot: "GmailBot", url: str, user_id: int):
        super().__init__(timeout=FLOW_TTL)
        self.bot = bot
        self.user_id = user_id
        if len(url) <= 512:  # Discord's limit for link buttons; the embed link always works
            self.add_item(discord.ui.Button(label="Sign in with Google", style=discord.ButtonStyle.link, url=url, row=0))

    @discord.ui.button(label="Paste result", style=discord.ButtonStyle.primary, emoji="📋", row=0)
    async def paste(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the person who ran /connect can do this.", ephemeral=True)
            return
        await interaction.response.send_modal(PasteModal(self.bot))


class GmailBot(discord.Client):
    def __init__(self, cfg: Config):
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents)
        self.cfg = cfg
        self.tree = app_commands.CommandTree(self)
        self.auth = AuthManager(cfg.client_secret_path, cfg.token_path)
        self.alerts = Alerter(cfg.alerts_path, self.post_alert)
        self.watcher = GmailWatcher(
            state_path=cfg.state_path,
            pending_path=cfg.pending_path,
            interval=cfg.check_interval,
            auth=self.auth,
            alerts=self.alerts,
            post_embed=self.post_embed,
        )
        self._channel: discord.abc.Messageable | None = None
        self._watcher_task: asyncio.Task | None = None

    async def setup_hook(self) -> None:
        try:
            channel = await self.fetch_channel(self.cfg.channel_id)
        except (discord.NotFound, discord.Forbidden) as e:
            raise SystemExit(
                f"Can't access channel {self.cfg.channel_id} ({e}). Check DISCORD_CHANNEL_ID and that "
                "the bot has been invited to that server with permission to view the channel."
            )
        self._channel = channel
        guild = discord.Object(id=channel.guild.id)

        self.tree.add_command(self._connect_command(), guild=guild)
        await self.tree.sync(guild=guild)
        log.info("Posting to #%s; /connect registered in server %s", getattr(channel, "name", channel.id), guild.id)

        try:  # Docker sends SIGTERM on stop
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, lambda: asyncio.ensure_future(self.close()))
        except (NotImplementedError, RuntimeError):
            pass  # not supported on Windows

        self._watcher_task = asyncio.create_task(self.watcher.run(), name="gmail-watcher")
        self._watcher_task.add_done_callback(self._watcher_stopped)

    def _watcher_stopped(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        log.critical("Gmail watcher crashed; stopping so the container restarts", exc_info=task.exception())
        asyncio.ensure_future(self.close())

    def _connect_command(self) -> app_commands.Command:
        # Only members with Manage Server (or Administrator) can see and use /connect. Discord enforces
        # this itself, and server admins can grant it to other roles under
        # Server Settings > Integrations > (this bot) > /connect.
        @app_commands.command(name="connect", description="Sign the bot in to Gmail (or sign in again)")
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.guild_only()
        @app_commands.describe(
            client_secret="The client_secret.json from Google Cloud. Needed the first time, or to replace it."
        )
        async def connect(interaction: discord.Interaction, client_secret: discord.Attachment | None = None) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            user = interaction.user
            note = ""
            if client_secret is not None:
                try:
                    if client_secret.size > MAX_CLIENT_SECRET_BYTES:
                        raise AuthFlowError("That file is too big to be a `client_secret.json` (they're under 1 KB).")
                    raw = await client_secret.read()
                    client_id = await asyncio.to_thread(self.auth.save_client_secret, raw)
                except AuthFlowError as e:
                    await interaction.followup.send(f"❌ {e}", ephemeral=True)
                    return
                except discord.HTTPException as e:
                    await interaction.followup.send(f"❌ Couldn't download the attachment: {e}", ephemeral=True)
                    return
                log.info("client_secret.json replaced by %s (%s)", user, user.id)
                await self.alerts.notice(
                    "🔑 Google client file updated",
                    f"{user.mention} uploaded a new `client_secret.json` (client `{client_id.split('-')[0]}…`).",
                )
                note = "✅ Client file saved.\n\n"
            try:
                url = await asyncio.to_thread(self.auth.start_flow, user.id)
            except AuthFlowError as e:
                await interaction.followup.send(f"{note}❌ {e}", ephemeral=True)
                return
            embed = discord.Embed(
                title="🔑 Connect Gmail",
                description=f"{note}**[Sign in with Google]({url})**\n\n{INSTRUCTIONS}",
                color=0x3498DB,
            )
            log.info("/connect started by %s (%s)", user, user.id)
            await interaction.followup.send(embed=embed, view=ConnectView(self, url, user.id), ephemeral=True)

        return connect

    async def post_embed(self, embed: discord.Embed) -> None:
        channel = self._channel or await self.fetch_channel(self.cfg.channel_id)
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def post_alert(self, title: str, description: str, color: int) -> None:
        await self.post_embed(discord.Embed(title=title, description=description, color=color))

    async def close(self) -> None:
        if self._watcher_task:
            self._watcher_task.cancel()
        await super().close()


def main() -> None:
    try:
        cfg = load_config()
    except ConfigError as e:
        print(e, file=sys.stderr)
        sys.exit(2)

    logging.basicConfig(level=cfg.log_level, format="%(asctime)s %(levelname)-8s %(name)s: %(message)s")
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)

    os.makedirs(cfg.data_dir, exist_ok=True)
    if not os.access(cfg.data_dir, os.W_OK):
        print(
            f"The data folder {os.path.abspath(cfg.data_dir)} isn't writable by this user (uid {os.getuid() if hasattr(os, 'getuid') else '?'}).\n"
            "On the host, run:  sudo chown -R 1000:1000 data",
            file=sys.stderr,
        )
        sys.exit(2)

    GmailBot(cfg).run(cfg.bot_token, log_handler=None)


if __name__ == "__main__":
    main()
