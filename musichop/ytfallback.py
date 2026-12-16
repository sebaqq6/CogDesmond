"""yt-dlp fallback for YouTube videos the Lavalink plugin fails to play.

yt-dlp resolves the direct audio address and Lavalink plays it through its HTTP
source. Addresses expire, so they are resolved only when a track has failed.
"""
import asyncio
from typing import Optional
from urllib.parse import urlparse

import lavalink
from red_commons.logging import getLogger

log = getLogger("red.cogs.Audio.musichop")

RESOLVE_TIMEOUT_SECONDS = 30
# YouTube refuses some requests at random ("confirm you're not a bot").
ATTEMPTS = 3
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}


def is_youtube_url(url: str) -> bool:
    parsed = urlparse(url or "")
    return parsed.scheme in ("http", "https") and parsed.hostname in _YOUTUBE_HOSTS


def _extract(url: str) -> dict:
    import yt_dlp

    options = {
        "format": "bestaudio[protocol^=http]/best[protocol^=http]",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "cachedir": False,
        "socket_timeout": 10,
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        return ydl.extract_info(url, download=False)


async def load(player: lavalink.Player, url: str) -> Optional[lavalink.Track]:
    """Return a playable track for a YouTube video URL, or None."""
    if not is_youtube_url(url):
        return None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            info = await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(None, _extract, url),
                RESOLVE_TIMEOUT_SECONDS,
            )
            if not info or info.get("is_live") or not info.get("url"):
                return None
            result = await player.load_tracks(info["url"])
            break
        except Exception as exc:
            # The message can carry a signed stream address, so log only the type.
            log.warning(
                "yt-dlp fallback attempt %s/%s failed for %s: %s",
                attempt,
                ATTEMPTS,
                url,
                type(exc).__name__,
            )
            if attempt == ATTEMPTS or isinstance(exc, ImportError):
                return None
            await asyncio.sleep(attempt)
    if not result.tracks:
        log.warning("Lavalink could not load the yt-dlp stream for %s", url)
        return None

    track = result.tracks[0]
    track.uri = url
    track.title = info.get("title") or track.title
    track.author = info.get("uploader") or track.author
    track.is_stream = False
    if info.get("duration"):
        track.length = int(info["duration"] * 1000)
    track._info["identifier"] = info.get("id")  # used for the thumbnail
    track.extras = {"ytdlp": True}
    log.info("Playing %s through the yt-dlp fallback", url)
    return track


async def replace_failed(player: lavalink.Player, failed: Optional[lavalink.Track]) -> bool:
    """Replay a failed track through yt-dlp.

    Returns True if nothing is left for the error handler to do.
    """
    if failed is None or failed.extras.get("ytdlp") or failed.is_stream:
        return False
    if not is_youtube_url(failed.uri):
        return False
    track = await load(player, failed.uri)
    if player.current is not failed:
        # Skipped or stopped while yt-dlp was working.
        return True
    if track is None:
        return False
    track.title = failed.title or track.title
    track.author = failed.author or track.author
    track.requester = failed.requester
    track.extras = dict(failed.extras, ytdlp=True)
    track.start_timestamp = failed.start_timestamp
    player.queue.insert(0, track)
    if player.repeat:
        player.current = None
    await player.skip()
    return True
