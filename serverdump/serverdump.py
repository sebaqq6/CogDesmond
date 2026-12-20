"""serverdump — read-only live view of a guild for a local AI agent.

A local client sends one JSON line to a unix socket:
    {"guild": "test" | "prod", "method": "messages", "args": {"channel": 123, "limit": 50}}
and gets one JSON line back: {"ok": true, "result": ...} or {"ok": false, "error": "..."}.

Only the methods in METHODS exist. None of them writes to Discord (no send, delete,
role/member edits, bans, ...). Every request is logged (method + argument names/ids,
never message content).
"""

import asyncio
import json
import logging
import os
import re
import stat
from datetime import datetime
from typing import Any

import discord

from redbot.core import commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

log = logging.getLogger("red.serverdump")

SOCKET_DIR = "/run/serverdump"
SOCKET_PATH = f"{SOCKET_DIR}/serverdump.sock"

GUILDS_FILE = "guilds.json"  # in the cog data dir, e.g. {"test": 123, "prod": 456}

MAX_REQUEST = 64 * 1024
REQUEST_TIMEOUT = 120
MAX_CONTENT = 4000
LINK_RE = re.compile(r"https?://\S+")
GIF_HOSTS = ("tenor.com", "giphy.com", "klipy.com", ".gif")


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _perm_names(perms: discord.Permissions) -> list[str]:
    return [name for name, value in perms if value]


def _int(args: dict, key: str, default: int | None = None, lo: int = 0, hi: int | None = None) -> int | None:
    value = args.get(key, default)
    if value is None:
        return None
    value = int(value)
    if value < lo:
        value = lo
    if hi is not None and value > hi:
        value = hi
    return value


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, discord.Permissions):
        return _perm_names(value)
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if hasattr(value, "id"):
        return {"id": getattr(value, "id", None), "name": str(getattr(value, "name", value))}
    return str(value)


class ServerDump(commands.Cog):
    """Read-only live guild view over a local unix socket."""

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self._server: asyncio.AbstractServer | None = None
        self._lock = asyncio.Lock()
        self._guilds: dict[str, int] = {}

    async def red_delete_data_for_user(self, **kwargs: Any) -> None:
        return

    async def cog_load(self) -> None:
        guilds_path = cog_data_path(self) / GUILDS_FILE
        if not guilds_path.is_file():
            raise RuntimeError(
                f'{guilds_path} is missing; create it as {{"test": <guild id>, "prod": <guild id>}}'
            )
        self._guilds = {str(k): int(v) for k, v in json.loads(guilds_path.read_text()).items()}
        os.makedirs(SOCKET_DIR, mode=0o700, exist_ok=True)
        os.chmod(SOCKET_DIR, 0o700)
        if os.path.exists(SOCKET_PATH):
            if not stat.S_ISSOCK(os.stat(SOCKET_PATH).st_mode):
                raise RuntimeError(f"{SOCKET_PATH} exists and is not a socket")
            os.unlink(SOCKET_PATH)
        self._server = await asyncio.start_unix_server(
            self._handle, path=SOCKET_PATH, limit=MAX_REQUEST
        )
        os.chmod(SOCKET_PATH, 0o600)
        log.info("serverdump listening on %s", SOCKET_PATH)

    async def cog_unload(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        try:
            os.unlink(SOCKET_PATH)
        except FileNotFoundError:
            pass

    # ---------- socket ----------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            request = json.loads(line.decode("utf-8"))
            response = await asyncio.wait_for(self._run(request), timeout=REQUEST_TIMEOUT)
        except Exception as e:  # noqa: BLE001 - every failure goes back to the client
            log.warning("serverdump request failed: %s: %s", type(e).__name__, e)
            response = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        try:
            writer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
        finally:
            writer.close()

    async def _run(self, request: dict) -> dict:
        key = request.get("guild")
        method = str(request.get("method") or "")
        args = request.get("args") or {}
        if key not in self._guilds:
            return {"ok": False, "error": f"guild must be one of {list(self._guilds)}"}
        handler = self._methods().get(method)
        if handler is None:
            return {"ok": False, "error": f"unknown method; available: {sorted(self._methods())}"}
        if not isinstance(args, dict):
            return {"ok": False, "error": "args must be an object"}

        await self.bot.wait_until_red_ready()
        guild = self.bot.get_guild(self._guilds[key])
        if guild is None:
            return {"ok": False, "error": f"bot is not in guild {self._guilds[key]}"}

        log.info("serverdump %s %s args=%s", key, method, sorted(args))
        async with self._lock:
            result = await handler(guild, args)
        return {"ok": True, "guild": key, "method": method, "result": result}

    def _methods(self) -> dict:
        return {
            "guild": self.m_guild,
            "roles": self.m_roles,
            "channels": self.m_channels,
            "emojis": self.m_emojis,
            "members": self.m_members,
            "member": self.m_member,
            "messages": self.m_messages,
            "message": self.m_message,
            "attachments": self.m_attachments,
            "bans": self.m_bans,
            "audit": self.m_audit,
        }

    # ---------- helpers ----------

    @staticmethod
    def _overwrites(channel: discord.abc.GuildChannel) -> list[dict]:
        out = []
        for target, ow in channel.overwrites.items():
            allow, deny = ow.pair()
            if not allow.value and not deny.value:
                continue
            out.append(
                {
                    "id": target.id,
                    "name": getattr(target, "name", str(target.id)),
                    "type": "role" if isinstance(target, discord.Role) else "member",
                    "allow": _perm_names(allow),
                    "deny": _perm_names(deny),
                }
            )
        return out

    @staticmethod
    def _member(m: discord.Member) -> dict:
        return {
            "id": m.id,
            "name": m.name,
            "display_name": m.display_name,
            "global_name": m.global_name,
            "bot": m.bot,
            "created_at": _iso(m.created_at),
            "joined_at": _iso(m.joined_at),
            "roles": [{"id": r.id, "name": r.name} for r in m.roles if not r.is_default()],
            "timed_out_until": _iso(m.timed_out_until),
            "pending": m.pending,
        }

    async def _channel(self, guild: discord.Guild, args: dict):
        channel_id = _int(args, "channel")
        if channel_id is None:
            raise ValueError("args.channel is required")
        channel = guild.get_channel_or_thread(channel_id)
        if channel is None:
            channel = await guild.fetch_channel(channel_id)
        if channel.guild.id != guild.id:
            raise ValueError("channel is not in this guild")
        return channel

    @staticmethod
    def _readable(guild: discord.Guild, channel) -> None:
        if not hasattr(channel, "history"):
            raise ValueError(f"{channel} has no message history")
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.read_message_history):
            raise ValueError("bot cannot read this channel (View Channel / Read Message History)")

    @staticmethod
    def _message(m: discord.Message) -> dict:
        links = LINK_RE.findall(m.content or "")
        return {
            "id": m.id,
            "channel_id": m.channel.id,
            "author": {"id": m.author.id, "name": m.author.name, "display_name": getattr(m.author, "display_name", m.author.name), "bot": m.author.bot},
            "created_at": _iso(m.created_at),
            "edited_at": _iso(m.edited_at),
            "type": m.type.name,
            "content": (m.content or "")[:MAX_CONTENT],
            "pinned": m.pinned,
            "reference": m.reference.message_id if m.reference else None,
            "attachments": [
                {"filename": a.filename, "url": a.url, "content_type": a.content_type, "size": a.size}
                for a in m.attachments
            ],
            "embeds": [
                {
                    "type": e.type,
                    "url": e.url,
                    "title": e.title,
                    "description": (e.description or "")[:500] or None,
                    "image": e.image.url if e.image else None,
                    "thumbnail": e.thumbnail.url if e.thumbnail else None,
                    "video": e.video.url if e.video else None,
                    "provider": e.provider.name if e.provider else None,
                }
                for e in m.embeds
            ],
            "stickers": [{"id": s.id, "name": s.name} for s in m.stickers],
            "reactions": [{"emoji": str(r.emoji), "count": r.count} for r in m.reactions],
            "links": links,
            "jump_url": m.jump_url,
        }

    def _banstrip(self):
        for name, cog in self.bot.cogs.items():
            if name.lower() == "banstrip":
                return cog
        return None

    # ---------- methods (all read-only) ----------

    async def m_guild(self, guild: discord.Guild, args: dict) -> dict:
        return {
            "id": guild.id,
            "name": guild.name,
            "owner_id": guild.owner_id,
            "created_at": _iso(guild.created_at),
            "member_count": guild.member_count,
            "premium_tier": guild.premium_tier,
            "premium_subscription_count": guild.premium_subscription_count,
            "features": guild.features,
            "verification_level": guild.verification_level.name,
            "roles": len(guild.roles),
            "channels": len(guild.channels),
            "threads": len(guild.threads),
            "emojis": len(guild.emojis),
            "system_channel": guild.system_channel.id if guild.system_channel else None,
            "rules_channel": guild.rules_channel.id if guild.rules_channel else None,
            "bot_permissions": _perm_names(guild.me.guild_permissions),
            "bot_top_role": {"id": guild.me.top_role.id, "name": guild.me.top_role.name, "position": guild.me.top_role.position},
        }

    async def m_roles(self, guild: discord.Guild, args: dict) -> list[dict]:
        out = []
        for r in sorted(guild.roles, key=lambda r: -r.position):
            out.append(
                {
                    "id": r.id,
                    "name": r.name,
                    "position": r.position,
                    "color": f"#{r.color.value:06x}",
                    "hoist": r.hoist,
                    "mentionable": r.mentionable,
                    "managed": r.managed,
                    "members": len(r.members),
                    "permissions": _perm_names(r.permissions),
                }
            )
        return out

    async def m_channels(self, guild: discord.Guild, args: dict) -> list[dict]:
        out = []
        for c in sorted(guild.channels, key=lambda c: (c.category.position if c.category else -1, c.position)):
            out.append(
                {
                    "id": c.id,
                    "name": c.name,
                    "type": c.type.name,
                    "category_id": c.category_id,
                    "category": c.category.name if c.category else None,
                    "position": c.position,
                    "topic": getattr(c, "topic", None),
                    "nsfw": getattr(c, "nsfw", None),
                    "slowmode": getattr(c, "slowmode_delay", None),
                    "overwrites": self._overwrites(c),
                }
            )
        return out

    async def m_emojis(self, guild: discord.Guild, args: dict) -> list[dict]:
        return [
            {"id": e.id, "name": e.name, "animated": e.animated, "url": str(e.url)}
            for e in guild.emojis
        ]

    async def m_members(self, guild: discord.Guild, args: dict) -> list[dict]:
        q = str(args.get("q") or "").strip().lower()
        role = _int(args, "role")
        limit = _int(args, "limit", 25, lo=1, hi=200)
        out = []
        for m in guild.members:
            if role and not any(r.id == role for r in m.roles):
                continue
            if q and not (
                q == str(m.id)
                or q in m.name.lower()
                or q in m.display_name.lower()
                or q in (m.global_name or "").lower()
            ):
                continue
            out.append(self._member(m))
            if len(out) >= limit:
                break
        return out

    async def m_member(self, guild: discord.Guild, args: dict) -> dict:
        user_id = _int(args, "id")
        if user_id is None:
            raise ValueError("args.id is required")
        m = guild.get_member(user_id)
        result: dict[str, Any] = {"in_guild": m is not None}
        if m is not None:
            result["member"] = self._member(m)
            result["guild_permissions"] = _perm_names(m.guild_permissions)
        else:
            try:
                u = await self.bot.fetch_user(user_id)
                result["user"] = {"id": u.id, "name": u.name, "bot": u.bot, "created_at": _iso(u.created_at)}
            except discord.NotFound:
                result["user"] = None
        try:
            ban = await guild.fetch_ban(discord.Object(id=user_id))
            result["discord_ban"] = {"reason": ban.reason}
        except discord.NotFound:
            result["discord_ban"] = None
        except discord.Forbidden:
            result["discord_ban"] = "no permission (Ban Members)"
        cog = self._banstrip()
        if cog is not None:
            try:
                result["banstrip"] = _jsonable(await cog.config.member_from_ids(guild.id, user_id).all())
            except Exception as e:  # noqa: BLE001
                result["banstrip"] = f"error: {type(e).__name__}: {e}"
        return result

    async def m_messages(self, guild: discord.Guild, args: dict) -> dict:
        channel = await self._channel(guild, args)
        self._readable(guild, channel)
        limit = _int(args, "limit", 50, lo=1, hi=100)
        author = _int(args, "author")
        contains = str(args.get("contains") or "").lower()
        filtered = bool(author or contains)
        scan = _int(args, "scan", 1000 if filtered else limit, lo=1, hi=2000)
        before = _int(args, "before")
        after = _int(args, "after")
        oldest_first = bool(args.get("oldest_first")) or (after is not None and before is None)

        kwargs: dict[str, Any] = {"limit": scan, "oldest_first": oldest_first}
        if before:
            kwargs["before"] = discord.Object(id=before)
        if after:
            kwargs["after"] = discord.Object(id=after)

        out, scanned = [], 0
        async for m in channel.history(**kwargs):
            scanned += 1
            if author and m.author.id != author:
                continue
            if contains and contains not in (m.content or "").lower():
                continue
            out.append(self._message(m))
            if len(out) >= limit:
                break
        return {"channel": {"id": channel.id, "name": channel.name}, "scanned": scanned, "count": len(out), "messages": out}

    async def m_message(self, guild: discord.Guild, args: dict) -> dict:
        channel = await self._channel(guild, args)
        self._readable(guild, channel)
        message_id = _int(args, "id")
        if message_id is None:
            raise ValueError("args.id is required")
        return self._message(await channel.fetch_message(message_id))

    async def m_attachments(self, guild: discord.Guild, args: dict) -> dict:
        channel = await self._channel(guild, args)
        self._readable(guild, channel)
        limit = _int(args, "limit", 50, lo=1, hi=200)
        scan = _int(args, "scan", 300, lo=1, hi=2000)
        author = _int(args, "author")
        before = _int(args, "before")
        kwargs: dict[str, Any] = {"limit": scan}
        if before:
            kwargs["before"] = discord.Object(id=before)

        out, scanned = [], 0
        async for m in channel.history(**kwargs):
            scanned += 1
            if author and m.author.id != author:
                continue
            msg = self._message(m)
            gif_links = [l for l in msg["links"] if any(h in l.lower() for h in GIF_HOSTS)]
            media_embeds = [e for e in msg["embeds"] if e["type"] in ("gifv", "image", "video") or e["image"] or e["video"]]
            if not (msg["attachments"] or media_embeds or gif_links or msg["stickers"]):
                continue
            out.append(
                {
                    "message_id": msg["id"],
                    "author": msg["author"],
                    "created_at": msg["created_at"],
                    "jump_url": msg["jump_url"],
                    "attachments": msg["attachments"],
                    "embeds": media_embeds,
                    "gif_links": gif_links,
                    "stickers": msg["stickers"],
                }
            )
            if len(out) >= limit:
                break
        return {"channel": {"id": channel.id, "name": channel.name}, "scanned": scanned, "count": len(out), "items": out}

    async def m_bans(self, guild: discord.Guild, args: dict) -> dict:
        limit = _int(args, "limit", 100, lo=1, hi=1000)
        q = str(args.get("q") or "").strip().lower()
        discord_bans: list[dict] | str = []
        try:
            async for entry in guild.bans(limit=limit):
                u = entry.user
                if q and not (q == str(u.id) or q in u.name.lower() or q in (entry.reason or "").lower()):
                    continue
                discord_bans.append({"id": u.id, "name": u.name, "reason": entry.reason})
        except discord.Forbidden:
            discord_bans = "no permission (Ban Members)"

        banstrip: list[dict] | str | None = None
        cog = self._banstrip()
        if cog is not None:
            try:
                members = (await cog.config.all_members()).get(guild.id, {})
                banstrip = []
                for uid, data in members.items():
                    m = guild.get_member(int(uid))
                    name = m.name if m else None
                    if q and not (q == str(uid) or q in (name or "").lower() or q in str(data.get("reason") or "").lower()):
                        continue
                    banstrip.append({"id": int(uid), "name": name, "in_guild": m is not None, **_jsonable(data)})
            except Exception as e:  # noqa: BLE001
                banstrip = f"error: {type(e).__name__}: {e}"
        return {"discord_bans": discord_bans, "banstrip": banstrip}

    async def m_audit(self, guild: discord.Guild, args: dict) -> dict:
        limit = _int(args, "limit", 50, lo=1, hi=100)
        kwargs: dict[str, Any] = {"limit": limit}
        action = args.get("action")
        if action:
            try:
                kwargs["action"] = discord.AuditLogAction[str(action)]
            except KeyError:
                raise ValueError(f"unknown action {action!r}; e.g. member_role_update, member_update, ban, kick, role_update, channel_update, message_delete") from None
        user = _int(args, "user")
        if user:
            kwargs["user"] = discord.Object(id=user)
        before = _int(args, "before")
        if before:
            kwargs["before"] = discord.Object(id=before)
        target = _int(args, "target")

        out = []
        try:
            async for e in guild.audit_logs(**kwargs):
                if target and getattr(e.target, "id", None) != target:
                    continue
                out.append(
                    {
                        "id": e.id,
                        "created_at": _iso(e.created_at),
                        "action": e.action.name,
                        "user": {"id": e.user.id, "name": e.user.name, "bot": e.user.bot} if e.user else None,
                        "target": _jsonable(e.target),
                        "reason": e.reason,
                        "before": _jsonable(dict(iter(e.changes.before))),
                        "after": _jsonable(dict(iter(e.changes.after))),
                    }
                )
        except discord.Forbidden:
            raise ValueError("bot has no View Audit Log permission") from None
        return {"count": len(out), "entries": out}
