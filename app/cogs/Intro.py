import asyncio
import io
import pathlib
import sys
import time

import discord
from discord.ext import commands

MAX_INTRO_BYTES = 5 * 1024**2


class Interlude(discord.AudioSource):
    """Plays short clips, then goes on with the song"""

    def __init__(self, clip, song):
        self.clips = [clip]
        self.song = song

    @property
    def volume(self):
        return self.song.volume

    @volume.setter
    def volume(self, volume):
        for source in (self.song, *self.clips):
            source.volume = volume

    def read(self):
        while self.clips:
            if data := self.clips[0].read():
                return data
            self.clips.pop(0).cleanup()
        return self.song.read()

    def cleanup(self):
        # Leaves the list alone, because read() may be using it in another thread
        for source in (self.song, *self.clips):
            source.cleanup()


class Intro(commands.Cog):
    """Plays a member's own sound when they join the bot's voice channel"""

    def __init__(self, bot):
        self.bot = bot
        self.played = {}  # (guild id, member id) -> when their sound last started

    @staticmethod
    def sound_file(member):
        # Not imported: loading the Music cog replaces its module
        return pathlib.Path(sys.modules["cogs.Music"].MUSIC_DIR, str(member.guild.id), ".intros", str(member.id))

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        guild_id, vc = member.guild.id, member.guild.voice_client
        if (member.bot or not vc or before.channel == after.channel or after.channel != vc.channel
                or not vc.is_connected() or vc.is_paused()):
            return
        now, path, music = time.monotonic(), self.sound_file(member), self.bot.get_cog("Music")
        ctx = music.contexts.get(guild_id)
        if (not ctx or "clip" in music.current.get(guild_id, {}) or not path.exists()
                or now - self.played.get((guild_id, member.id), -60) < 60):
            return
        try:
            clip = discord.PCMVolumeTransformer(
                discord.FFmpegPCMAudio(str(path), before_options=sys.modules["cogs.Music"].FILE_OPTIONS,
                                       options="-vn -t 10"),
                volume=music.volumes.get(guild_id, 100) / 100
            )
            if not vc.is_playing():
                # Over an empty song, so the sounds of people who come next wait for this one
                source = Interlude(clip, discord.PCMAudio(io.BytesIO()))

                async def go_on():
                    # After a voice drop discord.py still counts the ended sound as playing
                    if vc.source is source:
                        vc.stop()
                    # A !play during the clip only queues
                    await music.play_next(ctx)

                vc.play(source, after=lambda e: asyncio.run_coroutine_threadsafe(go_on(), self.bot.loop))
            elif isinstance(vc.source, Interlude):
                vc.source.clips.append(clip)
            else:
                vc.source = Interlude(clip, vc.source)
            self.played[guild_id, member.id] = now
        except Exception as e:
            print(f"Error playing an entrance sound: {e}")

    @commands.command(help="Attach a sound file that plays when you join the bot's voice channel. `!intro off` deletes it.")
    @commands.guild_only()
    async def intro(self, ctx, off=""):
        path = self.sound_file(ctx.author)
        if off.casefold() == "off":
            path.unlink(missing_ok=True)
            return await ctx.send("🗑️ You have no entrance sound any more.")
        if not ctx.message.attachments:
            return await ctx.send(
                "🎺 Attach a sound file to `!intro` and I play its first 10 seconds when you join my voice channel. "
                f"`!intro off` deletes it.\nYou have {'one saved' if path.exists() else 'none yet'}.")
        attachment = ctx.message.attachments[0]
        if not (attachment.content_type or "").startswith(("audio/", "video/")):
            return await ctx.send("❌ That is not a sound file.")
        if attachment.size > MAX_INTRO_BYTES:
            return await ctx.send("❌ That file is too big. The limit is 5 MB.")

        music = self.bot.get_cog("Music")
        temporary = path.with_name(f".{next(music.requests)}")
        try:
            data = await attachment.read()
            path.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(temporary.write_bytes, data)
            if music.library_is_full():
                return await ctx.send("❌ The library is full. `!unsave <name>` makes room.")
            temporary.replace(path)
        except (OSError, discord.DiscordException) as e:
            print(f"Error saving an entrance sound: {e}")
            return await ctx.send("⚠️ I couldn't save it.")
        finally:
            temporary.unlink(missing_ok=True)
        await ctx.send("🎺 Saved. I play its first 10 seconds when you join my voice channel.")


async def setup(bot):
    await bot.add_cog(Intro(bot))
