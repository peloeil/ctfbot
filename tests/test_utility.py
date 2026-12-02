import unittest
from typing import Any, cast
from unittest import mock

import discord
from discord import app_commands

from ctfbot.features.utility import UtilityCommands
from ctfbot.helpers import MAX_MESSAGE_CONTENT_LENGTH


async def _noop(interaction: discord.Interaction) -> None:
    return None


def make_command(name: str, description: str) -> app_commands.Command:
    return app_commands.Command(name=name, description=description, callback=_noop)


class UtilityCommandsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bot = mock.Mock()
        self.cog = UtilityCommands(self.bot)
        self.interaction = mock.Mock(spec=discord.Interaction)
        self.interaction.guild = mock.Mock(spec=discord.Guild)
        self.interaction.response = mock.Mock()
        self.interaction.response.is_done.return_value = False

        async def send_message(*args: Any, **kwargs: Any) -> None:
            self.interaction.response.is_done.return_value = True

        self.interaction.response.send_message = mock.AsyncMock(
            side_effect=send_message
        )
        self.interaction.followup = mock.Mock()
        self.interaction.followup.send = mock.AsyncMock()

    async def invoke_help(self, command: str | None = None) -> None:
        callback = cast(Any, self.cog.help_command.callback)
        await callback(self.cog, self.interaction, command)

    async def invoke_roll(self, notation: str) -> None:
        callback = cast(Any, self.cog.roll.callback)
        await callback(self.cog, self.interaction, notation)

    async def invoke_perms(
        self,
        channel: discord.TextChannel | None = None,
        role: discord.Role | None = None,
    ) -> None:
        callback = cast(Any, self.cog.perms_check.callback)
        await callback(self.cog, self.interaction, channel, role)

    @mock.patch("ctfbot.features.utility.random.randint", side_effect=[2, 5, 1])
    async def test_roll_rolls_ndm_and_reports_total(self, randint: mock.Mock) -> None:
        await self.invoke_roll("3d6")

        self.assertEqual(randint.call_args_list, [mock.call(1, 6)] * 3)
        args, kwargs = self.interaction.response.send_message.await_args
        self.assertEqual(args[0], "🎲 3d6: 2, 5, 1\n合計: 8")
        self.assertFalse(kwargs["ephemeral"])

    async def test_roll_rejects_invalid_notation(self) -> None:
        await self.invoke_roll("3x6")

        args, kwargs = self.interaction.response.send_message.await_args
        self.assertEqual(args[0], "NdM 形式で指定してください (例: 3d6)。")
        self.assertTrue(kwargs["ephemeral"])

    async def test_roll_rejects_values_over_100(self) -> None:
        await self.invoke_roll("101d6")

        args, kwargs = self.interaction.response.send_message.await_args
        self.assertEqual(args[0], "ダイスの個数と面数は 1〜100 で指定してください。")
        self.assertTrue(kwargs["ephemeral"])

    async def test_help_lists_guild_commands_sorted(self) -> None:
        group = app_commands.Group(name="alpaca", description="AlpacaHack コマンド")
        group.add_command(make_command("add", "ユーザー登録"))
        self.bot.tree.get_commands.return_value = [
            make_command("perms", "権限表示"),
            group,
        ]

        await self.invoke_help()

        self.bot.tree.get_commands.assert_called_once_with(guild=self.interaction.guild)
        args, kwargs = self.interaction.response.send_message.await_args
        self.assertEqual(args[0], "/alpaca add — ユーザー登録\n/perms — 権限表示")
        self.assertTrue(kwargs["ephemeral"])
        allowed = kwargs["allowed_mentions"]
        self.assertFalse(allowed.everyone)
        self.assertFalse(allowed.users)
        self.assertFalse(allowed.roles)
        self.assertFalse(allowed.replied_user)

    async def test_help_list_over_message_limit_is_sent_in_several_messages(
        self,
    ) -> None:
        self.bot.tree.get_commands.return_value = [
            make_command(f"cmd{index:02}", "説明" * 30) for index in range(40)
        ]

        await self.invoke_help()

        first = self.interaction.response.send_message.await_args.args[0]
        rest = [call.args[0] for call in self.interaction.followup.send.await_args_list]
        pages = [first, *rest]
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(page) <= MAX_MESSAGE_CONTENT_LENGTH for page in pages))
        listed = "\n".join(pages).splitlines()
        self.assertEqual(len(listed), 40)
        self.assertTrue(listed[0].startswith("/cmd00 — "))
        self.assertTrue(listed[-1].startswith("/cmd39 — "))

    async def test_help_details_include_usage_arguments_and_choices(self) -> None:
        @app_commands.command(
            name="open",
            description="募集作成",
            extras={"help": "開始日時を入力します。"},
        )
        @app_commands.describe(ctf_name="CTF名", status="募集状態", note="補足")
        @app_commands.rename(ctf_name="name")
        @app_commands.choices(
            status=[
                app_commands.Choice(name="募集中", value="active"),
                app_commands.Choice(name="終了", value="closed"),
            ]
        )
        async def open_campaign(
            interaction: discord.Interaction,
            ctf_name: str,
            status: str = "active",
            note: str | None = None,
        ) -> None:
            raise AssertionError("Help must not execute the command")

        group = app_commands.Group(name="ctfteam", description="CTF募集")
        group.add_command(open_campaign)
        self.bot.tree.get_commands.return_value = [group]

        await self.invoke_help("  /ctfteam   open  ")

        self.bot.tree.get_commands.assert_called_once_with(guild=self.interaction.guild)
        args, kwargs = self.interaction.response.send_message.await_args
        self.assertEqual(
            args[0],
            "**/ctfteam open**\n募集作成\n\n開始日時を入力します。\n\n"
            "使い方: `/ctfteam open <name> [status] [note]`\n引数:\n"
            "- `name` (必須): CTF名\n"
            "- `status` (任意、既定値: 募集中): 募集状態\n"
            "  選択肢: 募集中、終了\n- `note` (任意): 補足",
        )
        self.assertTrue(kwargs["ephemeral"])

    async def test_help_details_work_without_extra_help_or_arguments(self) -> None:
        self.bot.tree.get_commands.return_value = [make_command("ping", "接続確認")]

        await self.invoke_help("ping")

        args, _ = self.interaction.response.send_message.await_args
        self.assertEqual(args[0], "**/ping**\n接続確認\n\n使い方: `/ping`\n引数: なし")

    def register_nested_commands(self) -> None:
        group = app_commands.Group(name="admin", description="管理")
        subgroup = app_commands.Group(name="users", description="ユーザー管理")
        subgroup.add_command(make_command("list", "一覧"))
        subgroup.add_command(make_command("add", "登録"))
        group.add_command(subgroup)
        self.bot.tree.get_commands.return_value = [group]

    async def test_help_group_lists_sorted_children(self) -> None:
        self.register_nested_commands()

        await self.invoke_help("admin users")

        args, _ = self.interaction.response.send_message.await_args
        self.assertIn("**/admin users**\nユーザー管理", args[0])
        self.assertIn("/admin users add — 登録\n/admin users list — 一覧", args[0])

    async def test_help_resolves_nested_command(self) -> None:
        self.register_nested_commands()

        await self.invoke_help("admin users add")

        args, _ = self.interaction.response.send_message.await_args
        self.assertIn("使い方: `/admin users add`", args[0])

    async def test_help_rejects_empty_unknown_or_incomplete_paths(self) -> None:
        group = app_commands.Group(name="alpaca", description="AlpacaHack")
        group.add_command(make_command("add", "登録"))
        self.bot.tree.get_commands.return_value = [group, self.cog.roll]
        for command in ("", " / ", "missing", "add", "alpaca missing", "roll extra"):
            with self.subTest(command=command):
                await self.invoke_help(command)

                args, kwargs = self.interaction.response.send_message.await_args
                self.assertEqual(
                    args[0],
                    "コマンドが見つかりません。/help で一覧を確認してください。",
                )
                self.assertTrue(kwargs["ephemeral"])

    async def test_help_roll_includes_limits_and_example(self) -> None:
        self.bot.tree.get_commands.return_value = [self.cog.roll]

        await self.invoke_help("roll")

        args, _ = self.interaction.response.send_message.await_args
        self.assertIn("使い方: `/roll <notation>`", args[0])
        self.assertIn("1〜100", args[0])
        self.assertIn("/roll notation:3d6", args[0])

    async def test_help_outside_guild_reports_error(self) -> None:
        self.interaction.guild = None

        for command in (None, "roll"):
            with self.subTest(command=command):
                await self.invoke_help(command)

                self.bot.tree.get_commands.assert_not_called()
                args, _ = self.interaction.response.send_message.await_args
                self.assertEqual(args[0], "サーバー内で実行してください。")

    async def test_help_send_failure_is_suppressed(self) -> None:
        self.bot.tree.get_commands.return_value = [make_command("perms", "権限表示")]
        self.interaction.response.send_message.side_effect = discord.HTTPException(
            mock.Mock(status=500, reason="Internal Server Error"), "boom"
        )

        with self.assertLogs("ctfbot", level="ERROR"):
            await self.invoke_help()

        self.interaction.response.send_message.assert_awaited_once()

    async def test_perms_defaults_to_bot_and_current_channel(self) -> None:
        member = mock.Mock(spec=discord.Member)
        member.id = 123
        member.mention = "<@123>"
        member.guild_permissions = discord.Permissions(manage_roles=True)
        self.interaction.guild.me = member
        channel = mock.Mock(spec=discord.TextChannel)
        channel.id = 456
        channel.mention = "<#456>"
        channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        self.interaction.channel = channel

        await self.invoke_perms()

        channel.permissions_for.assert_called_once_with(member)
        args, kwargs = self.interaction.response.send_message.await_args
        self.assertIn("対象: <@123> (ID: 123)", args[0])
        self.assertIn("チャンネル: <#456> (ID: 456)", args[0])
        self.assertIn("Guild ✅ manage_roles", args[0])
        self.assertIn("Channel 追加 ✅ view_channel", args[0])
        self.assertIn("Channel 削除 ❌ manage_roles", args[0])
        self.assertTrue(kwargs["ephemeral"])

    async def test_perms_combines_everyone_with_selected_role(self) -> None:
        member = mock.Mock(spec=discord.Member)
        self.interaction.guild.me = member
        everyone = mock.Mock(spec=discord.Role)
        everyone.permissions = discord.Permissions(view_channel=True)
        self.interaction.guild.default_role = everyone
        role = mock.Mock(spec=discord.Role)
        role.id = 789
        role.mention = "<@&789>"
        role.position = 4
        role.permissions = discord.Permissions(manage_roles=True)
        channel = mock.Mock(spec=discord.TextChannel)
        channel.id = 456
        channel.mention = "<#456>"
        channel.permissions_for.return_value = discord.Permissions(
            view_channel=True, send_messages=True
        )

        await self.invoke_perms(channel, role)

        channel.permissions_for.assert_called_once_with(role)
        args, _ = self.interaction.response.send_message.await_args
        self.assertIn("対象: <@&789> (ID: 789)", args[0])
        self.assertIn("ロール順位: 4", args[0])
        self.assertIn("Guild ✅ view_channel、manage_roles", args[0])
        self.assertIn("Channel 追加 ✅ send_messages", args[0])
        self.assertIn("Channel 削除 ❌ manage_roles", args[0])

    def setup_perms_target(
        self, role_permissions: discord.Permissions, mention: str = "<@&789>"
    ) -> tuple[mock.Mock, mock.Mock]:
        self.interaction.guild.me = mock.Mock(spec=discord.Member)
        self.interaction.guild.default_role.permissions = discord.Permissions.none()
        role = mock.Mock(spec=discord.Role)
        role.id = 789
        role.mention = mention
        role.position = 4
        role.permissions = role_permissions
        channel = mock.Mock(spec=discord.TextChannel)
        channel.id = 456
        channel.mention = "<#456>"
        channel.permissions_for.return_value = role_permissions
        return role, channel

    def guild_permission_names(self, content: str) -> tuple[set[str], set[str]]:
        enabled, disabled = (
            next(
                line.removeprefix(prefix).split("、")
                for line in content.split("\n")
                if line.startswith(prefix)
            )
            for prefix in ("Guild ✅ ", "Guild ❌ ")
        )
        return set(enabled), set(disabled)

    async def test_perms_puts_each_guild_permission_in_exactly_one_group(
        self,
    ) -> None:
        role, channel = self.setup_perms_target(
            discord.Permissions(manage_roles=True, send_messages=True)
        )

        await self.invoke_perms(channel, role)

        args, _ = self.interaction.response.send_message.await_args
        enabled, disabled = self.guild_permission_names(args[0])
        self.assertEqual(enabled, {"send_messages", "manage_roles"})
        self.assertEqual(enabled & disabled, set())
        self.assertIn("administrator", disabled)

    async def test_perms_of_administrator_role_shows_every_permission_enabled(
        self,
    ) -> None:
        role, channel = self.setup_perms_target(discord.Permissions(administrator=True))

        await self.invoke_perms(channel, role)

        args, _ = self.interaction.response.send_message.await_args
        self.assertIn("Guild ❌ なし", args[0])

    async def test_perms_reports_no_channel_difference(self) -> None:
        role, channel = self.setup_perms_target(
            discord.Permissions(view_channel=True, send_messages=True)
        )

        await self.invoke_perms(channel, role)

        args, _ = self.interaction.response.send_message.await_args
        self.assertTrue(args[0].endswith("Channel 差分なし"))

    async def test_perms_outside_guild_asks_to_run_in_guild(self) -> None:
        self.interaction.guild = None

        await self.invoke_perms()

        args, _ = self.interaction.response.send_message.await_args
        self.assertEqual(args[0], "サーバー内で実行してください。")

    async def test_perms_in_non_guild_channel_reports_it_cannot_check(self) -> None:
        self.interaction.guild.me = mock.Mock(spec=discord.Member)
        self.interaction.channel = mock.Mock(spec=discord.DMChannel)

        await self.invoke_perms()

        args, kwargs = self.interaction.response.send_message.await_args
        self.assertEqual(args[0], "チャンネル権限を確認できません。")
        self.assertTrue(kwargs["ephemeral"])

    async def test_perms_splits_into_two_pages_before_message_limit(self) -> None:
        role, channel = self.setup_perms_target(
            discord.Permissions.none(), mention="x" * 300
        )
        channel.permissions_for.return_value = discord.Permissions.all()

        await self.invoke_perms(channel, role)

        first = self.interaction.response.send_message.await_args.args[0]
        second = self.interaction.followup.send.await_args.args[0]
        self.assertTrue(first.startswith("対象: " + "x" * 300))
        self.assertTrue(second.startswith("Channel 追加 ✅"))
        self.assertLessEqual(len(first), MAX_MESSAGE_CONTENT_LENGTH)
        self.assertLessEqual(len(second), MAX_MESSAGE_CONTENT_LENGTH)
