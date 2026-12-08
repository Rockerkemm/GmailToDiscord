"""Gmail to Discord bot: posts new Gmail messages to a channel.

Run with:  python bot.py   (configuration comes from environment variables; see .env.example)
"""

import asyncio
import hashlib
import json
import logging
import os
import signal
import sys

import discord
from discord import app_commands

import storage
from alerts import Alerter
from auth import FLOW_TTL, MAX_CLIENT_SECRET_BYTES, REDIRECT_URI, AuthFlowError, AuthManager
from config import Config, ConfigError, load_config
from gmail_watcher import GmailWatcher

log = logging.getLogger("bot")

PASTE_BUTTON_ID = "gmail2discord:paste"
STARTUP_ERROR_DELAY = 60  # seconds to wait before exiting on a config error, so Docker doesn't restart in a tight loop

INSTRUCTIONS = (
    "1. Click **Sign in with Google** and approve read access to Gmail.\n"
    f"2. Your browser ends up on a page that **won't load** (`{REDIRECT_URI}`). That's expected.\n"
    "3. Copy the **whole address** from the browser's address bar.\n"
    "4. Click **Paste result** below and paste it in.\n\n"
    "The link works for 10 minutes. Only you can see this message."
)


HELP_COMMANDS = [
    ("/connect [client_secret]", "Sign in to Gmail, or sign in again. Attach `client_secret.json` the first time, or to replace it."),
    ("/status", "Connected account, whether the bot is running or paused, last successful check, emails waiting and open problems."),
    ("/pause", "Hold new email notifications. Nothing is missed; they're kept until `/resume`."),
    ("/resume", "Post the held emails (one summary if there are more than 10) and carry on as normal."),
    ("/disconnect", "Sign the bot out of Gmail and revoke its access. `/connect` signs in again."),
    ("/reset", "After a confirmation: sign out and delete everything the bot has saved, including the client file."),
    ("/help", "Show this message."),
]


def admin_only(cmd: app_commands.Command) -> app_commands.Command:
    """Limit a command to members with Manage Server (or Administrator), in servers only.

    Discord enforces this itself. Server admins can grant a command to other roles under
    Server Settings > Integrations > (this bot).
    """
    cmd = app_commands.default_permissions(manage_guild=True)(cmd)
    return app_commands.guild_only()(cmd)


# ----- /connect UI -----------------------------------------------------------------


class PasteModal(discord.ui.Modal, title="Finish connecting Gmail"):
    response = discord.ui.TextInput(
        label="Address from your browser's address bar",
        style=discord.TextStyle.paragraph,
        placeholder=f"{REDIRECT_URI}?state=...&code=...",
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
    """The buttons under a /connect reply.

    The Paste button has a fixed ID, and one instance is registered at startup with no
    timeout. Buttons on messages from before a restart therefore still get a clear answer
    instead of Discord's "This interaction failed".
    """

    def __init__(self, bot: "GmailBot", url: str | None = None, timeout: float | None = None):
        super().__init__(timeout=timeout)
        self.bot = bot
        if url and len(url) <= 512:  # Discord's limit for link buttons; the embed link always works
            self.add_item(discord.ui.Button(label="Sign in with Google", style=discord.ButtonStyle.link, url=url, row=0))

    @discord.ui.button(label="Paste result", style=discord.ButtonStyle.primary, emoji="📋", row=0, custom_id=PASTE_BUTTON_ID)
    async def paste(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.bot.auth.has_flow(interaction.user.id):
            await interaction.response.send_message(
                "This sign-in link has expired, or the bot restarted since it was made. Run `/connect` again.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(PasteModal(self.bot))


class ResetConfirmView(discord.ui.View):
    def __init__(self, bot: "GmailBot", user_id: int):
        super().__init__(timeout=60)
        self.bot = bot
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the person who ran /reset can do this.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Reset everything", style=discord.ButtonStyle.danger, emoji="♻️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Resetting…", embed=None, view=None)
        revoked = await self.bot.watcher.reset(interaction.user.mention)
        text = "♻️ Reset done. Run `/connect` with a `client_secret.json` attached to set the bot up again."
        if not revoked:
            text += (
                "\n⚠️ Couldn't reach Google to revoke access. Remove it at "
                "<https://myaccount.google.com/permissions>."
            )
        await interaction.edit_original_response(content=text)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Reset cancelled.", embed=None, view=None)


# ----- the bot ---------------------------------------------------------------------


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
            log.error(
                "Can't access channel %s (%s). Check DISCORD_CHANNEL_ID and that the bot has been invited to "
                "that server with permission to view the channel. Exiting in %ss.",
                self.cfg.channel_id, e, STARTUP_ERROR_DELAY,
            )
            await asyncio.sleep(STARTUP_ERROR_DELAY)
            raise SystemExit(1)
        self._channel = channel
        guild = discord.Object(id=channel.guild.id)

        commands = self._commands()
        for cmd in commands:
            self.tree.add_command(cmd, guild=guild)
        await self._sync_commands(guild, commands)
        self.add_view(ConnectView(self))  # answers Paste clicks on messages from before a restart
        log.info("Posting to #%s in server %s", getattr(channel, "name", channel.id), guild.id)

        try:  # Docker sends SIGTERM on stop
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, lambda: asyncio.ensure_future(self.close()))
        except (NotImplementedError, RuntimeError):
            pass  # not supported on Windows

        self._watcher_task = asyncio.create_task(self.watcher.run(), name="gmail-watcher")
        self._watcher_task.add_done_callback(self._watcher_stopped)

    async def _sync_commands(self, guild: discord.Object, commands: list[app_commands.Command]) -> None:
        """Register the slash commands with Discord, but only when they've changed.

        Discord limits how often commands can be re-registered, which matters if the bot restarts a lot.
        """
        payload = json.dumps({"guild": guild.id, "commands": [c.to_dict(self.tree) for c in commands]}, sort_keys=True)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        saved = storage.read_json(self.cfg.commands_path, {})
        if isinstance(saved, dict) and saved.get("hash") == digest:
            log.info("Slash commands unchanged; skipping registration")
            return
        await self.tree.sync(guild=guild)
        storage.write_json(self.cfg.commands_path, {"hash": digest})
        log.info("Registered slash commands: %s", ", ".join(f"/{c.name}" for c in commands))

    def _watcher_stopped(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        log.critical("Gmail watcher crashed; stopping so the container restarts", exc_info=task.exception())
        asyncio.ensure_future(self.close())

    # ----- slash commands ----------------------------------------------------------

    def _commands(self) -> list[app_commands.Command]:
        @app_commands.command(name="connect", description="Sign the bot in to Gmail (or sign in again)")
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
                    await asyncio.to_thread(self.auth.save_client_secret, raw)
                except AuthFlowError as e:
                    await interaction.followup.send(f"❌ {e}", ephemeral=True)
                    return
                except discord.HTTPException as e:
                    await interaction.followup.send(f"❌ Couldn't download the attachment: {e}", ephemeral=True)
                    return
                log.info("client_secret.json replaced by %s (%s)", user, user.id)
                await self.alerts.notice("🔑 Google client file updated", f"{user.mention} uploaded a new `client_secret.json`.")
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
            await interaction.followup.send(embed=embed, view=ConnectView(self, url, timeout=FLOW_TTL), ephemeral=True)

        @app_commands.command(name="status", description="Show whether the bot is connected and working")
        async def status(interaction: discord.Interaction) -> None:
            await interaction.response.send_message(embed=self._status_embed(), ephemeral=True)

        @app_commands.command(name="pause", description="Hold email notifications until /resume")
        async def pause(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if await self.watcher.pause(interaction.user.mention):
                await interaction.followup.send("⏸️ Paused. New emails are held and posted when you run `/resume`.", ephemeral=True)
            else:
                await interaction.followup.send("Already paused. Run `/resume` to start posting again.", ephemeral=True)

        @app_commands.command(name="resume", description="Start posting email notifications again")
        async def resume(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            waiting = await self.watcher.resume(interaction.user.mention)
            if waiting is None:
                await interaction.followup.send("Notifications aren't paused.", ephemeral=True)
            elif waiting:
                await interaction.followup.send(f"▶️ Resumed. Posting {waiting} held email(s) now.", ephemeral=True)
            else:
                await interaction.followup.send("▶️ Resumed. No emails arrived while paused.", ephemeral=True)

        @app_commands.command(name="disconnect", description="Sign the bot out of Gmail (keeps the client file)")
        async def disconnect(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            revoked = await self.watcher.disconnect(interaction.user.mention)
            text = "🔌 Gmail disconnected. Run `/connect` to sign in again."
            if not revoked:
                text += (
                    "\n⚠️ Couldn't reach Google to revoke access. Remove it at "
                    "<https://myaccount.google.com/permissions>."
                )
            await interaction.followup.send(text, ephemeral=True)

        @app_commands.command(name="reset", description="Sign out and delete everything the bot has saved")
        async def reset(interaction: discord.Interaction) -> None:
            embed = discord.Embed(
                title="♻️ Reset the bot?",
                description=(
                    "This signs the bot out of Gmail and deletes the Google client file, the bot's place in "
                    "the mailbox, any emails waiting to be posted and all open alerts.\n\n"
                    "Afterwards, run `/connect` with a `client_secret.json` attached to set it up again."
                ),
                color=0xE74C3C,
            )
            await interaction.response.send_message(
                embed=embed, view=ResetConfirmView(self, interaction.user.id), ephemeral=True
            )

        @app_commands.command(name="help", description="What this bot does and how to use its commands")
        async def help(interaction: discord.Interaction) -> None:
            await interaction.response.send_message(embed=self._help_embed(), ephemeral=True)

        return [admin_only(c) for c in (connect, status, pause, resume, disconnect, reset, help)]

    def _help_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title="📖 Gmail to Discord: help",
            description=(
                f"Posts a message in <#{self.cfg.channel_id}> whenever an email arrives in (📬) or is sent "
                f"from (✈️) the connected Gmail account. Drafts, spam and trash are skipped. Problems such as "
                f"lost connections are reported in the same channel, grouped so they don't flood it."
            ),
            color=0x3498DB,
        )
        for name, text in HELP_COMMANDS:
            embed.add_field(name=name, value=text, inline=False)
        embed.add_field(
            name="Who can use the commands",
            value=(
                "All commands need the **Manage Server** permission. Server admins can allow "
                "other roles under **Server Settings → Integrations → (this bot)**. "
                "Replies are only visible to you."
            ),
            inline=False,
        )
        embed.add_field(
            name="First-time setup",
            value=(
                "1. Run `/connect` and attach the `client_secret.json` from Google Cloud.\n"
                "2. Click **Sign in with Google** and approve.\n"
                "3. Copy the address of the page that doesn't load and paste it with **Paste result**."
            ),
            inline=False,
        )
        return embed

    def _status_embed(self) -> discord.Embed:
        s = self.watcher.status()
        paused = s["paused"] or {}
        modes = {
            "running": ("🟢 Running", 0x2ECC71),
            "paused": (f"⏸️ Paused <t:{paused.get('since', 0)}:R> by {paused.get('by', 'someone')}", 0xF1C40F),
            "needs_auth": ("🔑 Needs `/connect`", 0xE74C3C),
            "disconnected": ("🔌 Disconnected. Run `/connect` to sign in.", 0x95A5A6),
        }
        label, color = modes[s["mode"]]
        embed = discord.Embed(title="Gmail to Discord status", color=color)
        embed.add_field(name="State", value=label, inline=False)
        embed.add_field(name="Gmail account", value=s["email"] or "Not connected")
        embed.add_field(
            name="Last successful check",
            value=f"<t:{int(s['last_success'])}:R>" if s["last_success"] else "Not since the bot started",
        )
        embed.add_field(name="Checks", value=f"Every {s['interval']}s")
        embed.add_field(name="Emails waiting", value=str(s["waiting"]))
        embed.add_field(name="Client file", value="Uploaded" if s["client_secret"] else "Missing (attach to `/connect`)")
        problems = "\n".join(f"• {t}" for t in s["problems"]) or "None"
        embed.add_field(name="Open problems", value=problems[:1024], inline=False)
        embed.add_field(name="Notification channel", value=f"<#{self.cfg.channel_id}>")
        return embed

    # ----- posting -----------------------------------------------------------------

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
