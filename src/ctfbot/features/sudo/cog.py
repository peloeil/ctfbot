import asyncio
import time
from collections import defaultdict

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ctfbot.errors import RepositoryError, ServiceError
from ctfbot.features.sudo.models import SudoGrant
from ctfbot.helpers import (
    format_log_role,
    format_log_user,
    log_audit,
    require_guild,
    resolve_messageable,
    send_interaction,
    send_safely,
)
from ctfbot.log import logger
from ctfbot.runtime import get_runtime

ROLE_ADD_ERROR = (
    "ロールを付与できません。bot のロール権限と順位を確認してください(/perms)。"
)
ROLE_REMOVE_ERROR = (
    "ロールを解除できません。bot のロール権限と順位を確認してください(/perms)。"
)


class Sudo(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        runtime = get_runtime(bot)
        self.bot = bot
        self.settings = runtime.settings
        self.db = runtime.db
        self._grant_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.revoke_expired_grants.start()

    async def cog_unload(self) -> None:
        self.revoke_expired_grants.cancel()

    @app_commands.command(
        name="sudo",
        description="管理者ロールを一時的に取得します。",
        extras={
            "help": "sudoer ロールを持つメンバーが、設定された期限付きで"
            "管理者ロールを取得します。\n"
            "昇格中に再実行すると、その時点から有効期限を延長します。"
            "期限が切れると自動解除され、`/unsudo` で先に解除することもできます。\n"
            "結果と有効期限は実行者だけに表示します。"
        },
    )
    async def sudo(self, interaction: discord.Interaction) -> None:
        try:
            guild = require_guild(interaction)
            admin_role_id, sudoer_role_id = self._require_configuration()
            member = self._require_sudoer(interaction, sudoer_role_id)

            lock = self._grant_locks[member.id]
            async with lock:
                grant = await asyncio.to_thread(self.db.get_sudo_grant, member.id)
                role, grant = await self._resolve_sudo_role(
                    guild, member, admin_role_id, grant
                )
                is_renewal = grant is not None
                now_unix = int(time.time())
                expires_at_unix = now_unix + self.settings.sudo_duration_minutes * 60
                # Record before add_roles: the reverse order leaves an untracked,
                # never-revoked elevation if the DB write fails after the grant.
                await asyncio.to_thread(
                    self.db.upsert_sudo_grant,
                    member.id,
                    role.id,
                    now_unix,
                    expires_at_unix,
                )
                if not self._has_role(member, role.id):
                    try:
                        await member.add_roles(role)
                    except discord.Forbidden, discord.HTTPException:
                        await self._restore_grant_after_role_add_failure(
                            member.id, grant
                        )
                        raise ServiceError(ROLE_ADD_ERROR) from None

            if is_renewal:
                message = f"⏫ 有効期限を <t:{expires_at_unix}:R> に延長しました。"
            else:
                message = (
                    "⏫ 管理者ロールを付与しました。"
                    f"<t:{expires_at_unix}:R> に自動解除されます。"
                )
        except ServiceError as exc:
            await send_interaction(interaction, str(exc))
            return

        await send_interaction(interaction, message)
        await log_audit(
            self.bot,
            interaction,
            command_name="sudo",
            details=[f"管理者ロール期限: <t:{expires_at_unix}:f>"],
        )

    @app_commands.command(
        name="unsudo",
        description="管理者ロールを解除します。",
        extras={
            "help": "`/sudo` で自分に付与された管理者ロールを、期限前に解除します。\n"
            "昇格中でなければその旨を案内します。結果は実行者だけに表示します。"
        },
    )
    async def unsudo(self, interaction: discord.Interaction) -> None:
        try:
            guild = require_guild(interaction)
            # No sudoer check: a member who lost the sudoer role while elevated
            # must still be able to step down.
            member = self._require_member(interaction)
            lock = self._grant_locks[member.id]
            async with lock:
                grant = await asyncio.to_thread(self.db.get_sudo_grant, member.id)
                if grant is None:
                    raise ServiceError("昇格中ではありません。")

                role = guild.get_role(grant.role_id)
                if role is not None:
                    try:
                        await member.remove_roles(role)
                    except discord.NotFound:
                        pass
                    except discord.Forbidden, discord.HTTPException:
                        raise ServiceError(ROLE_REMOVE_ERROR) from None

                # Delete only after removal so the expiry task can retry a
                # failed removal; deleting first could leave the role behind.
                await asyncio.to_thread(self.db.delete_sudo_grant, member.id)
        except ServiceError as exc:
            await send_interaction(interaction, str(exc))
            return

        await send_interaction(interaction, "⏬ 管理者ロールを解除しました。")
        await log_audit(
            self.bot,
            interaction,
            command_name="unsudo",
        )

    def _require_configuration(self) -> tuple[int, int]:
        admin_role_id = self.settings.admin_role_id
        sudoer_role_id = self.settings.sudoer_role_id
        if admin_role_id is None or sudoer_role_id is None:
            raise ServiceError("sudo 機能が設定されていません。")
        return admin_role_id, sudoer_role_id

    @staticmethod
    def _require_member(interaction: discord.Interaction) -> discord.Member:
        member = interaction.user
        if not isinstance(member, discord.Member):
            raise ServiceError("昇格中ではありません。")
        return member

    @classmethod
    def _require_sudoer(
        cls, interaction: discord.Interaction, sudoer_role_id: int
    ) -> discord.Member:
        member = interaction.user
        if not isinstance(member, discord.Member) or not cls._has_role(
            member, sudoer_role_id
        ):
            raise ServiceError("このコマンドを実行するには sudoer ロールが必要です。")
        return member

    @staticmethod
    def _has_role(member: discord.Member, role_id: int) -> bool:
        # Never match by name: `/ctfteam open` creates roles with any name and
        # hands them out, so role names are forgeable.
        return any(role.id == role_id for role in member.roles)

    async def _resolve_sudo_role(
        self,
        guild: discord.Guild,
        member: discord.Member,
        admin_role_id: int,
        grant: SudoGrant | None,
    ) -> tuple[discord.Role, SudoGrant | None]:
        if grant is not None:
            # Keep the role saved at grant time even if ADMIN_ROLE_ID changed;
            # following the new setting would leave the granted role unrevoked.
            granted_role = guild.get_role(grant.role_id)
            if granted_role is not None:
                return granted_role, grant
            await asyncio.to_thread(self.db.delete_sudo_grant, grant.user_id)
            grant = None

        configured_role = guild.get_role(admin_role_id)
        if configured_role is None:
            raise ServiceError("付与対象のロールが見つかりません。")
        # A holder without a grant got the role outside the bot; turning it into
        # a grant would auto-revoke a permanent role.
        if self._has_role(member, configured_role.id):
            raise ServiceError("既に管理者ロールを保持しています。")
        return configured_role, None

    async def _restore_grant_after_role_add_failure(
        self,
        user_id: int,
        previous_grant: SudoGrant | None,
    ) -> None:
        try:
            if previous_grant is None:
                await asyncio.to_thread(self.db.delete_sudo_grant, user_id)
                return
            await asyncio.to_thread(
                self.db.upsert_sudo_grant,
                previous_grant.user_id,
                previous_grant.role_id,
                previous_grant.granted_at_unix,
                previous_grant.expires_at_unix,
            )
        except RepositoryError:
            # Only logged: the expiry task reclaims a leftover record later.
            logger.exception(
                "Failed to restore sudo grant after role assignment failure: user=%s",
                format_log_user(None, user_id),
            )

    @tasks.loop(minutes=1)
    async def revoke_expired_grants(self) -> None:
        try:
            now_unix = int(time.time())
            grants = await asyncio.to_thread(self.db.list_expired_sudo_grants, now_unix)
            for grant in grants:
                try:
                    await self._revoke_expired_grant(grant, now_unix)
                except Exception:
                    logger.exception(
                        "Failed to process expired sudo grant: user=%s",
                        format_log_user(None, grant.user_id),
                    )
        except Exception:
            logger.exception("Error in revoke_expired_grants")

    @revoke_expired_grants.before_loop
    async def before_revoke_expired_grants(self) -> None:
        await self.bot.wait_until_ready()

    async def _revoke_expired_grant(
        self, candidate: SudoGrant, now_unix: int | None = None
    ) -> None:
        lock = self._grant_locks[candidate.user_id]
        async with lock:
            # Re-read under the lock: the expired snapshot may predate a renewal.
            grant = await asyncio.to_thread(self.db.get_sudo_grant, candidate.user_id)
            if grant is None:
                return
            cutoff = int(time.time()) if now_unix is None else now_unix
            if grant.expires_at_unix > cutoff:
                return

            guild = self.bot.get_guild(self.settings.guild_id)
            if guild is None:
                return

            member, confirmed_absent = await self._resolve_member(guild, grant.user_id)
            if member is None:
                if confirmed_absent:
                    await asyncio.to_thread(self.db.delete_sudo_grant, grant.user_id)
                return

            role = guild.get_role(grant.role_id)
            if role is not None:
                try:
                    await member.remove_roles(role)
                except discord.NotFound:
                    pass
                except discord.Forbidden, discord.HTTPException:
                    logger.warning(
                        "Failed to revoke sudo role: user=%s role=%s",
                        format_log_user(member),
                        format_log_role(role),
                    )
                    return

            await asyncio.to_thread(self.db.delete_sudo_grant, grant.user_id)
            logger.info(
                "Expired sudo grant revoked: user=%s role=%s",
                format_log_user(member),
                format_log_role(role, grant.role_id),
            )

        channel = await resolve_messageable(self.bot, self.settings.bot_channel_id)
        if channel is not None:
            await send_safely(
                channel,
                f"⏬ <@{member.id}> の管理者ロールを自動解除しました。",
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @staticmethod
    async def _resolve_member(
        guild: discord.Guild, user_id: int
    ) -> tuple[discord.Member | None, bool]:
        member = guild.get_member(user_id)
        if member is not None:
            return member, False
        try:
            return await guild.fetch_member(user_id), False
        except discord.NotFound:
            return None, True
        # Other failures do not prove departure; keep the grant and retry.
        except discord.Forbidden, discord.HTTPException:
            return None, False


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Sudo(bot))
