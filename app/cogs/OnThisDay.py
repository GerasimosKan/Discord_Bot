"""On this day: what was posted in a channel on this date in earlier years"""
import random
import re
from datetime import time, timedelta, timezone

import discord
import settings
from discord.ext import commands, tasks


class OnThisDay(commands.Cog):
    """Memories from earlier years"""

    def __init__(self, bot):
        self.bot = bot
        self.channels = settings.load("onthisday")  # guild id -> channel id
        self.daily.start()

    def cog_unload(self):
        self.daily.cancel()

    async def post(self, channel):
        """Post a memory of this date from this channel. False when there is none."""
        today = discord.utils.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        found = []
        # Not channel.created_at, which old threads do not have
        for year in range(discord.utils.snowflake_time(channel.id).year, today.year):
            try:
                day = today.replace(year=year)
            except ValueError:  # 29 February
                continue
            async for message in channel.history(limit=100, after=day, before=day + timedelta(days=1)):
                if (not message.author.bot
                        and message.type in (discord.MessageType.default, discord.MessageType.reply)
                        and not message.content.startswith("!")
                        # Without the codes of server emoji and mentions
                        and (len(re.sub(r"<(a?:\w+:|@[!&]?|#)\d+>", "", message.content)) >= 15
                             or any(a.height for a in message.attachments))):
                    found.append(message)
        if not found:
            return False
        pictures = [message for message in found if any(a.height for a in message.attachments)]
        message = random.choice(pictures or found)
        await channel.send(f"📅 **On this day in {message.created_at.year}**, {message.author.mention} posted this:",
                           allowed_mentions=discord.AllowedMentions.none())
        try:
            await message.forward(channel)
        except discord.HTTPException:
            await channel.send(message.jump_url)
        return True

    @commands.group(
        invoke_without_command=True,
        case_insensitive=True,
        help="Show a message posted here on this date in an earlier year. "
             "`!onthisday on` posts one here every day at 10:00 UTC, `!onthisday off` ends it.",
    )
    @commands.cooldown(1, 30, commands.BucketType.channel)
    @commands.bot_has_permissions(read_message_history=True)
    @commands.guild_only()
    async def onthisday(self, ctx):
        if not await self.post(ctx.channel):
            await ctx.send("📅 Nothing was posted here on this date in earlier years.")

    @onthisday.command(name="on", help="Post a memory in this channel every day at 10:00 UTC.")
    # A subcommand runs its checks from top to bottom, unlike a top command, so guild_only is first here
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.bot_has_permissions(read_message_history=True)
    async def turn_on(self, ctx):
        self.channels[ctx.guild.id] = ctx.channel.id
        problem = settings.save("onthisday", self.channels)
        await ctx.send(f"📅 I'll post a memory here every day at 10:00 UTC.{problem}")

    @onthisday.command(name="off", help="Stop the daily memory.")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def turn_off(self, ctx):
        self.channels.pop(ctx.guild.id, None)
        problem = settings.save("onthisday", self.channels)
        await ctx.send(f"📅 No more daily memories.{problem}")

    @tasks.loop(time=time(10, tzinfo=timezone.utc))
    async def daily(self):
        for channel_id in list(self.channels.values()):
            # An uncaught error here would stop the loop for every server
            try:
                # discord.py forgets a thread when it is archived
                await self.post(self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id))
            except Exception as e:
                print(f"On this day failed for channel {channel_id}: {e}")


async def setup(bot):
    await bot.add_cog(OnThisDay(bot))
