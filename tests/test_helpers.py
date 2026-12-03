import unittest
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import discord

from ctfbot.errors import ServiceError
from ctfbot.helpers import (
    MAX_EMBED_DESCRIPTION_LENGTH,
    MAX_MESSAGE_CONTENT_LENGTH,
    fetch_member,
    format_log_channel,
    format_log_guild,
    format_log_role,
    format_log_user,
    log_audit,
    normalize_channel_name,
    paginate_lines,
    require_guild,
    resolve_messageable,
    send_audit_message,
    send_interaction,
    send_safely,
)
from ctfbot.runtime import BotRuntime


def http_error(status: int = 500) -> discord.HTTPException:
    return discord.HTTPException(mock.Mock(status=status, reason="error"), "error")


def messageable() -> Any:
    channel = mock.Mock(spec=discord.TextChannel)
    channel.send = mock.AsyncMock()
    return channel


def bot_with_channel(channel: object | None, bot_channel_id: int | None = 10) -> Any:
    bot = mock.Mock()
    bot.runtime = BotRuntime(
        settings=cast(Any, SimpleNamespace(bot_channel_id=bot_channel_id)),
        db=mock.Mock(),
    )
    bot.get_channel.return_value = channel
    bot.fetch_channel = mock.AsyncMock(side_effect=discord.NotFound(mock.Mock(), ""))
    return bot


def interaction(*, responded: bool = False, channel_id: int | None = 2) -> Any:
    value = mock.Mock()
    value.user.id = 1
    value.channel_id = channel_id
    value.response.is_done.return_value = responded
    value.response.send_message = mock.AsyncMock()
    value.followup.send = mock.AsyncMock()
    return value


class LogEntityFormatTest(unittest.TestCase):
    def test_entities_show_name_with_id(self) -> None:
        self.assertEqual(
            format_log_user(SimpleNamespace(name="alice", id=1)), "alice(1)"
        )
        self.assertEqual(
            format_log_channel(SimpleNamespace(name="general", id=2)), "#general(2)"
        )
        self.assertEqual(format_log_role(SimpleNamespace(name="CTF", id=3)), "CTF(3)")
        self.assertEqual(
            format_log_guild(SimpleNamespace(name="guild", id=4)), "guild(4)"
        )

    def test_missing_entity_falls_back_to_unknown(self) -> None:
        self.assertEqual(format_log_user(None, 1), "unknown(1)")
        self.assertEqual(format_log_channel(None, 2), "unknown(2)")
        self.assertEqual(format_log_role(None, 3), "unknown(3)")
        self.assertEqual(format_log_guild(None, 4), "unknown(4)")

    def test_missing_id_omits_parentheses(self) -> None:
        self.assertEqual(format_log_user(None), "unknown")


class NormalizeChannelNameTest(unittest.TestCase):
    def test_lowercases_and_replaces_spaces(self) -> None:
        self.assertEqual(normalize_channel_name("My CTF 2026"), "my-ctf-2026")

    def test_preserves_japanese(self) -> None:
        self.assertEqual(normalize_channel_name("ボードゲーム"), "ボードゲーム")

    def test_replaces_symbols_and_underscores_and_collapses_dashes(self) -> None:
        self.assertEqual(normalize_channel_name("a!!b__c--d"), "a-b-c-d")

    def test_symbol_only_name_becomes_empty(self) -> None:
        self.assertEqual(normalize_channel_name("、、、"), "")

    def test_truncates_to_100_characters(self) -> None:
        self.assertEqual(normalize_channel_name("A" * 101), "a" * 100)

    def test_does_not_end_with_dash_after_truncation(self) -> None:
        self.assertEqual(normalize_channel_name("a" * 99 + " b"), "a" * 99)


class PaginateLinesTest(unittest.TestCase):
    def test_input_within_limit_returns_one_page(self) -> None:
        self.assertEqual(
            paginate_lines(["first", "second"], MAX_EMBED_DESCRIPTION_LENGTH),
            ["first\nsecond"],
        )

    def test_over_limit_input_preserves_lines_within_page_limit(self) -> None:
        lines = ["a" * 2000, "b" * 2000, "c" * 2000]

        pages = paginate_lines(lines, MAX_EMBED_DESCRIPTION_LENGTH)

        self.assertTrue(
            all(len(page) <= MAX_EMBED_DESCRIPTION_LENGTH for page in pages)
        )
        self.assertEqual("\n".join(pages), "\n".join(lines))

    def test_line_over_limit_is_split_without_losing_content(self) -> None:
        line = "a" * (MAX_EMBED_DESCRIPTION_LENGTH * 2 + 1)

        pages = paginate_lines([line], MAX_EMBED_DESCRIPTION_LENGTH)

        self.assertTrue(
            all(len(page) <= MAX_EMBED_DESCRIPTION_LENGTH for page in pages)
        )
        self.assertEqual("".join(pages), line)

    def test_empty_input_returns_no_pages(self) -> None:
        self.assertEqual(paginate_lines([], MAX_EMBED_DESCRIPTION_LENGTH), [])

    def test_page_boundary_does_not_return_empty_page(self) -> None:
        line = "x" * MAX_EMBED_DESCRIPTION_LENGTH

        self.assertEqual(
            paginate_lines(["", line], MAX_EMBED_DESCRIPTION_LENGTH), [line]
        )


class RequireGuildTest(unittest.TestCase):
    def test_command_outside_guild_is_rejected_with_user_message(self) -> None:
        with self.assertRaisesRegex(ServiceError, "サーバー内で実行してください。"):
            require_guild(cast(Any, SimpleNamespace(guild=None)))


class SendInteractionTest(unittest.IsolatedAsyncioTestCase):
    async def test_first_response_is_ephemeral_without_mentions(self) -> None:
        target = interaction()

        await send_interaction(target, "done")

        target.response.send_message.assert_awaited_once()
        kwargs = target.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertEqual(kwargs["allowed_mentions"].to_dict(), {"parse": []})

    async def test_deferred_interaction_is_answered_with_followup(self) -> None:
        target = interaction(responded=True)

        await send_interaction(target, "done", ephemeral=False)

        target.response.send_message.assert_not_awaited()
        kwargs = target.followup.send.await_args.kwargs
        self.assertFalse(kwargs["ephemeral"])
        self.assertEqual(kwargs["allowed_mentions"].to_dict(), {"parse": []})

    async def test_send_failure_is_logged_without_raising(self) -> None:
        for error in (
            discord.InteractionResponded(mock.Mock()),
            discord.NotFound(mock.Mock(status=404, reason="Not Found"), ""),
            http_error(),
        ):
            with self.subTest(error=type(error).__name__):
                target = interaction()
                target.response.send_message.side_effect = error
                with self.assertLogs("ctfbot", level="ERROR"):
                    await send_interaction(target, "done")


class SendSafelyTest(unittest.IsolatedAsyncioTestCase):
    async def test_http_failure_returns_none(self) -> None:
        channel = messageable()
        channel.send.side_effect = http_error()

        with self.assertLogs("ctfbot", level="ERROR"):
            self.assertIsNone(await send_safely(channel, "hello"))


class ResolveMessageableTest(unittest.IsolatedAsyncioTestCase):
    async def test_unset_channel_resolves_to_none_without_lookup(self) -> None:
        bot = bot_with_channel(messageable())

        self.assertIsNone(await resolve_messageable(bot, None))
        bot.get_channel.assert_not_called()

    async def test_uncached_channel_is_fetched(self) -> None:
        channel = messageable()
        bot = bot_with_channel(None)
        bot.fetch_channel = mock.AsyncMock(return_value=channel)

        self.assertIs(await resolve_messageable(bot, 10), channel)

    async def test_unresolvable_or_unmessageable_channel_is_none(self) -> None:
        cases = {
            "fetch fails": bot_with_channel(None),
            "not messageable": bot_with_channel(
                mock.Mock(spec=discord.CategoryChannel)
            ),
        }
        for label, bot in cases.items():
            with self.subTest(label), self.assertLogs("ctfbot", level="WARNING"):
                self.assertIsNone(await resolve_messageable(bot, 10))


class FetchMemberTest(unittest.IsolatedAsyncioTestCase):
    async def test_lookup_failure_returns_none(self) -> None:
        for error in (
            discord.NotFound(mock.Mock(status=404, reason="Not Found"), ""),
            discord.Forbidden(mock.Mock(status=403, reason="Forbidden"), ""),
            http_error(),
        ):
            with self.subTest(error=type(error).__name__):
                guild = mock.Mock()
                guild.get_member.return_value = None
                guild.fetch_member = mock.AsyncMock(side_effect=error)
                self.assertIsNone(await fetch_member(guild, 1))


class AuditMessageTest(unittest.IsolatedAsyncioTestCase):
    async def test_audit_message_is_skipped_when_channel_is_unset(self) -> None:
        bot = bot_with_channel(messageable(), bot_channel_id=None)

        await send_audit_message(bot, ["line"])

        bot.get_channel.assert_not_called()

    async def test_long_audit_message_is_truncated_and_mentions_suppressed(
        self,
    ) -> None:
        channel = messageable()
        bot = bot_with_channel(channel)

        await send_audit_message(bot, ["a" * 1000, "b" * 1000])

        content = channel.send.await_args.args[0]
        self.assertEqual(len(content), MAX_MESSAGE_CONTENT_LENGTH)
        self.assertTrue(content.endswith("..."))
        allowed = channel.send.await_args.kwargs["allowed_mentions"]
        self.assertEqual(allowed.to_dict(), {"parse": []})

    async def test_command_log_sanitizes_user_input_and_keeps_executor_mention(
        self,
    ) -> None:
        channel = messageable()
        bot = bot_with_channel(channel)

        await log_audit(
            bot,
            interaction(channel_id=None),
            command_name="ctf  <@2>",
            details=["name: <@3>\nnext"],
        )

        self.assertEqual(
            channel.send.await_args.args[0],
            "📝 <@1> が unknown で `/ctf <@\u200b2>` を実行しました。\n"
            "- name: <@\u200b3> next",
        )
