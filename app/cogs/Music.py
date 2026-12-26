import discord
from discord.ext import commands, tasks
import yt_dlp
import asyncio
import itertools
import os
import pathlib
import re
import time
import unicodedata

import settings
from controls import Controls, SongMenu

COOKIE_FILE = "./data/cookies.txt"

# Mount a volume here, or saved songs are lost on every update
MUSIC_DIR = "./music"
MAX_SONG_BYTES = 25 * 1024**2
MAX_LIBRARY_BYTES = 2 * 1024**3

# Leave a voice channel after this long without people in it
ALONE_SECONDS = 5 * 60

# What to type after !play, name, stream
STATIONS = [
    ("sfera", "Sfera 102.2", "https://sfera.live24.gr/sfera4132"),
    ("easy", "Easy 97.2", "https://stream.radiojar.com/cthtwxk5yvduv.mp3"),
    ("myradio", "My Radio 104.6", "https://streaming.myradio1046.fm/myradio1046"),
    ("rebel", "Rebel 105.2", "https://netradio.live24.gr/rebel1052"),
    ("peiratikos", "Πειρατικός 99.5", "https://shoutcast.k-planet.eu/9800/stream;"),
    ("jazz", "Greek Jazz Radio", "https://stream.newageradio.gr/listen/jazz/radio.mp3"),
    ("chill", "SomaFM Groove Salad (chill)", "https://ice1.somafm.com/groovesalad-128-mp3"),
    ("hiphop", "SomaFM Fluid (hip hop)", "https://ice1.somafm.com/fluid-128-mp3"),
    ("80s", "SomaFM Underground 80s", "https://ice1.somafm.com/u80s-128-mp3"),
    ("metal", "SomaFM Metal Detector", "https://ice1.somafm.com/metal-128-mp3"),
]

# Uploaded files are untrusted: playlist formats could make ffmpeg open internal addresses
FILE_OPTIONS = " -format_whitelist mp3,wav,ogg,flac,aac,mov,matroska"

class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.requests = itertools.count(1)
        self.connecting = set()
        self.queues = {}
        self.current = {}
        self.contexts = {}  # guild id -> the ctx that music last played with
        self.looping = set()
        self.volumes = settings.load("volumes")
        self.alone_since = {}
        self.controls = Controls(self)
        # Clicks on messages from before a restart come here
        bot.add_view(self.controls)
        bot.add_view(SongMenu(self, timeout=None))
        self.leave_empty.start()

    def cog_unload(self):
        self.leave_empty.cancel()

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        # leave_empty looks once a minute, so it can miss a short visit
        vc = member.guild.voice_client
        if not member.bot and vc and vc.channel in (before.channel, after.channel):
            self.alone_since.pop(member.guild.id, None)

    @tasks.loop(minutes=1)
    async def leave_empty(self):
        """Leave voice channels that have had no people in them for a while"""
        now = time.monotonic()
        alone = {vc.guild.id: vc for vc in self.bot.voice_clients
                 if vc.is_connected() and all(member.bot for member in vc.channel.members)}
        self.alone_since = {guild_id: self.alone_since.get(guild_id, now) for guild_id in alone}
        for guild_id, vc in alone.items():
            if now - self.alone_since.get(guild_id, now) < ALONE_SECONDS:
                continue
            # An uncaught error here would stop the loop for every server
            try:
                # While the bot was leaving another server, someone may have joined, moved it or started it again
                if not vc.is_connected() or not all(member.bot for member in vc.channel.members):
                    continue
                self.alone_since.pop(guild_id)
                self.reset(guild_id)
                await vc.disconnect()
            except Exception as e:
                print(f"Error leaving an empty channel: {e}")

    async def cog_check(self, ctx):
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    def reset(self, guild_id):
        self.queues.pop(guild_id, None)
        self.current.pop(guild_id, None)
        self.looping.discard(guild_id)

    @staticmethod
    def is_active(vc):
        # discord.py does not count a paused song as playing
        return bool(vc and (vc.is_playing() or vc.is_paused()))

    def get_queue(self, guild_id):
        return self.queues.setdefault(guild_id, [])

    def search_youtube(self, query):
        ydl_opts = {
            "format": "bestaudio/best",
            "noplaylist": True,
            # Only the first song is used; a channel link would otherwise look up thousands
            "playlist_items": "1",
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

    @staticmethod
    def find_station(query):
        """Match a station by its list number or exact keyword, so song names still reach YouTube"""
        for number, (key, name, url) in enumerate(STATIONS, start=1):
            if query.strip().casefold() in (str(number), key):
                return {"url": url, "title": f"📻 {name}", "live": True}
        return None

    @staticmethod
    def words(text):
        """Lowercase words without accents, so μπαλαντα finds Μπαλάντα"""
        text = unicodedata.normalize("NFD", text.casefold().replace("_", " "))
        return re.findall(r"\w+", "".join(c for c in text if not unicodedata.combining(c)))

    @staticmethod
    def saved_songs(guild_id):
        folder = pathlib.Path(MUSIC_DIR, str(guild_id))
        return sorted(p for p in folder.glob("*") if not p.name.startswith("."))

    @staticmethod
    def library_is_full():
        return sum(p.stat().st_size for p in pathlib.Path(MUSIC_DIR).rglob("*") if p.is_file()) > MAX_LIBRARY_BYTES

    def find_saved(self, guild_id, query):
        """Find the saved song whose name has every word of the query"""
        wanted = self.words(query)
        if not wanted or query.lower().startswith(("http://", "https://")):
            return None
        matches = [p for p in self.saved_songs(guild_id)
                   if all(any(word.startswith(w) for word in self.words(p.stem)) for w in wanted)]
        if not matches:
            return None
        path = min(matches, key=lambda p: (self.words(p.stem) != wanted, len(p.stem)))
        return {"url": str(path), "title": path.stem, "file": True}

    async def save_song(self, ctx, attachment, name):
        """Keep an attached file for later. Returns the saved song, or None if it was not kept."""
        extension = pathlib.Path(attachment.filename).suffix.lower()
        # Macs send accents as separate characters, which the filter below would drop, like a long dash
        name = re.sub("[–—]", "-", unicodedata.normalize("NFC", name))
        # The name becomes a file name, so keep only harmless characters
        name = " ".join(re.sub(r"[^\w\s\-&'(),.]", " ", name.replace("_", " ")).split())[:60].strip(" .")
        if not self.words(name) or not re.fullmatch(r"\.[a-z0-9]{1,5}", extension):
            return None
        if attachment.size > MAX_SONG_BYTES:
            await ctx.send("ℹ️ Playing it, but it's too big to save (over 25 MB).")
            return None
        if self.find_station(name):
            await ctx.send(f"ℹ️ Playing it, but not saving it: `{name}` is a radio station. "
                           "Attach it again with another name after `!play`.")
            return None

        folder = pathlib.Path(MUSIC_DIR, str(ctx.guild.id))
        temporary = folder / f".{next(self.requests)}"
        try:
            data = await attachment.read()
            folder.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(temporary.write_bytes, data)
            # Count after writing, so files saved at the same time see each other
            if self.library_is_full():
                await ctx.send("ℹ️ Playing it, but the library is full. `!unsave <name>` makes room.")
                return None
            # Nothing may await between this check and the rename, or a song could be overwritten
            taken = next((p for p in self.saved_songs(ctx.guild.id) if self.words(p.stem) == self.words(name)), None)
            if not taken:
                path = temporary.rename(folder / f"{name}{extension}")
        except (OSError, discord.DiscordException) as e:
            print(f"Error saving song: {e}")
            await ctx.send("⚠️ Playing it, but I couldn't save it.")
            return None
        finally:
            temporary.unlink(missing_ok=True)
        if taken:
            await ctx.send(f"ℹ️ Playing it, but not saving it: there is already a song called **{taken.stem}**.")
            return None
        await ctx.send(f"💾 Saved. Next time, type `!play {name}`.")
        return {"url": str(path), "title": name, "file": True}

    async def join_voice(self, ctx):
        if not ctx.author.voice:
            await ctx.send("❌ You must be in a voice channel.")
            return False
        vc = ctx.voice_client
        if vc and not vc.is_connected() and ctx.guild.id not in self.connecting:
            # discord.py may still be reconnecting, and replacing its client now would break the new one
            await ctx.send("⚠️ I lost the voice connection. Try again in a minute. "
                           "If it still fails, type `!leave` and then `!play`.")
            return False
        if ctx.voice_client is None:
            self.reset(ctx.guild.id)
            queue = self.get_queue(ctx.guild.id)
            self.connecting.add(ctx.guild.id)
            try:
                await ctx.author.voice.channel.connect()
            finally:
                self.connecting.discard(ctx.guild.id)
            if self.queues.get(ctx.guild.id) is not queue:
                # Stopped while connecting; only play what was asked for after that
                await self.play_next(ctx)
                return False
        elif (ctx.voice_client.is_connected() and ctx.voice_client.channel != ctx.author.voice.channel
              and all(member.bot for member in ctx.voice_client.channel.members)):
            # Nobody is listening there any more
            await ctx.voice_client.move_to(ctx.author.voice.channel)
        return True

    def now_playing(self, guild_id, vc):
        state = "⏸️ Paused" if vc.is_paused() else "🎶 Now playing"
        loop = " 🔁" if guild_id in self.looping else ""
        return f"{state}: **{self.current[guild_id]['title']}**{loop}"

    async def show_current(self, ctx, change=""):
        """Post the current song with buttons. Only the buttons of its newest post work."""
        song = self.current.get(ctx.guild.id)
        if not song:
            return await ctx.send("⚠️ Nothing is playing.")
        message = await ctx.send(change + self.now_playing(ctx.guild.id, ctx.voice_client), view=self.controls)
        song["message"] = message.id

    def end_current(self, ctx):
        """End the current song. Call play_next afterwards: after a voice drop discord.py may not."""
        # Forget the song so loop does not bring it back
        self.current.pop(ctx.guild.id, None)
        self.looping.discard(ctx.guild.id)
        source = ctx.voice_client.source
        ctx.voice_client.stop()
        # Ends ffmpeg, or a stalled stream would hold up the next song
        source.cleanup()

    async def play_next(self, ctx):
        guild_id = ctx.guild.id
        self.contexts[guild_id] = ctx
        # Nothing may await between the checks and vc.play, or two songs could start at once
        while True:
            vc = ctx.voice_client
            if not vc or not vc.is_connected() or self.is_active(vc):
                return

            song = self.current.pop(guild_id, None)
            if song and time.monotonic() - song["started"] < 3:
                # ffmpeg reports a refused link only by ending at once
                self.looping.discard(guild_id)
                if not song.get("file"):  # an attached clip can really be this short
                    await ctx.send(f"⚠️ Couldn't play **{song['title']}**. The link may be dead or blocked.")
                continue
            repeat = song is not None and guild_id in self.looping
            if not repeat:
                queue = self.get_queue(guild_id)
                if not queue:
                    return
                song = queue.pop(0)

            ffmpeg_opts = {
                # ffmpeg refuses the reconnect options for a saved song
                "before_options": ("-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
                                   if song["url"].startswith("http") else "")
                                  + (FILE_OPTIONS if song.get("file") else ""),
                "options": "-vn" + (f" -t {song['clip']}" if "clip" in song else "")
            }
            try:
                source = discord.PCMVolumeTransformer(
                    discord.FFmpegPCMAudio(song["url"], **ffmpeg_opts),
                    volume=self.volumes.get(guild_id, 100) / 100
                )
                vc.play(
                    source,
                    after=lambda e: asyncio.run_coroutine_threadsafe(self.play_next(ctx), self.bot.loop)
                )
            except Exception as e:
                # Move on to the next song in the queue
                self.looping.discard(guild_id)
                await ctx.send(f"⚠️ Error playing **{song['title']}**.")
                print(f"Playback error: {e}")
                continue
            # Not a copy, or show_current could store the id of its post in a forgotten one
            song["started"] = time.monotonic()
            self.current[guild_id] = song
            if not repeat:
                await self.show_current(ctx)
            return

    @commands.command(
        aliases=["p", "radio"],
        help="Play radio, a saved song or YouTube. Attach a sound file to play and save it. Alone, it lists everything.",
        description="Plays radio, saved songs, attached files and YouTube songs in the voice channel."
    )
    async def play(self, ctx, *, query=None):
        """Play a radio station, an attached file, a saved song or a song from YouTube"""
        attachment = ctx.message.attachments[0] if ctx.message.attachments else None
        if attachment and not (attachment.content_type or "").startswith(("audio/", "video/")):
            if not query:
                return await ctx.send("❌ That is not a sound file.")
            attachment = None
        if not attachment and not query:
            lines = [f"{i}. `!play {key}` {name}" for i, (key, name, _) in enumerate(STATIONS, start=1)]
            text = "📻 **Radio**\n" + "\n".join(lines)
            options = [discord.SelectOption(label=name, value=key, emoji="📻") for key, name, _ in STATIONS]
            if names := [p.stem for p in self.saved_songs(ctx.guild.id)]:
                shown = names[:15]  # 60 characters each at most, to fit in one message
                more = f"\n…and {len(names) - 15} more" if len(names) > 15 else ""
                text += "\n\n💿 **Saved songs**\n" + "\n".join(shown) + more
                # Discord allows 25 entries of at most 100 characters, all different
                options += [discord.SelectOption(label=name, emoji="💿") for name in dict.fromkeys(shown)
                            if len(name) <= 100 and not self.find_station(name)]
            return await ctx.send(text + "\n\n🎵 Attach a sound file to `!play` to play it and save it.",
                                  view=SongMenu(self, options))
        request = next(self.requests)
        connecting = ctx.voice_client is None
        if not await self.join_voice(ctx):
            return
        guild_id = ctx.guild.id
        queue = self.get_queue(guild_id)

        if attachment:
            name = query or attachment.title or pathlib.Path(attachment.filename).stem
            song = (await self.save_song(ctx, attachment, name)
                    or {"url": attachment.url, "title": attachment.filename[:100], "file": True})
        elif station := self.find_station(query):
            song = station
        elif saved := self.find_saved(guild_id, query):
            song = saved
        else:
            # yt-dlp blocks, so keep it off the event loop
            song = await asyncio.to_thread(self.search_youtube, query)
        if self.queues.get(guild_id) is not queue or not ctx.voice_client:
            return  # stopped or disconnected during the lookup
        if not song:
            await ctx.send("❌ Couldn't get that song. YouTube may be blocking the bot. "
                           "Attach its sound file to `!play` and I'll keep it, or type `!play` for radio.")
            return await self.play_next(ctx)  # something may have been queued while connecting
        if connecting and song.get("live") and queue:
            return await self.play_next(ctx)  # something newer was chosen while connecting
        song["request"] = request

        # Radio starts now, and gives way to a newer request because it never ends by itself
        current = self.current.get(guild_id, {})
        play_now = song.get("live") or (current.get("live") and current["request"] < request)
        if play_now:
            # Keep the waiting songs, but only one station
            queue[:] = [song, *(s for s in queue if not s.get("live"))]
        else:
            queue.append(song)

        if play_now and self.is_active(ctx.voice_client):
            self.end_current(ctx)
            await self.play_next(ctx)
        elif self.is_active(ctx.voice_client) or not ctx.voice_client.is_connected():
            await ctx.send(f"📥 Queued: **{song['title']}**")
        else:
            await self.play_next(ctx)

    @commands.command(help="Delete a saved song. Give its full name.")
    @commands.has_permissions(manage_messages=True)
    async def unsave(self, ctx, *, name):
        for path in self.saved_songs(ctx.guild.id):
            if self.words(path.stem) == self.words(name):
                path.unlink()
                queue = self.get_queue(ctx.guild.id)
                queue[:] = [song for song in queue if song["url"] != str(path)]
                return await ctx.send(f"🗑️ Deleted **{path.stem}**.")
        await ctx.send("❌ No saved song has that exact name. Type `!play` to see them.")

    @commands.command(
        aliases=["s", "next"],
        help="Skip the current song.",
        description="Stops the current song and plays the next one in the queue."
    )
    async def skip(self, ctx):
        """Skip the current song."""
        if self.is_active(ctx.voice_client):
            self.end_current(ctx)
            await ctx.send("⏭️ Skipped.")
            await self.play_next(ctx)
        else:
            await ctx.send("⚠️ Nothing is playing.")

    @commands.command(aliases=["q"], help="Show the songs that are waiting.")
    async def queue(self, ctx):
        # A moderator can disconnect the bot, which leaves the old queue behind
        queue = self.get_queue(ctx.guild.id) if ctx.voice_client else []
        if not queue:
            return await ctx.send("📭 The queue is empty.")
        lines = [f"{i}. {song['title']}" for i, song in enumerate(queue[:10], start=1)]
        if len(queue) > 10:
            lines.append(f"…and {len(queue) - 10} more")
        await ctx.send("📜 **Queue**\n" + "\n".join(lines))

    @commands.command(aliases=["np"], help="Show the current song.")
    async def nowplaying(self, ctx):
        if not self.is_active(ctx.voice_client):
            return await ctx.send("⚠️ Nothing is playing.")
        await self.show_current(ctx)

    @commands.command(help="Pause the current song.")
    async def pause(self, ctx):
        # An entrance sound can play while there is no current song
        if ctx.guild.id in self.current and ctx.voice_client and ctx.voice_client.is_playing():
            ctx.voice_client.pause()
            await self.show_current(ctx)
        else:
            await ctx.send("⚠️ Nothing is playing.")

    @commands.command(help="Continue a paused song.")
    async def resume(self, ctx):
        if ctx.voice_client and ctx.voice_client.is_paused():
            ctx.voice_client.resume()
            await self.show_current(ctx, "▶️ Resumed.\n")
        else:
            await ctx.send("⚠️ Nothing is paused.")

    @commands.command(aliases=["repeat"], help="Turn repeating the current song on or off.")
    async def loop(self, ctx):
        if ctx.guild.id not in self.current or not self.is_active(ctx.voice_client):
            return await ctx.send("⚠️ Nothing is playing.")
        self.looping ^= {ctx.guild.id}
        await self.show_current(ctx, "🔁 Loop is on.\n" if ctx.guild.id in self.looping else "➡️ Loop is off.\n")

    @commands.command(aliases=["vol"], help="Show or set the volume, from 0 to 100.")
    async def volume(self, ctx, percent: int = None):
        if percent is None:
            return await ctx.send(f"🔊 Volume is **{self.volumes.get(ctx.guild.id, 100)}%**.")
        if not 0 <= percent <= 100:
            return await ctx.send("⚠️ Volume must be between 0 and 100.")
        self.volumes[ctx.guild.id] = percent
        if self.is_active(ctx.voice_client):
            ctx.voice_client.source.volume = percent / 100
        problem = settings.save("volumes", self.volumes)
        await ctx.send(f"🔊 Volume set to **{percent}%**.{problem}")

    @commands.command(
        aliases=["clear", "end"],
        help="Stop playing and clear the queue.",
        description="Immediately stops playback and removes all queued songs."
    )
    async def stop(self, ctx):
        """Stop playback and clear the queue."""
        if ctx.voice_client:
            self.reset(ctx.guild.id)
            ctx.voice_client.stop()
            await ctx.send("⏹️ Stopped and cleared queue.")
        else:
            await ctx.send("⚠️ Nothing is playing.")

    @commands.command(
        aliases=["dc", "disconnect", "bye"],
        help="Disconnect the bot from the voice channel.",
        description="Forces the bot to leave the current voice channel."
    )
    async def leave(self, ctx):
        """Disconnect the bot from the voice channel."""
        if ctx.voice_client:
            self.reset(ctx.guild.id)
            if not ctx.voice_client.is_connected():
                # Leaving halfway through connecting would strand the bot in the channel
                await asyncio.to_thread(ctx.voice_client.wait_until_connected, 10)
            if ctx.voice_client:
                await ctx.voice_client.disconnect()
            await ctx.send("👋 Left the voice channel.")
        else:
            await ctx.send("❌ Not in a voice channel.")

async def setup(bot):
    await bot.add_cog(Music(bot))
