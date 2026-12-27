"""Counts messages, voice minutes and heard songs per person, never what was written or where"""
import pathlib
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

import settings

# Name of the count, emoji, label
BADGES = [("messages", "💬", "Most messages"), ("voice", "🎙️", "Most time in voice"), ("days", "📆", "Most days active"),
          ("points", "🎯", "Most !guess points"), ("afk", "😴", "AFK king")]

TABLE = """create table if not exists {} (
    guild integer, member integer, hour integer, messages integer, voice integer, afk integer,
    primary key (guild, member, hour)) without rowid"""
ADD = """on conflict do update set
    messages = messages + excluded.messages, voice = voice + excluded.voice, afk = afk + excluded.afk"""
SONGS = """create table if not exists {} (
    guild integer, member integer, year integer, title text, minutes integer,
    primary key (guild, member, year, title)) without rowid"""
ADD_SONG = "on conflict do update set minutes = minutes + excluded.minutes"


def connect(path):
    db = sqlite3.connect(path)
    try:
        # Damage in the middle would otherwise only show when that part is read
        found = db.execute("pragma quick_check(1)").fetchone()[0]
        if found != "ok":
            raise sqlite3.DatabaseError(found)
        db.execute(TABLE.format("main.activity"))
        db.execute(TABLE.format("main.history"))  # messages from before the live counting, read from Discord
        db.execute(SONGS.format("main.songs"))
        # What is not saved yet is in memory, in the same form, so every question can include it
        db.execute("attach ':memory:' as new")
        db.execute(TABLE.format("new.activity"))
        db.execute(SONGS.format("new.songs"))
        db.execute("create temp view everything as select * from main.activity union all select * from new.activity")
        db.execute("create temp view with_history as select * from everything union all select * from main.history")
        db.execute("create temp view heard as select * from main.songs union all select * from new.songs")
    except sqlite3.Error:
        db.close()
        raise
    return db


def open_file():
    path = pathlib.Path(settings.FOLDER, "stats.db")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            return connect(path)
        except sqlite3.OperationalError:
            raise  # a full disk or a busy file, but no damage
        except sqlite3.DatabaseError as e:
            print(f"Error reading the statistics, starting without them: {e}")
            path.replace(f"{path}.bad")
            return connect(path)
    except (OSError, sqlite3.Error) as e:
        print(f"Error opening the statistics, they only last until the bot restarts: {e}")
        return connect(":memory:")


def is_counted(message):
    """The same rule for new messages and for old ones"""
    return (message.guild and not message.author.bot
            and message.type in (discord.MessageType.default, discord.MessageType.reply))


class Stats(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.last = 0  # when voice minutes were counted
        self.read = set()  # ids of the servers whose old messages are counted
        self.db = open_file()
        self.every_minute.start()
        self.every_hour.start()

    def cog_unload(self):
        self.every_minute.cancel()
        self.every_hour.cancel()
        self.save()
        self.db.close()

    def add(self, guild_id, member_id, messages=0, voice=0, afk=0):
        with self.db:
            self.db.execute(f"insert into new.activity values (?, ?, ?, ?, ?, ?) {ADD}",
                            (guild_id, member_id, int(time.time()) // 3600, messages, voice, afk))

    def save(self):
        """Move the new counts to the file. If that fails, they wait in memory for the next minute."""
        try:
            with self.db:
                self.db.execute(f"insert into main.activity select * from new.activity where true {ADD}")
                self.db.execute("delete from new.activity")
                self.db.execute(f"insert into main.songs select * from new.songs where true {ADD_SONG}")
                self.db.execute("delete from new.songs")
        except sqlite3.Error as e:
            print(f"Error saving the statistics: {e}")

    @commands.Cog.listener()
    async def on_message(self, message):
        if is_counted(message):
            self.add(message.guild.id, message.author.id, messages=1)

    @tasks.loop(minutes=1)
    async def every_minute(self):
        # After the computer slept, all the missed runs come at once
        now = time.time()
        if abs(now - self.last) < 30:
            return
        self.last = now
        for guild in self.bot.guilds:
            if guild.unavailable:
                continue
            # An uncaught error here would stop the loop for every server
            try:
                awards = self.bot.get_cog("Awards")
                for kind, people in awards.in_voice(guild).items():
                    for member_id in people:
                        self.add(guild.id, member_id, **{kind: 1})
                title = awards.song(guild)
                if title:
                    with self.db:
                        self.db.executemany(f"insert into new.songs values (?, ?, ?, ?, 1) {ADD_SONG}", [
                            (guild.id, member.id, time.gmtime(now).tm_year, title)
                            for member in guild.voice_client.channel.members if not member.bot])
            except Exception as e:
                print(f"Error in the statistics of server {guild.id}: {e}")
        self.save()

    @tasks.loop(hours=1)
    async def every_hour(self):
        for guild in self.bot.guilds:
            if not guild.unavailable and guild.id not in self.read:
                await self.read_history(guild)

    @every_hour.before_loop
    async def before_every_hour(self):
        await self.bot.wait_until_ready()

    async def read_history(self, guild):
        """Count this year's messages from before the live counting, once for each server"""
        place, counts, done, skipped = None, Counter(), set(), set()
        try:
            if self.db.execute("select 1 from main.history where guild = ?", (guild.id,)).fetchone():
                self.read.add(guild.id)
                return
            end = self.since(guild.id) or int(time.time()) // 3600
            before = datetime.fromtimestamp(end * 3600, timezone.utc)
            # One less, or the first millisecond of the year would be left out
            after = discord.Object(discord.utils.time_snowflake(before.replace(month=1, day=1, hour=0)) - 1)
            places = [*guild.text_channels, *guild.forums, *guild.voice_channels, *guild.stage_channels, *guild.threads]
            for place in places:  # it grows meanwhile
                if place.id in done:
                    continue
                done.add(place.id)
                try:
                    if not isinstance(place, discord.ForumChannel):  # a forum only has threads
                        counts.update([(message.author.id, int(message.created_at.timestamp()) // 3600)
                                       async for message in place.history(limit=None, after=after, before=before)
                                       if is_counted(message)])
                    if isinstance(place, (discord.TextChannel, discord.ForumChannel)):
                        places += [thread async for thread in place.archived_threads(limit=None)]
                        places += guild.threads  # again, because an archived one may have been opened meanwhile
                except (discord.Forbidden, discord.NotFound):
                    # Without the server every channel is refused, and then a part would look like all of it
                    server = self.bot.get_guild(guild.id)
                    if not server or server.unavailable:
                        raise
                    skipped.add(place.id)
            with self.db:
                self.db.execute("delete from main.history where guild = ?", (guild.id,))
                self.db.executemany("insert into main.history values (?, ?, ?, ?, 0, 0)",
                                    [(guild.id, *key, messages) for key, messages in counts.items()])
            self.read.add(guild.id)
            print(f"Counted the old messages of {guild.name!r}: {counts.total()} messages, "
                  f"{len(done) - len(skipped)} channels read, {len(skipped)} skipped")
        except Exception as e:
            print(f"Error reading the old messages of {guild.name!r}, last channel {str(place)!r}, "
                  f"trying again in an hour: {e!r}")

    def hours(self, guild_id, first_hour, member_id=None):
        """Return (hour, messages, voice minutes) of everyone or one person, for each hour with something"""
        return self.db.execute(
            "select hour, sum(messages), sum(voice) from everything where guild = ? and hour >= ? "
            "and member = ifnull(?, member) and messages + voice > 0 group by hour order by hour",
            (guild_id, first_hour, member_id)).fetchall()

    def members(self, guild_id, first_hour):
        """Return {member id: (messages, voice minutes, AFK minutes)}"""
        return {row[0]: row[1:] for row in self.db.execute(
            "select member, sum(messages), sum(voice), sum(afk) from everything "
            "where guild = ? and hour >= ? group by member", (guild_id, first_hour))}

    def last_active(self, guild_id):
        """Return {member id: the last hour with a message or a voice minute}"""
        return dict(self.db.execute(
            "select member, max(hour) from everything where guild = ? and messages + voice > 0 group by member",
            (guild_id,)))

    def since(self, guild_id):
        """Return the first hour with something in this server, or None"""
        return self.db.execute("select min(hour) from everything where guild = ?", (guild_id,)).fetchone()[0]

    def days(self, guild_id, first_hour, end_hour=None, history=False):
        """Return (member id, day, messages, voice minutes, AFK minutes) for each day with something, before the end hour"""
        return self.db.execute(
            f"select member, hour / 24, sum(messages), sum(voice), sum(afk) from {'with_history' if history else 'everything'} "
            "where guild = ? and hour >= ? and hour < ifnull(?, hour + 1) group by member, hour / 24 order by member, hour / 24",
            (guild_id, first_hour, end_hour)).fetchall()

    def top_song(self, guild_id, year, member_id=None):
        """Return (title, minutes) of what everyone together or one person heard most, or None"""
        return self.db.execute(
            "select title, sum(minutes) from heard where guild = ? and year = ? and member = ifnull(?, member) "
            "group by title order by sum(minutes) desc, title limit 1", (guild_id, year, member_id)).fetchone()

    def holders(self, guild, first_hour, end_hour=None, history=False):
        """Return (member, emoji, label, value as text) for each badge that somebody has"""
        counts = defaultdict(Counter)
        for member_id, _, messages, voice, afk in self.days(guild.id, first_hour, end_hour, history):
            counts[member_id].update(messages=messages, voice=voice, afk=afk, days=messages + voice > 0)
        for member_id, points in self.bot.get_cog("Guess").scores(guild.id).items():
            counts[member_id]["points"] = points
        people = [member for member in map(guild.get_member, counts) if member and not member.bot]
        found = []
        for key, emoji, label in BADGES:
            best = max(people, key=lambda member: [counts[member.id][name] for name in (key, "messages", "voice")], default=None)
            number = counts[best.id][key] if best else 0
            if number:
                value = (self.bot.get_cog("Awards").duration(number) if key in ("voice", "afk")
                         else f"{number:,} {key if number > 1 else key[:-1]}")
                found.append((best, emoji, label, value))
        return found


async def setup(bot):
    await bot.add_cog(Stats(bot))
