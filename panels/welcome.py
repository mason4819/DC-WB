"""Welcome page of the /設定 panel (and its background sub-page)."""

import asyncio
import io
import logging

import discord

import config
import database
from panels.base import DANGER, PRIMARY, SUCCESS, PanelModal, PanelView, go_home, make_button, on_off, reject, show
from panels.common import MessageModal, message_field, style_label
from utils import assets_store, premium
from utils import image as imaging
from utils import pixabay
from utils.formatter import render_message
from utils.messaging import build_message_kwargs, channel_warnings

log = logging.getLogger(__name__)

DELIVERY_LABELS = {"channel": "發送到頻道", "dm": "私訊給新成員", "both": "頻道和私訊都要"}
TEXT_CHANNELS = [discord.ChannelType.text, discord.ChannelType.news]


def background_label(settings: dict) -> str:
    path = settings["background_path"]
    if path == "pixabay":
        return "隨機山景"
    return "預設橫幅" if path == "builtin" else ("自訂圖片" if path else "純色")


class WelcomeView(PanelView):
    @classmethod
    async def create(cls, bot, opener: discord.Interaction) -> "WelcomeView":
        s = await database.get_settings("welcome", opener.guild_id)
        view = cls(bot, opener, accent=imaging.theme_embed_colour(s["theme"]))
        view.settings = s
        guild = opener.guild

        view.heading("歡迎系統", "新成員加入時發送歡迎訊息")
        view.divider()
        view.item(
            "狀態",
            on_off(s["enabled"]),
            "停用" if s["enabled"] else "啟用",
            view._toggle("enabled"),
            style=DANGER if s["enabled"] else SUCCESS,
        )
        view.item("訊息樣式", style_label(s["use_embed"]), "切換樣式", view._toggle("use_embed"))
        view.item(
            "歡迎圖片",
            ("開啟" if s["image_enabled"] else "關閉")
            + f"・{imaging.get_theme(s['theme'])['label']}・{background_label(s)}",
            "關閉圖片" if s["image_enabled"] else "開啟圖片",
            view._toggle("image_enabled"),
        )
        view.item("頻道訊息", message_field(s["message"]), "編輯", view._edit_message, style=PRIMARY)
        view.item(
            "私訊內容",
            message_field(s["dm_message"]) if s["dm_message"] else "與頻道訊息相同",
            "編輯",
            view._edit_dm_message,
            style=PRIMARY,
        )
        view.divider()

        channel = guild.get_channel(s["channel_id"]) if s["channel_id"] else None
        view.channel_menu = discord.ui.ChannelSelect(
            channel_types=TEXT_CHANNELS,
            placeholder="選擇歡迎頻道",
            default_values=[channel] if channel is not None else [],
        )
        view.channel_menu.callback = view._pick_channel
        view.select(view.channel_menu)
        view.delivery_menu = discord.ui.Select(
            placeholder="發送方式",
            options=[
                discord.SelectOption(label=label, value=key, default=key == s["delivery"])
                for key, label in DELIVERY_LABELS.items()
            ],
        )
        view.delivery_menu.callback = view._pick_delivery
        view.select(view.delivery_menu)
        view.theme_menu = discord.ui.Select(
            placeholder="圖片主題",
            options=[
                discord.SelectOption(label=info["label"], value=key, default=key == s["theme"])
                for key, info in imaging.THEMES.items()
            ],
        )
        view.theme_menu.callback = view._pick_theme
        view.select(view.theme_menu)
        view.divider()
        view.buttons(
            make_button("背景", view._background),
            make_button("預覽", view._preview),
            make_button("測試", view._test),
            make_button("返回", view._back),
        )

        notes: list[str] = []
        if s["delivery"] in ("channel", "both"):
            if not s["channel_id"]:
                notes.append("還沒有選擇歡迎頻道，頻道這部分不會發送。")
            else:
                notes += await channel_warnings(
                    bot, channel, embeds=bool(s["use_embed"]), files=bool(s["image_enabled"])
                )
        if s["delivery"] in ("dm", "both"):
            notes.append("私訊：成員可以關閉「允許伺服器成員私訊」，這時私訊會失敗，不影響其他功能。")
        view.notes(notes)
        view.footer()
        return view

    # --------------------------------------------------------------- callbacks
    def _toggle(self, field: str):
        async def callback(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            await database.update_settings("welcome", interaction.guild_id, **{field: 0 if self.settings[field] else 1})
            await self.go(interaction, await WelcomeView.create(self.bot, self.opener))

        return callback

    async def _save_and_redraw(self, interaction: discord.Interaction, **changes) -> None:
        await interaction.response.defer()
        await database.update_settings("welcome", interaction.guild_id, **changes)
        await self.go(interaction, await WelcomeView.create(self.bot, self.opener))

    async def _pick_channel(self, interaction: discord.Interaction) -> None:
        await self._save_and_redraw(interaction, channel_id=self.channel_menu.values[0].id)

    async def _pick_delivery(self, interaction: discord.Interaction) -> None:
        await self._save_and_redraw(interaction, delivery=self.delivery_menu.values[0])

    async def _pick_theme(self, interaction: discord.Interaction) -> None:
        await self._save_and_redraw(interaction, theme=self.theme_menu.values[0])

    async def _edit_message(self, interaction: discord.Interaction) -> None:
        async def rebuild() -> PanelView:
            return await WelcomeView.create(self.bot, self.opener)

        await interaction.response.send_modal(
            MessageModal("welcome", "編輯歡迎訊息", self.settings["message"], rebuild)
        )

    async def _edit_dm_message(self, interaction: discord.Interaction) -> None:
        async def rebuild() -> PanelView:
            return await WelcomeView.create(self.bot, self.opener)

        await interaction.response.send_modal(
            MessageModal(
                "welcome",
                "編輯私訊內容",
                self.settings["dm_message"] or "",
                rebuild,
                column="dm_message",
                optional=True,
            )
        )

    async def _background(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.go(interaction, await BackgroundView.create(self.bot, self.opener))

    async def _back(self, interaction: discord.Interaction) -> None:
        await go_home(self, interaction)

    async def _preview(self, interaction: discord.Interaction) -> None:
        cog = self.bot.get_cog("Welcome")
        await interaction.response.defer(ephemeral=True, thinking=True)
        settings = await database.get_settings("welcome", interaction.guild_id)
        member = interaction.user
        text = render_message(
            await premium.welcome_text(interaction.guild_id, settings["message"]), member, interaction.guild
        )
        file = None
        if settings["image_enabled"]:
            png = await cog.render_image(member, settings)
            file = discord.File(io.BytesIO(png), filename="welcome.png") if png else None
        colour = await premium.embed_colour(interaction.guild_id, imaging.theme_embed_colour(settings["theme"]))
        kwargs = build_message_kwargs(member, text, bool(settings["use_embed"]), colour, file)
        await interaction.followup.send(ephemeral=True, **kwargs)

        if settings["delivery"] in ("dm", "both") and settings["dm_message"]:  # show the private one too
            dm_file = discord.File(io.BytesIO(png), filename="welcome.png") if file else None
            dm_kwargs = build_message_kwargs(
                member, cog.dm_text(member, settings, text), bool(settings["use_embed"]), colour, dm_file
            )
            await interaction.followup.send("以下是私訊版本：", ephemeral=True)
            await interaction.followup.send(ephemeral=True, **dm_kwargs)

    async def _test(self, interaction: discord.Interaction) -> None:
        cog = self.bot.get_cog("Welcome")
        settings = await database.get_settings("welcome", interaction.guild_id)
        if settings["delivery"] == "channel" and not settings["channel_id"]:
            await reject(interaction, "還沒有選擇歡迎頻道，請先在面板上選一個頻道。")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        results = await cog.send_welcome(interaction.user, settings)
        if not results:
            await interaction.followup.send("沒有可以發送的地方，請先選擇頻道，或把發送方式改成私訊。", ephemeral=True)
            return
        lines: list[str] = []
        for target, (sent, notes) in results.items():
            name = f"頻道 <#{settings['channel_id']}>" if target == "channel" else "私訊（發給你自己）"
            lines.append(f"{name}：{'已發送' if sent else '發送失敗'}")
            lines.extend(f"注意：{note}" for note in notes)
        await interaction.followup.send("\n".join(lines), ephemeral=True)


class BackgroundUploadModal(PanelModal):
    """Pop-up with a file picker for the custom welcome background."""

    def __init__(self, view: "BackgroundView") -> None:
        super().__init__("上傳自訂背景")
        self.page = view
        self.upload = discord.ui.FileUpload(required=True, min_values=1, max_values=1)
        self.add_item(
            discord.ui.Label(
                text="背景圖片",
                description=f"PNG 或 JPG，{config.MAX_BACKGROUND_BYTES // 1024 // 1024}MB 以內，會轉成黑白",
                component=self.upload,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        attachment = self.upload.values[0]
        content_type = (attachment.content_type or "").lower()
        if not (
            content_type in {"image/png", "image/jpeg"}
            or attachment.filename.lower().endswith((".png", ".jpg", ".jpeg"))
        ):
            await reject(interaction, "請上傳 PNG 或 JPG 圖片。")
            return
        if attachment.size > config.MAX_BACKGROUND_BYTES:
            await reject(interaction, f"圖片超過 {config.MAX_BACKGROUND_BYTES // 1024 // 1024}MB。")
            return
        await interaction.response.defer()
        guild_id = interaction.guild_id
        try:
            data = await attachment.read()
            async with imaging.RENDER_LOCK:
                processed = await asyncio.to_thread(imaging.process_background, data)
            del data
            version = await database.save_background(guild_id, processed)
            assets_store.cache_background(guild_id, version, processed)
        except imaging.BackgroundError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except discord.HTTPException:
            await interaction.followup.send("無法下載附件，請稍後再試。", ephemeral=True)
            return
        except OSError:
            log.warning("Could not cache the new background for guild %s", guild_id, exc_info=True)
        await database.update_settings("welcome", guild_id, background_path=f"db:{version}")
        await show(interaction, await BackgroundView.create(self.page.bot, self.page.opener))


class BackgroundView(PanelView):
    @classmethod
    async def create(cls, bot, opener: discord.Interaction) -> "BackgroundView":
        view = cls(bot, opener)
        view.settings = await database.get_settings("welcome", opener.guild_id)
        path = view.settings["background_path"]
        view.heading("歡迎圖片背景", f"目前使用：{background_label(view.settings)}")
        view.divider()
        view.item("純色", "簡約線條，不需要圖片", "使用", view._set_plain, disabled=path is None)
        view.item("預設橫幅", "機器人內建的黑白橫幅", "使用", view._set_banner, disabled=path == "builtin")
        view.item(
            "隨機山景",
            "每次從 Pixabay 隨機取一張山景並裁剪，取不到時用預設橫幅"
            if pixabay.is_enabled()
            else "尚未設定 PIXABAY_API_KEY",
            "使用",
            view._set_mountain,
            disabled=path == "pixabay" or not pixabay.is_enabled(),
        )
        view.item(
            "自訂圖片",
            f"PNG 或 JPG，{config.MAX_BACKGROUND_BYTES // 1024 // 1024}MB 以內，會轉成黑白",
            "上傳",
            view._upload,
            style=PRIMARY,
        )
        view.divider()
        view.buttons(make_button("返回歡迎設定", view._back))
        view.footer()
        return view

    async def _drop_custom(self, guild_id: int) -> None:
        await database.delete_background(guild_id)
        assets_store.drop_background_cache(guild_id)

    async def _set(self, interaction: discord.Interaction, path) -> None:
        await interaction.response.defer()
        await self._drop_custom(interaction.guild_id)
        await database.update_settings("welcome", interaction.guild_id, background_path=path)
        await self.go(interaction, await BackgroundView.create(self.bot, self.opener))

    async def _set_plain(self, interaction: discord.Interaction) -> None:
        await self._set(interaction, None)

    async def _set_banner(self, interaction: discord.Interaction) -> None:
        await self._set(interaction, "builtin")

    async def _set_mountain(self, interaction: discord.Interaction) -> None:
        await self._set(interaction, "pixabay")

    async def _upload(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(BackgroundUploadModal(self))

    async def _back(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.go(interaction, await WelcomeView.create(self.bot, self.opener))
