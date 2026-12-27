import logging
from contextlib import suppress
from datetime import datetime, timedelta
from io import StringIO

import discord
from discord import app_commands
from redbot.core import commands
from redbot.core.i18n import Translator, cog_i18n
from redbot.core.utils.chat_formatting import humanize_number, text_to_file
from redbot.core.utils.predicates import MessagePredicate

from ..abc import MixinMeta
from ..common.embeds import build_decision_embeds, build_pending_embed
from ..views.voteview import VoteView

log = logging.getLogger("red.vrt.ideaboard.commands.adminbase")
_ = Translator("IdeaBoard", __file__)


@cog_i18n(_)
class AdminBase(MixinMeta):
    def resolve_suggestion_number(self, ctx: commands.Context, number: int | None) -> int | None:
        """Use the given number, or find the suggestion whose discussion thread is the current channel."""
        if number is not None:
            return number
        conf = self.db.get_conf(ctx.guild)
        for num, suggestion in conf.suggestions.items():
            if suggestion.thread_id and suggestion.thread_id == ctx.channel.id:
                return num
        return None

    @commands.hybrid_command(name="approve", description=_("Approve a suggestion."))
    @app_commands.describe(
        number=_("Suggestion number (not needed inside the suggestion's thread)"),
        reason=_("Reason"),
    )
    @commands.guild_only()
    async def approve_suggestion(self, ctx: commands.Context, number: int | None = None, *, reason: str = None):
        """Approve an idea/suggestion."""
        conf = self.db.get_conf(ctx.guild)
        if not conf.approvers:
            txt = _("No approvers have been set! Use the {} command to add one.").format(
                f"`{ctx.clean_prefix}ideaset approverole @role`"
            )
            return await ctx.send(txt)
        if not any(role in [role.id for role in ctx.author.roles] for role in conf.approvers):
            txt = _("You do not have the required roles to approve suggestions.")
            return await ctx.send(txt)

        number = self.resolve_suggestion_number(ctx, number)
        if number is None:
            txt = _("Specify the suggestion number, or run this command inside the suggestion's thread.")
            return await ctx.send(txt, ephemeral=True)

        if not conf.pending:
            txt = _("The pending suggestions channel has not been set!")
            return await ctx.send(txt)
        if not conf.approved:
            txt = _("The approved suggestions channel has not been set!")
            return await ctx.send(txt)

        pending_channel = ctx.guild.get_channel(conf.pending)
        if not pending_channel:
            txt = _("The pending suggestions channel no longer exists!")
            return await ctx.send(txt)
        approved_channel = ctx.guild.get_channel(conf.approved)
        if not approved_channel:
            txt = _("The approved suggestions channel no longer exists!")
            return await ctx.send(txt)

        perms = [
            pending_channel.permissions_for(ctx.me).send_messages,
            pending_channel.permissions_for(ctx.me).embed_links,
            approved_channel.permissions_for(ctx.me).manage_channels,
            approved_channel.permissions_for(ctx.me).embed_links,
        ]
        if not all(perms):
            txt = _("I do not have the required permissions to send messages in the suggestion channels.")
            return await ctx.send(txt)

        suggestion = conf.suggestions.get(number)
        if not suggestion:
            txt = _("That suggestion does not exist!")
            return await ctx.send(txt)

        # The public message stays in the pending channel, it gets edited after the decision
        pending_message = None
        try:
            pending_message = await pending_channel.fetch_message(suggestion.message_id)
        except discord.HTTPException as e:
            txt = _("I couldn't update the pending message: {}").format(e.text)
            await ctx.send(txt)

        author = ctx.guild.get_member(suggestion.author_id)
        thread: discord.Thread | None = None
        if suggestion.thread_id:
            with suppress(discord.NotFound):
                thread = await ctx.guild.fetch_channel(suggestion.thread_id)
                if thread:
                    if conf.delete_threads:
                        with suppress(discord.HTTPException):
                            await thread.delete()
                        thread = None
                    else:
                        # Close and lock the thread
                        newname = thread.name + _(" [Approved]")
                        embeds = build_decision_embeds(
                            bot=self.bot,
                            conf=conf,
                            suggestion=suggestion,
                            number=number,
                            status="approved",
                            approver=ctx.author,
                            reason=reason,
                            thread=None,
                            author=author,
                        )
                        with suppress(discord.HTTPException):
                            await thread.send(embeds=embeds)
                            await thread.edit(archived=True, locked=True, name=newname)

        embeds = build_decision_embeds(
            bot=self.bot,
            conf=conf,
            suggestion=suggestion,
            number=number,
            status="approved",
            approver=ctx.author,
            reason=reason,
            thread=thread,
            author=author,
        )

        try:
            message = await approved_channel.send(embeds=embeds)
        except discord.Forbidden:
            txt = _("I do not have the required permissions to send messages in the approved suggestions channel.")
            return await ctx.send(txt)
        except discord.NotFound:
            txt = _("The approved suggestions channel no longer exists!")
            return await ctx.send(txt)

        # Add stats to users before deleting the suggestion from config
        profile = conf.get_profile(suggestion.author_id)
        profile.suggestions_approved += 1

        for uid in suggestion.upvotes:
            profile = conf.get_profile(uid)
            profile.wins += 1

        for uid in suggestion.downvotes:
            profile = conf.get_profile(uid)
            profile.losses += 1

        member = ctx.guild.get_member(suggestion.author_id)
        if member and conf.dm:
            txt = _("Your [suggestion #{}]({}) has been approved!").format(number, message.jump_url)
            if reason:
                txt += _("\nReason: {}").format(reason)
            try:
                await member.send(txt)
            except discord.Forbidden:
                pass

        if number in conf.suggestions:
            del conf.suggestions[number]

        # Only after the suggestion left the config, so a late vote can't overwrite the result
        if pending_message:
            try:
                await pending_message.edit(embeds=embeds, view=None)
            except discord.HTTPException as e:
                log.warning(f"Failed to update the message of suggestion #{number}: {e}")

        # The command may have been run inside the thread that was just deleted
        with suppress(discord.HTTPException):
            await ctx.send(_("Suggestion #{} has been approved.").format(number))

        await self.save()

    @commands.hybrid_command(name="reject", aliases=["deny"], description=_("Reject a suggestion."))
    @app_commands.describe(
        number=_("Suggestion number (not needed inside the suggestion's thread)"),
        reason=_("Reason"),
    )
    @commands.guild_only()
    async def reject_suggestion(self, ctx: commands.Context, number: int | None = None, *, reason: str = None):
        """Reject an idea/suggestion."""
        conf = self.db.get_conf(ctx.guild)
        if not conf.approvers:
            txt = _("No approvers have been set! Use the {} command to add one.").format(
                f"`{ctx.clean_prefix}ideaset approverole @role`"
            )
            return await ctx.send(txt)
        if not any(role in [role.id for role in ctx.author.roles] for role in conf.approvers):
            txt = _("You do not have the required roles to reject suggestions.")
            return await ctx.send(txt)

        number = self.resolve_suggestion_number(ctx, number)
        if number is None:
            txt = _("Specify the suggestion number, or run this command inside the suggestion's thread.")
            return await ctx.send(txt, ephemeral=True)

        if not conf.pending:
            txt = _("The pending suggestions channel has not been set!")
            return await ctx.send(txt)
        if not conf.rejected:
            txt = _("The rejected suggestions channel has not been set!")
            return await ctx.send(txt)

        pending_channel = ctx.guild.get_channel(conf.pending)
        if not pending_channel:
            txt = _("The pending suggestions channel no longer exists!")
            return await ctx.send(txt)
        rejected_channel = ctx.guild.get_channel(conf.rejected)
        if not rejected_channel:
            txt = _("The rejected suggestions channel no longer exists!")
            return await ctx.send(txt)

        perms = [
            pending_channel.permissions_for(ctx.me).send_messages,
            pending_channel.permissions_for(ctx.me).embed_links,
            rejected_channel.permissions_for(ctx.me).manage_channels,
            rejected_channel.permissions_for(ctx.me).embed_links,
        ]
        if not all(perms):
            txt = _("I do not have the required permissions to send messages in the suggestion channels.")
            return await ctx.send(txt)

        suggestion = conf.suggestions.get(number)
        if not suggestion:
            txt = _("That suggestion does not exist!")
            return await ctx.send(txt)

        # The public message stays in the pending channel, it gets edited after the decision
        pending_message = None
        try:
            pending_message = await pending_channel.fetch_message(suggestion.message_id)
        except discord.HTTPException as e:
            txt = _("I couldn't update the pending message: {}").format(e.text)
            await ctx.send(txt)

        error = await self.finalize_rejection(
            guild=ctx.guild,
            number=number,
            rejected_channel=rejected_channel,
            pending_message=pending_message,
            approver=ctx.author,
            reason=reason,
        )
        if error:
            return await ctx.send(error)

        with suppress(discord.HTTPException):
            await ctx.send(_("Suggestion #{} has been rejected.").format(number))

        await self.save()

    async def finalize_rejection(
        self,
        guild: discord.Guild,
        number: int,
        rejected_channel: discord.TextChannel,
        pending_message: discord.Message | None,
        approver: discord.Member | None,
        reason: str | None,
    ) -> str | None:
        """Reject a suggestion: post the decision, close the thread, update stats, DM the author.

        Shared by the reject command and the auto-reject loop (approver=None).
        Returns an error message, or None on success. Does not save the config.
        """
        conf = self.db.get_conf(guild)
        # Take the suggestion out of the config right away, so a concurrent decision
        # (or a late vote) can't act on it while we await below
        suggestion = conf.suggestions.pop(number, None)
        if not suggestion:
            return _("That suggestion does not exist!")
        auto = approver is None

        def decision_embeds(thread: discord.Thread | None) -> list[discord.Embed]:
            return build_decision_embeds(
                bot=self.bot,
                conf=conf,
                suggestion=suggestion,
                number=number,
                status="rejected",
                approver=approver,
                reason=reason,
                thread=thread,
                author=author,
                auto=auto,
            )

        author = guild.get_member(suggestion.author_id)

        try:
            message = await rejected_channel.send(embeds=decision_embeds(None))
        except (discord.Forbidden, discord.NotFound) as e:
            conf.suggestions[number] = suggestion  # Nothing happened yet, keep it pending
            if isinstance(e, discord.Forbidden):
                return _("I do not have the required permissions to send messages in the denied suggestions channel.")
            return _("The denied suggestions channel no longer exists!")

        thread: discord.Thread | None = None
        if suggestion.thread_id:
            with suppress(discord.NotFound):
                thread = await guild.fetch_channel(suggestion.thread_id)
                if thread:
                    if conf.delete_threads:
                        with suppress(discord.HTTPException):
                            await thread.delete()
                        thread = None
                    else:
                        # Close and lock the thread
                        newname = thread.name + _(" [Rejected]")
                        with suppress(discord.HTTPException):
                            await thread.send(embeds=decision_embeds(None))
                            await thread.edit(archived=True, locked=True, name=newname)
        if thread is not None:
            # Add the thread link to the decision now that we know it survived
            with suppress(discord.HTTPException):
                await message.edit(embeds=decision_embeds(thread))

        profile = conf.get_profile(suggestion.author_id)
        profile.suggestions_denied += 1

        for uid in suggestion.upvotes:
            profile = conf.get_profile(uid)
            profile.losses += 1

        for uid in suggestion.downvotes:
            profile = conf.get_profile(uid)
            profile.wins += 1

        if author and conf.dm:
            txt = _("Your [suggestion #{}]({}) has been rejected!").format(number, message.jump_url)
            if reason:
                txt += _("\nReason: {}").format(reason)
            with suppress(discord.HTTPException):
                await author.send(txt)

        if pending_message:
            try:
                await pending_message.edit(embeds=decision_embeds(thread), view=None)
            except discord.HTTPException as e:
                log.warning(f"Failed to update the message of suggestion #{number}: {e}")
        return None

    async def auto_reject_stale(self) -> None:
        """Reject pending suggestions that got too few votes (up + down) within the configured days."""
        now = datetime.now()
        changed = False
        for gid, conf in list(self.db.configs.items()):
            if not conf.auto_reject_days or not conf.auto_reject_min_votes or not conf.suggestions:
                continue
            guild = self.bot.get_guild(gid)
            if not guild:
                continue
            pending_channel = guild.get_channel(conf.pending)
            rejected_channel = guild.get_channel(conf.rejected)
            if not pending_channel or not rejected_channel:
                log.warning(f"Auto-reject skipped in {guild.name}: pending or rejected channel is missing")
                continue
            cutoff = now - timedelta(days=conf.auto_reject_days)
            for number in sorted(conf.suggestions):
                suggestion = conf.suggestions.get(number)
                if not suggestion:
                    continue
                if suggestion.created_local > cutoff:
                    continue
                votes = suggestion.total_votes
                if votes >= conf.auto_reject_min_votes:
                    continue

                pending_message = None
                try:
                    pending_message = await pending_channel.fetch_message(suggestion.message_id)
                except discord.HTTPException as e:
                    log.warning(f"Auto-reject: couldn't fetch the message of suggestion #{number}: {e}")

                reason = _("Not enough votes: {} of the required {} within {} days.").format(
                    votes, conf.auto_reject_min_votes, conf.auto_reject_days
                )
                try:
                    error = await self.finalize_rejection(
                        guild=guild,
                        number=number,
                        rejected_channel=rejected_channel,
                        pending_message=pending_message,
                        approver=None,
                        reason=reason,
                    )
                except Exception as e:
                    log.exception(f"Auto-reject of suggestion #{number} in {guild.name} failed", exc_info=e)
                    continue
                if error:
                    log.warning(f"Auto-reject of suggestion #{number} in {guild.name} failed: {error}")
                    continue
                changed = True
                log.info(f"Auto-rejected suggestion #{number} in {guild.name} ({votes} votes)")
        if changed:
            await self.save()

    @commands.hybrid_command(
        name="viewvotes",
        description=_("View the current upvoters and downvoters of a suggestion."),
    )
    @app_commands.describe(number=_("Suggestion number to view votes for"))
    @commands.guild_only()
    @app_commands.checks.has_permissions(manage_messages=True)
    @app_commands.checks.bot_has_permissions(attach_files=True, embed_links=True)
    @commands.bot_has_permissions(attach_files=True, embed_links=True)
    @commands.mod_or_permissions(manage_messages=True)
    async def view_votes(self, ctx: commands.Context, number: int):
        """View the list of who has upvoted and who has downvoted a suggestion."""
        conf = self.db.get_conf(ctx.guild)

        if not conf.approvers:
            txt = _("No approvers have been set! Use the {} command to add one.").format(
                f"`{ctx.clean_prefix}ideaset approverole @role`"
            )
            return await ctx.send(txt, ephemeral=True)

        if not any(role in [role.id for role in ctx.author.roles] for role in conf.approvers):
            txt = _("You do not have the required roles to inspect suggestions.")
            return await ctx.send(txt, ephemeral=True)

        suggestion = conf.suggestions.get(number)
        if not suggestion:
            await ctx.send(_("That suggestion does not exist!"), ephemeral=True)
            return

        pending = ctx.guild.get_channel(conf.pending)
        if pending:
            try:
                await pending.fetch_message(suggestion.message_id)
            except discord.HTTPException:
                txt = _(
                    "I cannot find the message associated with this suggestion, would you like me to repost it? (y/n)"
                )
                msg = await ctx.send(txt)
                pred = MessagePredicate.yes_or_no(ctx)
                await self.bot.wait_for("message", check=pred)
                if pred.result:
                    user = ctx.guild.get_member(suggestion.author_id) or await self.bot.get_or_fetch_user(
                        suggestion.author_id
                    )
                    embed = build_pending_embed(
                        bot=self.bot,
                        conf=conf,
                        suggestion=suggestion,
                        number=number,
                        author=user,
                        anonymous=conf.anonymous,
                        show_votes=conf.show_vote_counts,
                        guild_id=ctx.guild.id,
                    )
                    view = VoteView(self, ctx.guild, number, suggestion.id)
                    message = await pending.send(embed=embed, view=view)
                    self.views.append(view)
                    conf.suggestions[number].message_id = message.id
                    await self.save()
                    await msg.edit(content=_("Suggestion #{} has been reposted.").format(number))
                else:
                    txt = _("Not reposting Suggestion #{}.\n").format(number)
                    txt += _("You can remove it from the config by typing {}").format(
                        f"`{ctx.clean_prefix}ideaset cleanup`"
                    )
                    await msg.edit(content=txt)

        embed = discord.Embed(
            color=discord.Color.blue(),
            title=_("Votes for Suggestion #{}").format(number),
            description=suggestion.content,
            timestamp=suggestion.created,
        )

        upvoter_ids = suggestion.upvotes
        downvoter_ids = suggestion.downvotes

        upvoter_mentions = ", ".join(f"<@{uid}>" for uid in upvoter_ids)
        downvoter_mentions = ", ".join(f"<@{uid}>" for uid in downvoter_ids)

        upvoters_label = _("Upvoters ({})").format(len(upvoter_ids)) if upvoter_ids else _("No upvotes yet")
        downvoters_label = _("Downvoters ({})").format(len(downvoter_ids)) if downvoter_ids else _("No downvotes yet")

        file = None
        if len(upvoter_mentions) > 1024 or len(downvoter_mentions) > 1024:
            embed.add_field(name=upvoters_label, value=humanize_number(len(upvoter_ids) or _("N/A")), inline=False)
            embed.add_field(name=downvoters_label, value=humanize_number(len(upvoter_ids) or _("N/A")), inline=False)

            raw = StringIO()
            raw.write(_("Upvoters ({}):\n").format(len(upvoter_ids)))
            for uid in upvoter_ids:
                member = ctx.guild.get_member(uid)
                if member:
                    raw.write(f"{member.name} ({member.id})\n")
                else:
                    raw.write(f"LEFT SERVER ({uid})\n")

            raw.write(_("\nDownvoters ({}):\n").format(len(downvoter_ids)))
            for uid in downvoter_ids:
                member = ctx.guild.get_member(uid)
                if member:
                    raw.write(f"{member.name} ({member.id})\n")
                else:
                    raw.write(f"LEFT SERVER ({uid})\n")

            file = text_to_file(raw.getvalue(), filename="votes.txt")

        else:
            embed.add_field(name=upvoters_label, value=upvoter_mentions or _("N/A"), inline=False)
            embed.add_field(name=downvoters_label, value=downvoter_mentions or _("N/A"), inline=False)

        author = ctx.guild.get_member(suggestion.author_id)
        if author:
            embed.set_footer(
                text=_("Suggested by {}").format(f"{author.name} ({author.id})"), icon_url=author.display_avatar
            )
        else:
            user = await self.bot.fetch_user(suggestion.author_id)
            embed.set_footer(text=_("Suggested by {} [No longer in server]").format(f"{user.name} ({user.id})"))

        await ctx.send(embed=embed, file=file, ephemeral=True)

    @commands.hybrid_command(
        name="refresh",
        description=_("Refresh the buttons on a suggestion if it gets stuck."),
    )
    @app_commands.describe(number=_("Suggestion number to view votes for"))
    @commands.guild_only()
    @app_commands.checks.has_permissions(manage_messages=True)
    @commands.bot_has_permissions(attach_files=True, embed_links=True)
    async def refresh_suggestion(self, ctx: commands.Context, number: int):
        """Refresh the buttons on a suggestion if it gets stuck."""
        conf = self.db.get_conf(ctx.guild)

        if not conf.approvers:
            txt = _("No approvers have been set! Use the {} command to add one.").format(
                f"`{ctx.clean_prefix}ideaset approverole @role`"
            )
            return await ctx.send(txt, ephemeral=True)

        if not any(role in [role.id for role in ctx.author.roles] for role in conf.approvers):
            txt = _("You do not have the required roles to refresh suggestions.")
            return await ctx.send(txt, ephemeral=True)

        suggestion = conf.suggestions.get(number)
        if not suggestion:
            await ctx.send(_("That suggestion does not exist!"), ephemeral=True)
            return

        pending = ctx.guild.get_channel(conf.pending)
        if not pending:
            txt = _("The pending suggestions channel no longer exists!")
            return await ctx.send(txt, ephemeral=True)

        try:
            message = await pending.fetch_message(suggestion.message_id)
        except discord.HTTPException:
            txt = _("I cannot find the message associated with this suggestion.")
            return await ctx.send(txt, ephemeral=True)

        view = VoteView(self, ctx.guild, number, suggestion.id)
        await message.edit(view=view)
        self.views.append(view)
        await ctx.send(_("Suggestion #{} has been refreshed.").format(number), ephemeral=True)

    @reject_suggestion.autocomplete("number")
    @approve_suggestion.autocomplete("number")
    @refresh_suggestion.autocomplete("number")
    @view_votes.autocomplete("number")
    async def suggest_autocomplete(self, interaction: discord.Interaction, current: str):
        conf = self.db.get_conf(interaction.guild)
        opened = [str(i) for i in conf.suggestions]
        if current:
            return [app_commands.Choice(name=i, value=i) for i in opened if i.startswith(current)][:25]
        return [app_commands.Choice(name=i, value=i) for i in opened][:25]
