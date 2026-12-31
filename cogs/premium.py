"""/啟用: turn on the advanced features of a server with a one-time licence key.

The key is typed as a command option, which only the person who used the command can see (the
answer is private). Everything else about the advanced features is in utils/premium.py and the
"進階功能" page of the /設定 panel.
"""

import logging

import discord
from discord import app_commands
from discord.ext import commands

import database
from utils import premium
from utils.access import require_authorized

log = logging.getLogger(__name__)


class PremiumCog(commands.Cog, name="Premium"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="啟用", description="輸入序號，啟用這個伺服器的進階功能")
    @app_commands.rename(key="序號")
    @app_commands.describe(key="格式 XXXXXX-XXXXXX-XXXXXX-XXX，每組序號只能使用一次")
    @app_commands.guild_only()
    @app_commands.check(require_authorized)
    @app_commands.checks.cooldown(1, 3.0, key=lambda i: (i.guild_id, i.user.id))
    async def activate(self, interaction: discord.Interaction, key: app_commands.Range[str, 1, 40]) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            ok, message = await premium.activate(interaction.guild_id, interaction.user.id, key)
        except database.DatabaseError:
            log.warning("Database error while activating guild %s", interaction.guild_id, exc_info=True)
            ok, message = False, "資料庫目前無法使用，序號沒有被使用，請稍後再試。"
        if ok:
            log.info("Advanced features activated for guild %s by user %s", interaction.guild_id, interaction.user.id)
        await interaction.followup.send(message, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PremiumCog(bot))
