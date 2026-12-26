import asyncio
import difflib
import functools
import random
import re

import discord
from discord.ext import commands

import settings

ANSWER_SECONDS = 45


class Guess(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.playing = set()
        self.last = {}
        # Remembered, so a point also counts when it could not be saved
        self.scores = functools.cache(lambda guild_id: settings.load(f"scores_{guild_id}"))

    def is_right(self, text, title):
        """Every word must be in the title, so pasting the whole list of songs does not win"""
        words = self.bot.get_cog("Music").words
        typed, whole = words(text), words(title)
        # "(Official Video)" and "ft. somebody" may be typed, but nobody has to. Long names are cut, so the ) can be missing
        name = re.sub(r"(?i)\(.*?(\)|$)|\b(ft|feat|official)\b.*?(?= - |$)", " ", title)
        # Files are called "Artist - Song" or "Song - Artist", so either side is enough
        sides = [side for side in map(words, (name, *name.split(" - "))) if side] or [whole]
        if typed and "".join(typed) in map("".join, (whole, *sides)):
            return True  # "im yours" for I'm Yours
        known = whole + ["and", "και"] * ("&" in title)
        found = [difflib.get_close_matches(word, known, 1, 0.85) for word in typed]
        if not found or not all(found):
            return False
        got = {match[0] for match in found}
        # Half of the letters, not of the words, or "the" would win "The Wall"
        return any(2 * len("".join(got & set(side))) >= len("".join(set(side))) for side in sides)

    @commands.command(help="Guess a saved song from its first 15 seconds. "
                           "The first to type its name here within 45 seconds gets a point.")
    @commands.guild_only()
    async def guess(self, ctx):
        music, guild_id = self.bot.get_cog("Music"), ctx.guild.id
        songs = music.saved_songs(guild_id)
        if len(songs) < 3:
            return await ctx.send("❌ I need at least 3 saved songs. Attach a sound file to `!play` and I'll keep it.")
        if guild_id in self.playing:
            return await ctx.send("⚠️ You are already guessing a song.")
        self.playing.add(guild_id)
        try:
            if await music.join_voice(ctx):
                await self.play_round(ctx, music, random.choice([p for p in songs if p != self.last.get(guild_id)]))
        finally:
            self.playing.discard(guild_id)

    async def play_round(self, ctx, music, path):
        guild_id, title = ctx.guild.id, path.stem
        # Listen before playing: people can answer seconds before play_next returns, when Discord slows the bot down
        answer = asyncio.create_task(self.bot.wait_for("message", check=lambda message: (
            message.channel == ctx.channel and not message.author.bot and self.is_right(message.content, title))))
        try:
            await asyncio.sleep(0)  # the task must have started, or cancelling it would leave its listener behind
            queue = music.get_queue(guild_id)
            if queue or music.is_active(ctx.voice_client):
                await ctx.send("⚠️ Wait until the music has ended, or type `!stop` first.")
                return await music.play_next(ctx)  # something may have been queued while connecting
            song = {"url": str(path), "file": True, "clip": 15,
                    "title": f"❓ Guess the song! Type its name in {ctx.channel.mention} within {ANSWER_SECONDS} seconds"}
            queue.append(song)
            await music.play_next(ctx)
            if "started" not in song:
                queue[:] = [s for s in queue if s is not song]
                return await ctx.send("⚠️ I couldn't start the song. Try again in a minute.")
            self.last[guild_id] = path
            try:
                winner = (await asyncio.wait_for(answer, ANSWER_SECONDS)).author
            except TimeoutError:
                text = f"⏰ Time's up! It was **{title}**."
            else:
                scores = self.scores(guild_id)
                scores[winner.id] = scores.get(winner.id, 0) + 1
                problem = settings.save(f"scores_{guild_id}", scores)
                text = f"🎉 {winner.mention} got it: **{title}**! Points: **{scores[winner.id]}**.{problem}"
            if music.current.get(guild_id) is song and music.is_active(ctx.voice_client):
                music.end_current(ctx)
            await ctx.send(text, allowed_mentions=discord.AllowedMentions.none())
            await music.play_next(ctx)
        finally:
            answer.cancel()

    @commands.command(help="Show who guessed the most songs.")
    @commands.guild_only()
    async def top(self, ctx):
        scores = self.scores(ctx.guild.id)
        best = sorted(filter(ctx.guild.get_member, scores), key=scores.get, reverse=True)[:10]
        if not best:
            return await ctx.send("🏆 Nobody has points yet. Type `!guess` to play.")
        lines = [f"{i}. <@{user}> **{scores[user]}**" for i, user in enumerate(best, start=1)]
        await ctx.send("🏆 **Best at `!guess`**\n" + "\n".join(lines),
                       allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(Guess(bot))
