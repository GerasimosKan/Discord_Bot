"""Reminders an hour before the events that were planned on the web page"""
import textwrap
from datetime import timedelta

import discord
from discord.ext import commands, tasks

import settings

HOUR = timedelta(hours=1)


class Events(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.reminders = settings.load("reminders")  # event id -> channel id
        self.every_minute.start()

    def cog_unload(self):
        self.every_minute.cancel()

    def has_reminder(self, event_id):
        return event_id in self.reminders

    def remind(self, event, channel):
        """Remind of the event in this channel, or not at all if it is None. Returns what to add to the reply."""
        note = ""
        if channel and event.start_time - discord.utils.utcnow() <= HOUR:
            channel, note = None, " There is no reminder, because it starts within an hour."
        if channel:
            self.reminders[event.id] = channel.id
        else:
            self.reminders.pop(event.id, None)
        return note + settings.save("reminders", self.reminders)

    @tasks.loop(minutes=1)
    async def every_minute(self):
        now = discord.utils.utcnow()
        available = [guild for guild in self.bot.guilds if not guild.unavailable]
        events = {event.id: event for guild in available for event in guild.scheduled_events}
        for event_id in list(self.reminders):
            event = events.get(event_id)
            planned = event and event.status is discord.EventStatus.scheduled
            if planned and event.start_time - now > HOUR:
                continue
            # Not here is not cancelled yet: before the login, while a server is unavailable, or when it is quite new
            if not event and (not available or len(available) < len(self.bot.guilds)
                              or now - discord.utils.snowflake_time(event_id) < HOUR):
                continue
            # Before sending, or a refused post would be tried again every minute
            channel_id = self.reminders.pop(event_id, None)
            settings.save("reminders", self.reminders)
            if channel_id and planned and event.start_time > now:
                # An uncaught error here would stop the loop for every server
                try:
                    await self.post(event, channel_id)
                except Exception as e:
                    print(f"The reminder of event {event_id} failed: {e}")

    async def post(self, event, channel_id):
        channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        # One request gives 100 people, more than fit in a message. Some may have left the server.
        people = [user async for user in event.users(limit=100) if event.guild.get_member(user.id)]
        text = f"⏰ **{event.name}** starts <t:{int(event.start_time.timestamp())}:R>.\n{event.url}\n"
        text += textwrap.shorten(" ".join(user.mention for user in people), 2000 - len(text), placeholder="")
        await channel.send(text, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=people))


async def setup(bot):
    await bot.add_cog(Events(bot))
