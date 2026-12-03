"""Chat page of the /設定 panel: switch the AI chat on or off for this server."""
import discord

import config
import database
from panels.base import DANGER, SUCCESS, PanelView, go_home, make_button, on_off


class ChatView(PanelView):
    @classmethod
    async def create(cls, bot, opener: discord.Interaction) -> "ChatView":
        view = cls(bot, opener)
        view.heading("聊天功能", "被標記時，用厭世又嘴欠的語氣陪你聊天")
        view.divider()
        if not config.AI_ENABLED:
            view.text("目前無法使用：機器人擁有者還沒有設定 `GROQ_API_KEY`。")
            view.divider()
            view.buttons(make_button("返回", view._back))
            view.footer()
            return view

        enabled = await database.ai_guild_enabled(opener.guild_id)
        view.enabled = enabled
        view.item("這個伺服器", on_off(enabled), "停用" if enabled else "啟用", view._toggle,
                  style=DANGER if enabled else SUCCESS)
        view.text("**運作方式**\n"
                  f"- 在這個伺服器標記機器人（`@迎賓客WCB`，標記 @everyone 或 @here 不算），或直接私訊機器人，它就會回話。\n"
                  f"- 每個人每天最多 {config.AI_DAILY_LIMIT} 次（台灣時間午夜重置），額度用完它會說一句然後就不理了。\n"
                  "- 私訊不受這個開關影響。\n"
                  "- 標記時的內容（以及最近幾句）會傳給 Groq 的 AI 模型處理，不會存起來。\n"
                  "- 它的個性是厭世、愛吐槽，語氣可能很欠揍；它不能執行任何操作。")
        view.divider()
        view.buttons(make_button("返回", view._back))
        view.footer()
        return view

    async def _toggle(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await database.set_ai_guild_enabled(interaction.guild_id, not self.enabled)
        await self.go(interaction, await ChatView.create(self.bot, self.opener))

    async def _back(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await go_home(self, interaction)
