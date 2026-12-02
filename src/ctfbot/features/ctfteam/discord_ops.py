import re
from typing import cast

import discord
from discord.ext import commands

from ctfbot.errors import ServiceError
from ctfbot.features.ctfteam.models import CampaignDraft
from ctfbot.helpers import (
    MAX_CHANNEL_NAME_LENGTH,
    format_log_channel,
    format_log_role,
    format_timestamp_with_relative,
    send_safely,
)
from ctfbot.log import logger

CLOSED_HEADER = "🔒 **この募集は終了しました。**"
MENTION_CHUNK_SIZE = 1700  # Margin under Discord's 2000-char message limit
type OverwriteMap = dict[
    discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite
]


def require_category(
    guild: discord.Guild, category_id: int | None
) -> discord.CategoryChannel:
    if category_id is None:
        raise ServiceError("ctfteam 機能が設定されていません。")
    channel = guild.get_channel(category_id)
    if not isinstance(channel, discord.CategoryChannel):
        raise ServiceError("CTF募集カテゴリが見つかりません。")
    return channel


def require_role_channel(
    guild: discord.Guild, channel_id: int | None
) -> discord.TextChannel:
    if channel_id is None:
        raise ServiceError("ctfteam 機能が設定されていません。")
    channel = guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        raise ServiceError("募集チャンネルが見つかりません。")
    return channel


# Not helpers.normalize_channel_name: its ASCII-only rule turned CTF names
# written in Japanese into the "ctf" fallback. times keeps the ASCII rule.
def normalize_channel_name(ctf_name: str) -> str:
    normalized = re.sub(r"(?:[^\w-]|_)+", "-", ctf_name.lower())
    normalized = re.sub(r"-+", "-", normalized).strip("-")
    return normalized[:MAX_CHANNEL_NAME_LENGTH].rstrip("-") or "ctf"


def pick_unique_channel_name(category: discord.CategoryChannel, base: str) -> str:
    existing = {channel.name for channel in category.channels}
    candidate = base[:MAX_CHANNEL_NAME_LENGTH]
    if candidate not in existing:
        return candidate
    suffix = 2
    while True:
        tail = f"-{suffix}"
        candidate = f"{base[: MAX_CHANNEL_NAME_LENGTH - len(tail)]}{tail}"
        if candidate not in existing:
            return candidate
        suffix += 1


def _text_overwrites(
    guild: discord.Guild,
    role: discord.Role,
    creator: discord.Member | None,
    bot_member: discord.Member | None,
) -> OverwriteMap:
    overwrites: OverwriteMap = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        role: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
        ),
    }
    if creator is not None:
        overwrites[creator] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
        )
    if bot_member is not None:
        overwrites[bot_member] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
        )
    return overwrites


def _voice_overwrites(
    guild: discord.Guild,
    role: discord.Role,
    creator: discord.Member | None,
    bot_member: discord.Member | None,
) -> OverwriteMap:
    overwrites: OverwriteMap = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        role: discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            speak=True,
            stream=True,
        ),
    }
    if creator is not None:
        overwrites[creator] = discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            speak=True,
            stream=True,
        )
    if bot_member is not None:
        overwrites[bot_member] = discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            speak=True,
            stream=True,
        )
    return overwrites


async def create_discussion_channel(
    guild: discord.Guild,
    category: discord.CategoryChannel,
    ctf_name: str,
    role: discord.Role,
    creator: discord.Member | None,
    bot_member: discord.Member | None,
) -> discord.TextChannel:
    base = normalize_channel_name(ctf_name)
    name = pick_unique_channel_name(category, base)
    return await guild.create_text_channel(
        name=name,
        category=category,
        overwrites=_text_overwrites(guild, role, creator, bot_member),
    )


async def create_voice_channel(
    guild: discord.Guild,
    category: discord.CategoryChannel,
    ctf_name: str,
    role: discord.Role,
    creator: discord.Member | None,
    bot_member: discord.Member | None,
) -> discord.VoiceChannel:
    base = normalize_channel_name(ctf_name)
    name = pick_unique_channel_name(category, f"{base}-voice")
    return await guild.create_voice_channel(
        name=name,
        category=category,
        overwrites=_voice_overwrites(guild, role, creator, bot_member),
    )


async def archive_discussion_channel(
    discussion: discord.TextChannel,
    archive_category: discord.CategoryChannel,
    role: discord.Role | None,
    bot_member: discord.Member | None,
    *,
    creator_id: int,
) -> bool:
    try:
        # The creator's own overwrite would outrank the @everyone deny below. It is
        # matched by stored ID, not a member lookup, so departed creators are removed.
        overwrites = {
            target: overwrite
            for target, overwrite in discussion.overwrites.items()
            if target.id != creator_id and (role is None or target.id != role.id)
        }
        overwrites[discussion.guild.default_role] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=False,
            add_reactions=False,
            create_public_threads=False,
            create_private_threads=False,
            send_messages_in_threads=False,
            send_voice_messages=False,
            send_polls=False,
            read_message_history=True,
        )
        if bot_member is not None:
            # Member subclasses User, but ty's protocol typing rejects it here.
            overwrite = discussion.overwrites_for(cast(discord.User, bot_member))
            overwrite.update(manage_channels=True)
            overwrites[bot_member] = overwrite
        await discussion.edit(category=archive_category, overwrites=overwrites)
        # Changing only the category leaves the old position, so Discord may show the
        # channel anywhere in the archive. edit(position=...) is not used because it
        # takes a guild-wide index and renumbers every text channel in the guild.
        await discussion.move(end=True, category=archive_category)
        return True
    except discord.NotFound:
        # Already gone: success, keeps the periodic loop idempotent
        return True
    except discord.Forbidden:
        logger.warning(
            "Forbidden while archiving discussion channel: channel=%s",
            format_log_channel(discussion),
        )
        return False
    except discord.HTTPException:
        logger.exception(
            "Failed to archive discussion channel: channel=%s",
            format_log_channel(discussion),
        )
        return False


async def delete_voice_channel(
    bot: commands.Bot,
    guild: discord.Guild,
    channel_id: int | None,
) -> bool:
    if channel_id is None:
        return True
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            fetched = await bot.fetch_channel(channel_id)
        except discord.NotFound:
            # Already gone: success, keeps the periodic loop idempotent
            return True
        except discord.Forbidden, discord.HTTPException:
            logger.warning(
                "Failed to fetch voice channel: channel=%s",
                format_log_channel(None, channel_id),
            )
            return False
        channel = fetched if isinstance(fetched, discord.VoiceChannel) else None
    if channel is None:
        return True
    try:
        await channel.delete()
        return True
    except discord.NotFound:
        # Already gone: success, keeps the periodic loop idempotent
        return True
    except discord.Forbidden, discord.HTTPException:
        logger.warning(
            "Failed to delete voice channel: channel=%s",
            format_log_channel(channel),
        )
        return False


def _describe_resource(
    resource: discord.Message
    | discord.Role
    | discord.TextChannel
    | discord.VoiceChannel,
) -> str:
    if isinstance(resource, discord.Message):
        return f"message={resource.id} channel={format_log_channel(resource.channel)}"
    if isinstance(resource, discord.Role):
        return f"role={format_log_role(resource)}"
    return f"channel={format_log_channel(resource)}"


async def cleanup_resources(
    *,
    message: discord.Message | None = None,
    role: discord.Role | None = None,
    discussion: discord.TextChannel | None = None,
    voice: discord.VoiceChannel | None = None,
) -> None:
    # Reverse of the creation order in /ctfteam open
    for resource in (message, voice, discussion, role):
        if resource is None:
            continue
        try:
            await resource.delete()
        except discord.NotFound, discord.Forbidden, discord.HTTPException:
            logger.warning(
                "Failed to cleanup resource: %s", _describe_resource(resource)
            )


async def mark_message_closed(
    channel: discord.TextChannel,
    message_id: int,
) -> bool:
    try:
        message = await channel.fetch_message(message_id)
        if message.content.startswith(CLOSED_HEADER):
            return True
        await message.edit(content=f"{CLOSED_HEADER}\n\n{message.content}")
        return True
    except discord.NotFound:
        # Already gone: success, keeps the periodic loop idempotent
        return True
    except discord.Forbidden, discord.HTTPException:
        logger.warning(
            "Failed to mark recruitment message closed: message=%s channel=%s",
            message_id,
            format_log_channel(channel),
        )
        return False


def _chunk_mentions(mentions: list[str]) -> list[str]:
    chunks: list[str] = []
    current = ""
    for mention in mentions:
        next_value = mention if not current else f"{current} {mention}"
        if len(next_value) > MENTION_CHUNK_SIZE:
            if current:
                chunks.append(current)
            current = mention
        else:
            current = next_value
    if current:
        chunks.append(current)
    return chunks


async def _send_header_then_mentions(
    channel: discord.TextChannel,
    header: str,
    members: list[discord.Member],
) -> tuple[int, bool]:
    success = (
        await send_safely(
            channel,
            header,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    ) is not None
    for chunk in _chunk_mentions([member.mention for member in members]):
        success = (
            await send_safely(
                channel,
                chunk,
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, users=True, roles=False
                ),
            )
        ) is not None and success
    return len(members), success


async def send_start_announcement(
    channel: discord.TextChannel,
    campaign_name: str,
    role: discord.Role,
) -> tuple[int, bool]:
    return await _send_header_then_mentions(
        channel,
        f"🚀 **{campaign_name}** が開始しました!",
        list(role.members),
    )


async def send_close_snapshot(
    channel: discord.TextChannel,
    campaign_name: str,
    role: discord.Role,
) -> tuple[int, bool]:
    members = list(role.members)
    return await _send_header_then_mentions(
        channel,
        f"🔒 **{campaign_name}** の募集が終了しました。\n"
        f"参加メンバー ({len(members)}人):",
        members,
    )


async def send_join_announcement(
    channel: discord.TextChannel,
    member: discord.Member,
    campaign_name: str,
) -> None:
    await send_safely(
        channel,
        f"🙋 {member.mention} が **{campaign_name}** に参加しました。",
        allowed_mentions=discord.AllowedMentions(
            everyone=False,
            # AllowedMentions only reads .id, but ty demands the Snowflake protocol.
            users=cast("list[discord.abc.Snowflake]", [member]),
            roles=False,
        ),
    )


def build_recruitment_message(
    draft: CampaignDraft,
    role: discord.Role,
    discussion_channel: discord.TextChannel,
) -> str:
    end_text = (
        "常設"
        if draft.end_at_unix is None
        else format_timestamp_with_relative(draft.end_at_unix)
    )
    return (
        f"📣 **{draft.ctf_name}** 参加者募集\n\n"
        f"🕐 開始: {format_timestamp_with_relative(draft.start_at_unix)}\n"
        f"🏁 終了: {end_text}\n"
        f"💬 CTFチャンネル: {discussion_channel.mention}\n"
        f"👥 ロール: {role.mention}\n\n"
        f"✅ リアクションを付けると {role.mention} ロールを付与します。"
    )
