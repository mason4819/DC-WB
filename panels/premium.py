"""Advanced features page of the /設定 panel: activate with a key, then customise."""

import discord

import config
import database
from panels.base import PRIMARY, PanelModal, PanelView, go_home, make_button, reject, show
from utils import premium
from utils.formatter import VARIABLES_HELP, clean_template


class KeyModal(PanelModal):
    """Pop-up where the licence key is typed."""

    def __init__(self, page: "PremiumView") -> None:
        super().__init__("輸入序號")
        self.page = page
        self.key = discord.ui.TextInput(required=True, max_length=40, placeholder="XXXXXX-XXXXXX-XXXXXX-XXX")
        self.add_item(discord.ui.Label(text="序號", description="每組序號只能使用一次", component=self.key))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        try:
            ok, message = await premium.activate(interaction.guild_id, interaction.user.id, self.key.value)
        except database.DatabaseError:
            ok, message = False, "資料庫目前無法使用，序號沒有被使用，請稍後再試。"
        if ok:
            await show(interaction, await PremiumView.create(self.page.bot, self.page.opener))
        await interaction.followup.send(message, ephemeral=True)


class _CustomModal(PanelModal):
    """Base for the customisation pop-ups: they only work while the server has the advanced features."""

    def __init__(self, title: str, page: "PremiumView") -> None:
        super().__init__(title)
        self.page = page

    async def finish(self, interaction: discord.Interaction, **fields) -> None:
        if not await database.is_premium(interaction.guild_id):
            await reject(interaction, "這個伺服器還沒有啟用進階功能。")
            return
        await interaction.response.defer()
        await database.update_premium_settings(interaction.guild_id, **fields)
        await show(interaction, await PremiumView.create(self.page.bot, self.page.opener))


class TextsModal(_CustomModal):
    def __init__(self, page: "PremiumView", title: str, subtitle: str) -> None:
        super().__init__("歡迎圖片文字", page)
        self.title_input = discord.ui.TextInput(
            default=title, required=False, max_length=premium.MAX_TITLE, placeholder=premium.DEFAULT_TITLE
        )
        self.sub_input = discord.ui.TextInput(
            default=subtitle, required=False, max_length=premium.MAX_SUBTITLE, placeholder=premium.DEFAULT_SUBTITLE
        )
        self.add_item(
            discord.ui.Label(text="標題", description="名字上方的小字，留空使用預設", component=self.title_input)
        )
        self.add_item(
            discord.ui.Label(
                text="副標題",
                description="名字下方的字，{server} 會換成伺服器名稱，留空使用預設",
                component=self.sub_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.finish(
            interaction,
            image_title=self.title_input.value.strip() or None,
            image_subtitle=self.sub_input.value.strip() or None,
        )


class ColourModal(_CustomModal):
    def __init__(self, page: "PremiumView", current: str) -> None:
        super().__init__("嵌入訊息顏色", page)
        self.colour = discord.ui.TextInput(default=current, required=False, max_length=7, placeholder="#8E9297")
        self.add_item(
            discord.ui.Label(
                text="顏色", description="六位數色碼，例如 #8E9297；留空跟隨圖片主題", component=self.colour
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text = self.colour.value.strip()
        value = premium.parse_colour(text) if text else None
        if text and value is None:
            await reject(interaction, "顏色格式不正確，請輸入六位數色碼，例如 #8E9297。")
            return
        await self.finish(interaction, embed_colour=value)


class MessagesModal(_CustomModal):
    def __init__(self, page: "PremiumView", current: list[str]) -> None:
        super().__init__("隨機歡迎詞", page)
        self.lines = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default="\n".join(current),
            required=False,
            max_length=min(4000, config.MAX_MESSAGE_LENGTH * premium.MAX_EXTRA_MESSAGES),
            placeholder="每行一則歡迎訊息",
        )
        self.add_item(
            discord.ui.Label(
                text=f"額外的歡迎訊息（最多 {premium.MAX_EXTRA_MESSAGES} 則）",
                description="每行一則，會和主訊息隨機輪流使用；留空就是不使用",
                component=self.lines,
            )
        )
        self.add_item(discord.ui.TextDisplay(f"可用變數：`{VARIABLES_HELP}`"))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        messages = [clean_template(line) for line in self.lines.value.splitlines() if line.strip()]
        if len(messages) > premium.MAX_EXTRA_MESSAGES:
            await reject(interaction, f"最多 {premium.MAX_EXTRA_MESSAGES} 則額外訊息，你填了 {len(messages)} 則。")
            return
        if any(len(message) > config.MAX_MESSAGE_LENGTH for message in messages):
            await reject(interaction, f"每則訊息最多 {config.MAX_MESSAGE_LENGTH} 個字。")
            return
        await self.finish(interaction, extra_messages=messages)


class PremiumView(PanelView):
    @classmethod
    async def create(cls, bot, opener: discord.Interaction) -> "PremiumView":
        view = cls(bot, opener)
        guild_id = opener.guild_id
        active = await database.is_premium(guild_id)
        view.heading("進階功能", "已啟用" if active else "尚未啟用")
        view.divider()
        if not active:
            view.text("**啟用後可以使用**\n" + "\n".join(f"- {feature}" for feature in premium.FEATURES))
            view.text(
                f"取得序號請聯絡 {premium.CONTACT}。序號格式是 XXXXXX-XXXXXX-XXXXXX-XXX，每組只能使用一次，"
                "輸入後立刻作廢，並啟用這個伺服器。"
            )
            view.divider()
            view.buttons(make_button("輸入序號", view._enter, style=PRIMARY), make_button("返回", view._back))
        else:
            info = await database.get_premium(guild_id)
            settings = await database.get_premium_settings(guild_id)
            if info:
                view.text(f"啟用時間：<t:{info['activated_at']}:D>")
            view.item(
                "歡迎圖片文字",
                f"標題：{settings['image_title'] or premium.DEFAULT_TITLE}\n"
                f"副標題：{settings['image_subtitle'] or premium.DEFAULT_SUBTITLE}",
                "編輯",
                view._texts,
            )
            colour = premium.colour_text(settings["embed_colour"])
            view.item("嵌入訊息顏色", colour or "跟隨圖片主題", "設定", view._colour)
            extras = settings["extra_messages"]
            view.item(
                "隨機歡迎詞",
                f"{len(extras)} 則額外訊息（連同主訊息隨機輪流使用）" if extras else "尚未設定",
                "編輯",
                view._messages,
            )
            view.text(f"自動身分組上限：{database.PREMIUM_MAX_AUTOROLES} 個（在自動身分組頁面選擇）")
            view.divider()
            view.buttons(make_button("返回", view._back))
        view.footer()
        return view

    async def _enter(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(KeyModal(self))

    async def _need_active(self, interaction: discord.Interaction) -> bool:
        if await database.is_premium(interaction.guild_id):
            return True
        await reject(interaction, "這個伺服器還沒有啟用進階功能。")
        return False

    async def _texts(self, interaction: discord.Interaction) -> None:
        if await self._need_active(interaction):
            s = await database.get_premium_settings(interaction.guild_id)
            await interaction.response.send_modal(TextsModal(self, s["image_title"] or "", s["image_subtitle"] or ""))

    async def _colour(self, interaction: discord.Interaction) -> None:
        if await self._need_active(interaction):
            s = await database.get_premium_settings(interaction.guild_id)
            await interaction.response.send_modal(ColourModal(self, premium.colour_text(s["embed_colour"])))

    async def _messages(self, interaction: discord.Interaction) -> None:
        if await self._need_active(interaction):
            s = await database.get_premium_settings(interaction.guild_id)
            await interaction.response.send_modal(MessagesModal(self, s["extra_messages"]))

    async def _back(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await go_home(self, interaction)
