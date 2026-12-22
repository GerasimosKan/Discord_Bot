import discord
from discord.ext import commands
import yt_dlp
import asyncio
import os
from collections import defaultdict

COOKIE_FILE = "./data/cookies.txt"

class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.queues = {}
        self.locks = defaultdict(asyncio.Lock)

    async def cog_check(self, ctx):
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    def get_queue(self, guild_id):
        return self.queues.setdefault(guild_id, [])

    def search_youtube(self, query):
        ydl_opts = {
            "format": "bestaudio/best",
            "noplaylist": True,
            # Any other site would let users make the server open internal addresses
            "allowed_extractors": ["youtube.*"],
            "quiet": True,
            "ignoreerrors": True,
            "skip_download": True,
        }
        # yt-dlp fails if the cookie file's folder does not exist
        if os.path.exists(COOKIE_FILE):
            ydl_opts["cookiefile"] = COOKIE_FILE

        if not query.lower().startswith(("http://", "https://")):
            query = f"ytsearch1:{query}"

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            try:
                info = ydl.extract_info(query, download=False)
                if "entries" in info:
                    info = info["entries"][0]
                return {"url": info["url"], "title": info["title"]}
            except Exception as e:
                print(f"Error searching YouTube: {e}")
                return None

    async def play_next(self, ctx):
        ffmpeg_opts = {
            "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
            "options": "-vn"
        }

        # Two !play commands at once must not both start a song, and
        # skip/stop/leave wait here until a loading song can be stopped
        async with self.locks[ctx.guild.id]:
            while True:
                queue = self.get_queue(ctx.guild.id)
                vc = ctx.voice_client
                if not queue or not vc or not vc.is_connected() or vc.is_playing():
                    return

                song = queue.pop(0)
                try:
                    source = await discord.FFmpegOpusAudio.from_probe(song["url"], **ffmpeg_opts)
                    vc.play(
                        source,
                        after=lambda e: asyncio.run_coroutine_threadsafe(self.play_next(ctx), self.bot.loop)
                    )
                except Exception as e:
                    # Move on to the next song in the queue
                    await ctx.send(f"⚠️ Error playing **{song['title']}**.")
                    print(f"Playback error: {e}")
                    continue
                await ctx.send(f"🎶 Now playing: **{song['title']}**")
                return

    @commands.command(
        aliases=["p"],
        help="Play or Search a song.",
        description="Searches YouTube and plays the best audio quality in the voice channel."
    )
    async def play(self, ctx, *, query):
        """Play a song from YouTube"""
        if not ctx.author.voice:
            return await ctx.send("❌ You must be in a voice channel.")
        if ctx.voice_client is None:
            self.queues.pop(ctx.guild.id, None)
            await ctx.author.voice.channel.connect()

        # yt-dlp blocks, so keep it off the event loop
        song = await asyncio.to_thread(self.search_youtube, query)
        if not song:
            return await ctx.send("❌ Couldn't find the song.")

        queue = self.get_queue(ctx.guild.id)
        queue.append(song)

        vc = ctx.voice_client
        if vc and (vc.is_playing() or self.locks[ctx.guild.id].locked()):
            await ctx.send(f"📥 Queued: **{song['title']}**")
        else:
            await self.play_next(ctx)

    @commands.command(
        aliases=["s", "next"],
        help="Skip the current song.",
        description="Stops the current song and plays the next one in the queue."
    )
    async def skip(self, ctx):
        """Skip the current song."""
        async with self.locks[ctx.guild.id]:
            if ctx.voice_client and ctx.voice_client.is_playing():
                ctx.voice_client.stop()
                await ctx.send("⏭️ Skipped.")
            else:
                await ctx.send("⚠️ Nothing is playing.")

    @commands.command(
        aliases=["clear", "end"],
        help="Stop playing and clear the queue.",
        description="Immediately stops playback and removes all queued songs."
    )
    async def stop(self, ctx):
        """Stop playback and clear the queue."""
        async with self.locks[ctx.guild.id]:
            if ctx.voice_client:
                self.queues[ctx.guild.id] = []
                ctx.voice_client.stop()
                await ctx.send("⏹️ Stopped and cleared queue.")

    @commands.command(
        aliases=["dc", "disconnect", "bye"],
        help="Disconnect the bot from the voice channel.",
        description="Forces the bot to leave the current voice channel."
    )
    async def leave(self, ctx):
        """Disconnect the bot from the voice channel."""
        async with self.locks[ctx.guild.id]:
            if ctx.voice_client:
                self.queues.pop(ctx.guild.id, None)
                await ctx.voice_client.disconnect()
                await ctx.send("👋 Left the voice channel.")
            else:
                await ctx.send("❌ Not in a voice channel.")

async def setup(bot):
    await bot.add_cog(Music(bot))
