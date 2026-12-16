"""Channel hopping: one queue per guild, the bot follows each track's requester.

Every way of advancing the queue in Audio and red-lavalink ends in
``lavalink.Player.play``, so that is wrapped here, together with ``Player.add``
for the per-user queue limit.
"""
import asyncio

import lavalink
from red_commons.logging import getLogger

log = getLogger("red.cogs.Audio.musichop")

IDLE_DISCONNECT_SECONDS = 60
DEFAULT_MAX_PER_USER = 3


class Hop:
    def __init__(self, cog):
        self.cog = cog
        self.limits = {}  # guild id -> max queued tracks per user, 0 = off
        self._moving = set()
        self._idle = {}
        self._orig_play = None
        self._orig_add = None

    def install(self):
        self._orig_play = orig_play = lavalink.Player.play
        self._orig_add = orig_add = lavalink.Player.add
        hop = self

        async def play(player):
            await hop.play(player, orig_play)

        def add(player, requester, track):
            if not hop.at_limit(player, requester):
                orig_add(player, requester, track)

        lavalink.Player.play = play
        lavalink.Player.add = add

    def uninstall(self):
        if self._orig_play is not None:
            lavalink.Player.play = self._orig_play
            lavalink.Player.add = self._orig_add
            self._orig_play = self._orig_add = None
        for task in self._idle.values():
            task.cancel()
        self._idle.clear()

    @staticmethod
    def _requester_id(track):
        return getattr(track.requester, "id", None) or track.extras.get("requester")

    def at_limit(self, player, requester) -> bool:
        limit = self.limits.get(player.guild.id, DEFAULT_MAX_PER_USER)
        if not limit or requester is None or requester.bot:
            return False
        return sum(self._requester_id(t) == requester.id for t in player.queue) >= limit

    def _next_channel(self, player):
        """Drop tracks whose requester can't be followed.

        Returns (channel to play the next track in or None to stay, dropped tracks).
        """
        dropped = []
        while player.queue:
            user_id = self._requester_id(player.queue[0])
            if user_id is None or user_id == player.guild.me.id:  # autoplay
                return None, dropped
            member = player.guild.get_member(user_id)
            channel = member.voice.channel if member and member.voice else None
            if channel and self.cog.can_join_and_speak(channel):
                return channel, dropped
            dropped.append(player.queue.pop(0))
        return None, dropped

    async def play(self, player, orig_play):
        guild = player.guild
        if guild.id in self._moving:
            # A move is in progress and will start the next track itself.
            return
        task = self._idle.pop(guild.id, None)
        if task:
            task.cancel()
        self._moving.add(guild.id)
        try:
            if player.repeat and player.current is not None:
                player.queue.append(player.current)
                player.current = None
            channel, dropped = self._next_channel(player)
            if channel and channel != player.channel:
                await self._move(player, channel)
                if not self._still_alive(player):
                    return
            await orig_play(player)
        finally:
            self._moving.discard(guild.id)
        if dropped:
            await self._notify_dropped(player, dropped)
        if player.current is None:
            self._idle[guild.id] = asyncio.create_task(self._idle_disconnect(player))

    async def _move(self, player, channel):
        # Stop first, so the previous track is not heard in the new channel and
        # move_to() does not resume it.
        player.current = None
        player.position = 0
        await player.node.stop(player.guild.id)
        deaf = await self.cog.config.guild(player.guild).auto_deafen()
        await player.move_to(channel, self_deaf=deaf)
        for _ in range(50):
            voice = player.guild.me.voice
            if voice and voice.channel == channel:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.5)  # let Lavalink receive the new voice session

    @staticmethod
    def _still_alive(player) -> bool:
        try:
            return lavalink.get_player(player.guild.id) is player
        except lavalink.errors.PlayerNotFound:
            return False

    async def _notify_dropped(self, player, dropped):
        channel = player.guild.get_channel_or_thread(player.fetch("notify_channel"))
        if not channel:
            return
        titles = "\n".join(f"- {t.title}" for t in dropped[:10])
        try:
            await self.cog.send_embed_msg(
                channel,
                title="Pominięto: osoby dodającej nie ma na kanale głosowym",
                description=titles,
            )
        except Exception as exc:
            log.debug("Could not send the skipped tracks notice", exc_info=exc)

    async def _idle_disconnect(self, player):
        await asyncio.sleep(IDLE_DISCONNECT_SECONDS)
        self._idle.pop(player.guild.id, None)
        if self._still_alive(player) and player.current is None and not player.queue:
            await player.stop()
            await player.disconnect()
