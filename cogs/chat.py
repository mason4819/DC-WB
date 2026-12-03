"""AI chat: when the bot is @mentioned (not @everyone) or sent a private message, answer with the
bored, cheeky personality from utils/ai.py. Each person gets AI_DAILY_LIMIT answers per day.

Cost control (the bot is built for very small hosts):
- Message events are only subscribed to when GROQ_API_KEY is set. They arrive for every message
  in every server, so the raw event is looked at first and thrown away unless it is a private
  message or mentions this bot. Nothing else is parsed, no message objects are built, nothing cached.
- The message content intent is not needed: Discord always includes the text of messages that
  mention the bot and of private messages.
"""
import logging
import re

import discord
from discord.ext import commands

import config
import database
from utils import ai

log = logging.getLogger(__name__)

# Message types worth looking at: a normal message and a reply (Discord type numbers 0 and 19).
WORTH_LOOKING_AT = (0, 19)
IGNORED_EVENTS = ("MESSAGE_UPDATE", "MESSAGE_DELETE", "MESSAGE_DELETE_BULK")   # arrive with the intent, never used


def _ignore(data) -> None:
    return None


class ChatCog(commands.Cog, name="Chat"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.history = ai.History()
        self.cooldown = ai.Cooldown(config.AI_COOLDOWN_SECONDS)
        self.notices = ai.Cooldown(600)             # a "limit reached" line at most every 10 minutes per person
        self._originals: dict[str, object] = {}
        self._cleaned_day = ""

    # ------------------------------------------------------------------ cheap filter
    async def cog_load(self) -> None:
        if not config.AI_ENABLED:
            log.info("AI chat is off (no GROQ_API_KEY)")
            return
        parsers = self.bot._connection.parsers
        for name in ("MESSAGE_CREATE", *IGNORED_EVENTS):
            self._originals[name] = parsers.get(name)
        parsers["MESSAGE_CREATE"] = self._parse_message_create
        for name in IGNORED_EVENTS:
            parsers[name] = _ignore
        log.info("AI chat is on (model %s, %d answers per person per day)", config.AI_MODEL, config.AI_DAILY_LIMIT)

    async def cog_unload(self) -> None:
        parsers = self.bot._connection.parsers
        for name, original in self._originals.items():
            if original is not None:
                parsers[name] = original
        self._originals.clear()
        await ai.close()

    def _parse_message_create(self, data: dict) -> None:
        try:
            if not self._worth_it(data):
                return
        except Exception:
            log.exception("Could not look at a message event")
            return
        self._originals["MESSAGE_CREATE"](data)     # discord.py builds the message and dispatches on_message

    def _worth_it(self, data: dict) -> bool:
        me = self.bot.user
        if me is None or data.get("type") not in WORTH_LOOKING_AT or data.get("webhook_id"):
            return False
        author = data.get("author") or {}
        if author.get("bot") or author.get("id") == str(me.id):
            return False
        if "guild_id" not in data:                  # a private message
            return True
        mine = str(me.id)                           # @everyone and @here are not in this list, so they never count
        return any(user.get("id") == mine for user in data.get("mentions") or ())

    # ------------------------------------------------------------------ answering
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        guild = message.guild
        try:
            if guild is not None and not await database.ai_guild_enabled(guild.id):
                return                              # the server's admin has not switched the chat on
            await self._answer(message)
        except database.DatabaseError:
            log.warning("AI chat: database error", exc_info=True)
        except Exception:
            log.exception("AI chat failed")

    async def _answer(self, message: discord.Message) -> None:
        user = message.author
        if not self.cooldown.ready(user.id):
            return                                  # too fast: stay quiet
        if message.guild is not None and not self._can_speak(message):
            return
        self.cooldown.mark(user.id)

        day = ai.today()
        if day != self._cleaned_day:                # once per day: forget old counts
            self._cleaned_day = day
            await database.ai_cleanup(ai.keep_days_from())

        if await database.ai_used(day, user.id) >= config.AI_DAILY_LIMIT:
            await self._notice(message, ai.LIMIT_LINES)
            return
        cap = config.AI_GLOBAL_DAILY_LIMIT
        if cap and await database.ai_used(day, 0) >= cap:
            await self._notice(message, ai.EVERYONE_LIMIT_LINES)
            return

        text = self._text_of(message)
        if not text:
            await self._send(message, ai.pick(ai.EMPTY_LINES))        # only a mention: no need to ask the AI
            return

        mine, total = await database.ai_reserve(day, user.id)         # count it first so two messages cannot slip through
        if mine > config.AI_DAILY_LIMIT or (cap and total > cap):
            await database.ai_refund(day, user.id)
            await self._notice(message, ai.LIMIT_LINES)
            return

        key = (message.channel.id, user.id)
        try:
            async with _typing(message.channel):
                answer = await ai.complete(self.history.get(key), user.display_name, text)
        except ai.ChatError:
            await database.ai_refund(day, user.id)                     # no answer, no count
            await self._notice(message, ai.ERROR_LINES)
            return
        self.history.add(key, text, answer)
        await self._send(message, answer)

    def _can_speak(self, message: discord.Message) -> bool:
        me = message.guild.me
        if me is None:
            return True
        permissions = message.channel.permissions_for(me)
        return permissions.send_messages_in_threads if isinstance(message.channel, discord.Thread) else permissions.send_messages

    def _text_of(self, message: discord.Message) -> str:
        """What the person said: the bot's own mention removed, other mentions turned into names."""
        text = message.content or ""
        me_id = self.bot.user.id
        text = re.sub(rf"<@!?{me_id}>", "", text)
        for member in message.mentions:
            if member.id != me_id:
                text = re.sub(rf"<@!?{member.id}>", f"@{member.display_name}", text)
        for role in message.role_mentions:
            text = text.replace(f"<@&{role.id}>", f"@{role.name}")
        text = ai.clean_input(text)
        if message.attachments:
            text = (text + " " if text else "") + f"（附了 {len(message.attachments)} 個附件，你看不到內容）"
        return text

    async def _notice(self, message: discord.Message, lines: tuple[str, ...]) -> None:
        """A canned line (limit reached, AI broken), but not more than once in a while per person."""
        if self.notices.ready(message.author.id):
            self.notices.mark(message.author.id)
            await self._send(message, ai.pick(lines))

    async def _send(self, message: discord.Message, text: str) -> None:
        try:
            await message.reply(text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return
        except discord.HTTPException as exc:
            log.debug("Reply failed (%s), sending a plain message instead", exc)
        if message.guild is None:
            return
        try:                                        # for example no "read message history": send without the reply link
            await message.channel.send(f"{message.author.mention} {text}",
                                       allowed_mentions=discord.AllowedMentions(users=[message.author]))
        except discord.HTTPException:
            log.debug("Could not answer in channel %s", message.channel.id)


class _typing:
    """Show 'typing...' while the AI thinks, but never fail because of it."""

    def __init__(self, channel) -> None:
        self._context = channel.typing()

    async def __aenter__(self):
        try:
            await self._context.__aenter__()
        except discord.HTTPException:
            self._context = None
        return self

    async def __aexit__(self, *exc) -> None:
        if self._context is not None:
            try:
                await self._context.__aexit__(*exc)
            except discord.HTTPException:
                pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ChatCog(bot))
