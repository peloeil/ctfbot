import asyncio
import re
from collections.abc import Sequence

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ctfbot.errors import ConflictError, ServiceError
from ctfbot.features.ctfteam import campaign, discord_ops
from ctfbot.features.ctfteam.models import (
    ActiveCampaign,
    Campaign,
    CampaignStatus,
    ClosedCampaign,
)
from ctfbot.helpers import (
    MAX_EMBED_DESCRIPTION_LENGTH,
    fetch_member,
    format_log_channel,
    format_log_guild,
    format_log_role,
    format_log_user,
    format_timestamp_with_relative,
    log_audit,
    require_guild,
    send_interaction,
    send_safely,
)
from ctfbot.log import logger
from ctfbot.runtime import get_runtime

REACTION_EMOJI = "✅"
_OMISSION_RESERVE = 30  # Room for the omission line under the embed limit

ROLE_COLOR_SUGGESTIONS = (
    ("🟥 Red", "#ef4444"),
    ("🟧 Orange", "#f97316"),
    ("🟨 Yellow", "#eab308"),
    ("🟩 Green", "#22c55e"),
    ("🟦 Blue", "#3b82f6"),
    ("🟪 Purple", "#a855f7"),
    ("🟫 Brown", "#92400e"),
    ("⬜ White", "#f3f4f6"),
    ("⬛ Gray", "#6b7280"),
)


class CTFTeamCreateModal(discord.ui.Modal, title="CTF募集作成"):
    start_at = discord.ui.TextInput(
        label="開始日時 (YYYY-MM-DD HH:MM)",
        placeholder="2026-01-15 21:00",
        required=True,
        max_length=16,
    )
    end_at = discord.ui.TextInput(
        label="終了日時 (空欄で常設)",
        placeholder="2026-01-17 21:00",
        required=False,
        max_length=16,
    )

    def __init__(
        self, cog: CTFTeamCampaigns, ctf_name: str, role_color: discord.Colour
    ) -> None:
        super().__init__()
        self.cog = cog
        self.ctf_name = ctf_name
        self.role_color = role_color

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_create_submit(
            interaction,
            self.ctf_name,
            self.role_color,
            self.start_at.value,
            self.end_at.value,
        )


class CTFTeamCampaigns(
    commands.GroupCog,
    group_name="ctfteam",
    group_description="CTF 参加者の募集を作成・確認・終了・archive します。",
):
    def __init__(self, bot: commands.Bot) -> None:
        super().__init__()
        runtime = get_runtime(bot)
        self.bot = bot
        self.settings = runtime.settings
        self.db = runtime.db
        self.start_due_campaigns.start()
        self.close_expired_campaigns.start()
        self.archive_closed_campaigns.start()

    async def cog_unload(self) -> None:
        self.start_due_campaigns.cancel()
        self.close_expired_campaigns.cancel()
        self.archive_closed_campaigns.cancel()

    @app_commands.command(
        name="open",
        description="CTF参加者の募集を作成します。",
        extras={
            "help": "CTF 名を指定すると、開始・終了日時の入力フォームを開きます。\n"
            "日時は bot の設定タイムゾーンで YYYY-MM-DD HH:MM 形式で入力します。"
            "終了日時を省略すると常設になります。\n"
            "募集メッセージ、参加者ロール、テキスト・ボイスチャンネルを作成し、"
            "作成者も参加者に加わります。他のメンバーは ✅ リアクションで参加できます。"
        },
    )
    @app_commands.describe(
        ctf_name="CTF名",
        role_color="ロールの色 (例: #3b82f6)",
    )
    @app_commands.choices(
        role_color=[
            app_commands.Choice(name=name, value=hex_value)
            for name, hex_value in ROLE_COLOR_SUGGESTIONS
        ]
    )
    async def open_campaign(
        self,
        interaction: discord.Interaction,
        ctf_name: str,
        role_color: str = "#3b82f6",
    ) -> None:
        if self.settings.ctfteam_category_id is None:
            await send_interaction(interaction, "ctfteam 機能が設定されていません。")
            return
        if re.fullmatch(r"#?[0-9A-Fa-f]{6}", role_color) is None:
            await send_interaction(
                interaction, "ロール色は #RRGGBB 形式で指定してください。"
            )
            return
        colour = discord.Colour(int(role_color.removeprefix("#"), 16))
        await interaction.response.send_modal(
            CTFTeamCreateModal(self, ctf_name, colour)
        )

    async def handle_create_submit(
        self,
        interaction: discord.Interaction,
        ctf_name: str,
        role_color: discord.Colour,
        start_at_raw: str,
        end_at_raw: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            guild = require_guild(interaction)
            draft = campaign.parse_campaign_draft(
                ctf_name=ctf_name,
                start_at_raw=start_at_raw,
                end_at_raw=end_at_raw,
                timezone=self.settings.tzinfo,
            )
            # create_campaign rechecks atomically; this early check only avoids
            # creating Discord resources for a request that would be rejected.
            await asyncio.to_thread(
                campaign.ensure_campaign_can_be_created,
                self.db,
                created_by=interaction.user.id,
                draft=draft,
            )
        except ServiceError as exc:
            await send_interaction(interaction, str(exc))
            return

        role: discord.Role | None = None
        discussion: discord.TextChannel | None = None
        voice: discord.VoiceChannel | None = None
        recruit_msg: discord.Message | None = None

        try:
            category = discord_ops.require_category(
                guild, self.settings.ctfteam_category_id
            )
            role_channel = discord_ops.require_role_channel(
                guild, self.settings.ctfteam_role_channel_id
            )

            role = await guild.create_role(
                name=draft.ctf_name, colour=role_color, mentionable=True
            )
            creator = guild.get_member(interaction.user.id)
            discussion = await discord_ops.create_discussion_channel(
                guild,
                category,
                draft.ctf_name,
                role,
                creator,
                guild.me,
            )
            voice = await discord_ops.create_voice_channel(
                guild,
                category,
                draft.ctf_name,
                role,
                creator,
                guild.me,
            )
            text = discord_ops.build_recruitment_message(draft, role, discussion)
            recruit_msg = await role_channel.send(
                text,
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, users=False, roles=[role]
                ),
            )
            await recruit_msg.add_reaction(REACTION_EMOJI)

            created = await asyncio.to_thread(
                self.db.create_campaign,
                channel_id=role_channel.id,
                message_id=recruit_msg.id,
                role_id=role.id,
                discussion_channel_id=discussion.id,
                voice_channel_id=voice.id,
                ctf_name=draft.ctf_name,
                start_at_unix=draft.start_at_unix,
                end_at_unix=draft.end_at_unix,
                created_by=interaction.user.id,
                created_at_unix=campaign.now_unix(),
                max_active_per_creator=campaign.MAX_ACTIVE_PER_USER,
            )
        except ConflictError:
            await discord_ops.cleanup_resources(
                message=recruit_msg, role=role, discussion=discussion, voice=voice
            )
            await send_interaction(
                interaction,
                "同名の募集が作成されたか、active 募集数の上限に達しました。",
            )
            return
        except ServiceError as exc:
            await discord_ops.cleanup_resources(
                message=recruit_msg, role=role, discussion=discussion, voice=voice
            )
            await send_interaction(interaction, str(exc))
            return
        except Exception:
            logger.exception(
                "Failed to create campaign: campaign=%s user=%s channel=%s",
                ctf_name,
                format_log_user(interaction.user),
                format_log_channel(interaction.channel, interaction.channel_id),
            )
            await discord_ops.cleanup_resources(
                message=recruit_msg, role=role, discussion=discussion, voice=voice
            )
            await send_interaction(interaction, "募集の作成中にエラーが発生しました。")
            return

        # Non-None: every except branch above returns, so the try block completed
        assert role is not None
        assert discussion is not None
        role_assignment_failed = False
        # The reaction handler may already have granted the role for the creator's ✅.
        if isinstance(creator, discord.Member) and role not in creator.roles:
            try:
                await creator.add_roles(role)
            except discord.Forbidden, discord.HTTPException:
                logger.warning(
                    "Failed to add creator role for campaign: "
                    "campaign_id=%s campaign=%s user=%s",
                    created.id,
                    created.ctf_name,
                    format_log_user(interaction.user),
                )
                role_assignment_failed = True

        if campaign.is_started(created):
            try:
                await self._send_start_if_claimed(discussion, role, created)
            except Exception:
                logger.exception(
                    "Failed to send immediate start announcement for campaign: "
                    "campaign_id=%s campaign=%s channel=%s",
                    created.id,
                    created.ctf_name,
                    format_log_channel(discussion),
                )

        response = f"**{draft.ctf_name}** の募集を作成しました。"
        if role_assignment_failed:
            response += (
                "\n⚠️ 作成者へのロール付与に失敗しました。"
                "募集メッセージに ✅ リアクションすると参加できます。"
            )
        await send_interaction(interaction, response)
        await log_audit(
            self.bot,
            interaction,
            command_name="ctfteam open",
            details=[f"CTF名: {draft.ctf_name}"],
        )
        logger.info(
            "Campaign created: campaign_id=%s campaign=%s user=%s channel=%s",
            created.id,
            created.ctf_name,
            format_log_user(interaction.user),
            format_log_channel(discussion),
        )

    @app_commands.command(
        name="list",
        description="CTF募集の一覧を表示します。",
        extras={
            "help": "募集の状態、開催日時、募集メッセージやチャンネルへのリンクを"
            "実行者だけに表示します。\n"
            "「終了」「すべて」には archive 済みの募集も含みます。"
        },
    )
    @app_commands.describe(status="表示するステータス")
    @app_commands.choices(
        status=[
            app_commands.Choice(name="募集中", value="active"),
            app_commands.Choice(name="終了", value="closed"),
            app_commands.Choice(name="すべて", value="all"),
        ]
    )
    async def list_campaigns(
        self, interaction: discord.Interaction, status: str = "active"
    ) -> None:
        try:
            guild = require_guild(interaction)
        except ServiceError as exc:
            await send_interaction(interaction, str(exc))
            return
        guild_id = guild.id
        filter_status = None if status == "all" else CampaignStatus(status)
        campaigns = await asyncio.to_thread(
            self.db.list_campaigns,
            filter_status,
        )
        embed = _build_campaigns_embed(guild_id, campaigns, status)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="close",
        description="CTF募集を終了します。",
        extras={
            "help": "募集中の CTF を終了し、参加受付を停止して"
            "ボイスチャンネルを削除します。\n"
            "テキストチャンネルには参加者一覧を残し、"
            f"{campaign.ARCHIVE_DELAY_DAYS}日後に自動で archive します。\n"
            "実行できるのは募集の作成者か「サーバー管理」権限を持つメンバーです。"
        },
    )
    @app_commands.describe(ctf_name="終了するCTF名")
    async def close_campaign_cmd(
        self, interaction: discord.Interaction, ctf_name: str
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            guild = require_guild(interaction)
        except ServiceError as exc:
            await send_interaction(interaction, str(exc))
            return
        found = await asyncio.to_thread(
            self.db.find_active_campaign_by_name,
            ctf_name=ctf_name.strip(),
        )
        if found is None:
            await send_interaction(
                interaction, f"active 募集 '{ctf_name}' が見つかりません。"
            )
            return
        if not _can_manage_campaign(interaction, found):
            await send_interaction(interaction, "この募集を終了する権限がありません。")
            return

        archive_at = await self._close_campaign_resources(guild, found)
        if archive_at is None:
            await send_interaction(
                interaction,
                "Discord リソースの更新に失敗したため、募集を終了しませんでした。",
            )
            return
        await send_interaction(
            interaction,
            f"**{found.ctf_name}** を終了しました。archive 予定: "
            f"{format_timestamp_with_relative(archive_at)}",
        )
        await log_audit(
            self.bot,
            interaction,
            command_name="ctfteam close",
            details=[f"CTF名: {found.ctf_name}"],
        )

    @app_commands.command(
        name="archive",
        description="終了済み募集を手動でarchiveします。",
        extras={
            "help": "終了済みの募集を、自動 archive の予定を待たずに整理します。\n"
            "テキストチャンネルを archive カテゴリへ移し、全員が閲覧できる"
            "読み取り専用にして参加者ロールを削除します。\n"
            "募集中なら先に `/ctfteam close` を実行してください。"
            "実行できるのは募集の作成者か「サーバー管理」権限を持つメンバーです。"
        },
    )
    @app_commands.describe(ctf_name="archiveするCTF名")
    async def archive_campaign_cmd(
        self, interaction: discord.Interaction, ctf_name: str
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            guild = require_guild(interaction)
        except ServiceError as exc:
            await send_interaction(interaction, str(exc))
            return
        found = await asyncio.to_thread(
            self.db.find_closed_campaign_by_name,
            ctf_name=ctf_name.strip(),
            archived=False,
        )
        if found is None:
            await self._send_archive_not_found(interaction, ctf_name)
            return
        if not _can_manage_campaign(interaction, found):
            await send_interaction(
                interaction, "この募集を archive する権限がありません。"
            )
            return

        if not await self._archive_campaign_resources(guild, found):
            await send_interaction(
                interaction,
                "Discord リソースの archive に失敗したため、"
                "DB状態を更新しませんでした。",
            )
            return
        await send_interaction(
            interaction, f"**{found.ctf_name}** を archive しました。"
        )
        await log_audit(
            self.bot,
            interaction,
            command_name="ctfteam archive",
            details=[f"CTF名: {found.ctf_name}"],
        )

    @commands.Cog.listener()
    async def on_raw_reaction_add(
        self, payload: discord.RawReactionActionEvent
    ) -> None:
        if str(payload.emoji) != REACTION_EMOJI:
            return
        if self.bot.user is not None and payload.user_id == self.bot.user.id:
            return
        if payload.guild_id is None:
            return
        found = await asyncio.to_thread(
            self.db.find_active_campaign_by_message,
            channel_id=payload.channel_id,
            message_id=payload.message_id,
        )
        if found is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        if campaign.is_expired(found):
            await self._close_campaign_resources(guild, found)
            return
        role = guild.get_role(found.role_id)
        if role is None:
            return
        member = await fetch_member(guild, payload.user_id)
        if member is None or role in member.roles:
            return
        try:
            await member.add_roles(role)
        except discord.Forbidden, discord.HTTPException:
            logger.warning(
                "Failed to add role to member: campaign_id=%s campaign=%s "
                "user=%s role=%s",
                found.id,
                found.ctf_name,
                format_log_user(member),
                format_log_role(role),
            )
            return
        disc_ch = (
            guild.get_channel(found.discussion_channel_id)
            if found.discussion_channel_id is not None
            else None
        )
        logger.info(
            "Campaign role added: campaign_id=%s campaign=%s user=%s role=%s "
            "channel=%s",
            found.id,
            found.ctf_name,
            format_log_user(member),
            format_log_role(role),
            format_log_channel(disc_ch),
        )
        if isinstance(disc_ch, discord.TextChannel):
            await discord_ops.send_join_announcement(disc_ch, member, found.ctf_name)

    def _find_loop_guild(
        self, due: Sequence[object], pending: str
    ) -> discord.Guild | None:
        guild = self.bot.get_guild(self.settings.guild_id)
        if guild is None and due:
            logger.warning(
                "Guild not found; %s pending: guild=%s",
                pending,
                format_log_guild(None, self.settings.guild_id),
            )
        return guild

    @tasks.loop(minutes=1)
    async def start_due_campaigns(self) -> None:
        try:
            now = campaign.now_unix()
            due = await asyncio.to_thread(self.db.list_due_starts, now)
            guild = self._find_loop_guild(due, "start notifications")
            if guild is None:
                return
            for item in due:
                disc_ch = (
                    guild.get_channel(item.discussion_channel_id)
                    if item.discussion_channel_id is not None
                    else None
                )
                role = guild.get_role(item.role_id)
                if not isinstance(disc_ch, discord.TextChannel) or role is None:
                    logger.warning(
                        "Failed to resolve discussion channel or role for campaign: "
                        "campaign_id=%s campaign=%s channel=%s role=%s",
                        item.id,
                        item.ctf_name,
                        format_log_channel(disc_ch, item.discussion_channel_id),
                        format_log_role(role, item.role_id),
                    )
                    continue
                await self._send_start_if_claimed(disc_ch, role, item)
        except Exception:
            logger.exception("Error in start_due_campaigns")

    @start_due_campaigns.before_loop
    async def before_start_due(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def close_expired_campaigns(self) -> None:
        try:
            now = campaign.now_unix()
            due = await asyncio.to_thread(self.db.list_due_campaigns, now)
            guild = self._find_loop_guild(due, "closes")
            if guild is None:
                return
            for item in due:
                await self._close_campaign_resources(guild, item)
        except Exception:
            logger.exception("Error in close_expired_campaigns")

    @close_expired_campaigns.before_loop
    async def before_close_expired(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def archive_closed_campaigns(self) -> None:
        try:
            now = campaign.now_unix()
            due = await asyncio.to_thread(self.db.list_due_archives, now)
            guild = self._find_loop_guild(due, "archives")
            if guild is None:
                return
            for item in due:
                await self._archive_campaign_resources(guild, item)
        except Exception:
            logger.exception("Error in archive_closed_campaigns")

    @archive_closed_campaigns.before_loop
    async def before_archive_closed(self) -> None:
        await self.bot.wait_until_ready()

    async def _send_archive_not_found(
        self, interaction: discord.Interaction, ctf_name: str
    ) -> None:
        active = await asyncio.to_thread(
            self.db.find_active_campaign_by_name,
            ctf_name=ctf_name.strip(),
        )
        if active is not None:
            await send_interaction(
                interaction,
                f"'{ctf_name}' は募集中です。"
                "先に `/ctfteam close` で終了してください。",
            )
            return
        archived = await asyncio.to_thread(
            self.db.find_closed_campaign_by_name,
            ctf_name=ctf_name.strip(),
            archived=True,
        )
        if archived is not None:
            await send_interaction(
                interaction, f"'{ctf_name}' は既に archive 済みです。"
            )
            return
        await send_interaction(interaction, f"募集 '{ctf_name}' が見つかりません。")

    async def _send_start_if_claimed(
        self,
        discussion: discord.TextChannel,
        role: discord.Role,
        item: ActiveCampaign,
    ) -> None:
        claimed = await asyncio.to_thread(
            self.db.mark_started,
            item.id,
            campaign.now_unix(),
        )
        if claimed:
            _, success = await discord_ops.send_start_announcement(
                discussion, item.ctf_name, role
            )
            if not success:
                logger.warning(
                    "Failed to send start announcement for campaign: "
                    "campaign_id=%s campaign=%s channel=%s",
                    item.id,
                    item.ctf_name,
                    format_log_channel(discussion),
                )
            else:
                logger.info(
                    "Campaign started: campaign_id=%s campaign=%s channel=%s",
                    item.id,
                    item.ctf_name,
                    format_log_channel(discussion),
                )

    async def _close_campaign_resources(
        self, guild: discord.Guild, item: ActiveCampaign
    ) -> int | None:
        closed_at, archive_at = campaign.calculate_close()

        # Discord first: closing the row first would drop it from the retry loop
        # while the voice channel or recruitment message is left behind.
        ok = True
        recruit_ch = guild.get_channel(item.channel_id)
        if isinstance(recruit_ch, discord.TextChannel):
            ok = await discord_ops.mark_message_closed(recruit_ch, item.message_id)
        ok = (
            await discord_ops.delete_voice_channel(
                self.bot, guild, item.voice_channel_id
            )
            and ok
        )
        if not ok:
            logger.warning(
                "Failed to close Discord resources for campaign: "
                "campaign_id=%s campaign=%s recruit_channel=%s voice_channel=%s",
                item.id,
                item.ctf_name,
                format_log_channel(recruit_ch, item.channel_id),
                format_log_channel(None, item.voice_channel_id),
            )
            return None

        was_closed = await asyncio.to_thread(
            self.db.close_campaign, item.id, closed_at, archive_at
        )
        if not was_closed:
            return archive_at

        disc_ch = (
            guild.get_channel(item.discussion_channel_id)
            if item.discussion_channel_id is not None
            else None
        )
        role = guild.get_role(item.role_id)
        if isinstance(disc_ch, discord.TextChannel) and role is not None:
            await discord_ops.send_close_snapshot(disc_ch, item.ctf_name, role)
        logger.info(
            "Campaign closed: campaign_id=%s campaign=%s channel=%s archive_at=%s",
            item.id,
            item.ctf_name,
            format_log_channel(disc_ch, item.discussion_channel_id),
            archive_at,
        )
        return archive_at

    async def _archive_campaign_resources(
        self, guild: discord.Guild, item: ClosedCampaign
    ) -> bool:
        archive_category_id = self.settings.ctfteam_archive_category_id
        if archive_category_id is None:
            logger.warning("ctfteam is not configured")
            return False
        archive_category = guild.get_channel(archive_category_id)
        if not isinstance(archive_category, discord.CategoryChannel):
            logger.warning(
                "Archive category not found: category=%s",
                format_log_channel(None, archive_category_id),
            )
            return False

        ok = True
        disc_ch = (
            guild.get_channel(item.discussion_channel_id)
            if item.discussion_channel_id is not None
            else None
        )
        role = guild.get_role(item.role_id)
        if isinstance(disc_ch, discord.TextChannel):
            ok = await discord_ops.archive_discussion_channel(
                disc_ch, archive_category, role, guild.me, creator_id=item.created_by
            )
        ok = (
            await discord_ops.delete_voice_channel(
                self.bot, guild, item.voice_channel_id
            )
            and ok
        )
        if role is not None:
            try:
                await role.delete()
            except discord.NotFound:
                pass
            except discord.Forbidden, discord.HTTPException:
                logger.warning("Failed to delete role: role=%s", format_log_role(role))
                ok = False
        if not ok:
            logger.warning(
                "Failed to archive Discord resources for campaign: "
                "campaign_id=%s campaign=%s channel=%s",
                item.id,
                item.ctf_name,
                format_log_channel(disc_ch, item.discussion_channel_id),
            )
            return False
        claimed = await asyncio.to_thread(
            self.db.mark_archived,
            item.id,
            campaign.now_unix(),
        )
        if claimed and isinstance(disc_ch, discord.TextChannel):
            await send_safely(
                disc_ch,
                "📦 このチャンネルは archive カテゴリに移動されました。",
            )
        if claimed:
            logger.info(
                "Campaign archived: campaign_id=%s campaign=%s channel=%s",
                item.id,
                item.ctf_name,
                format_log_channel(disc_ch, item.discussion_channel_id),
            )
        return True


def _can_manage_campaign(interaction: discord.Interaction, item: Campaign) -> bool:
    if item.created_by == interaction.user.id:
        return True
    permissions = getattr(interaction.user, "guild_permissions", None)
    return bool(permissions and permissions.manage_guild)


def _build_campaigns_embed(
    guild_id: int, campaigns: list[Campaign], status: str
) -> discord.Embed:
    status_label = {"active": "募集中", "closed": "終了", "all": "すべて"}.get(
        status, status
    )
    embed = discord.Embed(title=f"CTF募集一覧 ({status_label})")
    if not campaigns:
        embed.description = "該当する募集はありません。"
        return embed

    lines = [f"{len(campaigns)}件を表示しています。"]
    for index, item in enumerate(campaigns, start=1):
        block_lines = [
            f"**{index}. {item.ctf_name}**",
            f"状態: {'募集中' if item.status is CampaignStatus.ACTIVE else '終了'}",
            f"開始: {format_timestamp_with_relative(item.start_at_unix)}",
            "終了: "
            + (
                "常設"
                if item.end_at_unix is None
                else format_timestamp_with_relative(item.end_at_unix)
            ),
            "募集: "
            f"[メッセージへ移動](https://discord.com/channels/{guild_id}/"
            f"{item.channel_id}/{item.message_id})",
            f"議論: <#{item.discussion_channel_id}>"
            if item.discussion_channel_id is not None
            else "議論: -",
            f"VC: <#{item.voice_channel_id}>"
            if item.voice_channel_id is not None
            else "VC: -",
            f"ロール: <@&{item.role_id}>",
            f"作成者: <@{item.created_by}>",
        ]
        if isinstance(item, ClosedCampaign):
            block_lines.append(
                f"archive予定: {format_timestamp_with_relative(item.archive_at_unix)}"
            )
        block = "\n".join(block_lines)
        limit = (
            MAX_EMBED_DESCRIPTION_LENGTH
            if index == len(campaigns)
            else MAX_EMBED_DESCRIPTION_LENGTH - _OMISSION_RESERVE
        )
        candidate = "\n\n".join([*lines, block])
        if len(candidate) > limit:
            remaining = len(campaigns) - (len(lines) - 1)
            lines.append(f"他 {remaining} 件は省略しています。")
            break
        lines.append(block)
    embed.description = "\n\n".join(lines)
    return embed


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(CTFTeamCampaigns(bot))
