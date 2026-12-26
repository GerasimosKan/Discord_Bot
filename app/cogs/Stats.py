"""Counts messages and voice minutes per person and hour, never what was written or where"""
import contextlib
import pathlib
import sqlite3
import time

import discord
from discord.ext import commands, tasks

import settings

TABLE = """create table if not exists {}.activity (
    guild integer, member integer, hour integer, messages integer, voice integer, afk integer,
    primary key (guild, member, hour)) without rowid"""
ADD = """on conflict do update set
    messages = messages + excluded.messages, voice = voice + excluded.voice, afk = afk + excluded.afk"""


def connect(path):
    db = sqlite3.connect(path)
    try:
        # Damage in the middle would otherwise only show when that part is read
        found = db.execute("pragma quick_check(1)").fetchone()[0]
        if found != "ok":
            raise sqlite3.DatabaseError(found)
        db.execute(TABLE.format("main"))
        # What is not saved yet is in memory, in the same form, so every question can include it
        db.execute("attach ':memory:' as new")
        db.execute(TABLE.format("new"))
        db.execute("create temp view everything as select * from main.activity union all select * from new.activity")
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


class Stats(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.last = 0  # when voice minutes were counted
        self.db = open_file()
        # On a full disk the old ones stay until the next start
        with contextlib.suppress(sqlite3.Error), self.db:
            self.db.execute("delete from main.activity where hour < ?", (int(time.time()) // 3600 - 366 * 24,))
        self.every_minute.start()

    def cog_unload(self):
        self.every_minute.cancel()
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
        except sqlite3.Error as e:
            print(f"Error saving the statistics: {e}")

    @commands.Cog.listener()
    async def on_message(self, message):
        if (message.guild and not message.author.bot
                and message.type in (discord.MessageType.default, discord.MessageType.reply)):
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
                for kind, people in self.bot.get_cog("Awards").in_voice(guild).items():
                    for member_id in people:
                        self.add(guild.id, member_id, **{kind: 1})
            except Exception as e:
                print(f"Error in the statistics of server {guild.id}: {e}")
        self.save()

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


async def setup(bot):
    await bot.add_cog(Stats(bot))
