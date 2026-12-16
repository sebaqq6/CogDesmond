import logging

import discord
from redbot.core import commands
from redbot.core.i18n import Translator

from ..abc import MixinMeta

log = logging.getLogger("red.vrt.ideaboard.listeners")

_ = Translator("IdeaBoard", __file__)


class Listeners(MixinMeta):
    @commands.Cog.listener()
    async def on_assistant_cog_add(self, cog: commands.Cog):
        schema = {
            "name": "get_user_suggestion_stats",
            "description": ("Get the current user's suggestion stats, including votes, wins, and losses.\n"),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        }
        await cog.register_function(self.qualified_name, schema, category="utility")

    async def get_user_suggestion_stats(self, user: discord.Member, *args, **kwargs):
        """Get the number of suggestions a user has submitted"""
        conf = self.db.get_conf(user.guild)
        profile = conf.get_profile(user)
        txt = (
            f"Suggestion Stats for {user.display_name}\n"
            f"Total suggestions that the user made: {profile.suggestions_made}\n"
            f"Suggestions user made that were approved: {profile.suggestions_approved}\n"
            f"Suggestions user made that were denied: {profile.suggestions_denied}\n"
            f"Total upvotes: {profile.upvotes}\n"
            f"Total downvotes: {profile.downvotes}\n"
            f"Suggestions user voted on that won in their favor: {profile.wins}\n"
            f"Suggestions user voted on that did not go in their favor: {profile.losses}\n"
        )
        return txt

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Keep the sticky 'Submit suggestion' message at the bottom of the pending channel"""
        if message.guild is None:
            return
        conf = self.db.configs.get(message.guild.id)
        if not conf or not conf.sticky_enabled or message.channel.id != conf.pending:
            return
        if self.is_sticky_message(message):
            return
        self.schedule_sticky(message.guild.id)

    # Raw events also fire for messages that are not cached (e.g. posted before a restart)
    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.drop_suggestions(payload.guild_id, {payload.message_id})

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self.drop_suggestions(payload.guild_id, payload.message_ids)

    async def drop_suggestions(self, guild_id: int | None, message_ids: set[int]) -> None:
        """Forget open suggestions whose message was deleted (moderation) and remove their threads."""
        if not self.initialized or not (guild := self.bot.get_guild(guild_id or 0)):
            return
        conf = self.db.configs.get(guild.id)
        if not conf:
            return
        removed = {n: s for n, s in conf.suggestions.items() if s.message_id in message_ids}
        if not removed:
            return

        # Update the config first, so nothing else can act on these suggestions while threads are deleted
        for num, suggestion in removed.items():
            del conf.suggestions[num]
            author = conf.get_profile(suggestion.author_id)
            author.suggestions_made -= 1
            author.upvotes_received -= len(suggestion.upvotes)
            author.downvotes_received -= len(suggestion.downvotes)
            for uid in suggestion.upvotes:
                conf.get_profile(uid).upvotes -= 1
            for uid in suggestion.downvotes:
                conf.get_profile(uid).downvotes -= 1
        await self.save()

        # The thread is deleted and the content is never posted again
        for num, suggestion in removed.items():
            log.info(f"Suggestion #{num} had its message deleted in {guild.name} ({guild.id})")
            if not suggestion.thread_id:
                continue
            try:
                thread = await guild.fetch_channel(suggestion.thread_id)
                await thread.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as e:
                log.warning(f"Failed to delete the thread of suggestion #{num}: {e}")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        """Remove all votes from a user when they leave the server"""
        if member.guild is None:
            return
        conf = self.db.get_conf(member.guild)
        if member.id not in conf.profiles:
            return
        purged = False
        for num, suggestion in conf.suggestions.copy().items():
            if member.id in suggestion.upvotes:
                conf.suggestions[num].upvotes.remove(member.id)
                purged = True
            if member.id in suggestion.downvotes:
                conf.suggestions[num].downvotes.remove(member.id)
                purged = True
        if purged:
            await self.save()
            log.info(
                f"Votes from {member.display_name} ({member.id}) were purged in {member.guild.name} ({member.guild.id})"
            )
