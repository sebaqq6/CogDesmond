"""Channel hopping: one queue per guild, the bot follows each track's requester.

Every way of advancing the queue in Audio and red-lavalink ends in
``lavalink.Player.play``, so that is wrapped here, together with ``Player.add``
for the per-user queue limit.
"""
import asyncio

import lavalink
from red_commons.logging import getLogger

from .staff import is_staff

log = getLogger("red.cogs.Audio.musichop")

IDLE_DISCONNECT_SECONDS = 60
IDLE_CHECK_SECONDS = 10
REQUESTER_LEFT_SECONDS = 30
DEFAULT_MAX_PER_USER = 3


class Hop:
    def __init__(self, cog):
        self.cog = cog
        self.limits = {}  # guild id -> max queued tracks per user, 0 = off
        self._moving = set()
        self._idle = {}
        self._left = {}  # guild id -> pending skip after the requester left
        self._watcher = None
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
        self._watcher = asyncio.create_task(self._watch_idle())

    def uninstall(self):
        if self._orig_play is not None:
            lavalink.Player.play = self._orig_play
            lavalink.Player.add = self._orig_add
            self._orig_play = self._orig_add = None
        if self._watcher:
            self._watcher.cancel()
            self._watcher = None
        for task in [*self._idle.values(), *self._left.values()]:
            task.cancel()
        self._idle.clear()
        self._left.clear()

    @staticmethod
    def _requester_id(track):
        return getattr(track.requester, "id", None) or track.extras.get("requester")

    def at_limit(self, player, requester) -> bool:
        limit = self.limits.get(player.guild.id, DEFAULT_MAX_PER_USER)
        if not limit or requester is None or requester.bot:
            return False
        return sum(self._requester_id(t) == requester.id for t in player.queue) >= limit

    async def _next_channel(self, player):
        """Drop tracks whose requester can't be followed.

        Live streams from ordinary users are dropped too: they never end.
        Returns (channel to play the next track in or None to stay, dropped
        tracks, dropped streams).
        """
        dropped, streams = [], []
        while player.queue:
            user_id = self._requester_id(player.queue[0])
            if user_id is None or user_id == player.guild.me.id:  # autoplay
                return None, dropped, streams
            member = player.guild.get_member(user_id)
            channel = member.voice.channel if member and member.voice else None
            if channel and self.cog.can_join_and_speak(channel):
                if player.queue[0].is_stream and not await is_staff(self.cog, player.guild, member):
                    streams.append(player.queue.pop(0))
                    continue
                return channel, dropped, streams
            dropped.append(player.queue.pop(0))
        return None, dropped, streams

    async def play(self, player, orig_play):
        guild = player.guild
        if guild.id in self._moving:
            # A move is in progress and will start the next track itself.
            return
        for tasks in (self._idle, self._left):
            task = tasks.pop(guild.id, None)
            if task:
                task.cancel()
        self._moving.add(guild.id)
        try:
            if player.repeat and player.current is not None:
                player.queue.append(player.current)
                player.current = None
            channel, dropped, streams = await self._next_channel(player)
            if channel and channel != player.channel:
                await self._move(player, channel)
                if not self._still_alive(player):
                    return
            await orig_play(player)
        finally:
            self._moving.discard(guild.id)
        if dropped:
            await self._notify(player, "Pominięto: osoby dodającej nie ma na kanale głosowym", dropped)
        if streams:
            await self._notify(player, "Pominięto: transmisje na żywo tylko dla DJ i moderatorów", streams)
        if player.current is None:
            self._start_idle(player)
            return
        # The requester may have left while the bot was moving.
        member = guild.get_member(self._requester_id(player.current))
        if member and not member.bot:
            self.voice_update(member)

    @staticmethod
    def _listening(member, player) -> bool:
        return bool(member and member.voice and member.voice.channel == player.channel)

    def voice_update(self, member):
        """Start or cancel the skip when the current requester leaves or returns."""
        guild_id = member.guild.id
        try:
            player = lavalink.get_player(guild_id)
        except (lavalink.errors.PlayerNotFound, lavalink.errors.NodeNotFound):
            return
        if player.current is None or self._requester_id(player.current) != member.id:
            return
        task = self._left.get(guild_id)
        if self._listening(member, player):
            if task:
                self._left.pop(guild_id).cancel()
        elif task is None or task.done():
            self._left[guild_id] = asyncio.create_task(
                self._skip_if_gone(player, player.current, member.id)
            )

    async def _skip_if_gone(self, player, track, user_id):
        await asyncio.sleep(REQUESTER_LEFT_SECONDS)
        guild = player.guild
        # Dropped from the dict first, so play() below does not cancel this task.
        self._left.pop(guild.id, None)
        if not self._still_alive(player) or player.current is not track:
            return
        if self._listening(guild.get_member(user_id), player):
            return
        await self._notify(player, "Pominięto: autor utworu wyszedł z kanału", [track])
        if player.current is not track:
            return
        player.current = None  # so that repeat does not queue it again
        await player.play()

    async def _move(self, player, channel):
        # Stop first, so the previous track is not heard in the new channel and
        # move_to() does not resume it. No event: the queue has not ended.
        player.current = None
        player.position = 0
        await player.node.no_event_stop(player.guild.id)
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

    async def _notify(self, player, title, tracks):
        channel = player.guild.get_channel_or_thread(player.fetch("notify_channel"))
        if not channel:
            return
        titles = "\n".join(f"- {t.title}" for t in tracks[:10])
        try:
            await self.cog.send_embed_msg(
                channel,
                title=title,
                description=titles,
            )
        except Exception as exc:
            log.debug("Could not send the skipped tracks notice", exc_info=exc)

    def _start_idle(self, player):
        self._idle[player.guild.id] = asyncio.create_task(self._idle_disconnect(player))

    def check_idle(self):
        """Start the countdown for every connected player with nothing to play.

        Covers the ways into that state which never reach play(): stop, summon,
        a search with no pick, a track that failed to load.
        """
        for player in lavalink.all_players():
            guild_id = player.guild.id
            busy = player.current is not None or player.queue or guild_id in self._moving
            task = self._idle.get(guild_id)
            if not busy and (task is None or task.done()):
                self._start_idle(player)
            elif busy and task:
                self._idle.pop(guild_id).cancel()

    async def _watch_idle(self):
        while True:
            try:
                self.check_idle()
            except Exception as exc:
                log.debug("Idle player check failed", exc_info=exc)
            await asyncio.sleep(IDLE_CHECK_SECONDS)

    async def _idle_disconnect(self, player):
        await asyncio.sleep(IDLE_DISCONNECT_SECONDS)
        self._idle.pop(player.guild.id, None)
        if self._still_alive(player) and player.current is None and not player.queue:
            # No player.stop() first: it would announce "Queue ended" again.
            await player.disconnect()
