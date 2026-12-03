import re
from collections.abc import Sequence

import discord
from discord.ext import commands

from ctfbot.errors import ServiceError
from ctfbot.log import logger
from ctfbot.runtime import get_runtime

MAX_MESSAGE_CONTENT_LENGTH = 1900  # Margin under Discord's 2000-char message limit
MAX_EMBED_DESCRIPTION_LENGTH = 4096
MAX_CHANNEL_NAME_LENGTH = 100


def _format_log_entity(
    entity: object | None, entity_id: int | None, *, prefix: str = ""
) -> str:
    identifier = getattr(entity, "id", None)
    if not isinstance(identifier, int):
        identifier = entity_id if isinstance(entity_id, int) else None
    name = getattr(entity, "name", None)
    if not isinstance(name, str) or not name:
        name = None
    label = f"{prefix}{name}" if name else "unknown"
    return f"{label}({identifier})" if identifier is not None else label


def format_log_user(user: object | None, user_id: int | None = None) -> str:
    return _format_log_entity(user, user_id)


def format_log_channel(channel: object | None, channel_id: int | None = None) -> str:
    return _format_log_entity(channel, channel_id, prefix="#")


def format_log_role(role: object | None, role_id: int | None = None) -> str:
    return _format_log_entity(role, role_id)


def format_log_guild(guild: object | None, guild_id: int | None = None) -> str:
    return _format_log_entity(guild, guild_id)


def normalize_channel_name(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9\-]", "-", value.lower())
    normalized = re.sub(r"-+", "-", normalized).strip("-")
    return normalized[:MAX_CHANNEL_NAME_LENGTH].rstrip("-")


def require_guild(interaction: discord.Interaction) -> discord.Guild:
    guild = interaction.guild
    if guild is None:
        raise ServiceError("サーバー内で実行してください。")
    return guild


async def send_safely(
    channel: discord.abc.Messageable,
    content: str | None = None,
    embed: discord.Embed | None = None,
    allowed_mentions: discord.AllowedMentions | None = None,
) -> discord.Message | None:
    try:
        # discord.py's send() overloads reject explicit None for embed/allowed_mentions
        if embed is not None and allowed_mentions is not None:
            return await channel.send(
                content, embed=embed, allowed_mentions=allowed_mentions
            )
        if embed is not None:
            return await channel.send(content, embed=embed)
        if allowed_mentions is not None:
            return await channel.send(content, allowed_mentions=allowed_mentions)
        return await channel.send(content)
    except discord.HTTPException:
        logger.exception(
            "Failed to send message safely: channel=%s",
            format_log_channel(channel),
        )
        return None


async def send_interaction(
    interaction: discord.Interaction,
    content: str,
    ephemeral: bool = True,
) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(
                content,
                ephemeral=ephemeral,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.response.send_message(
                content,
                ephemeral=ephemeral,
                allowed_mentions=discord.AllowedMentions.none(),
            )
    except (
        discord.InteractionResponded,
        discord.NotFound,
        discord.HTTPException,
    ):
        logger.exception(
            "Failed to send interaction response: user=%s channel=%s",
            format_log_user(interaction.user),
            format_log_channel(interaction.channel, interaction.channel_id),
        )


def format_timestamp_with_relative(value: int | None, *, style: str = "f") -> str:
    if value is None:
        return "-"
    return f"<t:{value}:{style}> (<t:{value}:R>)"


def is_markdown_link_safe(value: str) -> bool:
    return bool(value) and not any(ch in value for ch in "]()")


def sanitize_audit_text(value: object) -> str:
    normalized = re.sub(r"\s+", " ", str(value)).strip()
    # Zero-width space keeps user input from pinging
    return normalized.replace("<@", "<@\u200b")


# The embed default is for sota-bot, which pages embed descriptions with it.
def paginate_lines(
    lines: Sequence[str], limit: int = MAX_EMBED_DESCRIPTION_LENGTH
) -> list[str]:
    pages: list[str] = []
    current = ""
    for line in lines:
        # Empty lines must be visited so separators between lines are preserved.
        for start in range(0, len(line) or 1, limit):
            fragment = line[start : start + limit]
            candidate = current + "\n" + fragment if current else fragment
            if current and len(candidate) > limit:
                pages.append(current)
                current = fragment
            else:
                current = candidate

    return [*pages, current] if current else pages


# Callers sanitize user input themselves: sanitizing every line here would also
# break the mentions the bot shows on purpose (e.g. the executor).
async def send_audit_message(bot: commands.Bot, lines: Sequence[str]) -> None:
    runtime = get_runtime(bot)
    channel = await resolve_messageable(bot, runtime.settings.bot_channel_id)
    if channel is None:
        return
    content = "\n".join(lines)
    if len(content) > MAX_MESSAGE_CONTENT_LENGTH:
        content = content[: MAX_MESSAGE_CONTENT_LENGTH - 3] + "..."
    await send_safely(channel, content, allowed_mentions=discord.AllowedMentions.none())


async def log_audit(
    bot: commands.Bot,
    interaction: discord.Interaction,
    *,
    command_name: str,
    details: Sequence[str] = (),
) -> None:
    channel_ref = (
        f"<#{interaction.channel_id}>"
        if interaction.channel_id is not None
        else "unknown"
    )
    # Sent with AllowedMentions.none(), so the mention renders without notifying
    lines = [
        f"📝 <@{interaction.user.id}> "
        f"が {channel_ref} で "
        f"`/{sanitize_audit_text(command_name)}` を実行しました。"
    ]
    lines.extend(f"- {sanitize_audit_text(item)}" for item in details)
    await send_audit_message(bot, lines)


async def resolve_messageable(
    bot: commands.Bot,
    channel_id: int | None,
) -> discord.abc.Messageable | None:
    if channel_id is None:
        return None
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except discord.NotFound, discord.Forbidden, discord.HTTPException:
            logger.warning(
                "Failed to resolve channel: channel=%s",
                format_log_channel(None, channel_id),
            )
            return None
    if isinstance(channel, discord.abc.Messageable):
        return channel
    logger.warning(
        "Channel is not messageable: channel=%s", format_log_channel(channel)
    )
    return None


async def fetch_member(
    guild: discord.Guild,
    user_id: int,
) -> discord.Member | None:
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound, discord.Forbidden, discord.HTTPException:
        return None
