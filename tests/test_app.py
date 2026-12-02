import contextlib
import signal
import unittest
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import discord
from discord.ext import commands

from ctfbot.app import CTFBot, create_bot, run_bot
from ctfbot.cogs_loader import DEFAULT_EXTENSIONS
from ctfbot.runtime import BotRuntime


def settings(tts_enabled: bool = False) -> Any:
    return SimpleNamespace(
        discord_token="token",
        bot_channel_id=10,
        tzinfo=None,
        guild_id=999,
        database_path=":memory:",
        log_level="INFO",
        tts_enabled=tts_enabled,
    )


async def loaded_extensions(bot: CTFBot) -> tuple[str, ...]:
    tree = mock.Mock()
    tree.sync = mock.AsyncMock(return_value=[])
    with (
        mock.patch("ctfbot.app.load_cogs", new_callable=mock.AsyncMock) as load_cogs,
        mock.patch.object(CTFBot, "tree", new_callable=mock.PropertyMock) as tree_prop,
    ):
        tree_prop.return_value = tree
        await bot.setup_hook()
    assert load_cogs.await_args is not None
    return load_cogs.await_args.args[1]


class AppTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def runtime() -> BotRuntime:
        return BotRuntime(settings=settings(), db=mock.Mock())

    async def test_mention_chat_keeps_message_content_intent_off(self) -> None:
        bot = CTFBot(self.runtime())
        self.assertFalse(bot.intents.message_content)

    async def test_unknown_mention_command_is_ignored(self) -> None:
        bot = CTFBot(self.runtime())
        with mock.patch.object(
            commands.Bot, "on_command_error", new_callable=mock.AsyncMock
        ) as parent:
            await bot.on_command_error(mock.Mock(), commands.CommandNotFound("unknown"))
        parent.assert_not_awaited()

    async def test_other_command_errors_are_delegated_to_discord_py(self) -> None:
        bot = CTFBot(self.runtime())
        with mock.patch.object(
            commands.Bot, "on_command_error", new_callable=mock.AsyncMock
        ) as parent:
            await bot.on_command_error(mock.Mock(), commands.CommandError("failed"))
        parent.assert_awaited_once()

    async def test_setup_hook_syncs_commands_to_the_configured_guild_only(
        self,
    ) -> None:
        bot = CTFBot(self.runtime())
        tree = mock.Mock()
        tree.sync = mock.AsyncMock(return_value=[])

        with (
            mock.patch(
                "ctfbot.app.load_cogs", new_callable=mock.AsyncMock
            ) as load_cogs,
            mock.patch.object(
                CTFBot, "tree", new_callable=mock.PropertyMock
            ) as tree_prop,
        ):
            tree_prop.return_value = tree
            await bot.setup_hook()

        load_cogs.assert_awaited_once_with(bot, DEFAULT_EXTENSIONS)
        tree.copy_global_to.assert_called_once()
        guild = tree.copy_global_to.call_args.kwargs["guild"]
        self.assertEqual(guild.id, 999)
        self.assertEqual(tree.sync.await_args_list, [mock.call(guild=guild)])
        tree.clear_commands.assert_not_called()

    async def test_command_completion_log_shows_names_with_ids(self) -> None:
        bot = CTFBot(self.runtime())
        command = cast(Any, SimpleNamespace(qualified_name="ctf list"))
        user = SimpleNamespace(name="alice", id=1)
        cases = {
            "named channel": (SimpleNamespace(name="general"), "#general(2)"),
            "channel without name": (SimpleNamespace(), "unknown(2)"),
            "missing channel": (None, "unknown(2)"),
        }
        for label, (channel, expected) in cases.items():
            with self.subTest(label):
                interaction = cast(
                    Any, SimpleNamespace(user=user, channel=channel, channel_id=2)
                )
                with self.assertLogs("ctfbot", level="INFO") as logs:
                    await bot.on_app_command_completion(interaction, command)
                self.assertEqual(
                    logs.records[0].getMessage(),
                    "Application command completed: command=/ctf list "
                    f"user=alice(1) channel={expected}",
                )

    async def test_create_bot_loads_private_extensions_after_defaults(self) -> None:
        with mock.patch("ctfbot.app.Database", return_value=mock.Mock()):
            bot = create_bot(settings(), extra_extensions=("private_bot.feature",))

        self.assertEqual(
            await loaded_extensions(bot),
            (*DEFAULT_EXTENSIONS, "private_bot.feature"),
        )

    def test_create_bot_message_content_intent(self) -> None:
        cases = (
            (False, False, False),
            (False, True, True),
            (True, False, True),
            (True, True, True),
        )
        for tts_enabled, message_content, expected in cases:
            with self.subTest(tts_enabled=tts_enabled, message_content=message_content):
                with mock.patch("ctfbot.app.Database", return_value=mock.Mock()):
                    bot = create_bot(
                        settings(tts_enabled),
                        message_content=message_content,
                    )
                self.assertEqual(bot.intents.message_content, expected)


class AppCommandErrorTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        with mock.patch("ctfbot.app.Database", return_value=mock.Mock()):
            self.bot = create_bot(settings())
        self.interaction = mock.Mock()
        self.send = self.enterContext(
            mock.patch("ctfbot.app.send_interaction", new_callable=mock.AsyncMock)
        )

    async def test_cooldown_is_answered_without_error_log(self) -> None:
        error = discord.app_commands.CommandOnCooldown(
            discord.app_commands.Cooldown(1, 10), 5
        )

        with self.assertNoLogs("ctfbot", level="ERROR"):
            await self.bot.tree.on_error(self.interaction, error)

        self.send.assert_awaited_once_with(
            self.interaction, "コマンドはクールダウン中です。"
        )

    async def test_missing_permissions_is_answered_without_error_log(self) -> None:
        error = discord.app_commands.MissingPermissions(["manage_guild"])

        with self.assertNoLogs("ctfbot", level="ERROR"):
            await self.bot.tree.on_error(self.interaction, error)

        self.send.assert_awaited_once_with(
            self.interaction, "このコマンドを実行する権限がありません。"
        )

    async def test_unexpected_error_is_logged_and_answered_generically(self) -> None:
        error = discord.app_commands.AppCommandError("boom")

        with self.assertLogs("ctfbot", level="ERROR"):
            await self.bot.tree.on_error(self.interaction, error)

        self.send.assert_awaited_once_with(
            self.interaction, "コマンド実行中にエラーが発生しました。"
        )


@contextlib.contextmanager
def signal_during_run(
    signum: signal.Signals, previous: Any = signal.SIG_DFL
) -> Generator[None]:
    """Make CTFBot.run receive `signum` while `previous` was the installed handler."""
    original = signal.signal(signum, previous)

    def run(*args: object, **kwargs: object) -> None:
        handler = signal.getsignal(signum)
        assert callable(handler)
        handler(signum, None)

    try:
        with mock.patch.object(CTFBot, "run", side_effect=run):
            yield
    finally:
        signal.signal(signum, original)


class StatusNotificationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = CTFBot(BotRuntime(settings=settings(), db=mock.Mock()))
        self.channel = mock.Mock()
        self.enterContext(
            mock.patch(
                "ctfbot.app.resolve_messageable",
                new_callable=mock.AsyncMock,
                return_value=self.channel,
            )
        )
        self.send = self.enterContext(
            mock.patch("ctfbot.app.send_safely", new_callable=mock.AsyncMock)
        )
        self.enterContext(
            mock.patch.object(commands.Bot, "close", new_callable=mock.AsyncMock)
        )

    def sent_texts(self) -> list[str]:
        return [call.args[1] for call in self.send.await_args_list]

    async def test_connection_is_announced_only_on_first_ready(self) -> None:
        with self.assertLogs("ctfbot", level="INFO"):
            await self.bot.on_ready()
            await self.bot.on_ready()

        self.assertEqual(len(self.sent_texts()), 1)
        self.assertIn("接続しました", self.sent_texts()[0])

    async def test_stop_is_announced_after_sigint_or_sigterm(self) -> None:
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signum.name):
                self.bot = CTFBot(BotRuntime(settings=settings(), db=mock.Mock()))
                self.send.reset_mock()
                with signal_during_run(signum), self.assertRaises(KeyboardInterrupt):
                    run_bot(self.bot)

                await self.bot.close()

                self.assertEqual(len(self.sent_texts()), 1)
                self.assertIn("停止します", self.sent_texts()[0])

    async def test_stop_is_not_announced_without_shutdown_signal(self) -> None:
        await self.bot.close()

        self.send.assert_not_awaited()


class RunBotTest(unittest.TestCase):
    def test_signal_reaches_previous_handler_which_is_restored_after_run(
        self,
    ) -> None:
        bot = CTFBot(BotRuntime(settings=settings(), db=mock.Mock()))
        previous = mock.Mock()

        with signal_during_run(signal.SIGTERM, previous):
            run_bot(bot)

            previous.assert_called_once_with(signal.SIGTERM, None)
            self.assertIs(signal.getsignal(signal.SIGTERM), previous)
