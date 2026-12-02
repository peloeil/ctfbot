import datetime
import signal
from types import FrameType

import discord
from discord.ext import commands

from ctfbot.cogs_loader import DEFAULT_EXTENSIONS, load_cogs
from ctfbot.config import Settings, load_settings
from ctfbot.db import Database
from ctfbot.helpers import (
    format_log_channel,
    format_log_user,
    resolve_messageable,
    send_interaction,
    send_safely,
)
from ctfbot.log import configure_logging, logger
from ctfbot.runtime import BotRuntime


class CTFBot(commands.Bot):
    def __init__(
        self,
        runtime: BotRuntime,
        *,
        extensions: tuple[str, ...] = DEFAULT_EXTENSIONS,
        message_content: bool = False,
    ) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = message_content
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.runtime = runtime
        self._extension_names = extensions
        self._has_announced_ready = False
        self._shutdown_requested = False

    async def setup_hook(self) -> None:
        await load_cogs(self, self._extension_names)
        guild = discord.Object(id=self.runtime.settings.guild_id)
        self.tree.copy_global_to(guild=guild)
        synced = await self.tree.sync(guild=guild)
        # The guild cache is empty before connecting, so only the ID is available.
        logger.info("Synced %s command(s) to guild: guild_id=%s", len(synced), guild.id)

    async def on_ready(self) -> None:
        logger.info("%s has connected to Discord!", self.user)
        if not self._has_announced_ready:
            now = datetime.datetime.now(self.runtime.settings.tzinfo)
            await self._send_status(
                f"🟢 ctfbot が接続しました ({now:%Y-%m-%d %H:%M:%S %Z})"
            )
            self._has_announced_ready = True

    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: discord.app_commands.Command | discord.app_commands.ContextMenu,
    ) -> None:
        logger.info(
            "Application command completed: command=/%s user=%s channel=%s",
            command.qualified_name,
            format_log_user(interaction.user),
            format_log_channel(interaction.channel, interaction.channel_id),
        )

    async def on_command_error(
        self, context: commands.Context, exception: commands.CommandError
    ) -> None:
        # With the when_mentioned prefix, every AI chat mention is also parsed
        # as a prefix command; its CommandNotFound is expected, not an error.
        if isinstance(exception, commands.CommandNotFound):
            return
        await super().on_command_error(context, exception)

    async def close(self) -> None:
        if self._shutdown_requested and not self.is_closed():
            now = datetime.datetime.now(self.runtime.settings.tzinfo)
            await self._send_status(
                f"🔴 ctfbot が停止します ({now:%Y-%m-%d %H:%M:%S %Z})"
            )
        await super().close()

    def mark_shutdown_requested(self) -> None:
        self._shutdown_requested = True

    async def _send_status(self, content: str) -> None:
        ch = await resolve_messageable(self, self.runtime.settings.bot_channel_id)
        if ch is not None:
            await send_safely(ch, content)


def create_bot(
    settings: Settings | None = None,
    *,
    extra_extensions: tuple[str, ...] = (),
    message_content: bool = False,
) -> CTFBot:
    loaded = settings or load_settings()
    configure_logging(loaded.log_level)
    db = Database(loaded.database_path)
    runtime = BotRuntime(settings=loaded, db=db)
    bot = CTFBot(
        runtime,
        extensions=DEFAULT_EXTENSIONS + extra_extensions,
        message_content=message_content or loaded.tts_enabled,
    )

    @bot.tree.error
    async def on_app_command_error(
        interaction: discord.Interaction,
        error: discord.app_commands.AppCommandError,
    ) -> None:
        if isinstance(error, discord.app_commands.CommandOnCooldown):
            await send_interaction(interaction, "コマンドはクールダウン中です。")
            return
        if isinstance(error, discord.app_commands.MissingPermissions):
            await send_interaction(
                interaction, "このコマンドを実行する権限がありません。"
            )
            return
        name = interaction.command.name if interaction.command else "<unknown>"
        logger.error(
            "Unhandled error in /%s: user=%s channel=%s error=%s",
            name,
            format_log_user(interaction.user),
            format_log_channel(interaction.channel, interaction.channel_id),
            error,
            exc_info=error,
        )
        await send_interaction(interaction, "コマンド実行中にエラーが発生しました。")

    return bot


def run_bot(bot: CTFBot) -> None:
    signums = (signal.SIGINT, signal.SIGTERM)
    previous = {signum: signal.getsignal(signum) for signum in signums}

    def handle_shutdown(signum: int, frame: FrameType | None) -> None:
        bot.mark_shutdown_requested()
        handler = previous[signal.Signals(signum)]
        if handler is signal.SIG_IGN:
            return
        if callable(handler):
            handler(signum, frame)
            return
        # Raise KeyboardInterrupt for SIGTERM too, so discord.py's run() closes
        # the bot (sending the stop notice) instead of the process dying.
        signal.default_int_handler(signum, frame)

    for signum in signums:
        signal.signal(signum, handle_shutdown)
    try:
        bot.run(bot.runtime.settings.discord_token, log_handler=None)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
