import asyncio
import time
from collections import Counter
from io import BytesIO

import discord
from discord.ext import commands, tasks
from PIL import Image, ImageDraw, ImageFont

import settings

# Name of the counts, emoji, label
AWARDS = [("voice", "🎙️", "Most time in voice"), ("afk", "😴", "AFK king"), ("songs", "🎵", "Top song")]

WEEK = 7 * 24 * 60 * 60
# Unix time starts on a Thursday, so its first Sunday 18:00 UTC comes after 3 days and 18 hours
FIRST_SUNDAY = (3 * 24 + 18) * 60 * 60


def draw(panels):
    """Draw a panel for each (profile picture or None for a note, label, time)"""
    image = Image.new("RGB", (300 * len(panels), 340), "#2b2d31")
    pen = ImageDraw.Draw(image)
    # Drawn big and then made smaller, for a smooth edge
    circle = Image.new("L", (800, 800))
    ImageDraw.Draw(circle).ellipse((0, 0, 799, 799), fill=255)
    circle = circle.resize((200, 200))
    for left, (avatar, label, duration) in zip(range(0, image.width, 300), panels):
        face = Image.new("RGBA", (200, 200), "#5865f2")
        if avatar:
            face.alpha_composite(Image.open(BytesIO(avatar)).convert("RGBA").resize((200, 200)))
        else:
            note = ImageDraw.Draw(face)
            note.ellipse((48, 122, 92, 156), fill="white")
            note.ellipse((112, 108, 156, 142), fill="white")
            note.polygon([(82, 140), (82, 58), (156, 44), (156, 126), (146, 126), (146, 70), (92, 80), (92, 140)],
                         fill="white")
        image.paste(face, (left + 50, 30), circle)
        # This font has no Greek, so names and titles are only in the message
        pen.text((left + 150, 265), label, "white", ImageFont.load_default(26), "mm")
        pen.text((left + 150, 302), duration, "#b5bac1", ImageFont.load_default(24), "mm")
    data = BytesIO()
    image.save(data, "PNG")
    data.seek(0)
    return data


class Awards(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.posted = settings.load("awards_posted")  # guild id -> unix time of the last post
        self.off = settings.load("awards_off")  # guild id -> 1 if nothing is posted there
        self.every_minute.start()

    def cog_unload(self):
        self.every_minute.cancel()

    @staticmethod
    def minutes(guild, name):
        return settings.load(f"{name}_{guild.id}", str if name == "songs" else int)

    @tasks.loop(minutes=1)
    async def every_minute(self):
        for guild in self.bot.guilds:
            # An unavailable server has no members, so everybody would lose their award
            if guild.unavailable:
                continue
            # An uncaught error here would stop the loop for every server
            try:
                self.count(guild)
                await self.post(guild)
            except Exception as e:
                print(f"Error in the weekly awards of {guild.name}: {e}")

    @staticmethod
    def in_voice(guild):
        """Return the ids of the people in voice, and apart from them those in the AFK channel"""
        found = {"voice": [], "afk": []}
        for channel in (*guild.voice_channels, *guild.stage_channels):
            found["afk" if channel == guild.afk_channel else "voice"] += [m.id for m in channel.members if not m.bot]
        return found

    def song(self, guild):
        """Return the title of the song that people hear now, or None"""
        vc = guild.voice_client
        if vc and vc.is_playing() and not all(member.bot for member in vc.channel.members):
            song = self.bot.get_cog("Music").current.get(guild.id)
            if song and not song.get("live") and "clip" not in song:
                return song["title"]

    @staticmethod
    def duration(minutes):
        return (f"{minutes // 60} h " if minutes >= 60 else "") + f"{minutes % 60} min"

    def count(self, guild):
        """Add one minute for everyone in voice and for the song they hear"""
        title = self.song(guild)
        now = {**self.in_voice(guild), "songs": [title] if title else []}
        for name, found in now.items():
            if found:
                settings.save(f"{name}_{guild.id}", Counter(self.minutes(guild, name)) + Counter(found))

    def winners(self, guild):
        """Return (member or None for a song, label, time, line of text) for each award that has a winner"""
        won = []
        for name, emoji, label in AWARDS:
            best = max(((minutes, key) for key, minutes in self.minutes(guild, name).items()
                        if name == "songs" or guild.get_member(key)), default=None)
            if best:
                minutes, key = best
                member = None if name == "songs" else guild.get_member(key)
                duration = self.duration(minutes)
                won.append((member, label, duration,
                            f"{emoji} {label}: {member.mention if member else f'**{key}**'}, {duration}"))
        return won

    async def post(self, guild):
        """Post the awards if a Sunday evening has passed since the last time"""
        now = int(time.time())
        last = self.posted.get(guild.id)
        if last and last >= now - (now - FIRST_SUNDAY) % WEEK:
            return
        # Before sending, or a refused post would be tried again every minute
        self.posted[guild.id] = now
        settings.save("awards_posted", self.posted)
        if not last:
            return  # a new server
        won = self.winners(guild)
        for name, _, _ in AWARDS:
            settings.save(f"{name}_{guild.id}", {})
        channel = guild.system_channel
        if not won or not channel or self.off.get(guild.id):
            return
        text = "🏆 **Weekly awards**\n" + "\n".join(line for *_, line in won)
        try:
            panels = [(await member.display_avatar.replace(size=256, format="png").read() if member else None, label, duration)
                      for member, label, duration, _ in won]
            picture = discord.File(await asyncio.to_thread(draw, panels), "awards.png")
            await channel.send(text, file=picture)
        except Exception as e:
            print(f"Posting the weekly awards without a picture: {e}")
            await channel.send(text)

    @commands.command(help="Show who leads the weekly awards so far. The winners are posted every Sunday evening.")
    @commands.guild_only()
    async def awards(self, ctx):
        won = self.winners(ctx.guild)
        if not won:
            return await ctx.send("📭 Nothing counted yet this week. Join a voice channel!")
        await ctx.send("🏆 **This week so far**\n" + "\n".join(line for *_, line in won),
                       allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(Awards(bot))
