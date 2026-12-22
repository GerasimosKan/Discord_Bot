"""Run from the app folder: python -m unittest discover -s ../tests"""
import asyncio
import sys
import threading
import unittest
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

sys.path.insert(0, ".")
from cogs.Music import STATIONS
from main import MyBot


class BotTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = MyBot()
        self.bot.loop = MagicMock()
        with patch("threading.Thread"):  # no web server during tests
            await self.bot.setup_hook()

    async def asyncTearDown(self):
        self.bot.get_cog("AutoAFK").afk_check.cancel()

    async def test_all_cogs_load(self):
        self.assertEqual(len(self.bot.cogs), 8)

    async def test_revoke_needs_manage_messages(self):
        ctx = MagicMock(permissions=discord.Permissions.none())
        with self.assertRaises(commands.MissingPermissions):
            for check in self.bot.get_command("revoke").checks:
                check(ctx)

    async def test_help_fits_discord_limits(self):
        ctx = MagicMock(send=AsyncMock())
        cog = self.bot.get_cog("CustomHelp")
        await cog.custom_help.callback(cog, ctx)
        embed = ctx.send.call_args.kwargs["embed"]
        self.assertTrue(embed.fields)
        self.assertTrue(all(len(f.value) <= 1024 for f in embed.fields))

    async def test_muted_member_is_moved_once(self):
        cog = self.bot.get_cog("AutoAFK")
        voice, afk = object(), object()
        guild = MagicMock(id=1, afk_channel=afk, system_channel=None)
        member = MagicMock(id=2, bot=False, guild=guild, move_to=AsyncMock())
        guild.get_member.return_value = member
        self.bot.get_guild = lambda _: guild
        # Muting without changing channel must start the timer
        await cog.on_voice_state_update(
            member, NS(channel=voice, self_mute=False), NS(channel=voice, self_mute=True))
        await cog.afk_check.coro(cog)
        member.move_to.assert_not_awaited()
        cog.muted_users[(1, 2)] -= timedelta(minutes=6)
        await cog.afk_check.coro(cog)
        await cog.afk_check.coro(cog)
        member.move_to.assert_awaited_once_with(afk)

    def music(self, *titles):
        """Music cog with a fake voice client that behaves like discord.py's"""
        cog, state = self.bot.get_cog("Music"), {"now": None}
        vc = MagicMock(played=[])

        def play(source, after):
            vc.played.append(source)
            vc.source = source
            state["now"] = "playing"

        vc.play.side_effect = play
        vc.stop.side_effect = lambda: state.update(now=None)
        vc.pause.side_effect = lambda: state.update(now="paused")
        vc.resume.side_effect = lambda: state.update(now="playing")
        vc.is_playing.side_effect = lambda: state["now"] == "playing"
        vc.is_paused.side_effect = lambda: state["now"] == "paused"
        ctx = MagicMock(send=AsyncMock(), voice_client=vc)
        cog.queues[ctx.guild.id] = [{"url": t, "title": t} for t in titles]
        for name, fake in (("FFmpegPCMAudio", self.ffmpeg),
                           ("PCMVolumeTransformer", lambda url, volume: NS(url=url, volume=volume))):
            patcher = patch(f"discord.{name}", fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        return cog, ctx, vc

    @staticmethod
    def ffmpeg(url, **options):
        if url == "bad":
            raise OSError(url)
        return url

    async def run_command(self, cog, ctx, name, *args):
        await self.bot.get_command(name).callback(cog, ctx, *args)
        return ctx.send.call_args.args[0]

    async def test_failed_song_is_skipped(self):
        cog, ctx, vc = self.music("bad", "good")
        await cog.play_next(ctx)
        self.assertEqual([s.url for s in vc.played], ["good"])

    async def test_paused_song_is_not_replaced(self):
        cog, ctx, vc = self.music("a", "b")
        await cog.play_next(ctx)
        await self.run_command(cog, ctx, "pause")
        await cog.play_next(ctx)
        self.assertEqual([s.url for s in vc.played], ["a"])
        self.assertIn("Paused", await self.run_command(cog, ctx, "nowplaying"))
        self.assertIn("1. b", await self.run_command(cog, ctx, "queue"))
        await self.run_command(cog, ctx, "resume")
        self.assertTrue(vc.is_playing())

    async def test_loop_repeats_until_skipped(self):
        cog, ctx, vc = self.music("a", "b")
        await cog.play_next(ctx)
        await self.run_command(cog, ctx, "loop")
        for _ in range(2):  # the song ends by itself
            cog.current[ctx.guild.id]["started"] -= 60
            vc.stop()
            await cog.play_next(ctx)
        await self.run_command(cog, ctx, "skip")
        await cog.play_next(ctx)
        self.assertEqual([s.url for s in vc.played], ["a", "a", "a", "b"])
        self.assertFalse(cog.looping)

    async def test_refused_song_is_reported(self):
        cog, ctx, vc = self.music("a", "b")
        await cog.play_next(ctx)
        vc.stop()  # ends at once, like a 403 from YouTube
        await cog.play_next(ctx)
        self.assertIn("Couldn't play **a**", ctx.send.call_args_list[1].args[0])
        self.assertEqual([s.url for s in vc.played], ["a", "b"])

    async def test_loop_gives_up_on_dead_link(self):
        cog, ctx, vc = self.music("a")
        await cog.play_next(ctx)
        await self.run_command(cog, ctx, "loop")
        vc.stop()
        await cog.play_next(ctx)
        self.assertEqual(len(vc.played), 1)
        self.assertFalse(cog.looping)

    async def test_stop_clears_everything(self):
        cog, ctx, vc = self.music("a", "b")
        await cog.play_next(ctx)
        await self.run_command(cog, ctx, "loop")
        await self.run_command(cog, ctx, "stop")
        await cog.play_next(ctx)
        self.assertEqual(len(vc.played), 1)

    async def test_volume(self):
        cog, ctx, vc = self.music("a", "b")
        await cog.play_next(ctx)
        await self.run_command(cog, ctx, "volume", 40)
        self.assertEqual(vc.source.volume, 0.4)
        self.assertIn("between", await self.run_command(cog, ctx, "volume", 101))
        await self.run_command(cog, ctx, "skip")
        await cog.play_next(ctx)
        self.assertEqual(vc.source.volume, 0.4)

    async def test_radio_plays_now_and_gives_way_to_a_song(self):
        cog, ctx, vc = self.music("a", "b")
        await cog.play_next(ctx)
        await self.play(cog, ctx, "Rebel")
        await cog.play_next(ctx)
        ctx.message.attachments = [NS(url="file", filename="x.mp3", content_type="audio/mpeg")]
        await cog.play.callback(cog, ctx)
        await cog.play_next(ctx)
        self.assertEqual([s.url for s in vc.played], ["a", STATIONS[3][2], "file"])
        self.assertEqual([s["url"] for s in cog.queues[ctx.guild.id]], ["b"])

    async def test_short_file_is_not_reported_as_failed(self):
        cog, ctx, vc = self.music("a", "b")
        cog.queues[ctx.guild.id][0]["file"] = True
        await cog.play_next(ctx)
        await self.run_command(cog, ctx, "loop")
        vc.stop()
        await cog.play_next(ctx)
        self.assertFalse(any("Couldn't" in c.args[0] for c in ctx.send.call_args_list))
        self.assertEqual([s.url for s in vc.played], ["a", "b"])

    async def test_only_the_last_station_waits(self):
        cog, ctx, vc = self.music("a")
        vc.is_connected.return_value = False
        for number in (1, 2):
            await self.play(cog, ctx, str(number))
        self.assertEqual([s["url"] for s in cog.queues[ctx.guild.id]], [STATIONS[1][2], "a"])

    async def play(self, cog, ctx, query=None):
        ctx.message.attachments = []
        await cog.play.callback(cog, ctx, query=query)
        return ctx.send.call_args.args[0] if ctx.send.call_args else None

    async def test_play_alone_lists_every_station(self):
        cog, ctx, vc = self.music()
        text = await self.play(cog, ctx)
        self.assertTrue(all(f"`!play {key}`" in text for key, _, _ in STATIONS))
        self.assertLess(len(text), 2000)
        self.assertEqual(vc.played, [])

    async def test_song_names_still_go_to_youtube(self):
        cog, ctx, vc = self.music()
        for query in ("rebel rebel", "0", "11", "metal songs"):
            self.assertIsNone(cog.find_station(query))
        with patch.object(cog, "search_youtube", return_value=None) as search:
            self.assertIn("Couldn't get that song", await self.play(cog, ctx, "rebel rebel"))
        search.assert_called_once_with("rebel rebel")

    async def play_during_lookup(self, cog, ctx, during, found):
        """Run `during` while !play is still waiting for YouTube"""
        async def lookup(*_):
            await during()
            return found

        with patch("cogs.Music.asyncio.to_thread", lookup):
            await self.play(cog, ctx, "song")

    async def test_stop_or_leave_cancels_a_lookup(self):
        found = {"url": "song", "title": "song"}
        for name in ("stop", "leave"):
            cog, ctx, vc = self.music("a")
            vc.disconnect = AsyncMock(side_effect=lambda *a, **k: setattr(ctx, "voice_client", None))
            await cog.play_next(ctx)
            await self.play_during_lookup(cog, ctx, lambda: self.run_command(cog, ctx, name), found)
            self.assertEqual([s.url for s in vc.played], ["a"])
            self.assertFalse(cog.queues.get(ctx.guild.id))

    async def test_failed_lookup_still_plays_what_waits(self):
        cog, ctx, vc = self.music()

        async def queue_station():
            cog.get_queue(ctx.guild.id).append(cog.find_station("1"))

        await self.play_during_lookup(cog, ctx, queue_station, None)
        self.assertEqual([s.url for s in vc.played], [STATIONS[0][2]])

    async def test_older_song_waits_behind_newer_radio(self):
        cog, ctx, vc = self.music()
        await self.play_during_lookup(
            cog, ctx, lambda: self.play(cog, ctx, "sfera"), {"url": "song", "title": "song"})
        self.assertEqual([s.url for s in vc.played], [STATIONS[0][2]])
        self.assertTrue(vc.is_playing())
        self.assertEqual([s["url"] for s in cog.queues[ctx.guild.id]], ["song"])

    async def play_while_connecting(self, cog, ctx, during):
        """Run `during` while `!play 1` is still joining the voice channel"""
        vc, ctx.voice_client = ctx.voice_client, None

        async def connect():
            ctx.voice_client = vc
            vc.is_connected.return_value = False
            await during()
            vc.is_connected.return_value = True

        ctx.author.voice.channel.connect = connect
        await self.play(cog, ctx, "1")

    async def test_newest_station_wins_while_connecting(self):
        cog, ctx, vc = self.music()
        await self.play_while_connecting(cog, ctx, lambda: self.play(cog, ctx, "2"))
        self.assertEqual([s.url for s in vc.played], [STATIONS[1][2]])

    async def test_newer_file_beats_a_connecting_station(self):
        cog, ctx, vc = self.music()

        async def attach():
            ctx.message.attachments = [NS(url="file", filename="x.mp3", content_type="audio/mpeg")]
            await cog.play.callback(cog, ctx)

        await self.play_while_connecting(cog, ctx, attach)
        self.assertEqual([s.url for s in vc.played], ["file"])

    async def test_stop_while_connecting(self):
        for then, expected in ((None, []), ("2", [STATIONS[1][2]])):
            cog, ctx, vc = self.music()

            async def stop():
                await self.run_command(cog, ctx, "stop")
                if then:
                    await self.play(cog, ctx, then)

            await self.play_while_connecting(cog, ctx, stop)
            self.assertEqual([s.url for s in vc.played], expected)

    async def test_newer_song_replaces_an_older_radio(self):
        cog, ctx, vc = self.music()
        lookup_started, finish = asyncio.Event(), asyncio.Event()

        async def lookup(*_):
            lookup_started.set()
            await finish.wait()
            return {"url": "song", "title": "song"}

        async def ask_for_song():
            self.song_task = asyncio.create_task(self.play(cog, ctx, "song"))
            await lookup_started.wait()

        with patch("cogs.Music.asyncio.to_thread", lookup):
            await self.play_while_connecting(cog, ctx, ask_for_song)
            finish.set()
            await self.song_task
        await cog.play_next(ctx)
        self.assertEqual([s.url for s in vc.played], [STATIONS[0][2], "song"])

    async def test_same_station_again_beats_an_older_song(self):
        cog, ctx, vc = self.music()
        await self.play(cog, ctx, "1")

        async def again():
            await self.play(cog, ctx, "1")
            await cog.play_next(ctx)

        await self.play_during_lookup(cog, ctx, again, {"url": "song", "title": "song"})
        self.assertTrue(vc.is_playing())
        self.assertEqual([s["url"] for s in cog.queues[ctx.guild.id]], ["song"])

    async def test_radio_still_works_as_a_name(self):
        self.assertIs(self.bot.get_command("radio"), self.bot.get_command("play"))

    async def test_only_sound_files_are_played(self):
        cog, ctx, vc = self.music()
        ctx.message.attachments = [NS(url="x", filename="x.txt", content_type="text/plain")]
        self.assertIn("not a sound file", await self.run_command(cog, ctx, "play"))
        self.assertEqual(vc.played, [])

    async def test_play_only_opens_youtube(self):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.end_headers()
            do_HEAD = do_GET

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/song.mp3"
        song = await asyncio.to_thread(self.bot.get_cog("Music").search_youtube, url)
        self.assertIsNone(song)
        self.assertEqual(hits, [])

    async def test_afk_timeout_is_per_server(self):
        cog = self.bot.get_cog("AutoAFK")
        ctx = MagicMock(send=AsyncMock(), guild=NS(id=1))
        await cog.set_timeout.callback(cog, ctx, 30)
        await cog.set_timeout.callback(cog, ctx, 10**12)
        self.assertEqual((cog.get_timeout(1), cog.get_timeout(2)), (30, 5))


if __name__ == "__main__":
    unittest.main()
