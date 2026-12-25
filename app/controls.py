"""Buttons and menus for the music commands. They are extras: everything also works by command"""
import discord


class Controls(discord.ui.View):
    """Buttons under the current song. This one view serves every server, also after a restart"""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    async def interaction_check(self, interaction):
        vc = interaction.guild.voice_client
        song = self.cog.current.get(interaction.guild_id, {})
        post = interaction.message
        # People can see a post seconds before ctx.send returns its id, when Discord slows the bot down
        if song and post.id > song.get("message", 0) and f": **{song['title']}**" in post.content:
            song["message"] = post.id
        # Two people may click at once, and the second click must not hit the next song
        if song.get("message") != post.id or not self.cog.is_active(vc):
            await interaction.response.edit_message(view=None)
            return False
        if interaction.user not in vc.channel.members:
            await interaction.response.send_message("❌ Join my voice channel to use the buttons.", ephemeral=True)
            return False
        return True

    async def refresh(self, interaction):
        text = self.cog.now_playing(interaction.guild_id, interaction.guild.voice_client)
        await interaction.response.edit_message(content=text)

    @discord.ui.button(label="Pause / Resume", emoji="⏯️", custom_id="music:pause")
    async def pause(self, interaction, button):
        vc = interaction.guild.voice_client
        if vc.is_paused():
            vc.resume()
        else:
            vc.pause()
        await self.refresh(interaction)

    @discord.ui.button(label="Skip", emoji="⏭️", custom_id="music:skip")
    async def skip(self, interaction, button):
        title = self.cog.current[interaction.guild_id]["title"]
        ctx = await self.cog.bot.get_context(interaction.message)
        self.cog.end_current(ctx)
        try:
            await interaction.response.edit_message(content=f"⏭️ Skipped: **{title}**", view=None)
        finally:
            await self.cog.play_next(ctx)

    @discord.ui.button(label="Loop", emoji="🔁", custom_id="music:loop")
    async def loop(self, interaction, button):
        self.cog.looping ^= {interaction.guild_id}
        await self.refresh(interaction)

    @discord.ui.button(label="Stop", emoji="⏹️", custom_id="music:stop", style=discord.ButtonStyle.danger)
    async def stop_music(self, interaction, button):  # View already has a stop
        self.cog.reset(interaction.guild_id)
        interaction.guild.voice_client.stop()
        await interaction.response.edit_message(content="⏹️ Stopped and cleared queue.", view=None)


class SongMenu(discord.ui.View):
    """The list under !play. Each list is forgotten after a while; then the one without a timeout answers"""

    def __init__(self, cog, options=(), timeout=180):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.pick.options = list(options)

    async def interaction_check(self, interaction):
        # Discord lets people click where they may not write
        thread = isinstance(interaction.channel, discord.Thread)
        allowed = interaction.permissions
        if not (allowed.send_messages_in_threads if thread else allowed.send_messages):
            refusal = "❌ You can't write in this channel."
        elif not interaction.user.voice:
            refusal = "❌ You must be in a voice channel."
        else:
            return True
        await interaction.response.send_message(refusal, ephemeral=True)
        return False

    @discord.ui.select(placeholder="Pick what to play", custom_id="music:play")
    async def pick(self, interaction, select):
        await interaction.response.defer()  # joining and looking up can take longer than a click may
        ctx = await self.cog.bot.get_context(interaction.message)
        ctx.author = interaction.user  # the bot wrote the message
        try:
            await ctx.invoke(self.cog.play, query=select.values[0])
        except Exception as e:
            await self.cog.bot.on_command_error(ctx, e)
