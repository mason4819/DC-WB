"""AI chat: answers when the bot is mentioned, or in a private message.

Mentions and private messages carry their text without the privileged Message Content intent.
Conversation memory and the daily counter live in RAM only and reset when the bot restarts.
"""

import collections
import datetime
import logging
import re
import time

import discord
from discord.ext import commands

import config
from utils import ai

log = logging.getLogger(__name__)

HISTORY_MESSAGES = 6
HISTORY_SECONDS = 30 * 60
HISTORY_CHATS = 200
MAX_INPUT = 2000
TAIPEI = datetime.timezone(datetime.timedelta(hours=8))
NO_PINGS = discord.AllowedMentions.none()


class ChatCog(commands.Cog, name="Chat"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.history: collections.OrderedDict = collections.OrderedDict()  # (channel, user) -> (time, messages)
        self.day = None
        self.used: collections.Counter = collections.Counter()
        self.busy: set[int] = set()  # users with an answer on the way

    def take_turn(self, user_id: int) -> bool:
        today = datetime.datetime.now(TAIPEI).date()
        if today != self.day:
            self.day = today
            self.used.clear()
        if self.used[user_id] >= config.AI_DAILY_LIMIT:
            return False
        self.used[user_id] += 1
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        me = self.bot.user
        if message.author.bot or me is None:
            return
        if message.guild is not None and (message.mention_everyone or me not in message.mentions):
            return
        if not ai.is_enabled():  # say so instead of staying silent
            log.warning("AI chat: no API key is set on this host")
            try:
                await message.reply("非常抱歉，聊天功能尚未設定完成（主機缺少 AI 金鑰）。", allowed_mentions=NO_PINGS)
            except discord.HTTPException:
                pass
            return
        text = re.sub(rf"<@!?{me.id}>", "", message.content).strip()[:MAX_INPUT]
        user_id = message.author.id
        if user_id in self.busy:
            return
        self.busy.add(user_id)
        try:
            await self.answer(message, text or "（對方只是叫了你一聲，請打個招呼）")
        except discord.HTTPException as exc:
            log.warning("Could not answer in channel %s (%s)", message.channel.id, type(exc).__name__)
        finally:
            self.busy.discard(user_id)

    async def answer(self, message: discord.Message, text: str) -> None:
        if not self.take_turn(message.author.id):
            await message.reply("今天和你聊了很多呢，我們明天再繼續好嗎？", allowed_mentions=NO_PINGS)
            return
        key = (message.channel.id, message.author.id)
        stamp, past = self.history.pop(key, (0.0, []))
        if time.monotonic() - stamp > HISTORY_SECONDS:
            past = []
        messages = [*past, {"role": "user", "content": text}]

        async with message.channel.typing():
            answer = await ai.reply(messages)
        if answer is None:
            self.used[message.author.id] -= 1  # a failed answer does not count
            await message.reply("非常抱歉，我現在暫時無法回答，請你稍後再試一次。", allowed_mentions=NO_PINGS)
            return

        self.history[key] = (
            time.monotonic(),
            [*messages, {"role": "assistant", "content": answer}][-HISTORY_MESSAGES:],
        )
        while len(self.history) > HISTORY_CHATS:
            self.history.popitem(last=False)
        await message.reply(answer[:2000], allowed_mentions=NO_PINGS)
        for start in range(2000, min(len(answer), 6000), 2000):
            await message.channel.send(answer[start : start + 2000], allowed_mentions=NO_PINGS)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ChatCog(bot))
