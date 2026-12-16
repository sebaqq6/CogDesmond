"""Commands that change playback for every channel are limited to DJ and mods."""
import functools
from types import SimpleNamespace


def staff_only(func):
    """Put it directly above ``async def``, below all command decorators.

    The check is in the callback itself, so reaction buttons that call
    ``ctx.invoke`` are covered too.
    """

    @functools.wraps(func)
    async def wrapper(self, ctx, *args, **kwargs):
        if not (
            await self._has_dj_role(ctx, ctx.author)
            or await self._can_instaskip(ctx, ctx.author)
        ):
            return await self.send_embed_msg(
                ctx,
                title="Brak uprawnień",
                description="Tej komendy może użyć tylko DJ lub moderator.",
            )
        return await func(self, ctx, *args, **kwargs)

    return wrapper


async def is_staff(cog, guild, member) -> bool:
    """Same rule as ``staff_only``, for places without a command context."""
    if member.id == guild.owner_id or await cog.bot.is_owner(member):
        return True
    if await cog.bot.is_mod(member):
        return True
    return await cog._has_dj_role(SimpleNamespace(guild=guild), member)
