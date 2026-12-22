from discord import Member, VoiceState
from discord.ext import commands, tasks
from datetime import datetime, timedelta

import discord

class AutoAFK(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.afk_timeouts: dict[int, int] = {}  # guild id -> minutes
        # (guild id, member id) -> when they muted
        self.muted_users: dict[tuple[int, int], datetime] = {}
        self.afk_check.start()

    def get_timeout(self, guild_id: int) -> int:
        return self.afk_timeouts.get(guild_id, 5)

    def cog_unload(self):
        self.afk_check.cancel()

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: Member, before: VoiceState, after: VoiceState):
        # Ignore bots
        if member.bot:
            return
        
        afk_channel = member.guild.afk_channel
        if not afk_channel:
            return
        
        key = (member.guild.id, member.id)
        # User muted themselves
        if after.self_mute and after.channel and after.channel != afk_channel:
            self.muted_users.setdefault(key, discord.utils.utcnow())
        # User unmutes, leaves voice or is already in the AFK channel
        else:
            self.muted_users.pop(key, None)

    @tasks.loop(minutes=1)
    async def afk_check(self):
        now = discord.utils.utcnow()

        for key, muted_time in list(self.muted_users.items()):
            timeout = self.get_timeout(key[0])
            if now - muted_time < timedelta(minutes=timeout):
                continue
            # Skip anyone who unmuted while an earlier move was running
            if self.muted_users.get(key) != muted_time:
                continue
            self.muted_users.pop(key)

            guild = self.bot.get_guild(key[0])
            member = guild.get_member(key[1]) if guild else None
            if not member or not member.voice or not guild.afk_channel:
                continue

            # An uncaught error here would stop the loop for every server
            try:
                await member.move_to(guild.afk_channel)
                if guild.system_channel:
                    await guild.system_channel.send(
                        f"{member.mention} was moved to AFK for being muted over {timeout} minutes."
                    )
            except discord.HTTPException as e:
                print(f"AFK move failed for {member.display_name}: {e}")

    @commands.command(name="set_afk_timeout")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    async def set_timeout(self, ctx: commands.Context, minutes: int):
        if not 1 <= minutes <= 1440:
            return await ctx.send("Timeout must be between 1 and 1440 minutes.")
        self.afk_timeouts[ctx.guild.id] = minutes
        await ctx.send(f"AFK timeout set to **{minutes}** minutes for self-muted users.")

async def setup(bot: commands.Bot):
    await bot.add_cog(AutoAFK(bot))
