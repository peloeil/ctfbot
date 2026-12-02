import asyncio
import tempfile
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import discord
from discord import app_commands
from discord.ext import commands

from ctfbot import podman as podman_module
from ctfbot.db import Database
from ctfbot.errors import ExternalAPIError, RepositoryError
from ctfbot.features.tts import cog as tts_cog
from ctfbot.features.tts.cog import (
    CATALOG_RETRY_SECONDS,
    CATALOG_TTL_SECONDS,
    MAX_QUEUE_SIZE,
    TTS,
)
from ctfbot.features.tts.service import Voice
from ctfbot.podman import PodmanEngine
from ctfbot.runtime import BotRuntime

GUILD_ID = 99
BOT_ID = 42
CHANNEL_A = 10
CHANNEL_B = 11
ALICE = 1
BOB = 2
ADMIN = 3
CAROL = 4
DAVE = 5
EVE = 6
SUDOER = 7
SUDOER_ROLE_ID = 20
POOL = (3, 2, 8, 1, 11)
VOICES = tuple(Voice(i, f"キャラ{i}", "ノーマル") for i in (1, 2, 3, 8, 11))


class FakeVoiceClient:
    def __init__(self) -> None:
        self.playing = False
        self.after: Callable[[Exception | None], None] | None = None
        self.play_calls = 0
        self.play_error: Exception | None = None
        self.disconnect = mock.AsyncMock()

    def is_playing(self) -> bool:
        return self.playing

    def play(self, source: object, after: Callable[[Exception | None], None]) -> None:
        if self.play_error is not None:
            raise self.play_error
        self.play_calls += 1
        self.playing = True
        self.after = after

    def stop(self) -> None:
        self.finish()

    def finish(self) -> None:
        self.playing = False
        if self.after is not None:
            after, self.after = self.after, None
            after(None)


def make_channel(channel_id: int, voice_client: FakeVoiceClient) -> mock.Mock:
    channel = mock.Mock(spec=discord.VoiceChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    channel.connect = mock.AsyncMock(return_value=voice_client)
    channel.permissions_for.return_value = SimpleNamespace(
        view_channel=True, connect=True, speak=True
    )
    return channel


async def wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


class PassThroughEngine:
    """Stands in for PodmanEngine without touching podman."""

    def hold(self) -> None:
        pass

    def release(self) -> None:
        pass

    def start_idle_watch(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    async def call(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(func, *args, **kwargs)


class TTSTestCase(unittest.IsolatedAsyncioTestCase):
    grace_seconds = 0.05

    async def asyncSetUp(self) -> None:
        self.voice_client = FakeVoiceClient()
        self.channels = {
            CHANNEL_A: make_channel(CHANNEL_A, self.voice_client),
            CHANNEL_B: make_channel(CHANNEL_B, self.voice_client),
        }
        self.voice_of: dict[int, mock.Mock | None] = {}
        self.guild = mock.Mock()
        self.guild.id = GUILD_ID
        self.guild.voice_client = None
        self.names: dict[int, str] = {}
        self.guild.get_member.side_effect = lambda user_id: (
            SimpleNamespace(
                display_name=self.names.get(user_id, f"user{user_id}"),
                voice=SimpleNamespace(channel=self.voice_of[user_id]),
            )
            if user_id in self.voice_of
            else None
        )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(str(Path(tmp.name) / "test.db"))
        self.bot = mock.Mock()
        self.bot.user.id = BOT_ID
        self.bot.intents.message_content = True
        self.bot.runtime = BotRuntime(
            settings=cast(
                Any,
                SimpleNamespace(
                    guild_id=GUILD_ID,
                    sudoer_role_id=SUDOER_ROLE_ID,
                    bot_channel_id=None,
                    tts_max_chars=200,
                    tts_speed_scale=1.5,
                    tts_voicevox_url="http://127.0.0.1:50021",
                    tts_speaker_ids=POOL,
                ),
            ),
            db=self.db,
        )
        self.client = mock.Mock()
        self.client.synthesize.return_value = b"RIFFdata"
        self.client.fetch_voices.return_value = VOICES
        self.cog = TTS(
            cast(Any, self.bot),
            self.client,
            engine=cast(Any, PassThroughEngine()),
            grace_seconds=self.grace_seconds,
            playback_ready=True,
        )
        patcher = mock.patch.object(tts_cog.discord, "FFmpegPCMAudio")
        self.ffmpeg = patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        await self.cog.cog_unload()

    def interaction(
        self,
        user_id: int,
        channel_id: int | None = CHANNEL_A,
        manage: bool = False,
        sudoer: bool = False,
    ) -> mock.Mock:
        channel = self.channels[channel_id] if channel_id is not None else None
        self.voice_of[user_id] = channel
        interaction = mock.Mock()
        interaction.guild = self.guild
        interaction.user.id = user_id
        interaction.user.voice = SimpleNamespace(channel=channel) if channel else None
        interaction.user.guild_permissions.manage_guild = manage
        interaction.user.roles = [SimpleNamespace(id=SUDOER_ROLE_ID)] if sudoer else []
        interaction.response.is_done.return_value = False
        interaction.response.defer = mock.AsyncMock(
            side_effect=lambda **_: interaction.response.is_done.configure_mock(
                return_value=True
            )
        )
        interaction.response.send_message = mock.AsyncMock()
        interaction.followup.send = mock.AsyncMock()
        return interaction

    def reply(self, interaction: mock.Mock) -> str:
        send = (
            interaction.followup.send
            if interaction.response.is_done()
            else interaction.response.send_message
        )
        return send.await_args.args[0]

    async def run_command(self, command: Any, interaction: mock.Mock) -> str:
        await command.callback(self.cog, interaction)
        return self.reply(interaction)

    async def join(self, user_id: int, channel_id: int = CHANNEL_A) -> str:
        return await self.run_command(
            self.cog.join, self.interaction(user_id, channel_id)
        )

    def message(
        self,
        user_id: int,
        content: str = "こんにちは",
        *,
        channel_id: int = CHANNEL_A,
        message_id: int = 1000,
    ) -> mock.Mock:
        message = mock.Mock()
        message.id = message_id
        message.guild.id = GUILD_ID
        message.channel.id = channel_id
        message.author.id = user_id
        message.author.bot = False
        message.author.display_name = f"user{user_id}"
        voice_channel = self.voice_of.get(user_id)
        message.author.voice = (
            SimpleNamespace(channel=voice_channel) if voice_channel else None
        )
        message.webhook_id = None
        message.type = discord.MessageType.default
        message.content = content
        return message

    def spoken(self) -> list[str]:
        """Texts handed to synthesis so far, in order."""
        return [call.args[0] for call in self.client.synthesize.call_args_list]

    def played_audio(self) -> list[bytes]:
        return [call.args[0].read() for call in self.ffmpeg.call_args_list]

    async def pump(self, until: Callable[[], bool]) -> None:
        """Finish each playback as it starts, until the condition holds."""
        async with asyncio.timeout(2):
            while not until():
                if self.voice_client.playing:
                    self.voice_client.finish()
                await asyncio.sleep(0.005)

    async def pump_until_spoken(self, count: int) -> None:
        await self.pump(lambda: len(self.spoken()) >= count)

    def voice_state(self, channel_id: int | None) -> mock.Mock:
        state = mock.Mock()
        state.channel = self.channels[channel_id] if channel_id is not None else None
        return state

    def member(self, user_id: int) -> mock.Mock:
        member = mock.Mock()
        member.id = user_id
        member.guild.id = GUILD_ID
        member.bot = user_id == BOT_ID
        member.display_name = self.names.get(user_id, f"user{user_id}")
        return member


class JoinAnnouncementTest(TTSTestCase):
    async def test_entry_and_move_are_announced_without_opting_in(self) -> None:
        await self.join(ALICE)
        self.names[BOB] = "ボブ"
        for count, before in enumerate((None, CHANNEL_B), start=1):
            with self.subTest(before=before):
                await self.cog.on_voice_state_update(
                    self.member(BOB),
                    self.voice_state(before),
                    self.voice_state(CHANNEL_A),
                )
                await self.pump_until_spoken(count)
                self.assertEqual(
                    self.client.synthesize.call_args.args,
                    ("ボブさんが参加しました。", POOL[0]),
                )
                assert self.cog.session is not None
                self.assertNotIn(BOB, self.cog.session.opted_in)

    async def test_announcement_uses_existing_playback(self) -> None:
        await self.join(ALICE)
        await self.cog.on_voice_state_update(
            self.member(BOB), self.voice_state(None), self.voice_state(CHANNEL_A)
        )
        await wait_until(lambda: self.voice_client.play_calls == 1)
        self.client.synthesize.assert_called_once_with(
            "user2さんが参加しました。", POOL[0]
        )

    async def test_unrelated_voice_events_are_not_announced(self) -> None:
        await self.join(ALICE)
        other_bot = self.member(BOB)
        other_bot.bot = True
        other_guild = self.member(BOB)
        other_guild.guild.id = GUILD_ID + 1
        for member, before, after in (
            (self.member(BOB), CHANNEL_A, CHANNEL_A),
            (self.member(BOB), CHANNEL_A, None),
            (self.member(BOB), None, CHANNEL_B),
            (other_bot, None, CHANNEL_A),
            (other_guild, None, CHANNEL_A),
            (self.member(BOT_ID), None, CHANNEL_A),
        ):
            with self.subTest(member=member, before=before, after=after):
                await self.cog.on_voice_state_update(
                    member, self.voice_state(before), self.voice_state(after)
                )
        # Only the real entry below is read, so nothing above was queued
        await self.cog.on_voice_state_update(
            self.member(CAROL), self.voice_state(None), self.voice_state(CHANNEL_A)
        )
        await self.pump_until_spoken(1)
        self.assertEqual(self.spoken(), ["user4さんが参加しました。"])

    async def test_no_session_does_not_announce(self) -> None:
        await self.cog.on_voice_state_update(
            self.member(BOB), self.voice_state(None), self.voice_state(CHANNEL_A)
        )
        self.client.synthesize.assert_not_called()

    async def test_name_is_normalized_and_announcement_is_bounded(self) -> None:
        await self.join(ALICE)
        for count, (name, expected) in enumerate(
            (
                ("**ボブ**\n<@123>", "ボブさんが参加しました。"),
                ("<@123>", "誰かさんが参加しました。"),
                ("あいうえお" * 100, ("あいうえお" * 100)[: self.cog.max_chars]),
            ),
            start=1,
        ):
            with self.subTest(name=name):
                self.names[BOB] = name
                await self.cog.on_voice_state_update(
                    self.member(BOB),
                    self.voice_state(None),
                    self.voice_state(CHANNEL_A),
                )
                await self.pump_until_spoken(count)
                self.assertEqual(self.spoken()[-1], expected)

    async def test_announcement_uses_first_pool_voice_in_catalog_not_personal_voice(
        self,
    ) -> None:
        self.cog.catalog = tuple(v for v in VOICES if v.style_id != POOL[0])
        self.cog.catalog_fetched_at = self.cog.clock()
        await self.join(ALICE)
        self.db.upsert_tts_voice(BOB, 11, 0)
        await self.cog.on_voice_state_update(
            self.member(BOB), self.voice_state(None), self.voice_state(CHANNEL_A)
        )
        await self.pump_until_spoken(1)
        self.assertEqual(self.client.synthesize.call_args.args[1], POOL[1])

    async def test_full_queue_drops_announcement_without_replacing_posts(self) -> None:
        await self.join(ALICE)
        for message_id in range(MAX_QUEUE_SIZE):
            await self.cog.on_message(
                self.message(ALICE, f"投稿{message_id}", message_id=message_id)
            )
        with self.assertLogs("ctfbot", level="WARNING"):
            await self.cog.on_voice_state_update(
                self.member(BOB), self.voice_state(None), self.voice_state(CHANNEL_A)
            )
        await self.pump_until_spoken(MAX_QUEUE_SIZE)
        # Had the dropped announcement been queued, it would precede this one
        await self.cog.on_voice_state_update(
            self.member(CAROL), self.voice_state(None), self.voice_state(CHANNEL_A)
        )
        await self.pump_until_spoken(MAX_QUEUE_SIZE + 1)
        self.assertEqual(
            self.spoken(),
            [f"投稿{index}" for index in range(MAX_QUEUE_SIZE)]
            + ["user4さんが参加しました。"],
        )


class JoinTest(TTSTestCase):
    async def test_requires_a_voice_channel(self) -> None:
        reply = await self.run_command(self.cog.join, self.interaction(ALICE, None))
        self.assertIn("ボイスチャンネルに参加", reply)
        self.assertIsNone(self.cog.session)

    async def test_stage_channel_is_not_a_target(self) -> None:
        stage = mock.Mock(spec=discord.StageChannel)
        interaction = self.interaction(BOB)
        interaction.user.voice = SimpleNamespace(channel=stage)
        reply = await self.run_command(self.cog.join, interaction)
        self.assertIn("ボイスチャンネルに参加", reply)
        self.assertIsNone(self.cog.session)

    async def test_missing_channel_permissions_are_rejected(self) -> None:
        for missing in ("view_channel", "connect", "speak"):
            with self.subTest(missing=missing):
                permissions = {"view_channel": True, "connect": True, "speak": True}
                permissions[missing] = False
                self.channels[CHANNEL_A].permissions_for.return_value = SimpleNamespace(
                    **permissions
                )
                reply = await self.join(ALICE)
                self.assertIn("権限がありません", reply)
                self.channels[CHANNEL_A].connect.assert_not_awaited()

    async def test_playback_not_ready_is_reported(self) -> None:
        self.cog.playback_ready = False
        self.assertEqual(await self.join(ALICE), "音声再生の準備ができていません。")
        self.channels[CHANNEL_A].connect.assert_not_awaited()

    async def test_join_defers_connects_deafened_and_opts_in(self) -> None:
        interaction = self.interaction(ALICE)
        await self.run_command(self.cog.join, interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        self.channels[CHANNEL_A].connect.assert_awaited_once()
        self.assertTrue(self.channels[CHANNEL_A].connect.await_args.kwargs["self_deaf"])
        self.assertIn("開始しました", self.reply(interaction))
        assert self.cog.session is not None
        self.assertEqual(self.cog.session.channel_id, CHANNEL_A)
        self.assertEqual(set(self.cog.session.opted_in), {ALICE})

    async def test_other_channel_is_rejected_while_active(self) -> None:
        await self.join(ALICE)
        reply = await self.join(BOB, CHANNEL_B)
        self.assertEqual(reply, "既に別の VC で読み上げ中です。")
        self.channels[CHANNEL_B].connect.assert_not_awaited()
        assert self.cog.session is not None
        self.assertEqual(set(self.cog.session.opted_in), {ALICE})

    async def test_same_channel_adds_user_without_reconnecting(self) -> None:
        await self.join(ALICE)
        await self.join(BOB)
        self.channels[CHANNEL_A].connect.assert_awaited_once()
        assert self.cog.session is not None
        self.assertEqual(set(self.cog.session.opted_in), {ALICE, BOB})

    async def test_simultaneous_joins_from_different_channels_connect_once(
        self,
    ) -> None:
        async def slow_connect(**_: object) -> FakeVoiceClient:
            await asyncio.sleep(0.02)
            return self.voice_client

        self.channels[CHANNEL_A].connect.side_effect = slow_connect
        self.channels[CHANNEL_B].connect.side_effect = slow_connect
        replies = await asyncio.gather(
            self.join(ALICE, CHANNEL_A), self.join(BOB, CHANNEL_B)
        )
        connects = (
            self.channels[CHANNEL_A].connect.await_count
            + self.channels[CHANNEL_B].connect.await_count
        )
        self.assertEqual(connects, 1)
        self.assertEqual(
            sorted(reply.startswith("✅") for reply in replies), [False, True]
        )

    async def test_connect_failure_cleans_up_leftover_voice_client(self) -> None:
        for error in (
            TimeoutError(),
            discord.ClientException("Already connected"),
            discord.opus.OpusNotLoaded(),
            RuntimeError("davey library needed"),
        ):
            with self.subTest(error=type(error).__name__):
                leftover = FakeVoiceClient()
                self.guild.voice_client = leftover
                self.channels[CHANNEL_A].connect.side_effect = error
                reply = await self.join(ALICE)
                self.assertEqual(reply, "ボイスチャンネルに接続できませんでした。")
                leftover.disconnect.assert_awaited_once_with(force=True)
                self.assertIsNone(self.cog.session)

    async def test_user_who_left_during_connect_is_not_opted_in(self) -> None:
        async def connect_then_leave(**_: object) -> FakeVoiceClient:
            self.voice_of[ALICE] = None
            return self.voice_client

        self.channels[CHANNEL_A].connect.side_effect = connect_then_leave
        reply = await self.join(ALICE)
        self.assertIn("ボイスチャンネルに参加", reply)
        await wait_until(lambda: self.cog.session is None)
        self.voice_client.disconnect.assert_awaited_once_with(force=True)


class LeaveTest(TTSTestCase):
    async def test_leave_without_session(self) -> None:
        reply = await self.run_command(self.cog.leave, self.interaction(ALICE))
        self.assertEqual(reply, "読み上げは開始されていません。")

    async def test_leave_keeps_connection_while_others_remain(self) -> None:
        await self.join(ALICE)
        await self.join(BOB)
        reply = await self.run_command(self.cog.leave, self.interaction(ALICE))
        self.assertIn("外れました", reply)
        assert self.cog.session is not None
        self.assertEqual(set(self.cog.session.opted_in), {BOB})
        self.voice_client.disconnect.assert_not_awaited()

    async def test_last_user_leaving_disconnects(self) -> None:
        await self.join(ALICE)
        await self.run_command(self.cog.leave, self.interaction(ALICE))
        self.assertIsNone(self.cog.session)
        self.voice_client.disconnect.assert_awaited_once_with(force=True)

    async def test_non_member_cannot_leave_but_manager_can_end_everything(
        self,
    ) -> None:
        await self.join(ALICE)
        await self.join(BOB)
        reply = await self.run_command(self.cog.leave, self.interaction(ADMIN))
        self.assertIn("対象ではありません", reply)
        self.assertIsNotNone(self.cog.session)
        await self.run_command(self.cog.leave, self.interaction(ADMIN, manage=True))
        self.assertIsNone(self.cog.session)
        self.voice_client.disconnect.assert_awaited_once_with(force=True)

    async def test_sudoer_without_sudo_cannot_end_everything(self) -> None:
        await self.join(ALICE)
        reply = await self.run_command(
            self.cog.leave, self.interaction(SUDOER, None, sudoer=True)
        )
        self.assertIn("対象ではありません", reply)
        self.assertIsNotNone(self.cog.session)


class BanTest(TTSTestCase):
    async def run_member_command(
        self, command: Any, interaction: mock.Mock, target: int
    ) -> str:
        member = mock.Mock(id=target, display_name=f"user{target}")
        member.mention = f"<@{target}>"
        await command.callback(self.cog, interaction, member)
        return self.reply(interaction)

    async def ban(self, target: int) -> str:
        return await self.run_member_command(
            self.cog.ban, self.interaction(ADMIN, None, manage=True), target
        )

    async def unban(self, target: int) -> str:
        return await self.run_member_command(
            self.cog.unban, self.interaction(ADMIN, None, manage=True), target
        )

    async def test_ban_and_unban_require_manage_guild_even_for_sudoers(
        self,
    ) -> None:
        for actor in (self.interaction(ALICE), self.interaction(SUDOER, sudoer=True)):
            for command in (self.cog.ban, self.cog.unban):
                with self.subTest(actor=actor.user.id, command=command.name):
                    reply = await self.run_member_command(command, actor, BOB)
                    self.assertIn("`/sudo` で昇格してから", reply)
        self.assertFalse(self.db.is_tts_banned(BOB))

    async def test_manager_can_ban(self) -> None:
        reply = await self.ban(BOB)
        self.assertIn("禁止しました", reply)
        self.assertTrue(self.db.is_tts_banned(BOB))

    async def test_ban_lookup_failure_rejects_join_without_connecting(self) -> None:
        with (
            mock.patch.object(self.db, "is_tts_banned", side_effect=RepositoryError),
            self.assertLogs("ctfbot", "ERROR"),
        ):
            reply = await self.join(ALICE)
        self.assertEqual(reply, "読み上げの設定を確認できませんでした。")
        self.channels[CHANNEL_A].connect.assert_not_awaited()
        self.assertIsNone(self.cog.session)

    async def test_banned_member_cannot_join_until_unbanned(self) -> None:
        await self.ban(ALICE)
        reply = await self.join(ALICE)
        self.assertEqual(reply, "読み上げを禁止されているため参加できません。")
        self.assertIsNone(self.cog.session)
        reply = await self.unban(ALICE)
        self.assertIn("解除しました", reply)
        reply = await self.join(ALICE)
        self.assertIn("開始しました", reply)

    async def test_ban_removes_member_and_their_queued_posts(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        self.client.synthesize.side_effect = lambda text, speaker_id: (
            release.wait(2) and b"RIFFdata"
        )
        await self.join(ALICE)
        await self.join(BOB)
        await self.cog.on_message(self.message(ALICE, "A1", message_id=1))
        await wait_until(lambda: self.client.synthesize.call_count == 1)
        await self.cog.on_message(self.message(BOB, "B2", message_id=2))
        await self.cog.on_message(self.message(ALICE, "A3", message_id=3))
        await self.cog.on_message(self.message(BOB, "B4", message_id=4))

        await self.ban(BOB)

        session = self.cog.session
        assert session is not None
        self.assertEqual(set(session.opted_in), {ALICE})
        self.voice_client.disconnect.assert_not_awaited()
        release.set()
        await self.cog.on_message(self.message(ALICE, "A5", message_id=5))
        await self.pump_until_spoken(3)
        self.assertEqual(self.spoken(), ["A1", "A3", "A5"])

    async def test_banning_the_last_member_disconnects(self) -> None:
        await self.join(ALICE)
        await self.ban(ALICE)
        self.assertIsNone(self.cog.session)
        self.voice_client.disconnect.assert_awaited_once_with(force=True)

    async def test_only_successful_ban_and_unban_are_audited(self) -> None:
        with mock.patch.object(tts_cog, "log_audit") as log_audit:
            await self.run_member_command(self.cog.ban, self.interaction(ALICE), BOB)
            await self.ban(BOB)
            await self.ban(BOB)
            await self.unban(BOB)
            await self.unban(BOB)
        self.assertEqual(
            [
                (call.kwargs["command_name"], call.kwargs["details"])
                for call in log_audit.await_args_list
            ],
            [
                ("read ban", [f"対象: user{BOB} ({BOB})"]),
                ("read unban", [f"対象: user{BOB} ({BOB})"]),
            ],
        )

    async def test_repeated_ban_and_unban_are_reported(self) -> None:
        await self.ban(BOB)
        self.assertEqual(await self.ban(BOB), "既に読み上げを禁止しています。")
        await self.unban(BOB)
        self.assertEqual(await self.unban(BOB), "読み上げを禁止していません。")


class MessageTest(TTSTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # Keep the worker idle so queued items stay observable
        self.client.synthesize.side_effect = self.block_synthesis
        self.release = threading.Event()
        await self.join(ALICE)
        await self.join(BOB)

    def block_synthesis(self, text: str, speaker_id: int) -> bytes:
        self.release.wait(2)
        return b"RIFFdata"

    async def asyncTearDown(self) -> None:
        self.release.set()
        await super().asyncTearDown()

    async def test_opted_in_members_in_the_voice_channel_are_read_in_order(
        self,
    ) -> None:
        await self.cog.on_message(self.message(ALICE, "一人目", message_id=1))
        await wait_until(lambda: self.client.synthesize.call_count == 1)
        await self.cog.on_message(self.message(BOB, "二人目", message_id=2))
        self.release.set()
        await self.pump_until_spoken(2)
        self.assertEqual(self.spoken(), ["一人目", "二人目"])

    async def test_ignored_messages(self) -> None:
        self.release.set()
        self.voice_of[ADMIN] = self.channels[CHANNEL_A]
        variants: dict[str, Callable[[], mock.Mock]] = {
            "other channel": lambda: self.message(ALICE, channel_id=999),
            "not opted in": lambda: self.message(ADMIN),
            "bot": lambda: self.bot_message(),
            "webhook": lambda: self.webhook_message(),
            "system": lambda: self.system_message(),
            "left the voice channel": lambda: self.left_message(),
            "empty": lambda: self.message(ALICE, content=""),
            "url only": lambda: self.message(ALICE, content="https://example.com"),
            "spoiler only": lambda: self.message(ALICE, content="||secret||"),
            "bot mention": lambda: self.message(ALICE, content=f"<@{BOT_ID}> hi"),
            "other guild": lambda: self.other_guild_message(),
        }
        for name, build in variants.items():
            with self.subTest(name=name):
                await self.cog.on_message(build())
        # Messages are read in order, so a read sentinel being first proves
        # that none of the ignored ones were queued before it
        await self.cog.on_message(self.message(ALICE, "番兵", message_id=1))
        await self.pump_until_spoken(1)
        self.assertEqual(self.spoken(), ["番兵"])

    def bot_message(self) -> mock.Mock:
        message = self.message(ALICE)
        message.author.bot = True
        return message

    def webhook_message(self) -> mock.Mock:
        message = self.message(ALICE)
        message.webhook_id = 5
        return message

    def system_message(self) -> mock.Mock:
        message = self.message(ALICE)
        message.type = discord.MessageType.pins_add
        return message

    def left_message(self) -> mock.Mock:
        message = self.message(ALICE)
        message.author.voice = SimpleNamespace(channel=self.channels[CHANNEL_B])
        return message

    def other_guild_message(self) -> mock.Mock:
        message = self.message(ALICE)
        message.guild.id = 1
        return message

    async def test_reply_ping_without_bot_mention_is_read(self) -> None:
        message = self.message(ALICE, content="返信です")
        message.type = discord.MessageType.reply
        message.mentions = [self.bot.user]
        await self.cog.on_message(message)
        await wait_until(lambda: self.client.synthesize.call_count == 1)
        self.assertEqual(self.spoken(), ["返信です"])

    async def test_full_queue_drops_new_messages_and_logs_no_body(self) -> None:
        await self.cog.on_message(self.message(ALICE, "先頭", message_id=0))
        await wait_until(lambda: self.client.synthesize.call_count == 1)
        for index in range(MAX_QUEUE_SIZE):
            await self.cog.on_message(
                self.message(ALICE, f"投稿{index}", message_id=index)
            )
        with self.assertLogs("ctfbot", "WARNING") as logs:
            await self.cog.on_message(self.message(ALICE, "溢れ", message_id=99))
        self.assertNotIn("溢れ", "\n".join(logs.output))
        self.release.set()
        await self.pump_until_spoken(MAX_QUEUE_SIZE + 1)
        # Had the overflowing post been queued, it would precede the sentinel
        await self.cog.on_message(self.message(ALICE, "番兵", message_id=100))
        await self.pump_until_spoken(MAX_QUEUE_SIZE + 2)
        self.assertEqual(
            self.spoken(),
            ["先頭"] + [f"投稿{index}" for index in range(MAX_QUEUE_SIZE)] + ["番兵"],
        )


class PlaybackTest(TTSTestCase):
    async def test_item_is_played_from_memory_pipe(self) -> None:
        await self.join(ALICE)
        await self.cog.on_message(self.message(ALICE))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        source_args = self.ffmpeg.call_args
        self.assertTrue(source_args.kwargs["pipe"])
        self.assertEqual(source_args.args[0].read(), b"RIFFdata")
        self.voice_client.finish()

    async def test_next_item_waits_for_playback_to_finish(self) -> None:
        await self.join(ALICE)
        await self.cog.on_message(self.message(ALICE, "一つ目", message_id=1))
        await self.cog.on_message(self.message(ALICE, "二つ目", message_id=2))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        # The worker is parked on the first playback, so it has not started
        # the second item
        self.assertEqual(self.spoken(), ["一つ目"])
        self.voice_client.finish()
        await wait_until(lambda: self.voice_client.play_calls == 2)
        self.assertEqual(self.spoken(), ["一つ目", "二つ目"])
        self.voice_client.finish()

    async def test_synthesis_failure_skips_only_that_item(self) -> None:
        self.client.synthesize.side_effect = [ExternalAPIError("down"), b"RIFFsecond"]
        await self.join(ALICE)
        await self.cog.on_message(self.message(ALICE, "失敗", message_id=1))
        await self.cog.on_message(self.message(ALICE, "成功", message_id=2))
        with self.assertLogs("ctfbot", "WARNING"):
            await wait_until(lambda: self.voice_client.play_calls == 1)
        self.assertEqual(self.spoken(), ["失敗", "成功"])
        self.assertEqual(self.played_audio(), [b"RIFFsecond"])
        self.voice_client.finish()

    async def test_failure_logs_do_not_contain_the_post_body(self) -> None:
        self.client.synthesize.side_effect = [ExternalAPIError("down"), b"RIFFdata"]
        await self.join(ALICE)
        with self.assertLogs("ctfbot", "WARNING") as logs:
            await self.cog.on_message(self.message(ALICE, "合成失敗", message_id=1))
            await wait_until(lambda: self.client.synthesize.call_count == 1)
            self.voice_client.play_error = discord.ClientException("reconnecting")
            await self.cog.on_message(self.message(ALICE, "再生失敗", message_id=2))
            await wait_until(lambda: self.ffmpeg.return_value.cleanup.call_count == 1)
        output = "\n".join(logs.output)
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn("合成失敗", output)
        self.assertNotIn("再生失敗", output)

    async def test_after_called_twice_is_harmless(self) -> None:
        await self.join(ALICE)
        await self.cog.on_message(self.message(ALICE))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        after = self.voice_client.after
        assert after is not None
        with self.assertNoLogs("asyncio"):
            after(None)
            after(None)
            # The worker must still be alive and take the next post
            await self.cog.on_message(self.message(ALICE, "次", message_id=2))
            await wait_until(lambda: self.voice_client.play_calls == 2)
        self.assertEqual(self.spoken(), ["こんにちは", "次"])
        self.voice_client.finish()

    async def test_play_client_exception_moves_to_next_item(self) -> None:
        await self.join(ALICE)
        self.voice_client.play_error = discord.ClientException("reconnecting")
        await self.cog.on_message(self.message(ALICE, "失敗", message_id=1))
        # The failed source is cleaned up once the item has been given up on
        await wait_until(lambda: self.ffmpeg.return_value.cleanup.call_count == 1)
        self.voice_client.play_error = None
        await self.cog.on_message(self.message(ALICE, "成功", message_id=2))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        self.assertEqual(self.spoken(), ["失敗", "成功"])
        self.voice_client.finish()

    async def test_opus_not_loaded_ends_the_session(self) -> None:
        await self.join(ALICE)
        self.voice_client.play_error = discord.opus.OpusNotLoaded()
        await self.cog.on_message(self.message(ALICE))
        await wait_until(lambda: self.cog.session is None)
        self.voice_client.disconnect.assert_awaited_once_with(force=True)

    async def test_disconnect_during_synthesis_discards_the_old_item(self) -> None:
        release = threading.Event()
        started = threading.Event()

        def slow(text: str, speaker_id: int) -> bytes:
            started.set()
            release.wait(2)
            return b"RIFF" + text.encode()

        self.client.synthesize.side_effect = slow
        await self.join(ALICE)
        await self.cog.on_message(self.message(ALICE, "古い", message_id=1))
        await wait_until(started.is_set)
        await self.run_command(self.cog.leave, self.interaction(ALICE))
        self.assertIsNone(self.cog.session)

        new_client = FakeVoiceClient()
        self.channels[CHANNEL_A].connect.return_value = new_client
        await self.join(ALICE)
        release.set()
        await self.cog.on_message(self.message(ALICE, "新しい", message_id=2))
        await wait_until(lambda: new_client.play_calls == 1)
        # The old post finished synthesizing first but never reached playback
        self.assertEqual(self.played_audio(), [b"RIFF" + "新しい".encode()])
        self.assertEqual(self.voice_client.play_calls, 0)
        new_client.finish()


class ControlTest(TTSTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.release = threading.Event()
        self.client.synthesize.side_effect = lambda text, speaker_id: (
            self.release.wait(2) and b"RIFFdata"
        )

    async def asyncTearDown(self) -> None:
        self.release.set()
        await super().asyncTearDown()

    async def test_skip_and_stop_require_a_session_and_permission(self) -> None:
        for command in (self.cog.skip, self.cog.stop):
            reply = await self.run_command(command, self.interaction(ALICE))
            self.assertEqual(reply, "読み上げは開始されていません。")
        await self.join(ALICE)
        reply = await self.run_command(self.cog.skip, self.interaction(BOB))
        self.assertIn("対象の人か、sudoer ロールかサーバー管理権限", reply)
        reply = await self.run_command(self.cog.stop, self.interaction(BOB))
        self.assertIn("対象の人か、サーバー管理権限", reply)

    async def test_sudoer_without_sudo_cannot_stop(self) -> None:
        await self.join(ALICE)
        reply = await self.run_command(
            self.cog.stop, self.interaction(SUDOER, None, sudoer=True)
        )
        self.assertIn("対象の人か、サーバー管理権限", reply)

    async def test_sudoer_can_skip_without_opting_in(self) -> None:
        self.client.synthesize.side_effect = None
        self.client.synthesize.return_value = b"RIFFdata"
        await self.join(ALICE)
        await self.cog.on_message(self.message(ALICE))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        reply = await self.run_command(
            self.cog.skip, self.interaction(SUDOER, None, sudoer=True)
        )
        self.assertIn("スキップ", reply)
        self.assertFalse(self.voice_client.playing)

    async def test_skip_stops_current_playback(self) -> None:
        self.client.synthesize.side_effect = None
        self.client.synthesize.return_value = b"RIFFdata"
        await self.join(ALICE)
        reply = await self.run_command(self.cog.skip, self.interaction(ALICE))
        self.assertEqual(reply, "再生中の読み上げはありません。")
        await self.cog.on_message(self.message(ALICE))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        reply = await self.run_command(
            self.cog.skip, self.interaction(ADMIN, manage=True)
        )
        self.assertIn("スキップ", reply)
        self.assertFalse(self.voice_client.playing)

    async def test_stop_clears_queue_keeps_connection(self) -> None:
        self.client.synthesize.side_effect = lambda text, speaker_id: (
            self.release.wait(2) and b"RIFF" + text.encode()
        )
        await self.join(ALICE)
        for index in range(3):
            await self.cog.on_message(
                self.message(ALICE, f"投稿{index}", message_id=index)
            )
        await wait_until(lambda: self.client.synthesize.call_count == 1)
        reply = await self.run_command(self.cog.stop, self.interaction(ALICE))
        self.assertIn("停止", reply)
        self.voice_client.disconnect.assert_not_awaited()
        self.assertIsNotNone(self.cog.session)
        self.release.set()
        await self.cog.on_message(self.message(ALICE, "停止後", message_id=10))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        # Neither the in-flight post nor the queued ones were played or spoken
        self.assertEqual(self.played_audio(), [b"RIFF" + "停止後".encode()])
        self.assertEqual(self.spoken(), ["投稿0", "停止後"])
        self.voice_client.finish()


class LifecycleTest(TTSTestCase):
    async def test_leaving_the_channel_removes_opt_in_and_leaves_after_grace(
        self,
    ) -> None:
        await self.join(ALICE)
        await self.join(BOB)
        self.voice_of[ALICE] = self.channels[CHANNEL_B]
        await self.cog.on_voice_state_update(
            self.member(ALICE), self.voice_state(CHANNEL_A), self.voice_state(CHANNEL_B)
        )
        assert self.cog.session is not None
        self.assertEqual(set(self.cog.session.opted_in), {BOB})
        self.voice_client.disconnect.assert_not_awaited()

        # Re-entering does not restore the opt-in
        self.voice_of[ALICE] = self.channels[CHANNEL_A]
        await self.cog.on_voice_state_update(
            self.member(ALICE), self.voice_state(CHANNEL_B), self.voice_state(CHANNEL_A)
        )
        self.assertEqual(set(self.cog.session.opted_in), {BOB})

        await self.cog.on_voice_state_update(
            self.member(BOB), self.voice_state(CHANNEL_A), self.voice_state(None)
        )
        self.voice_client.disconnect.assert_not_awaited()
        await wait_until(lambda: self.cog.session is None)
        self.voice_client.disconnect.assert_awaited_once_with(force=True)

    async def test_join_during_grace_cancels_the_pending_leave(self) -> None:
        await self.join(ALICE)
        await self.cog.on_voice_state_update(
            self.member(ALICE), self.voice_state(CHANNEL_A), self.voice_state(None)
        )
        self.voice_of[BOB] = self.channels[CHANNEL_A]
        await self.join(BOB)
        await asyncio.sleep(self.grace_seconds * 3)
        self.assertIsNotNone(self.cog.session)
        self.voice_client.disconnect.assert_not_awaited()
        await self.cog.on_message(self.message(BOB, "続行", message_id=1))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        self.assertEqual(self.spoken(), ["続行"])
        self.voice_client.finish()

    async def test_bot_moved_to_another_channel_discards_state(self) -> None:
        await self.join(ALICE)
        await self.cog.on_voice_state_update(
            self.member(BOT_ID),
            self.voice_state(CHANNEL_A),
            self.voice_state(CHANNEL_B),
        )
        self.assertIsNone(self.cog.session)
        self.voice_client.disconnect.assert_awaited_once_with(force=True)

    async def test_external_disconnect_discards_state_without_reconnecting(
        self,
    ) -> None:
        await self.join(ALICE)
        await self.cog.on_voice_state_update(
            self.member(BOT_ID), self.voice_state(CHANNEL_A), self.voice_state(None)
        )
        self.assertIsNone(self.cog.session)
        self.channels[CHANNEL_A].connect.assert_awaited_once()

    async def test_bot_state_change_in_the_same_channel_is_ignored(self) -> None:
        await self.join(ALICE)
        await self.cog.on_voice_state_update(
            self.member(BOT_ID),
            self.voice_state(CHANNEL_A),
            self.voice_state(CHANNEL_A),
        )
        self.assertIsNotNone(self.cog.session)

    async def test_unload_disconnects(self) -> None:
        await self.join(ALICE)
        await self.cog.cog_unload()
        self.assertIsNone(self.cog.session)
        self.voice_client.disconnect.assert_awaited_once_with(force=True)


class VoiceTestCase(TTSTestCase):
    async def vset(
        self, user_id: int, query: str, channel_id: int | None = CHANNEL_A
    ) -> str:
        interaction = self.interaction(user_id, channel_id)
        await cast(Any, self.cog.voice_set).callback(self.cog, interaction, query)
        return self.reply(interaction)

    async def vshow(self, user_id: int) -> str:
        interaction = self.interaction(user_id, CHANNEL_A)
        return await self.run_command(self.cog.voice_show, interaction)

    async def vreset(self, user_id: int) -> str:
        interaction = self.interaction(user_id, CHANNEL_A)
        return await self.run_command(self.cog.voice_reset, interaction)

    def session_voice(self, user_id: int) -> int:
        assert self.cog.session is not None
        return self.cog.session.voices[user_id]

    def saved(self, user_id: int) -> int | None:
        return self.db.find_tts_voice(user_id)

    def save(self, user_id: int, speaker_id: int) -> None:
        self.db.upsert_tts_voice(user_id, speaker_id, 0)


class MembersTest(VoiceTestCase):
    async def members(self, user_id: int = ALICE, channel_id: int | None = CHANNEL_A):
        interaction = self.interaction(user_id, channel_id)
        reply = await self.run_command(self.cog.members, interaction)
        return interaction, reply

    def seed(self, count: int) -> None:
        assert self.cog.session is not None
        for user_id in range(100, 100 + count):
            self.voice_of[user_id] = self.channels[CHANNEL_A]
            self.cog.session.voices[user_id] = 3

    async def test_without_session(self) -> None:
        _, reply = await self.members()
        self.assertEqual(reply, "読み上げは開始されていません。")

    async def test_no_participants_during_grace(self) -> None:
        self.cog.grace_seconds = 10
        await self.join(ALICE)
        assert self.cog.session is not None
        self.cog.session.voices.clear()
        _, reply = await self.members()
        self.assertIn("参加者はいません", reply)
        self.assertIn(f"<#{CHANNEL_A}>", reply)

    async def test_lists_in_join_order_and_marks_the_caller(self) -> None:
        for user in (ALICE, BOB, CAROL):
            await self.join(user)
        _, reply = await self.members(BOB)
        lines = reply.split("\n")
        self.assertEqual(lines[0], f"🔊 <#{CHANNEL_A}> の読み上げ参加者（3 人）")
        expected = [
            f"- user{user}{'（あなた）' if user == BOB else ''}: "
            f"キャラ{self.session_voice(user)}（ノーマル）"
            for user in (ALICE, BOB, CAROL)
        ]
        self.assertEqual(lines[1:], expected)

    async def test_rejoin_moves_to_the_end_and_voice_change_keeps_order(self) -> None:
        for user in (ALICE, BOB, CAROL):
            await self.join(user)
        await self.run_command(self.cog.leave, self.interaction(BOB))
        await self.join(BOB)
        assert self.cog.session is not None
        new = next(v for v in POOL if v not in self.cog.session.voices.values())
        await self.vset(ALICE, str(new))
        _, reply = await self.members()
        names = [line.split(":")[0] for line in reply.split("\n")[1:]]
        self.assertEqual(names, ["- user1（あなた）", f"- user{CAROL}", f"- user{BOB}"])
        self.assertIn(f"- user1（あなた）: キャラ{new}（ノーマル）", reply)

    async def test_caller_need_not_be_in_vc_or_opted_in(self) -> None:
        await self.join(ALICE)
        _, reply = await self.members(ADMIN, None)
        self.assertIn("（1 人）", reply)
        self.assertNotIn("あなた", reply)

    async def test_unknown_member(self) -> None:
        await self.join(ALICE)
        await self.join(BOB)
        del self.voice_of[BOB]
        _, reply = await self.members()
        self.assertIn(f"- 不明なメンバー: キャラ{self.session_voice(BOB)}", reply)

    async def test_display_name_is_escaped(self) -> None:
        await self.join(ALICE)
        self.names[ALICE] = "a*b_c"
        _, reply = await self.members()
        self.assertIn(r"a\*b\_c", reply)

    async def test_without_catalog_shows_ids_and_no_credit(self) -> None:
        await self.join(ALICE)
        self.cog.catalog = None
        _, reply = await self.members()
        self.assertIn(f"ID {self.session_voice(ALICE)}", reply)
        self.assertNotIn("VOICEVOX:", reply)

    async def test_more_than_twenty_members_are_summarized(self) -> None:
        await self.join(ALICE)
        self.seed(20)
        _, reply = await self.members()
        lines = reply.split("\n")
        self.assertIn("（21 人）", lines[0])
        self.assertEqual(len(lines), 1 + 20 + 1)
        self.assertEqual(lines[-1], "他 1 人")

    async def test_long_lines_are_cut_within_the_message_limit(self) -> None:
        await self.join(ALICE)
        self.seed(19)
        self.cog.catalog = (Voice(3, "あ" * 150, "ノーマル"),)
        _, reply = await self.members()
        lines = reply.split("\n")
        self.assertLessEqual(len(reply), 1900)
        shown = len(lines) - 2
        self.assertLess(shown, 20)
        self.assertEqual(lines[-1], f"他 {20 - shown} 人")

    async def test_ephemeral_without_defer(self) -> None:
        await self.join(ALICE)
        interaction, _ = await self.members()
        interaction.response.defer.assert_not_awaited()
        self.assertTrue(
            interaction.response.send_message.await_args.kwargs["ephemeral"]
        )

    async def test_does_not_wait_for_the_lock(self) -> None:
        await self.join(ALICE)
        async with self.cog.lock:
            async with asyncio.timeout(1):
                _, reply = await self.members()
        self.assertIn("（1 人）", reply)


class VoiceAssignmentTest(VoiceTestCase):
    async def test_post_is_synthesized_as_body_only_with_the_authors_voice(
        self,
    ) -> None:
        await self.join(ALICE)
        await self.join(BOB)
        await self.cog.on_message(self.message(BOB, "こんにちは"))
        await wait_until(lambda: self.client.synthesize.call_count == 1)
        self.assertEqual(
            self.client.synthesize.call_args.args,
            ("こんにちは", self.session_voice(BOB)),
        )
        self.voice_client.finish()

    async def test_participants_get_distinct_voices_until_the_pool_runs_out(
        self,
    ) -> None:
        users = (ALICE, BOB, CAROL, ADMIN, DAVE)
        for user in users:
            await self.join(user)
        voices = {self.session_voice(user) for user in users}
        self.assertEqual(voices, set(POOL))

    async def test_simultaneous_joins_do_not_share_a_voice(self) -> None:
        await asyncio.gather(self.join(ALICE), self.join(BOB))
        self.assertNotEqual(self.session_voice(ALICE), self.session_voice(BOB))

    async def test_join_reply_shows_the_voice_with_credit(self) -> None:
        reply = await self.join(ALICE)
        voice = self.session_voice(ALICE)
        self.assertIn(f"声: キャラ{voice}（ノーマル）（VOICEVOX:キャラ{voice}）", reply)

    async def test_saved_voice_is_used(self) -> None:
        self.save(ALICE, 11)
        reply = await self.join(ALICE)
        self.assertEqual(self.session_voice(ALICE), 11)
        self.assertIn("キャラ11", reply)

    async def test_saved_voice_in_use_goes_to_the_earlier_participant(self) -> None:
        await self.join(ALICE)
        taken = self.session_voice(ALICE)
        self.save(BOB, taken)
        reply = await self.join(BOB)
        self.assertEqual(self.session_voice(ALICE), taken)
        self.assertNotEqual(self.session_voice(BOB), taken)
        self.assertIn(self.session_voice(BOB), POOL)
        self.assertIn("使用中", reply)

    async def test_saved_voice_is_kept_as_duplicate_when_the_pool_is_full(
        self,
    ) -> None:
        for user in (ALICE, BOB, CAROL, DAVE, EVE):
            await self.join(user)
        taken = self.session_voice(ALICE)
        self.save(ADMIN, taken)
        await self.join(ADMIN)
        self.assertEqual(self.session_voice(ADMIN), taken)

    async def test_saved_voice_missing_from_catalog_falls_back_and_keeps_the_row(
        self,
    ) -> None:
        # With none of the pool in the catalog the pool is used as is, so a
        # pool ID can still be absent from the catalog
        self.client.fetch_voices.return_value = (Voice(50, "他", "ノーマル"),)
        self.save(ALICE, 11)
        with self.assertLogs("ctfbot", "ERROR"):
            reply = await self.join(ALICE)
        self.assertIn(self.session_voice(ALICE), POOL)
        self.assertIn("設定した声（ID 11）が見つからないため", reply)
        self.assertEqual(self.saved(ALICE), 11)

    async def test_saved_voice_outside_pool_falls_back_and_keeps_the_row(
        self,
    ) -> None:
        self.save(ALICE, 4)
        reply = await self.join(ALICE)
        self.assertIn(self.session_voice(ALICE), POOL)
        self.assertIn("ID 4", reply)
        self.assertEqual(self.saved(ALICE), 4)

    async def test_preference_read_failure_does_not_block_join(self) -> None:
        with (
            mock.patch.object(self.db, "find_tts_voice", side_effect=RepositoryError),
            self.assertLogs("ctfbot", "ERROR"),
        ):
            reply = await self.join(ALICE)
        self.assertIn("開始しました", reply)
        self.assertIn(self.session_voice(ALICE), POOL)

    async def test_voice_is_kept_while_others_leave_and_after_rejoining(self) -> None:
        await self.join(ALICE)
        await self.join(BOB)
        alice = self.session_voice(ALICE)
        await self.run_command(self.cog.leave, self.interaction(BOB))
        self.assertEqual(self.session_voice(ALICE), alice)
        await self.run_command(self.cog.leave, self.interaction(ALICE, manage=False))
        await self.join(ALICE)
        self.assertEqual(self.session_voice(ALICE), alice)

    async def test_rejoining_while_opted_in_keeps_the_voice(self) -> None:
        await self.join(ALICE)
        voice = self.session_voice(ALICE)
        self.save(ALICE, 11)
        await self.join(ALICE)
        self.assertEqual(self.session_voice(ALICE), voice)

    async def test_leaving_the_channel_releases_the_voice(self) -> None:
        await self.join(ALICE)
        await self.join(BOB)
        self.voice_of[ALICE] = self.channels[CHANNEL_B]
        await self.cog.on_voice_state_update(
            self.member(ALICE), self.voice_state(CHANNEL_A), self.voice_state(CHANNEL_B)
        )
        reply = await self.run_command(self.cog.members, self.interaction(BOB))
        self.assertIn("（1 人）", reply)
        self.assertNotIn("user1:", reply)


class VoiceSetTest(VoiceTestCase):
    async def test_set_saves_without_a_session(self) -> None:
        reply = await self.vset(ALICE, "11", None)
        self.assertIn("キャラ11（ノーマル）（VOICEVOX:キャラ11） に設定しました", reply)
        self.assertNotIn("現在の読み上げ", reply)
        self.assertEqual(self.saved(ALICE), 11)

    async def test_set_accepts_an_exact_label(self) -> None:
        await self.vset(ALICE, "キャラ８（ノーマル）", None)
        self.assertEqual(self.saved(ALICE), 8)

    async def test_set_applies_immediately_but_queued_posts_keep_the_old_voice(
        self,
    ) -> None:
        release = threading.Event()
        used: list[int] = []

        def synth(text: str, speaker_id: int) -> bytes:
            used.append(speaker_id)
            release.wait(2)
            return b"RIFFdata"

        self.client.synthesize.side_effect = synth
        await self.join(ALICE)
        old = self.session_voice(ALICE)
        new = 11
        await self.cog.on_message(self.message(ALICE, message_id=1))
        await self.cog.on_message(self.message(ALICE, message_id=2))
        reply = await self.vset(ALICE, str(new))
        self.assertIn("現在の読み上げにも反映しました", reply)
        self.assertEqual(self.session_voice(ALICE), new)
        await self.cog.on_message(self.message(ALICE, message_id=3))
        release.set()
        async with asyncio.timeout(2):
            while len(used) < 3:
                if self.voice_client.playing:
                    self.voice_client.finish()
                await asyncio.sleep(0.005)
        self.assertEqual(used, [old, old, new])

    async def test_set_to_a_voice_in_use_saves_but_keeps_the_session_voice(
        self,
    ) -> None:
        await self.join(ALICE)
        await self.join(BOB)
        bob = self.session_voice(BOB)
        taken = self.session_voice(ALICE)
        reply = await self.vset(BOB, str(taken))
        self.assertIn("使用中", reply)
        self.assertIn(f"キャラ{bob}", reply)
        self.assertEqual(self.saved(BOB), taken)
        self.assertEqual(self.session_voice(BOB), bob)

    async def test_unknown_input_is_not_saved(self) -> None:
        for query in ("存在しない", "999"):
            with self.subTest(query=query):
                reply = await self.vset(ALICE, query, None)
                self.assertEqual(reply, "声が見つかりません。候補から選んでください。")
                self.assertIsNone(self.saved(ALICE))

    async def test_voice_outside_pool_is_not_saved(self) -> None:
        self.cog.catalog = (*VOICES, Voice(4, "キャラ4", "ノーマル"))
        self.cog.catalog_fetched_at = self.cog.clock()
        reply = await self.vset(ALICE, "4", None)
        self.assertEqual(reply, "声が見つかりません。候補から選んでください。")
        self.assertIsNone(self.saved(ALICE))

    async def test_unknown_id_triggers_one_forced_refresh(self) -> None:
        await self.vset(ALICE, "999", None)
        self.assertEqual(self.client.fetch_voices.call_count, 2)

    async def test_catalog_failure_is_not_saved(self) -> None:
        self.client.fetch_voices.side_effect = ExternalAPIError("down")
        with self.assertLogs("ctfbot", "WARNING"):
            reply = await self.vset(ALICE, "3", None)
        self.assertEqual(reply, "声の一覧を取得できませんでした。")
        self.assertIsNone(self.saved(ALICE))

    async def test_write_failure_changes_neither_db_nor_session(self) -> None:
        await self.join(ALICE)
        before = self.session_voice(ALICE)
        with (
            mock.patch.object(self.db, "upsert_tts_voice", side_effect=RepositoryError),
            self.assertLogs("ctfbot", "ERROR"),
        ):
            reply = await self.vset(ALICE, "11")
        self.assertEqual(reply, "声の設定を保存できませんでした。")
        self.assertIsNone(self.saved(ALICE))
        self.assertEqual(self.session_voice(ALICE), before)


class VoiceConcurrencyTest(VoiceTestCase):
    def block_first_write(self) -> tuple[threading.Event, threading.Event, list[int]]:
        entered, release = threading.Event(), threading.Event()
        writes: list[int] = []
        real = self.db.upsert_tts_voice

        def upsert(user_id: int, speaker_id: int, updated_at_unix: int) -> None:
            writes.append(speaker_id)
            if len(writes) == 1:
                entered.set()
                release.wait(2)
            real(user_id, speaker_id, updated_at_unix)

        patcher = mock.patch.object(self.db, "upsert_tts_voice", side_effect=upsert)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(release.set)
        return entered, release, writes

    async def test_concurrent_sets_leave_db_and_session_in_agreement(self) -> None:
        await self.join(ALICE)
        entered, release, writes = self.block_first_write()
        first = asyncio.create_task(self.vset(ALICE, "11"))
        await wait_until(entered.is_set)
        second = asyncio.create_task(self.vset(ALICE, "1"))
        await asyncio.sleep(0.05)
        self.assertEqual(writes, [11])
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual(writes, [11, 1])
        self.assertEqual(self.saved(ALICE), self.session_voice(ALICE))
        self.assertEqual(self.session_voice(ALICE), 1)

    async def test_reset_after_a_blocked_set_wins_in_both_places(self) -> None:
        await self.join(ALICE)
        entered, release, _ = self.block_first_write()
        first = asyncio.create_task(self.vset(ALICE, "11"))
        await wait_until(entered.is_set)
        second = asyncio.create_task(self.vreset(ALICE))
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(first, second)
        self.assertIsNone(self.saved(ALICE))
        self.assertIn(self.session_voice(ALICE), POOL)

    async def test_set_waiting_for_join_applies_to_the_new_session(self) -> None:
        connecting = asyncio.Event()

        async def slow_connect(**_: object) -> FakeVoiceClient:
            connecting.set()
            await asyncio.sleep(0.05)
            return self.voice_client

        self.channels[CHANNEL_A].connect.side_effect = slow_connect
        joined = asyncio.create_task(self.join(ALICE))
        await connecting.wait()
        await self.vset(ALICE, "11")
        await joined
        self.assertEqual(self.session_voice(ALICE), 11)
        self.assertEqual(self.saved(ALICE), 11)

    async def test_catalog_fetch_does_not_hold_the_session_lock(self) -> None:
        await self.join(ALICE)
        release = threading.Event()
        started = threading.Event()

        def slow_fetch() -> tuple[Voice, ...]:
            started.set()
            release.wait(2)
            return VOICES

        self.addCleanup(release.set)
        self.client.fetch_voices.side_effect = slow_fetch
        pending = asyncio.create_task(self.vset(BOB, "999", None))
        await wait_until(started.is_set)
        async with asyncio.timeout(1):
            await self.join(CAROL)
        self.assertIn(self.session_voice(CAROL), POOL)
        release.set()
        await pending


class VoiceResetShowTest(VoiceTestCase):
    async def test_reset_returns_to_auto_and_applies_immediately(self) -> None:
        self.save(ALICE, 11)
        await self.join(ALICE)
        self.assertEqual(self.session_voice(ALICE), 11)
        reply = await self.vreset(ALICE)
        self.assertIn("自動に戻しました", reply)
        self.assertIsNone(self.saved(ALICE))
        self.assertIn(self.session_voice(ALICE), POOL)
        self.assertIn(f"キャラ{self.session_voice(ALICE)}", reply)

    async def test_reset_without_preference(self) -> None:
        self.assertEqual(await self.vreset(ALICE), "声は既に自動です。")

    async def test_reset_failure(self) -> None:
        with (
            mock.patch.object(self.db, "delete_tts_voice", side_effect=RepositoryError),
            self.assertLogs("ctfbot", "ERROR"),
        ):
            reply = await self.vreset(ALICE)
        self.assertEqual(reply, "声の設定を戻せませんでした。")

    async def test_show_auto_and_saved(self) -> None:
        self.assertIn("自動（通常は", await self.vshow(ALICE))
        self.save(ALICE, 11)
        reply = await self.vshow(ALICE)
        self.assertIn("声の設定: キャラ11（ノーマル）（VOICEVOX:キャラ11）", reply)
        self.assertNotIn("現在の読み上げ", reply)

    async def test_show_fetches_the_catalog_for_labels_and_credit(self) -> None:
        self.save(ALICE, 11)
        reply = await self.vshow(ALICE)
        self.assertIn("声の設定: キャラ11（ノーマル）（VOICEVOX:キャラ11）", reply)

    async def test_show_explains_a_saved_voice_outside_the_pool(self) -> None:
        self.save(ALICE, 4)
        reply = await self.vshow(ALICE)
        self.assertIn("自動", reply)
        self.assertIn("保存されている ID 4", reply)

    async def test_show_explains_a_session_voice_that_differs(self) -> None:
        await self.join(ALICE)
        self.save(BOB, self.session_voice(ALICE))
        await self.join(BOB)
        reply = await self.vshow(BOB)
        self.assertIn("現在の読み上げ", reply)
        self.assertIn("使用中", reply)

    async def test_show_without_catalog_uses_ids(self) -> None:
        self.client.fetch_voices.side_effect = ExternalAPIError("down")
        self.save(ALICE, 11)
        with self.assertLogs("ctfbot", "WARNING"):
            await self.join(ALICE)
        reply = await self.vshow(ALICE)
        self.assertIn("声の設定: ID 11", reply)
        self.assertNotIn("VOICEVOX:", reply)

    async def test_show_read_failure(self) -> None:
        with (
            mock.patch.object(self.db, "find_tts_voice", side_effect=RepositoryError),
            self.assertLogs("ctfbot", "ERROR"),
        ):
            reply = await self.vshow(ALICE)
        self.assertEqual(reply, "声の設定を読み込めませんでした。")


class CatalogTest(VoiceTestCase):
    async def test_concurrent_requests_fetch_the_catalog_once(self) -> None:
        await asyncio.gather(*(self.vshow(ALICE) for _ in range(5)))
        self.assertEqual(self.client.fetch_voices.call_count, 1)

    async def test_failure_backs_off_and_keeps_the_stale_catalog(self) -> None:
        now = [0.0]
        self.cog.clock = lambda: now[0]
        self.save(ALICE, 11)
        await self.vshow(ALICE)
        self.client.fetch_voices.side_effect = ExternalAPIError("down")
        now[0] = CATALOG_TTL_SECONDS + 1
        with self.assertLogs("ctfbot", "WARNING"):
            reply = await self.vshow(ALICE)
        self.assertIn("キャラ11", reply)
        calls = self.client.fetch_voices.call_count
        now[0] += CATALOG_RETRY_SECONDS - 1
        await self.vshow(ALICE)
        self.assertEqual(self.client.fetch_voices.call_count, calls)
        now[0] += 2
        with self.assertLogs("ctfbot", "WARNING"):
            await self.vshow(ALICE)
        self.assertEqual(self.client.fetch_voices.call_count, calls + 1)

    async def test_fresh_catalog_is_reused(self) -> None:
        await self.vshow(ALICE)
        await self.vshow(ALICE)
        self.assertEqual(self.client.fetch_voices.call_count, 1)

    async def test_autocomplete_answers_from_memory_and_starts_a_refresh(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_fetch() -> tuple[Voice, ...]:
            release.wait(2)
            return VOICES

        self.client.fetch_voices.side_effect = slow_fetch
        interaction = self.interaction(ALICE)
        async with asyncio.timeout(1):
            choices = await cast(Any, self.cog).voice_set_autocomplete(interaction, "")
        self.assertEqual(choices, [])
        release.set()
        assert self.cog.catalog_task is not None
        await self.cog.catalog_task
        choices = await cast(Any, self.cog).voice_set_autocomplete(
            interaction, "キャラ1"
        )
        self.assertEqual(
            [(c.name, c.value) for c in choices],
            [("キャラ1（ノーマル）", "1"), ("キャラ11（ノーマル）", "11")],
        )

    async def test_autocomplete_offers_only_normal_styles(self) -> None:
        self.cog.catalog = (
            Voice(1, "ノーマル", "ノーマル"),
            Voice(2, "感情", "あまあま"),
            Voice(3, "English", "Normal"),
        )
        self.cog.catalog_fetched_at = self.cog.clock()
        interaction = self.interaction(ALICE)
        choices = await cast(Any, self.cog).voice_set_autocomplete(interaction, "")
        self.assertEqual(
            [(c.name, c.value) for c in choices],
            [("ノーマル（ノーマル）", "1"), ("English（Normal）", "3")],
        )

    async def test_autocomplete_offers_only_pool_voices(self) -> None:
        self.cog.catalog = (
            Voice(1, "プール内", "ノーマル"),
            Voice(4, "プール外", "ノーマル"),
        )
        self.cog.catalog_fetched_at = self.cog.clock()
        interaction = self.interaction(ALICE)
        choices = await cast(Any, self.cog).voice_set_autocomplete(interaction, "")
        self.assertEqual(
            [(c.name, c.value) for c in choices], [("プール内（ノーマル）", "1")]
        )

    async def test_unload_cancels_the_background_refresh(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        self.client.fetch_voices.side_effect = lambda: release.wait(2)
        await cast(Any, self.cog).voice_set_autocomplete(self.interaction(ALICE), "")
        task = self.cog.catalog_task
        assert task is not None
        await self.cog.cog_unload()
        await asyncio.sleep(0.01)
        self.assertTrue(task.cancelled())


class SetupTest(unittest.IsolatedAsyncioTestCase):
    def bot(self, url: str | None) -> commands.Bot:
        bot = commands.Bot(
            command_prefix=commands.when_mentioned, intents=discord.Intents.default()
        )
        cast(Any, bot).runtime = BotRuntime(
            settings=cast(
                Any,
                SimpleNamespace(
                    guild_id=GUILD_ID,
                    sudoer_role_id=SUDOER_ROLE_ID,
                    bot_channel_id=None,
                    tts_max_chars=200,
                    tts_speed_scale=1.5,
                    tts_voicevox_url=url,
                    tts_speaker_ids=POOL,
                    tts_voicevox_container="voicevox",
                ),
            ),
            db=mock.Mock(),
        )
        return bot

    async def test_disabled_adds_no_cog_and_no_commands(self) -> None:
        bot = self.bot(None)
        await tts_cog.setup(bot)
        self.assertIsNone(bot.get_cog("TTS"))
        self.assertEqual(bot.tree.get_commands(), [])

    async def enable(self) -> tuple[commands.Bot, list[str]]:
        bot = self.bot("http://127.0.0.1:50021")
        process = mock.Mock(returncode=0)
        process.communicate = mock.AsyncMock(return_value=(b"", b""))
        patcher = mock.patch.object(
            podman_module.asyncio, "create_subprocess_exec", return_value=process
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        with (
            mock.patch.object(tts_cog, "check_playback_ready", return_value=True),
            mock.patch.object(
                tts_cog.VoicevoxClient, "fetch_voices", return_value=VOICES
            ),
            self.assertLogs("ctfbot", "ERROR") as logs,
        ):
            await tts_cog.setup(bot)
        self.addAsyncCleanup(bot.remove_cog, "TTS")
        return bot, logs.output

    def read_group(self, bot: commands.Bot) -> app_commands.Group:
        groups = {command.name: command for command in bot.tree.get_commands()}
        self.assertEqual(set(groups), {"read"})
        group = groups["read"]
        assert isinstance(group, app_commands.Group)
        return group

    async def test_enabled_warns_when_message_content_intent_is_missing(self) -> None:
        _, output = await self.enable()
        self.assertIn("Message Content Intent", output[0])

    async def test_enabled_registers_the_read_group_with_help(self) -> None:
        bot, _ = await self.enable()
        self.assertIn("help", self.read_group(bot).extras)

    async def test_read_subcommands_are_registered_with_help(self) -> None:
        bot, _ = await self.enable()
        commands_by_name = {c.name: c for c in self.read_group(bot).commands}
        self.assertEqual(
            set(commands_by_name),
            {"join", "leave", "skip", "stop", "ban", "unban", "members", "voice"},
        )
        for command in commands_by_name.values():
            with self.subTest(command=command.name):
                self.assertIn("help", command.extras)

    async def test_voice_subcommands_are_registered_with_help(self) -> None:
        bot, _ = await self.enable()
        voice_group = next(
            c for c in self.read_group(bot).commands if c.name == "voice"
        )
        assert isinstance(voice_group, app_commands.Group)
        voice_commands = {c.name: c for c in voice_group.commands}
        self.assertEqual(set(voice_commands), {"show", "set", "reset"})
        for command in voice_commands.values():
            with self.subTest(command=command.name):
                self.assertIn("help", command.extras)

    async def test_voice_set_offers_autocomplete(self) -> None:
        bot, _ = await self.enable()
        voice_group = next(
            c for c in self.read_group(bot).commands if c.name == "voice"
        )
        assert isinstance(voice_group, app_commands.Group)
        set_command = next(c for c in voice_group.commands if c.name == "set")
        assert isinstance(set_command, app_commands.Command)
        parameter = set_command.get_parameter("voice")
        assert parameter is not None
        self.assertIsNotNone(parameter.autocomplete)


class OnDemandEngineTest(TTSTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.podman: list[tuple[str, ...]] = []
        self.podman_exit = 0

        async def create(*args: Any, **_: Any) -> Any:
            self.podman.append(tuple(args))
            process = mock.Mock(returncode=self.podman_exit)
            process.communicate = mock.AsyncMock(return_value=(b"", b"no container"))
            return process

        patcher = mock.patch.object(
            podman_module.asyncio, "create_subprocess_exec", side_effect=create
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.check_version.return_value = None
        self.engine = PodmanEngine(self.client.check_version, "voicevox", "VOICEVOX")
        self.cog.engine = self.engine

    async def test_engine_stays_up_during_a_session_and_stops_after_it(self) -> None:
        now = [1000.0]

        async def sleep(seconds: float) -> None:
            now[0] += seconds
            await asyncio.sleep(0)

        self.engine = PodmanEngine(
            self.client.check_version,
            "voicevox",
            "VOICEVOX",
            idle_seconds=300.0,
            clock=lambda: now[0],
            sleep=sleep,
        )
        self.cog.engine = self.engine
        # A catalog fetch before the session starts would run the idle timer
        # while nothing holds the engine yet
        self.cog.catalog = VOICES
        self.cog.catalog_fetched_at = self.cog.clock()
        await self.join(ALICE)
        await self.cog.on_message(self.message(ALICE))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        self.voice_client.finish()
        task = self.engine.idle_task
        assert task is not None
        # The idle timer runs to its end at once; it must not stop the engine
        await asyncio.wait({task})
        self.assertNotIn(("podman", "stop", "voicevox"), self.podman)

        await self.run_command(self.cog.leave, self.interaction(ALICE))
        await wait_until(lambda: ("podman", "stop", "voicevox") in self.podman)

    async def test_synthesis_starts_the_engine_first(self) -> None:
        await self.join(ALICE)
        await self.cog.on_message(self.message(ALICE))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        self.assertEqual(self.podman, [("podman", "start", "voicevox")])
        self.voice_client.finish()

    async def test_start_failure_skips_the_post_and_keeps_the_queue_going(self) -> None:
        # The first synthesis failing means the engine was stopped from outside
        self.client.synthesize.side_effect = [ExternalAPIError("gone"), b"RIFFdata"]
        await self.join(ALICE)
        with self.assertLogs("ctfbot", "WARNING"):
            await self.cog.on_message(self.message(ALICE, "一つ目", message_id=1))
            await wait_until(lambda: self.client.synthesize.call_count == 1)
            self.podman.clear()
            self.podman_exit = 1
            await self.cog.on_message(self.message(ALICE, "二つ目", message_id=2))
            await wait_until(lambda: len(self.podman) == 1)
        self.podman_exit = 0
        await self.cog.on_message(self.message(ALICE, "三つ目", message_id=3))
        await wait_until(lambda: self.voice_client.play_calls == 1)
        # The post whose start failed never reached synthesis
        self.assertEqual(self.spoken(), ["一つ目", "三つ目"])
        self.voice_client.finish()

    async def test_load_does_not_start_the_engine_and_unload_stops_it(self) -> None:
        await self.cog.cog_load()
        await asyncio.sleep(0.02)
        self.client.fetch_voices.assert_not_called()
        self.assertEqual(self.podman, [])
        await self.cog.cog_unload()
        self.assertEqual(self.podman, [("podman", "stop", "voicevox")])
