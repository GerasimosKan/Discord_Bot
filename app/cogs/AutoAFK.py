from discord import Member, VoiceState
from discord.ext import commands, tasks
from datetime import datetime, timedelta

import discord
import settings

class AutoAFK(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.afk_timeouts: dict[int, int] = settings.load("afk_timeouts")  # guild id -> minutes
        # (guild id, member id) -> when they muted
        self.muted_users: dict[tuple[int, int], datetime] = {}
        self.afk_check.start()

    def get_timeout(self, guild_id: int) -> int:
        return self.afk_timeouts.get(guild_id, 3)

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

    @commands.Cog.listener()
    async def on_ready(self):
        # Mutes and unmutes are missed while the bot is offline
        now = discord.utils.utcnow()
        self.muted_users = {
            (guild.id, member.id): self.muted_users.get((guild.id, member.id), now)
            for guild in self.bot.guilds if guild.afk_channel
            for channel in (*guild.voice_channels, *guild.stage_channels) if channel != guild.afk_channel
            for member in channel.members if not member.bot and member.voice and member.voice.self_mute
        }

    @tasks.loop(minutes=1)
    async def afk_check(self):
        # Finds people missed so far: they muted before there was an AFK channel, or a move failed.
        # Not during a reconnect, when servers are still empty and every count would be lost.
        if not any(guild.unavailable for guild in self.bot.guilds):
            await self.on_ready()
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
            if not member or not member.voice or not member.voice.self_mute or not guild.afk_channel:
                continue

            # An uncaught error here would stop the loop for every server
            try:
                await member.move_to(guild.afk_channel)
                if guild.system_channel:
                    await guild.system_channel.send(
                        f"{member.mention} was moved to AFK for being muted over {timeout} minutes."
                    )
            except discord.HTTPException as e:
                print(f"AFK move or its message failed for {member.display_name}: {e}")

    @commands.command(name="set_afk_timeout", help="Set after how many muted minutes a member is moved to AFK (3 if never set).")
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def set_timeout(self, ctx: commands.Context, minutes: int):
        if not 1 <= minutes <= 1440:
            return await ctx.send("Timeout must be between 1 and 1440 minutes.")
        self.afk_timeouts[ctx.guild.id] = minutes
        problem = settings.save("afk_timeouts", self.afk_timeouts)
        await ctx.send(f"AFK timeout set to **{minutes}** minutes for self-muted users.{problem}")

async def setup(bot: commands.Bot):
    await bot.add_cog(AutoAFK(bot))
