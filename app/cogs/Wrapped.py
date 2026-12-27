import asyncio
import textwrap
import typing
from bisect import bisect_right
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from io import BytesIO

import discord
from discord.ext import commands, tasks
from PIL import Image, ImageDraw, ImageFont

import settings

MONTHS = ("January February March April May June July August September October November December").split()

GROUND, BAND, QUIET, SOFT, WHITE = "#1e2a3a", "#141d29", "#2c3c53", "#a9b8ca", "#e9eff6"
SHADES = ["#67562b", "#8f732d", "#b9922a", "#e0b536", "#fddf69"]


def draw(year, face, days, numbers, winners=()):
    """Draw a year. days: how much happened on each day, None for a day to come. numbers: four (number, label),
    the last one is the best month. winners: (profile picture, label). Without a picture there are four squares."""
    # Everything is twice as big here and made smaller in the end, for smooth edges
    image = Image.new("RGB", (2200, 1800 if winners else 1400), GROUND)
    pen = ImageDraw.Draw(image)
    small, big = ImageFont.load_default(60), ImageFont.load_default(152)
    before = date(year, 1, 1).weekday()  # empty places in the first week, which begins on Monday
    width = ((before + len(days) - 1) // 7 + 1) * 38 - 6
    left = (2200 - width) // 2

    def circle(picture, x, y, size):
        mask = Image.new("L", (size, size))
        ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
        disc = Image.new("RGBA", (size, size), "#34476a")
        if picture:
            disc.alpha_composite(Image.open(BytesIO(picture)).convert("RGBA").resize((size, size)))
        else:  # as in the icon of the dashboard
            for column, row in ((0, 0), (1, 0), (0, 1), (1, 1)):
                corner = [size * (27 + 25 * n) // 100 for n in (column, row)]
                ImageDraw.Draw(disc).rounded_rectangle((*corner, *(n + size * 21 // 100 for n in corner)), size // 40,
                                                       SHADES[-1] if column != row else "#5d718f")
        image.paste(disc, (x, y), mask)

    circle(face, left, 76, 248)
    title, font = f"Wrapped {year}", ImageFont.load_default(156)
    pen.text((left + 300, 256), title, WHITE, font, "ls", stroke_width=3)
    if days[-1] is None:
        pen.text((left + 350 + font.getlength(title), 256), "so far", SOFT, ImageFont.load_default(84), "ls")

    pen.rectangle((0, 400, 2200, 907), BAND)
    busy = sorted(filter(None, days))
    for place, count in enumerate(days, before):
        x, y = left + place // 7 * 38, 478 + place % 7 * 38
        square = (x, y, x + 31, y + 31)
        if count is None:
            pen.rounded_rectangle(square, 6, outline="#40536e", width=2)
        else:
            pen.rounded_rectangle(square, 6, SHADES[(5 * bisect_right(busy, count) - 1) // len(busy)] if count else QUIET)
    for month, name in enumerate(MONTHS, 1):
        week = (before + date(year, month, 1).timetuple().tm_yday - 1) // 7
        best = name[:3] == numbers[-1][0]
        pen.text((left + week * 38, 828), name[:3], WHITE if best else SOFT, small, "ls", stroke_width=int(best))

    widths = [max(big.getlength(number), *map(small.getlength, label.split("\n"))) for number, label in numbers]
    x = left
    for (number, label), column in zip(numbers, widths):
        pen.text((x + 4 - big.getmask(number).getbbox()[0], 1120), number, WHITE, big, "ls", stroke_width=2)
        pen.text((x, 1154), label, SOFT, small, spacing=14)
        x += column + (width - sum(widths)) / 3

    for place, (picture, label) in enumerate(winners):
        x = left + place * width // len(winners)
        circle(picture, x, 1374, 188)
        pen.text((x, 1584), textwrap.fill(label, 60 // len(winners)), SOFT, small, spacing=14)
    data = BytesIO()
    image.resize((1100, image.height // 2), Image.Resampling.LANCZOS).save(data, "PNG")
    data.seek(0)
    return data


def wrapped_year(now):
    """In January it is still last year"""
    return (now - timedelta(days=31)).year


def plural(number, word):
    return word if number == 1 else f"{word}s"


def rank(counts, own):
    """Return for example ", 2nd of 14" among those with something. People with the same number share a place."""
    if not own:
        return ""
    others = [count for count in counts if count]
    place = 1 + sum(count > own for count in others)
    ending = "th" if place // 10 % 10 == 1 else {1: "st", 2: "nd", 3: "rd"}.get(place % 10, "th")
    return f", {place}{ending} of {len(others)}"


async def read(picture):
    return picture and await picture.replace(size=256, format="png").read()


class Wrapped(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.posted = settings.load("wrapped_posted")  # guild id -> year of the last post
        self.every_five_minutes.start()

    def cog_unload(self):
        self.every_five_minutes.cancel()

    def sum_up(self, guild, member=None):
        """Return (text, year, days, numbers, badges) of a server or one person, or None if nothing was counted"""
        stats, now = self.bot.get_cog("Stats"), discord.utils.utcnow()
        year, duration = wrapped_year(now), self.bot.get_cog("Awards").duration
        first, end = (int(datetime(y, 1, 1, tzinfo=timezone.utc).timestamp()) // 86400 for y in (year, year + 1))
        since = stats.since(guild.id) or int(now.timestamp()) // 3600
        whole = since // 24 <= first  # or there is only voice from the last part of the year
        begin = datetime.fromtimestamp(since * 3600, timezone.utc)
        month = MONTHS[begin.month - 1]

        written, talked, lights = Counter(), Counter(), Counter()
        for person, day, messages, voice, _ in stats.days(guild.id, first * 24, end * 24, history=True):
            if messages or voice:
                written[person] += messages
                talked[person] += voice
                if not member or person == member.id:
                    lights[day - first] += messages + (voice if whole else 0)
        if not lights:
            return None
        messages, voice = (counts[member.id] if member else counts.total() for counts in (written, talked))
        today = int(now.timestamp()) // 86400 - first
        # At least 1, so a day with only voice is never a quiet day
        days = [None if day > today else lights[day] or int(day in lights) for day in range(end - first)]
        months = Counter()
        for day, count in enumerate(days):
            months[MONTHS[(date(year, 1, 1) + timedelta(day)).month - 1]] += count or 0
        best = max(months, key=months.get)
        hours, unit = (voice // 60, "hour") if voice >= 60 else (voice, "minute")
        numbers = [(f"{messages:,}", plural(messages, "message")),
                   (f"{hours:,}", f"{plural(hours, unit)} in voice" + ("" if whole else f"\nsince {begin.day} {month[:3]}")),
                   (str(len(lights)), f"{plural(len(lights), 'day')} active"), (best[:3], "best month")]

        # People who have left count for the server, but they have no place and no badge
        there = [person for person in written if (found := guild.get_member(person)) and not found.bot]
        writer, talker = (rank([counts[person] for person in there], member and counts[member.id]) for counts in (written, talked))
        so_far, partly = " so far" if days[-1] is None else "", "" if whole else f" since {begin.day} {month}"
        lines = [f"🎁 **Wrapped {year}{so_far}** of {member.mention if member else 'this server'}",
                 f"💬 {messages:,} {plural(messages, 'message')}{writer}",
                 f"🎙️ {duration(voice)} in voice{partly}{talker}",
                 f"📆 {len(lights)} {plural(len(lights), 'day')} active, best month: {best}"]
        song = stats.top_song(guild.id, year, member and member.id)
        if song:
            heard = "" if whole else " since I started counting songs"
            lines.append(f"🎵 Most heard song: **{discord.utils.escape_markdown(song[0])}**, {duration(song[1])}{heard}")
        badges = stats.holders(guild, first * 24, end * 24, history=True)
        if not member:
            lines += [f"{emoji} {label}: {holder.mention}, {value}" for holder, emoji, label, value in badges]
            lines.append("Type `!wrapped` for your own.")
        elif mine := [f"{emoji} {label}" for holder, emoji, label, _ in badges if holder.id == member.id]:
            lines.append(f"🏅 {', '.join(mine)}")
        if not whole and guild.id not in stats.read:
            lines.append("-# I'm still reading the older messages, so some are missing.")
        return "\n".join(lines), year, days, numbers, badges

    async def show(self, place, guild, member=None, ping=False):
        """Send the picture and the text there. False when nothing was counted."""
        found = self.sum_up(guild, member)
        if not found:
            return False
        text, year, days, numbers, badges = found
        # Each once, because Discord refuses a list with the same person twice
        winners = {holder for holder, *_ in badges}
        mentions = discord.AllowedMentions(everyone=False, roles=False, users=list(winners) if ping else False)
        try:
            faces = {} if member else {winner: await read(winner.display_avatar) for winner in winners}
            picture = await asyncio.to_thread(
                draw, year, await read(member.display_avatar if member else guild.icon), days, numbers,
                [(faces[holder], label) for holder, _, label, _ in badges if not member])
            await place.send(text, file=discord.File(picture, "wrapped.png"), allowed_mentions=mentions)
        except Exception as e:
            print(f"Sending the wrapped without a picture: {e}")
            await place.send(text, allowed_mentions=mentions)
        return True

    @tasks.loop(minutes=5)
    async def every_five_minutes(self):
        """Post the year of each server once, on 31 December at 18:00 UTC or up to a week later"""
        now = discord.utils.utcnow()
        year = wrapped_year(now)
        evening = datetime(year, 12, 31, 18, tzinfo=timezone.utc)
        if not evening <= now < evening + timedelta(days=7):
            return
        for guild in self.bot.guilds:
            # An uncaught error here would stop the loop for every server
            try:
                if (guild.unavailable or guild.id not in self.bot.get_cog("Stats").read
                        or self.posted.get(guild.id) == year):
                    continue
                # Before sending, or a refused post would be tried again every five minutes
                self.posted[guild.id] = year
                settings.save("wrapped_posted", self.posted)
                if guild.system_channel and not self.bot.get_cog("Awards").off.get(guild.id):
                    await self.show(guild.system_channel, guild, ping=True)
            except Exception as e:
                print(f"Error in the wrapped of {guild.name}: {e}")

    @every_five_minutes.before_loop
    async def before_every_five_minutes(self):
        await self.bot.wait_until_ready()

    # A mistyped name must not use up the turn
    @commands.command(cooldown_after_parsing=True,
                      help="Show your year in a picture. `!wrapped @somebody` shows another person's and "
                           "`!wrapped server` the server's, which is also posted on 31 December.")
    @commands.cooldown(1, 15, commands.BucketType.user)
    @commands.guild_only()
    async def wrapped(self, ctx, who: typing.Literal["server"] | discord.Member = None):
        member = None if who == "server" else who or ctx.author
        if not await self.show(ctx, ctx.guild, member):
            await ctx.send(f"📭 Nothing counted{f' for {member.mention}' if member else ''} "
                           f"in {wrapped_year(discord.utils.utcnow())}.", allowed_mentions=discord.AllowedMentions.none())

    @commands.command(help="Show who holds each badge for the last month.")
    @commands.cooldown(1, 15, commands.BucketType.user)
    @commands.guild_only()
    async def badges(self, ctx):
        stats, first = self.bot.get_cog("Stats"), int(discord.utils.utcnow().timestamp()) // 3600 - 30 * 24
        badges = stats.holders(ctx.guild, first)
        if not badges:
            return await ctx.send("📭 Nothing counted in the last month. Write something or join a voice channel!")
        lines = ["🏅 **Badges of the last month**",
                 *(f"{emoji} {label}: {holder.mention}, {value}" for holder, emoji, label, value in badges)]
        since = stats.since(ctx.guild.id)
        if since and since > first:
            day = datetime.fromtimestamp(since * 3600, timezone.utc)
            lines.append(f"-# Counted since {day.day} {MONTHS[day.month - 1]}")
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(Wrapped(bot))
