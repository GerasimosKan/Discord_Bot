"""Run from the app folder: python -m unittest discover -s ../tests"""
import asyncio
import concurrent.futures
import contextlib
import functools
import itertools
import os
import pathlib
import sqlite3
import re
import sys
import tempfile
import threading
import time as clock
import unicodedata
import unittest
from datetime import datetime, time, timedelta, timezone
from io import BytesIO
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands
from PIL import Image

sys.path.insert(0, ".")
from cogs.Music import STATIONS
import settings
from main import MyBot


guild_ids = itertools.count(1)


class BotTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = MyBot()
        self.bot._ready = asyncio.Event()  # as after the login
        self.bot.loop = MagicMock()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = patch("settings.FOLDER", folder.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch("threading.Thread"):  # no web server during tests
            await self.bot.setup_hook()
        # Only now, because loading the cogs imports Music again
        patcher = patch("cogs.Music.MUSIC_DIR", folder.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        self.bot.get_cog("AutoAFK").afk_check.cancel()
        self.bot.get_cog("Music").leave_empty.cancel()
        self.bot.get_cog("Awards").every_minute.cancel()
        self.bot.get_cog("OnThisDay").daily.cancel()
        self.bot.get_cog("Events").every_minute.cancel()
        self.bot.get_cog("Wrapped").every_five_minutes.cancel()
        self.bot.get_cog("Stats").cog_unload()  # Windows cannot delete an open file

    async def test_all_cogs_load(self):
        self.assertEqual(len(self.bot.cogs), 15)

    async def test_revoke_needs_manage_messages(self):
        ctx = MagicMock(permissions=discord.Permissions.none())
        with self.assertRaises(commands.MissingPermissions):
            for check in self.bot.get_command("revoke").checks:
                check(ctx)

    async def test_purge_only_works_in_a_server(self):
        with self.assertRaises(commands.NoPrivateMessage):
            for check in self.bot.get_command("purge").checks:
                check(MagicMock(guild=None))

    async def test_every_command_has_help(self):
        self.assertEqual([c.name for c in self.bot.commands if not c.help], [])

    async def test_purge_follows_channel_permissions(self):
        for allowed in (False, True):
            ctx = MagicMock(send=AsyncMock(), permissions=discord.Permissions(manage_messages=allowed))
            ctx.author.guild_permissions = discord.Permissions(manage_messages=not allowed)
            ctx.channel.purge = AsyncMock(return_value=[1, 2])
            cog = self.bot.get_cog("Commands")
            with patch("cogs.Commands.asyncio.sleep", AsyncMock()):
                await cog.purge.callback(cog, ctx, 1)
            self.assertEqual(ctx.channel.purge.await_count, int(allowed))

    async def test_stray_quote_is_not_an_unexpected_error(self):
        ctx = MagicMock(send=AsyncMock())
        await self.bot.on_command_error(ctx, commands.ExpectedClosingQuoteError('"'))
        self.assertIn("Bad argument", ctx.send.call_args.args[0])

    async def test_transparent_avatar_keeps_the_picture_behind_it(self):
        avatar = BytesIO()
        Image.new("RGBA", (64, 64), (0, 0, 0, 0)).save(avatar, "PNG")
        response = MagicMock(status=200, read=AsyncMock(return_value=avatar.getvalue()))
        session = MagicMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.get.return_value.__aenter__ = AsyncMock(return_value=response)
        sent = []

        async def send(*args, file):
            sent.append(Image.open(BytesIO(file.fp.read())).convert("RGBA"))

        member = MagicMock(add_roles=AsyncMock())
        member.guild.roles = [NS(id=sys.modules["cogs.Welcome"].Role_ID)]
        self.bot.get_channel = lambda _: NS(send=send)
        cog, ctx = self.bot.get_cog("Commands"), MagicMock(send=send)
        with patch("aiohttp.ClientSession", return_value=session):
            await cog.my_id.callback(cog, ctx)
            await cog.certificate.callback(cog, ctx)
            await self.bot.get_cog("Welcome").on_member_join(member)
        for picture, spot in zip(sent, ((200, 150), (530, 350), (200, 150)), strict=True):
            self.assertGreater(min(picture.getpixel(spot)), 200)

    async def test_welcome_role_survives_a_failed_picture(self):
        member = MagicMock(add_roles=AsyncMock())
        role = NS(id=sys.modules["cogs.Welcome"].Role_ID)
        member.guild.roles = [role]
        self.bot.get_channel = lambda _: MagicMock()
        with patch("aiohttp.ClientSession", side_effect=OSError("down")):
            await self.bot.get_cog("Welcome").on_member_join(member)
        member.add_roles.assert_awaited_once_with(role)

    async def test_dashboard_opens_before_login(self):
        self.assertIsNone(self.bot.user)
        page = self.bot.get_cog("Dashboard").flask_app.test_client().get("/")
        self.assertEqual(page.status_code, 200)
        for name in re.findall(r"/static/[\w./-]+", page.text):
            with self.bot.get_cog("Dashboard").flask_app.test_client().get(name) as file:
                self.assertEqual(file.status_code, 200, name)

    async def test_stop_answers_when_not_connected(self):
        cog, ctx, vc = self.music()
        ctx.voice_client = None
        self.assertIn("Nothing is playing", await self.run_command(cog, ctx, "stop"))

    async def test_help_fits_discord_limits(self):
        ctx = MagicMock(send=AsyncMock())
        cog = self.bot.get_cog("CustomHelp")
        await cog.custom_help.callback(cog, ctx)
        embed = ctx.send.call_args.kwargs["embed"]
        self.assertTrue(embed.fields)
        self.assertTrue(all(len(f.value) <= 1024 for f in embed.fields))
        await cog.custom_help.callback(cog, ctx, "onthisday", "on")
        self.assertEqual(ctx.send.call_args.kwargs["embed"].title, "Help for onthisday on")

    async def test_muted_member_is_moved_once(self):
        cog = self.bot.get_cog("AutoAFK")
        cog.on_ready = AsyncMock()  # this server is not in bot.guilds
        voice, afk = object(), object()
        guild = MagicMock(id=1, afk_channel=afk, system_channel=None)
        member = MagicMock(id=2, bot=False, guild=guild, move_to=AsyncMock())
        guild.get_member.return_value = member
        self.bot.get_guild = lambda _: guild
        # Muting without changing channel must start the timer
        await cog.on_voice_state_update(
            member, NS(channel=voice, self_mute=False), NS(channel=voice, self_mute=True))
        cog.muted_users[(1, 2)] -= timedelta(minutes=2, seconds=50)
        await cog.afk_check.coro(cog)
        member.move_to.assert_not_awaited()
        cog.muted_users[(1, 2)] -= timedelta(seconds=10)
        await cog.afk_check.coro(cog)
        await cog.afk_check.coro(cog)
        member.move_to.assert_awaited_once_with(afk)

    async def test_mutes_are_read_again_after_a_reconnect(self):
        cog, afk = self.bot.get_cog("AutoAFK"), NS(members=[])
        muted, talking = (NS(id=i, bot=False, voice=NS(self_mute=i == 1)) for i in (1, 2))
        guild = NS(id=1, afk_channel=afk, voice_channels=[afk, NS(members=[muted, talking])], stage_channels=[])
        long_ago = discord.utils.utcnow() - timedelta(hours=1)
        cog.muted_users = {(1, 2): long_ago}
        with patch.object(type(self.bot), "guilds", [guild]):
            await cog.on_ready()
            self.assertEqual(list(cog.muted_users), [(1, 1)])
            cog.muted_users[(1, 1)] = long_ago
            await cog.on_ready()
        self.assertEqual(cog.muted_users, {(1, 1): long_ago})

    async def test_muted_member_is_found_later_and_a_failed_move_is_tried_again(self):
        cog, afk = self.bot.get_cog("AutoAFK"), NS(members=[])
        refused = discord.HTTPException(MagicMock(status=403), "Missing Permissions")
        member = MagicMock(id=2, bot=False, voice=NS(self_mute=True), move_to=AsyncMock(side_effect=[refused, None]))
        guild = MagicMock(id=1, afk_channel=None, unavailable=False, system_channel=None,
                          voice_channels=[NS(members=[member])], stage_channels=[])
        guild.get_member.return_value = member
        self.bot.get_guild = lambda _: guild
        now = discord.utils.utcnow()

        async def minutes_pass(minutes):
            nonlocal now
            for _ in range(minutes):
                now += timedelta(minutes=1)
                with patch("cogs.AutoAFK.discord.utils.utcnow", return_value=now):
                    await cog.afk_check.coro(cog)

        with patch.object(type(self.bot), "guilds", [guild]):
            await minutes_pass(5)
            guild.afk_channel = afk  # set while the member is already muted
            await minutes_pass(3)
            guild.unavailable, guild.voice_channels = True, []  # reconnecting must not restart the count
            await minutes_pass(1)
            guild.unavailable, guild.voice_channels = False, [NS(members=[member])]
            self.assertEqual(member.move_to.await_count, 1)
            await minutes_pass(4)
        self.assertEqual(member.move_to.await_count, 2)
        member.move_to.assert_awaited_with(afk)

    async def test_unmuted_member_is_never_moved(self):
        cog = self.bot.get_cog("AutoAFK")
        cog.on_ready = AsyncMock()  # this server is not in bot.guilds
        member = MagicMock(voice=NS(self_mute=False), move_to=AsyncMock())
        self.bot.get_guild = lambda _: MagicMock(get_member=lambda _: member)
        cog.muted_users = {(1, 2): discord.utils.utcnow() - timedelta(hours=1)}
        await cog.afk_check.coro(cog)
        member.move_to.assert_not_awaited()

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
        ctx.guild.id = next(guild_ids)
        vc.channel = ctx.author.voice.channel
        cog.queues[ctx.guild.id] = [{"url": t, "title": t} for t in titles]
        for name, fake in (("FFmpegPCMAudio", self.ffmpeg),
                           ("PCMVolumeTransformer", lambda url, volume: NS(url=url, volume=volume, cleanup=MagicMock()))):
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

    async def test_skip_ends_a_stalled_stream(self):
        cog, ctx, vc = self.music("a", "b")
        await cog.play_next(ctx)
        await self.run_command(cog, ctx, "skip")
        vc.played[0].cleanup.assert_called_once_with()

    async def test_follows_the_asker_out_of_an_empty_channel(self):
        for listeners, moves in (([NS(bot=True)], 1), ([NS(bot=True), NS(bot=False)], 0)):
            cog, ctx, vc = self.music()
            vc.channel, vc.move_to = NS(members=listeners), AsyncMock()
            await self.play(cog, ctx, "1")
            self.assertEqual(vc.move_to.await_count, moves)
            self.assertEqual(len(vc.played), 1)

    async def test_play_explains_a_lost_connection(self):
        cog, ctx, vc = self.music("waiting")
        vc.is_connected.return_value = False
        self.assertIn("!leave", await self.play(cog, ctx, "1"))
        self.assertEqual([s["url"] for s in cog.queues[ctx.guild.id]], ["waiting"])

    async def test_next_song_starts_without_discord_calling_back(self):
        cog, ctx, vc = self.music("a", "b")
        await cog.play_next(ctx)
        await self.run_command(cog, ctx, "skip")
        await self.play(cog, ctx, "1")
        self.assertEqual([s.url for s in vc.played], ["a", "b", STATIONS[0][2]])

    async def test_leave_waits_for_the_connection(self):
        cog, ctx, vc = self.music()
        steps = []
        vc.is_connected.return_value = False
        vc.wait_until_connected.side_effect = lambda _: steps.append("connected")
        vc.disconnect = AsyncMock(side_effect=lambda: steps.append("left"))
        await self.run_command(cog, ctx, "leave")
        self.assertEqual(steps, ["connected", "left"])

    async def test_queue_is_empty_after_a_kick(self):
        cog, ctx, vc = self.music("a")
        ctx.voice_client = None
        self.assertIn("empty", await self.run_command(cog, ctx, "queue"))

    async def test_playlist_looks_up_one_song(self):
        with patch("yt_dlp.YoutubeDL") as ydl:
            self.bot.get_cog("Music").search_youtube("https://www.youtube.com/@x/videos")
        self.assertEqual(ydl.call_args.args[0]["playlist_items"], "1")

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
        ctx.message.attachments = [NS(url="file", filename="x.mp3", content_type="audio/mpeg", title=None, size=99 * 1024**2)]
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
        cog.connecting.add(ctx.guild.id)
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
            ctx.message.attachments = [NS(url="file", filename="x.mp3", content_type="audio/mpeg", title=None, size=99 * 1024**2)]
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

    async def attach(self, cog, ctx, filename, query=None, data=b"sound", title=None):
        ctx.message.attachments = [NS(url="http://discord/x", filename=filename, title=title, size=len(data),
                                      content_type="audio/mpeg", read=AsyncMock(return_value=data))]
        await cog.play.callback(cog, ctx, query=query)

    async def test_attached_file_is_saved_and_found_by_name(self):
        cog, ctx, vc = self.music()
        await self.attach(cog, ctx, "x.mp3", title="Η Μπαλάντα_των Χριστουγέννων")
        saved = cog.saved_songs(ctx.guild.id)
        self.assertEqual([p.name for p in saved], ["Η Μπαλάντα των Χριστουγέννων.mp3"])
        self.assertEqual(saved[0].read_bytes(), b"sound")
        self.assertEqual(vc.played[0].url, str(saved[0]))
        with patch.object(cog, "search_youtube") as search:
            await self.play(cog, ctx, "ΜΠΑΛΑΝΤΑ χριστ")
        search.assert_not_called()
        self.assertEqual(cog.queues[ctx.guild.id][0]["url"], str(saved[0]))
        self.assertIsNone(cog.find_saved(ctx.guild.id, "μπαλαντα rock"))
        self.assertIsNone(cog.find_saved(ctx.guild.id + 1000, "μπαλαντα"))
        self.assertIn("Η Μπαλάντα των Χριστουγέννων", await self.play(cog, ctx))

    async def test_saved_name_cannot_leave_the_folder(self):
        cog, ctx, vc = self.music()
        for name in ("../../main", "/etc/passwd", "..", ".hidden", "a" * 300, "ω" * 300, "x\0y"):
            await self.attach(cog, ctx, "x.mp3", query=name)
        folder = pathlib.Path(sys.modules["cogs.Music"].MUSIC_DIR)
        files = [p for p in folder.rglob("*") if p.is_file() and p.name != "stats.db"]
        self.assertEqual(len(files), 6)
        self.assertTrue(all(p.parent == folder / str(ctx.guild.id) for p in files))
        self.assertEqual(len(cog.saved_songs(ctx.guild.id)), 6)

    async def test_songs_that_are_played_but_not_saved(self):
        cog, ctx, vc = self.music()
        await self.attach(cog, ctx, "song.mp3", data=b"first")
        await self.attach(cog, ctx, "SONG.ogg", data=b"second")
        await self.attach(cog, ctx, "jazz.mp3")
        with patch("cogs.Music.MAX_SONG_BYTES", 2):
            await self.attach(cog, ctx, "big.mp3")
        with patch("cogs.Music.MAX_LIBRARY_BYTES", 6):
            await self.attach(cog, ctx, "full.mp3")
        with patch("pathlib.Path.write_bytes", side_effect=OSError("disk")):
            await self.attach(cog, ctx, "disk.mp3")
        self.assertEqual([p.read_bytes() for p in cog.saved_songs(ctx.guild.id)], [b"first"])
        self.assertEqual([s["url"] for s in cog.queues[ctx.guild.id]], ["http://discord/x"] * 5)
        self.assertFalse(list(pathlib.Path(sys.modules["cogs.Music"].MUSIC_DIR).rglob(".*")))

    async def test_mac_accents_and_full_names_are_found(self):
        cog, ctx, vc = self.music()
        await self.attach(cog, ctx, "x.mp3", title=unicodedata.normalize("NFD", "Μπαλάντα"))
        for name in ("Boom", "Boom Boom", "Αργυρός – Άνοιξη"):
            await self.attach(cog, ctx, "x.mp3", query=name)
        for query, title in (("Μπαλάντα", "Μπαλάντα"), ("άνοιξη", "Αργυρός - Άνοιξη"), ("boom", "Boom"), ("boom boom", "Boom Boom")):
            self.assertEqual(cog.find_saved(ctx.guild.id, query)["title"], title)

    async def test_songs_saved_together_respect_the_limit(self):
        cog, ctx, vc = self.music()

        async def slow_disk(write, data):
            await asyncio.sleep(0.01)
            write(data)

        with patch("cogs.Music.MAX_LIBRARY_BYTES", 6), patch("cogs.Music.asyncio.to_thread", slow_disk):
            files = [NS(filename="x.mp3", size=5, read=AsyncMock(return_value=b"sound")) for _ in range(3)]
            await asyncio.gather(*(cog.save_song(ctx, f, f"song {i}") for i, f in enumerate(files)))
        self.assertLessEqual(len(cog.saved_songs(ctx.guild.id)), 1)

    async def test_unsave(self):
        cog, ctx, vc = self.music()
        await self.attach(cog, ctx, "my song.mp3")
        await self.play(cog, ctx, "my song")  # waits in the queue
        await cog.unsave.callback(cog, ctx, name="my")
        self.assertEqual(len(cog.saved_songs(ctx.guild.id)), 1)
        await cog.unsave.callback(cog, ctx, name="My Song")
        self.assertEqual(cog.saved_songs(ctx.guild.id), [])
        self.assertEqual(cog.queues[ctx.guild.id], [])
        ctx.permissions = discord.Permissions.none()
        with self.assertRaises(commands.MissingPermissions):
            for check in cog.unsave.checks:
                check(ctx)

    async def test_full_list_fits_in_a_message(self):
        cog, ctx, vc = self.music()
        for i in range(20):
            await self.attach(cog, ctx, "x.mp3", query=f"{i:02}" + "w" * 80)
        text = await self.play(cog, ctx)
        self.assertLess(len(text), 2000)
        self.assertIn("and 5 more", text)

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

    async def test_afk_timeout_in_a_private_chat(self):
        ctx = MagicMock(guild=None, permissions=discord.Permissions.none())
        with self.assertRaises(commands.NoPrivateMessage):
            for check in self.bot.get_command("set_afk_timeout").checks:
                check(ctx)

    async def test_afk_timeout_is_per_server(self):
        cog = self.bot.get_cog("AutoAFK")
        ctx = MagicMock(send=AsyncMock(), guild=NS(id=1))
        await cog.set_timeout.callback(cog, ctx, 30)
        await cog.set_timeout.callback(cog, ctx, 10**12)
        self.assertEqual((cog.get_timeout(1), cog.get_timeout(2)), (30, 3))

    async def restart(self):
        """Load every cog again, as after a restart"""
        await self.asyncTearDown()
        self.bot = MyBot()
        self.bot._ready = asyncio.Event()
        self.bot.loop = MagicMock()
        with patch("threading.Thread"):
            await self.bot.setup_hook()

    async def test_settings_survive_a_restart(self):
        cog, ctx, vc = self.music()
        await self.run_command(cog, ctx, "volume", 40)
        await self.run_command(self.bot.get_cog("AutoAFK"), ctx, "set_afk_timeout", 30)
        await self.restart()
        self.assertIn("40%", await self.run_command(self.bot.get_cog("Music"), ctx, "volume"))
        self.assertEqual(self.bot.get_cog("AutoAFK").get_timeout(ctx.guild.id), 30)
        self.assertEqual(self.bot.get_cog("AutoAFK").get_timeout(ctx.guild.id + 1000), 3)

    async def test_damaged_settings_do_not_stop_the_bot(self):
        for text in ('{"1": 4', "[]", '{"x": 1}', '{"1": null}', ""):
            for name in ("volumes", "afk_timeouts"):
                pathlib.Path(settings.FOLDER, f"{name}.json").write_text(text)
            await self.restart()
            self.assertEqual(self.bot.get_cog("Music").volumes, {})
            self.assertEqual(self.bot.get_cog("AutoAFK").get_timeout(1), 3)
            # Kept, or the next save would erase every server's setting
            self.assertEqual(pathlib.Path(settings.FOLDER, "volumes.json.bad").read_text(), text)

    async def test_saving_keeps_the_other_servers(self):
        cog, ctx, vc = self.music()
        _, other, _ = self.music()
        await self.run_command(cog, ctx, "volume", 40)
        await self.run_command(cog, other, "volume", 50)
        self.assertEqual(settings.load("volumes"), {ctx.guild.id: 40, other.guild.id: 50})

    async def test_empty_channels_are_checked_every_minute(self):
        cog = self.bot.get_cog("Music")
        self.assertTrue(cog.leave_empty.is_running())
        self.assertEqual(cog.leave_empty.minutes, 1)
        cog.cog_unload()
        await asyncio.sleep(0.01)
        self.assertFalse(cog.leave_empty.is_running())

    async def test_says_when_a_setting_was_not_saved(self):
        cog, ctx, vc = self.music()
        with patch("pathlib.Path.write_text", side_effect=OSError("disk")):
            self.assertIn("until the bot restarts", await self.run_command(cog, ctx, "volume", 40))
            self.assertIn("until the bot restarts", await self.run_command(
                self.bot.get_cog("AutoAFK"), ctx, "set_afk_timeout", 30))
            ctx.channel.id = 5
            for name in ("onthisday on", "onthisday off"):
                self.assertIn("until the bot restarts", await self.run_command(self.bot.get_cog("OnThisDay"), ctx, name))
        self.assertNotIn("restarts", await self.run_command(cog, ctx, "volume", 41))

    async def minutes_pass(self, cog, vc, minutes, *others):
        """Run the check once a minute"""
        with patch.object(type(self.bot), "voice_clients", [vc, *others]):
            for _ in range(minutes):
                self.now += 60
                with patch("cogs.Music.time.monotonic", return_value=self.now):
                    await cog.leave_empty.coro(cog)

    async def test_leaves_after_five_minutes_alone(self):
        cog, ctx, vc = self.music("a", "b")
        self.now, vc.guild, vc.disconnect = 1000, ctx.guild, AsyncMock()
        person, bot = NS(bot=False), NS(bot=True)
        vc.channel = NS(members=[bot, person])
        await cog.play_next(ctx)
        await self.minutes_pass(cog, vc, 10)
        vc.channel.members = [bot, bot]
        await self.minutes_pass(cog, vc, 4)
        vc.channel.members = [bot, person]  # coming back starts the count again
        await self.minutes_pass(cog, vc, 1)
        vc.channel.members = [bot, bot]
        await self.minutes_pass(cog, vc, 5)
        vc.disconnect.assert_not_awaited()
        await self.minutes_pass(cog, vc, 1)
        vc.disconnect.assert_awaited_once_with()
        self.assertFalse(cog.queues.get(ctx.guild.id))

    async def test_a_short_visit_restarts_the_count(self):
        cog, ctx, vc = self.music()
        self.now, vc.guild, vc.disconnect, vc.channel = 1000, ctx.guild, AsyncMock(), NS(members=[])
        ctx.guild.voice_client = vc
        here, elsewhere, nowhere = NS(channel=vc.channel), NS(channel=NS(members=[1])), NS(channel=None)
        for bot, before, after, leaves in (
                (False, nowhere, here, 0), (False, here, nowhere, 0),
                (True, nowhere, here, 1), (False, elsewhere, elsewhere, 1), (False, nowhere, elsewhere, 1)):
            cog.alone_since.clear()
            vc.disconnect.reset_mock()
            await self.minutes_pass(cog, vc, 5)
            await cog.on_voice_state_update(NS(bot=bot, guild=ctx.guild), before, after)
            await self.minutes_pass(cog, vc, 1)
            self.assertEqual(vc.disconnect.await_count, leaves)

    async def test_servers_are_left_separately(self):
        cog = self.bot.get_cog("Music")
        self.now, person = 1000, NS(bot=False)
        later, first, joined, replaced = clients = [
            MagicMock(guild=NS(id=next(guild_ids)), channel=NS(members=[]), disconnect=AsyncMock()) for _ in range(4)]

        async def meanwhile():
            """What happens in other servers while the bot leaves the first one"""
            joined.channel.members = [person]
            replaced.is_connected.return_value = False  # someone moved the bot or started it again

        first.disconnect.side_effect = meanwhile
        later.channel.members = [person]
        await self.minutes_pass(cog, later, 3, *clients[1:])
        later.channel.members = []
        cog.queues[replaced.guild.id] = queue = ["new song"]
        await self.minutes_pass(cog, later, 3, *clients[1:])
        self.assertEqual([vc.disconnect.await_count for vc in clients], [0, 1, 0, 0])
        self.assertIs(cog.queues[replaced.guild.id], queue)

    async def test_failed_leave_does_not_end_the_check(self):
        cog, ctx, vc = self.music()
        self.now, vc.guild, vc.channel = 1000, ctx.guild, NS(members=[])
        vc.disconnect = AsyncMock(side_effect=[OSError("socket"), None])
        await self.minutes_pass(cog, vc, 12)
        self.assertEqual(vc.disconnect.await_count, 2)

    def clickable(self, *titles):
        """Music cog whose messages have ids, with a listener who can click"""
        cog, ctx, vc = self.music(*titles)
        self.posts = {}

        def send(text, **options):
            post = NS(id=len(self.posts) + 1, content=text)
            self.posts[post.id] = post
            return post

        ctx.send.side_effect = send
        ctx.guild.voice_client = vc
        ctx.invoke = lambda command, **options: command(ctx, **options)
        listener = NS(bot=False, voice=ctx.author.voice)
        vc.channel.members = [listener]

        async def get_context(message):
            self.assertIsInstance(message, NS)  # discord.py refuses the click itself
            return ctx

        self.bot.get_context = get_context
        return cog, ctx, vc, listener

    def button_click(self, ctx, message):
        return MagicMock(guild=ctx.guild, guild_id=ctx.guild.id, message=self.posts[message], response=AsyncMock())

    async def click(self, ctx, name, message, member, *values, **details):
        """Click the way discord.py passes it on, and return what the click answered"""
        kind = discord.ComponentType.select if values else discord.ComponentType.button
        interaction = MagicMock(guild=ctx.guild, guild_id=ctx.guild.id, user=member,
                                message=self.posts.get(message) or NS(id=message, content=""),
                                data={"custom_id": name, "values": list(values)}, response=AsyncMock(), **details)
        before = asyncio.all_tasks()
        with self.assertNoLogs("discord.ui"):  # discord.py only logs errors in a click
            self.bot._connection._view_store.dispatch_view(kind.value, name, interaction)
            clicks = asyncio.all_tasks() - before
            self.assertEqual(len(clicks), 1)
            await asyncio.gather(*clicks)
        return interaction.response

    async def test_buttons_control_the_current_song(self):
        cog, ctx, vc, listener = self.clickable("a", "b")
        await cog.play_next(ctx)
        self.assertEqual(len(ctx.send.call_args.kwargs["view"].children), 4)
        edited = (await self.click(ctx, "music:pause", 1, listener)).edit_message
        self.assertTrue(vc.is_paused())
        edited.assert_awaited_once_with(content="⏸️ Paused: **a**")
        await self.click(ctx, "music:pause", 1, listener)
        self.assertTrue(vc.is_playing())
        edited = (await self.click(ctx, "music:loop", 1, listener)).edit_message
        edited.assert_awaited_once_with(content="🎶 Now playing: **a** 🔁")
        edited = (await self.click(ctx, "music:loop", 1, listener)).edit_message
        edited.assert_awaited_once_with(content="🎶 Now playing: **a**")
        await self.click(ctx, "music:loop", 1, listener)
        edited = (await self.click(ctx, "music:skip", 1, listener)).edit_message
        edited.assert_awaited_once_with(content="⏭️ Skipped: **a**", view=None)
        self.assertEqual([s.url for s in vc.played], ["a", "b"])
        self.assertFalse(cog.looping)
        cog.queues[ctx.guild.id] = [{"url": "c", "title": "c"}]
        edited = (await self.click(ctx, "music:stop", 2, listener)).edit_message
        edited.assert_awaited_once_with(content="⏹️ Stopped and cleared queue.", view=None)
        await cog.play_next(ctx)
        self.assertFalse(vc.is_playing())
        self.assertEqual(len(vc.played), 2)

    async def test_old_buttons_do_nothing_and_disappear(self):
        cog, ctx, vc, listener = self.clickable("a", "b", "c")
        await cog.play_next(ctx)
        await self.click(ctx, "music:skip", 1, listener)
        for name in ("pause", "skip", "loop", "stop"):  # as when two people click at once
            edited = (await self.click(ctx, f"music:{name}", 1, listener)).edit_message
            edited.assert_awaited_once_with(view=None)
        self.assertEqual([s.url for s in vc.played], ["a", "b"])
        self.assertTrue(vc.is_playing())
        self.assertFalse(cog.looping)
        ctx.guild.voice_client = None  # a moderator disconnected the bot
        (await self.click(ctx, "music:skip", 2, listener)).edit_message.assert_awaited_once_with(view=None)

    async def test_buttons_stay_with_a_repeating_song(self):
        cog, ctx, vc, listener = self.clickable("a")
        await cog.play_next(ctx)
        await self.click(ctx, "music:loop", 1, listener)
        cog.current[ctx.guild.id]["started"] -= 60
        vc.stop()
        await cog.play_next(ctx)
        await self.click(ctx, "music:pause", 1, listener)
        self.assertTrue(vc.is_paused())
        self.assertEqual(ctx.send.await_count, 1)

    async def test_only_listeners_can_click(self):
        cog, ctx, vc, listener = self.clickable("a")
        await cog.play_next(ctx)
        for voice in (None, "another channel"):
            answer = await self.click(ctx, "music:stop", 1, NS(bot=False, voice=voice))
            self.assertIn("voice channel", answer.send_message.call_args.args[0])
            self.assertTrue(answer.send_message.call_args.kwargs["ephemeral"])
            self.assertTrue(vc.is_playing())

    async def test_nowplaying_brings_the_buttons_back_down(self):
        cog, ctx, vc, listener = self.clickable("a")
        await cog.play_next(ctx)
        await self.run_command(cog, ctx, "nowplaying")
        await self.click(ctx, "music:pause", 2, listener)
        self.assertTrue(vc.is_paused())
        await self.click(ctx, "music:pause", 1, listener)
        self.assertTrue(vc.is_paused())

    async def test_menu_plays_what_was_picked(self):
        cog, ctx, vc, listener = self.clickable()
        await self.attach(cog, ctx, "x.mp3", query="My Song")
        await self.play(cog, ctx)
        menu = ctx.send.call_args.kwargs["view"].children[0]
        self.assertEqual([o.value for o in menu.options], [key for key, _, _ in STATIONS] + ["My Song"])
        ctx.message.attachments = []
        ctx.author = NS(voice=None)  # the list was written by the bot, not by who picks
        answer = await self.click(ctx, "music:play", 99, listener, "rebel")
        answer.defer.assert_awaited_once_with()
        self.assertIs(ctx.author, listener)
        self.assertEqual(vc.played[-1].url, STATIONS[3][2])
        await self.click(ctx, "music:play", 99, listener, "My Song")
        self.assertEqual(vc.played[-1].url, str(cog.saved_songs(ctx.guild.id)[0]))

    async def test_menu_fits_discord_limits(self):
        cog, ctx, vc = self.music()
        for i in range(20):
            await self.attach(cog, ctx, "x.mp3", query=f"{i:02}" + "w" * 80)
        # Copied in by hand; Discord refuses a menu that has the same entry twice
        folder = cog.saved_songs(ctx.guild.id)[0].parent
        for extension in ("mp3", "ogg"):
            (folder / f"00.{extension}").write_bytes(b"")
        await self.play(cog, ctx)
        options = ctx.send.call_args.kwargs["view"].children[0].options
        self.assertEqual(len({o.value for o in options}), len(options))
        self.assertLessEqual(len(options), 25)
        self.assertLessEqual(max(len(text) for o in options for text in (o.label, o.value)), 100)

    async def test_song_files_that_do_not_fit_the_menu(self):
        cog, ctx, vc = self.music()
        await self.attach(cog, ctx, "x.mp3", query="My Song")
        folder = cog.saved_songs(ctx.guild.id)[0].parent
        for name in ("jazz", "1", "w" * 101):  # copied in by hand: a station, its number, too long
            (folder / f"{name}.mp3").write_bytes(b"")
        self.assertIn("w" * 101, await self.play(cog, ctx))
        options = ctx.send.call_args.kwargs["view"].children[0].options
        self.assertEqual([o.value for o in options[len(STATIONS):]], ["My Song"])

    async def test_menu_refuses_in_private(self):
        cog, ctx, vc, listener = self.clickable()
        text, thread = MagicMock(), MagicMock(spec=discord.Thread)
        nothing, writer = discord.Permissions.none(), discord.Permissions(send_messages=True)
        in_threads = discord.Permissions(send_messages_in_threads=True)
        for member, channel, permissions, works in (
                (listener, text, nothing, False), (listener, thread, writer, False),
                (NS(bot=False, voice=None), text, writer, False),
                (listener, text, writer, True), (listener, thread, in_threads, True)):
            ctx.message.attachments, vc.played[:] = [], []
            answer = await self.click(ctx, "music:play", 99, member, "rebel", channel=channel, permissions=permissions)
            self.assertEqual(len(vc.played), int(works))
            self.assertEqual(answer.send_message.await_count, int(not works))
            if not works:
                self.assertTrue(answer.send_message.call_args.kwargs["ephemeral"])
                ctx.send.assert_not_awaited()

    async def test_typed_commands_post_the_new_state(self):
        cog, ctx, vc, listener = self.clickable("a")
        await cog.play_next(ctx)
        for number, (name, line) in enumerate((
                ("pause", "⏸️ Paused: **a**"), ("resume", "🎶 Now playing: **a**"),
                ("loop", "🎶 Now playing: **a** 🔁"), ("loop", "🎶 Now playing: **a**")), start=2):
            text = await self.run_command(cog, ctx, name)
            self.assertEqual(text.splitlines()[-1], line)
            # The post before it shows the old state, so its buttons must not work any more
            old = await self.click(ctx, "music:pause", number - 1, listener)
            old.edit_message.assert_awaited_once_with(view=None)
        await self.click(ctx, "music:pause", 5, listener)
        self.assertTrue(vc.is_paused())

    async def test_commands_while_the_bot_is_leaving(self):
        cog, ctx, vc = self.music("a")
        await cog.play_next(ctx)
        vc.pause()
        cog.reset(ctx.guild.id)  # !leave does this first; the sound stops a moment later
        for name in ("pause", "resume", "nowplaying"):
            self.assertIn("Nothing is playing", await self.run_command(cog, ctx, name))

    async def test_commands_after_a_kick(self):
        cog, ctx, vc = self.music("a", "b")
        await cog.play_next(ctx)
        await self.run_command(cog, ctx, "loop")
        ctx.voice_client = None
        for name in ("loop", "pause", "nowplaying", "skip", "stop"):
            self.assertIn("Nothing is playing", await self.run_command(cog, ctx, name))

    async def test_skip_goes_on_when_its_answer_fails(self):
        cog, ctx, vc, listener = self.clickable("a", "b")
        await cog.play_next(ctx)
        click = self.button_click(ctx, 1)
        click.response.edit_message.side_effect = OSError("too late")
        with self.assertRaises(OSError):
            await cog.controls.skip.callback(click)
        self.assertEqual([s.url for s in vc.played], ["a", "b"])

    async def test_newest_buttons_work_when_a_song_repeats_meanwhile(self):
        cog, ctx, vc, listener = self.clickable("a")
        await cog.play_next(ctx)
        await self.click(ctx, "music:loop", 1, listener)

        send = ctx.send.side_effect

        async def slow_send(*args, **kwargs):
            post = send(*args, **kwargs)
            cog.current[ctx.guild.id]["started"] -= 60
            vc.stop()
            await cog.play_next(ctx)
            return post

        ctx.send.side_effect = slow_send
        await self.run_command(cog, ctx, "nowplaying")
        await self.click(ctx, "music:pause", 2, listener)
        self.assertTrue(vc.is_paused())

    async def test_buttons_work_while_discord_slows_the_bot_down(self):
        """After a few quick posts, sending returns seconds after people see the post"""
        cog, ctx, vc, listener = self.clickable("a", "b", "c")
        await cog.play_next(ctx)
        send, sent = ctx.send.side_effect, {2: asyncio.Event(), 3: asyncio.Event()}

        async def slow_send(*args, **kwargs):
            post = send(*args, **kwargs)
            await sent[post.id].wait()
            return post

        ctx.send.side_effect = slow_send
        waiting = []
        for command in (cog.controls.skip.callback(self.button_click(ctx, 1)), self.run_command(cog, ctx, "nowplaying")):
            waiting.append(asyncio.create_task(command))
            await asyncio.sleep(0.01)
        self.assertEqual([p.content for p in self.posts.values()], [f"🎶 Now playing: **{t}**" for t in "abb"])
        # The post of an earlier song must not control this one, even now
        (await self.click(ctx, "music:pause", 1, listener)).edit_message.assert_awaited_once_with(view=None)
        self.assertTrue(vc.is_playing())
        await self.click(ctx, "music:pause", 3, listener)
        self.assertTrue(vc.is_paused())
        for post in (3, 2):  # answered in the wrong order
            sent[post].set()
            await asyncio.sleep(0.01)
        await asyncio.gather(*waiting)
        await self.click(ctx, "music:pause", 3, listener)
        self.assertTrue(vc.is_playing())

    async def test_failed_pick_is_reported(self):
        cog, ctx, vc, listener = self.clickable()
        ctx.message.attachments = []
        with patch.object(cog, "join_voice", side_effect=OSError("down")), patch("sys.stderr"):
            await self.click(ctx, "music:play", 99, listener, "rebel")
        self.assertIn("unexpected error", ctx.send.call_args.args[0])

    async def poll(self, text):
        """What !poll sends: (question, answers), or the refusal"""
        ctx = MagicMock(send=AsyncMock())
        ctx.guild.get_member = {123456789012345678: NS(display_name="Nikos | Admin")}.get
        ctx.message.mentions = []
        await self.bot.get_command("poll").callback(self.bot.get_cog("Commands"), ctx, question=text)
        ctx.send.assert_awaited_once()
        if not (poll := ctx.send.call_args.kwargs.get("poll")):
            return ctx.send.call_args.args[0]
        self.assertEqual(poll.duration, timedelta(days=1))
        return poll.question, [answer.text for answer in poll.answers]

    async def test_poll(self):
        self.assertEqual(await self.poll("Ταινία; | Ναι |Όχι|  | Ίσως "), ("Ταινία;", ["Ναι", "Όχι", "Ίσως"]))
        self.assertEqual(await self.poll("Pizza tonight?"), ("Pizza tonight?", ["Yes", "No"]))
        self.assertEqual(await self.poll("q" * 300 + "|" + "|".join(["a" * 55] * 10)), ("q" * 300, ["a" * 55] * 10))

    async def test_poll_shows_names_instead_of_codes(self):
        """Discord sends mentions and server emoji as codes, and polls show plain text"""
        self.assertEqual(await self.poll("Who <a:wow:123456789012345678>? | <@123456789012345678> | <:hm:123456789012345678> " + "a" * 40),
                         ("Who :wow:?", ["@Nikos | Admin", ":hm: " + "a" * 40]))

    async def test_poll_explains_what_does_not_fit(self):
        for text in ("| a | b", "|", "q" * 301):
            self.assertIn("question", await self.poll(text))
        for text in ("q | a", "q | a | " + "b" * 56, "q" + "| a" * 11):
            self.assertIn("answers", await self.poll(text))

    async def test_poll_follows_the_create_polls_permission(self):
        none, polls = discord.Permissions.none(), discord.Permissions(send_polls=True)
        checks = self.bot.get_command("poll").checks
        for person, bot, guild, error in ((none, polls, 1, commands.MissingPermissions),
                                          (polls, none, 1, commands.BotMissingPermissions),
                                          (polls, polls, None, commands.NoPrivateMessage), (polls, polls, 1, None)):
            ctx = MagicMock(permissions=person, bot_permissions=bot, guild=guild)
            with self.assertRaises(error) if error else contextlib.nullcontext():
                for check in checks:
                    check(ctx)

    async def who(self, names, bots=(), hidden=()):
        """What !who sends to a channel with these members"""
        members = [MagicMock(display_name=name, bot=name in bots) for name in (*names, *bots, *hidden)]
        ctx = MagicMock(send=AsyncMock())
        ctx.guild.members = members
        ctx.channel.permissions_for = lambda member: discord.Permissions(read_messages=member.display_name not in hidden)
        await self.bot.get_command("who").callback(self.bot.get_cog("Commands"), ctx)
        return ctx.send.call_args

    async def test_who_asks_about_five_readers_who_are_not_bots(self):
        names = [f"Νίκος {i}" for i in range(8)]
        poll = (await self.who(names, bots=["Robot"], hidden=["Outsider"])).kwargs["poll"]
        answers = [answer.text for answer in poll.answers]
        self.assertEqual((len(answers), len(set(answers))), (5, 5))
        self.assertLessEqual(set(answers), set(names))
        self.assertEqual(poll.duration, timedelta(days=1))
        questions = sys.modules["cogs.Commands"].WHO_QUESTIONS
        self.assertIn(poll.question, questions)
        self.assertTrue(len(set(questions)) == len(questions) >= 30)
        for question in questions:
            self.assertRegex(question, r"^Who is most likely to .{1,270}\?$")
        poll = (await self.who(["a", "b"])).kwargs["poll"]
        self.assertEqual(sorted(answer.text for answer in poll.answers), ["a", "b"])

    async def test_who_needs_two_people(self):
        call = await self.who(["alone"], bots=["Robot"], hidden=["Outsider"])
        self.assertNotIn("poll", call.kwargs)
        self.assertIn("at least 2", call.args[0])

    async def test_who_needs_the_same_permissions_as_poll(self):
        none, polls = discord.Permissions.none(), discord.Permissions(send_polls=True)
        checks = self.bot.get_command("who").checks
        for person, bot, guild, error in ((none, polls, 1, commands.MissingPermissions),
                                          (polls, none, 1, commands.BotMissingPermissions),
                                          (none, none, None, commands.NoPrivateMessage), (polls, polls, 1, None)):
            ctx = MagicMock(permissions=person, bot_permissions=bot, guild=guild)
            with self.assertRaises(error) if error else contextlib.nullcontext():
                for check in checks:
                    check(ctx)

    def old_message(self, when, content="Remember this lovely evening?", picture=False, **more):
        attachments = [NS(height=600 if picture else None)]
        return MagicMock(**{"created_at": when, "content": content, "attachments": attachments,
                            "type": discord.MessageType.default, "author.bot": False, "author.mention": "<@7>",
                            "forward": AsyncMock(), **more})

    def old_channel(self, *messages, made=2021, guild_id=10):
        channel = MagicMock(send=AsyncMock(), searched=[])
        channel.id = discord.utils.time_snowflake(discord.utils.utcnow().replace(year=made, month=1, day=1))
        channel.guild.id = guild_id

        async def history(*, limit, after, before):
            channel.searched.append((limit, after, before))
            for message in messages:
                if after <= message.created_at < before:
                    yield message

        channel.history = history
        return channel

    async def on_this_day(self, channel, name="onthisday", today=None):
        cog = self.bot.get_cog("OnThisDay")
        ctx = MagicMock(channel=channel, guild=channel.guild, send=channel.send)
        with patch("cogs.OnThisDay.discord.utils.utcnow", return_value=today or self.today):
            await self.bot.get_command(name).callback(cog, ctx)

    async def run_daily(self):
        with patch("cogs.OnThisDay.discord.utils.utcnow", return_value=self.today):
            await self.bot.get_cog("OnThisDay").daily.coro(self.bot.get_cog("OnThisDay"))

    today = datetime(2026, 3, 15, 10, tzinfo=timezone.utc)

    async def test_on_this_day_searches_this_date_of_earlier_years_in_the_same_channel(self):
        old = self.old_message(datetime(2023, 3, 15, 23, 59, tzinfo=timezone.utc))
        others = [self.old_message(datetime(*date, tzinfo=timezone.utc))
                  for date in ((2023, 3, 16), (2024, 3, 14, 23, 59), (2026, 3, 15, 1))]
        channel = self.old_channel(old, *others)
        await self.on_this_day(channel)
        self.assertEqual(channel.searched, [
            (100, datetime(year, 3, 15, tzinfo=timezone.utc), datetime(year, 3, 16, tzinfo=timezone.utc))
            for year in range(2021, 2026)])
        old.forward.assert_awaited_once_with(channel)
        self.assertEqual(channel.send.call_args.args[0], "📅 **On this day in 2023**, <@7> posted this:")
        self.assertFalse(channel.send.call_args.kwargs["allowed_mentions"].users)

    async def test_on_this_day_skips_years_without_29_february(self):
        channel = self.old_channel(made=2019)
        await self.on_this_day(channel, today=datetime(2028, 2, 29, 10, tzinfo=timezone.utc))
        self.assertEqual([after.year for _, after, _ in channel.searched], [2020, 2024])
        self.assertIn("Nothing", channel.send.call_args.args[0])

    async def test_on_this_day_picks_only_what_is_worth_showing(self):
        when = datetime(2024, 3, 15, 12, tzinfo=timezone.utc)
        boring = [self.old_message(when, **{"author.bot": True}), self.old_message(when, "!play something long"),
                  self.old_message(when, "x" * 14), self.old_message(when, type=discord.MessageType.new_member),
                  self.old_message(when, "<:kappa:123456789012345678> <@123456789012345678> <#123456789012345678>")]
        channel = self.old_channel(*boring)
        await self.on_this_day(channel)
        self.assertIn("Nothing", channel.send.call_args.args[0])
        reply = self.old_message(when, "x" * 15, type=discord.MessageType.reply)
        await self.on_this_day(self.old_channel(*boring, reply))
        reply.forward.assert_awaited_once()
        picture = self.old_message(when.replace(year=2022), "", picture=True)
        texts = [self.old_message(when) for _ in range(20)]
        await self.on_this_day(self.old_channel(*texts, picture))
        picture.forward.assert_awaited_once()
        for message in (*boring, *texts):
            message.forward.assert_not_awaited()

    async def test_on_this_day_links_a_message_that_cannot_be_forwarded(self):
        refused = discord.HTTPException(MagicMock(status=403), "no")
        old = self.old_message(datetime(2024, 3, 15, tzinfo=timezone.utc), jump_url="https://discord.com/x",
                               forward=AsyncMock(side_effect=refused))
        channel = self.old_channel(old)
        await self.on_this_day(channel)
        self.assertEqual(channel.send.call_args.args[0], "https://discord.com/x")

    async def test_on_this_day_remembers_the_daily_channel(self):
        first, second, other, left = (self.old_channel(made=year, guild_id=guild)
                                      for year, guild in ((2021, 1), (2022, 2), (2023, 2), (2024, 3)))
        for channel in (first, second, other, left):
            await self.on_this_day(channel, "onthisday on")  # one channel per server: the last one wins
        await self.on_this_day(left, "onthisday off")
        self.assertEqual(self.bot.get_cog("OnThisDay").channels, {1: first.id, 2: other.id})
        await self.restart()
        self.assertEqual(settings.load("onthisday"), {1: first.id, 2: other.id})

    async def test_on_this_day_loop_goes_on_after_a_failure_and_is_silent_without_memories(self):
        old = self.old_message(datetime(2024, 3, 15, tzinfo=timezone.utc))
        broken, quiet, full = self.old_channel(made=2021), self.old_channel(made=2022), self.old_channel(old, made=2023)
        broken.history = MagicMock(side_effect=RuntimeError("broken"))
        channels = {channel.id: channel for channel in (broken, quiet, full)}
        cog = self.bot.get_cog("OnThisDay")
        self.assertTrue(cog.daily.is_running())
        cog.channels = {1: broken.id, 2: quiet.id, 3: 999, 4: full.id}
        # discord.py forgets a thread that was archived, but Discord still has it
        self.bot.get_channel = {channel.id: channel for channel in (broken, quiet)}.get
        self.bot.fetch_channel = AsyncMock(side_effect=lambda channel_id: channels[channel_id])
        await self.run_daily()
        quiet.send.assert_not_awaited()
        old.forward.assert_awaited_once_with(full)
        self.assertEqual(self.bot.get_cog("OnThisDay").daily.time, [time(10, tzinfo=timezone.utc)])

    async def test_on_this_day_checks(self):
        nothing = discord.Permissions.none()
        history, manage = discord.Permissions(read_message_history=True), discord.Permissions(manage_messages=True)
        for name, person, bot, guild, error in (
                ("onthisday", nothing, history, 1, None),
                ("onthisday", nothing, nothing, 1, commands.BotMissingPermissions),
                ("onthisday", nothing, history, None, commands.NoPrivateMessage),
                ("onthisday on", nothing, history, 1, commands.MissingPermissions),
                ("onthisday on", manage, nothing, 1, commands.BotMissingPermissions),
                ("onthisday on", nothing, nothing, None, commands.NoPrivateMessage),
                ("onthisday on", manage, history, 1, None),
                ("onthisday off", nothing, history, 1, commands.MissingPermissions),
                ("onthisday off", nothing, nothing, None, commands.NoPrivateMessage),
                ("onthisday off", manage, nothing, 1, None)):
            ctx = MagicMock(permissions=person, bot_permissions=bot, guild=guild)
            with self.assertRaises(error) if error else contextlib.nullcontext():
                for check in self.bot.get_command(name).checks:
                    check(ctx)
        self.assertTrue(self.bot.get_command("onthisday").invoke_without_command)
        self.assertIs(self.bot.get_command("onthisday OFF"), self.bot.get_command("onthisday off"))
        cooldown = self.bot.get_command("onthisday")._buckets
        self.assertEqual((cooldown._cooldown.rate, cooldown._cooldown.per, cooldown._type),
                         (1, 30, commands.BucketType.channel))

    def guessing(self, *names):
        """Music and Guess cogs with saved songs, and a bot whose wait_for really waits"""
        cog, ctx, vc = self.music()
        self.bot.loop, self.bot.on_message = asyncio.get_running_loop(), AsyncMock()
        patcher = patch("cogs.Guess.ANSWER_SECONDS", 0.5)
        patcher.start()
        self.addCleanup(patcher.stop)
        folder = pathlib.Path(sys.modules["cogs.Music"].MUSIC_DIR, str(ctx.guild.id))
        folder.mkdir()
        for name in names or ("Nothing Else Matters", "Η Μπαλάντα (Live)", "Thriller"):
            (folder / f"{name}.mp3").write_bytes(b"")
        return cog, ctx, vc

    async def start_guess(self, ctx):
        """Type !guess, and return it while people can answer"""
        round_ = asyncio.create_task(self.run_command(self.bot.get_cog("Guess"), ctx, "guess"))
        await asyncio.sleep(0.01)
        return round_

    def say(self, ctx, text, user=7, bot=False, channel=None, type=discord.MessageType.default):
        author = NS(id=user, bot=bot, mention=f"<@{user}>")
        self.bot.dispatch("message", NS(content=text, author=author, channel=channel or ctx.channel, guild=ctx.guild, type=type))

    async def assert_no_round(self, ctx):
        await asyncio.sleep(0)
        self.assertTrue(all(answer.done() for answer, _ in self.bot._listeners.get("message", [])))
        self.assertFalse(self.bot.get_cog("Guess").playing)

    async def test_first_right_guess_wins(self):
        cog, ctx, vc = self.guessing()
        for points in (1, 2):
            round_ = await self.start_guess(ctx)
            title = pathlib.Path(vc.played[-1].url).stem
            self.assertIn("Type its name in ", ctx.send.call_args.args[0])
            for name in ("nowplaying", "queue"):
                self.assertNotIn(title, await self.run_command(cog, ctx, name))
            self.say(ctx, "is it Bohemian Rhapsody?", user=1)
            self.say(ctx, title, user=2, bot=True)
            self.say(ctx, title, user=3, channel="another")
            await asyncio.sleep(0.01)
            self.assertFalse(round_.done())
            self.say(ctx, title.upper())
            self.say(ctx, title, user=4)
            text = await round_
            self.assertTrue(all(part in text for part in ("<@7>", title, f"**{points}**")), text)
            self.assertFalse(ctx.send.call_args.kwargs["allowed_mentions"].users)
            self.assertFalse(vc.is_playing())
            await self.assert_no_round(ctx)
        self.assertEqual(settings.load(f"scores_{ctx.guild.id}"), {7: 2})

    async def test_what_counts_as_a_right_guess(self):
        cog = self.bot.get_cog("Guess")
        for text, title, right in (
                ("nothing else matters", "Nothing Else Matters", True), ("nothing else", "Nothing Else Matters", True),
                ("nothing", "Nothing Else Matters", False), ("nothing nothing", "Nothing Else Matters", False),
                ("nothng else maters", "Nothing Else Matters", True), ("Μπαλαντα", "Η Μπαλάντα (Live)", True),
                ("live", "Η Μπαλάντα (Live)", False), ("Η Μπαλάντα (Live)", "Η Μπαλάντα (Live)", True), ("intro", "(Intro)", True),
                ("to", "(Intro to Everything)", False), ("thriller 2008", "Thriller(Live)2008", True),
                ("thriller", "Michael Jackson - Thriller", True), ("thriller", "Thriller - Michael Jackson", True),
                ("το κόκκινο φουστάνι", "Νατάσσα Θεοδωρίδου - Το Κόκκινο Φουστάνι (Official Music Vid", True),
                ("im yours", "I'm Yours", True), ("its my life", "Bon Jovi - It's My Life", True),
                ("acdc thunderstruck", "AC DC - Thunderstruck", True), ("rock and roll", "Rock & Roll", True),
                ("εγώ και εσύ", "Εγώ & Εσύ", True), ("and", "Rock & Roll", False), ("η", "Η Μπαλάντα", False),
                ("the", "The Wall", False), ("wall", "The Wall", True), ("one", "Metallica - One", True),
                ("despacito", "Luis Fonsi - Despacito ft. Daddy Yankee", True), ("titanium", "David Guetta ft. Sia - Titanium", True),
                ("official video", "Κωνσταντίνος Αργυρός - Ξημερώματα - Official Music Video", False),
                ("thriller nothing else matters", "Thriller", False), ("", "Thriller", False), ("👍", "!!!", False)):
            self.assertEqual(bool(cog.is_right(text, title)), right, (text, title))

    async def test_guess_plays_fifteen_seconds(self):
        cog, ctx, vc = self.guessing()
        with patch("discord.FFmpegPCMAudio", side_effect=self.ffmpeg) as ffmpeg:
            round_ = await self.start_guess(ctx)
            self.say(ctx, pathlib.Path(vc.played[0].url).stem)
            await round_
            cog.queues[ctx.guild.id] = [{"url": "song", "title": "song"}]
            await cog.play_next(ctx)
        self.assertEqual([call.kwargs["options"] for call in ffmpeg.call_args_list], ["-vn -t 15", "-vn"])
        self.assertIn("-format_whitelist", ffmpeg.call_args_list[0].kwargs["before_options"])

    async def test_nobody_guesses_in_time(self):
        cog, ctx, vc = self.guessing()
        with patch("cogs.Guess.ANSWER_SECONDS", 0.05):
            round_ = await self.start_guess(ctx)
            cog.get_queue(ctx.guild.id).append({"url": "song", "title": "song"})
            await round_
        title = pathlib.Path(vc.played[0].url).stem
        self.assertEqual(sum(title in call.args[0] for call in ctx.send.call_args_list), 1)
        self.assertEqual([s.url for s in vc.played[1:]], ["song"])
        self.assertEqual(settings.load(f"scores_{ctx.guild.id}"), {})
        await self.assert_no_round(ctx)

    async def test_guess_leaves_the_next_song_alone(self):
        cog, ctx, vc = self.guessing()
        round_ = await self.start_guess(ctx)
        cog.get_queue(ctx.guild.id).append({"url": "song", "title": "song"})
        vc.stop()  # the clip is over before anybody knows it
        await cog.play_next(ctx)
        self.say(ctx, pathlib.Path(vc.played[0].url).stem)
        self.assertIn("<@7>", await round_)
        self.assertEqual(vc.played[-1].url, "song")
        self.assertTrue(vc.is_playing())
        self.assertEqual(len(vc.played), 2)

    async def test_guess_counts_while_discord_slows_the_bot_down(self):
        for clip_ends in (False, True):
            cog, ctx, vc = self.guessing()
            sent = asyncio.Event()

            async def slow_send(*args, **kwargs):
                await sent.wait()
                return NS(id=1)

            ctx.send.side_effect = slow_send
            round_ = await self.start_guess(ctx)
            self.say(ctx, pathlib.Path(vc.played[0].url).stem)
            if clip_ends:
                vc.stop()
                await cog.play_next(ctx)
            sent.set()
            self.assertIn("<@7>", await round_)

    async def test_guess_needs_three_songs(self):
        cog, ctx, vc = self.guessing("one", "two")
        self.assertIn("`!play`", await (await self.start_guess(ctx)))
        self.assertEqual(vc.played, [])
        await self.assert_no_round(ctx)

    async def test_guess_does_not_interrupt(self):
        cog, ctx, vc = self.guessing()
        round_ = await self.start_guess(ctx)
        self.assertIn("already", await (await self.start_guess(ctx)))
        self.say(ctx, pathlib.Path(vc.played[0].url).stem)
        await round_
        cog.queues[ctx.guild.id] = [{"url": "a", "title": "a"}, {"url": "b", "title": "b"}]
        await cog.play_next(ctx)
        self.assertIn("music", await (await self.start_guess(ctx)))
        await self.run_command(cog, ctx, "pause")
        self.assertIn("music", await (await self.start_guess(ctx)))
        self.assertEqual([s.url for s in vc.played[1:]], ["a"])
        self.assertEqual([s["url"] for s in cog.queues[ctx.guild.id]], ["b"])
        await self.assert_no_round(ctx)

    async def test_guess_starts_what_was_queued_while_connecting(self):
        cog, ctx, vc = self.guessing()
        ctx.voice_client = None

        async def connect():
            ctx.voice_client = vc
            cog.get_queue(ctx.guild.id).append({"url": "song", "title": "song"})

        ctx.author.voice.channel.connect = connect
        await (await self.start_guess(ctx))
        self.assertIn("music", ctx.send.call_args_list[0].args[0])
        self.assertEqual([s.url for s in vc.played], ["song"])
        await self.assert_no_round(ctx)

    async def test_guess_that_cannot_start(self):
        cog, ctx, vc = self.guessing()
        vc.is_connected.return_value = False
        cog.connecting.add(ctx.guild.id)
        self.assertIn("couldn't start", await (await self.start_guess(ctx)))
        self.assertEqual(cog.queues[ctx.guild.id], [])
        await self.assert_no_round(ctx)
        ctx.author.voice = None
        self.assertIn("voice channel", await (await self.start_guess(ctx)))
        await self.assert_no_round(ctx)

    async def test_bot_is_kicked_during_a_guess(self):
        cog, ctx, vc = self.guessing()
        round_ = await self.start_guess(ctx)
        vc.stop()
        ctx.voice_client = None
        self.say(ctx, pathlib.Path(vc.played[0].url).stem)
        self.assertIn("<@7>", await round_)

    async def test_guess_never_plays_a_song_twice_in_a_row(self):
        cog, ctx, vc = self.guessing()
        for _ in range(20):
            round_ = await self.start_guess(ctx)
            self.say(ctx, pathlib.Path(vc.played[-1].url).stem)
            await round_
        songs = [s.url for s in vc.played]
        self.assertEqual(len(songs), 20)
        self.assertTrue(all(a != b for a, b in zip(songs, songs[1:])))

    async def test_point_counts_until_the_restart_when_it_is_not_saved(self):
        cog, ctx, vc = self.guessing()
        with patch("pathlib.Path.write_text", side_effect=OSError("disk")):
            round_ = await self.start_guess(ctx)
            self.say(ctx, pathlib.Path(vc.played[0].url).stem)
            self.assertIn("until the bot restarts", await round_)
        self.assertIn("<@7>", await self.run_command(self.bot.get_cog("Guess"), ctx, "top"))

    async def test_top(self):
        ctx = MagicMock(send=AsyncMock(), guild=NS(id=1, get_member=lambda user: user != 5))
        cog = self.bot.get_cog("Guess")
        self.assertIn("!guess", await self.run_command(cog, ctx, "top"))
        settings.save("scores_1", {user: user * 10 for user in range(1, 14)})
        await self.restart()
        lines = (await self.run_command(self.bot.get_cog("Guess"), ctx, "top")).splitlines()[1:]
        self.assertEqual([line.split()[1] for line in lines], [f"<@{user}>" for user in (13, 12, 11, 10, 9, 8, 7, 6, 4, 3)])
        self.assertIn("130", lines[0])
        self.assertFalse(ctx.send.call_args.kwargs["allowed_mentions"].users)

    async def test_guess_only_works_in_a_server(self):
        for name in ("guess", "top"):
            with self.assertRaises(commands.NoPrivateMessage):
                for check in self.bot.get_command(name).checks:
                    check(MagicMock(guild=None))

    @staticmethod
    def person(number, bot=False, avatar=(255, 0, 0, 255)):
        picture = BytesIO()
        Image.new("RGBA", (64, 64), avatar).save(picture, "PNG")
        member = MagicMock(id=number, bot=bot, mention=f"<@{number}>")
        member.display_avatar.replace.return_value.read = AsyncMock(return_value=picture.getvalue())
        return member

    def server(self, *people):
        """A server with these people in its voice channel"""
        members = {person.id: person for person in people}
        afk = MagicMock(members=[])
        return MagicMock(
            id=next(guild_ids), unavailable=False, voice_client=None, get_member=members.get, afk_channel=afk,
            voice_channels=[MagicMock(members=list(people)), afk], stage_channels=[MagicMock(members=[])],
            system_channel=MagicMock(send=AsyncMock()))

    async def awards_minute(self, day, *guilds, minutes=1):
        """Run the check of the awards, by default once. 2026-12-27 is a Sunday."""
        cog = self.bot.get_cog("Awards")
        cog.every_minute.cancel()
        with patch.object(type(self.bot), "guilds", guilds), \
                patch("cogs.Awards.time.time", return_value=datetime.fromisoformat(f"{day}Z").timestamp()):
            for _ in range(minutes):
                await cog.every_minute.coro(cog)

    @staticmethod
    def counted(guild):
        return [settings.load(f"{name}_{guild.id}", key) for name, key in (("voice", int), ("afk", int), ("songs", str))]

    async def test_settings_can_have_text_keys(self):
        settings.save("songs_1", {"Μπαλάντα": 2})
        self.assertEqual(settings.load("songs_1", str), {"Μπαλάντα": 2})

    async def test_awards_check_runs_every_minute(self):
        loop = self.bot.get_cog("Awards").every_minute
        self.assertTrue(loop.is_running())
        self.assertEqual(loop.minutes, 1)
        self.bot.get_cog("Awards").cog_unload()
        await asyncio.sleep(0.01)
        self.assertFalse(loop.is_running())

    async def test_awards_count_the_minutes_of_people(self):
        guild, other = self.server(self.person(1), self.person(2, bot=True)), self.server(self.person(1))
        guild.stage_channels[0].members, guild.afk_channel.members = [self.person(3)], [self.person(4)]
        other.afk_channel = None
        await self.awards_minute("2026-12-21 12:00", guild, other, minutes=2)
        guild.voice_channels[0].members = []
        await self.awards_minute("2026-12-21 12:02", guild, other)
        self.assertEqual(self.counted(guild), [{1: 2, 3: 3}, {4: 3}, {}])
        self.assertEqual(self.counted(other), [{1: 3}, {}, {}])

    async def test_awards_count_the_song_that_people_hear(self):
        cog, ctx, vc = self.music("Μπαλάντα")
        guild, people, bots = self.server(), [NS(bot=True), NS(bot=False)], [NS(bot=True)]
        guild.id, guild.voice_client, vc.channel = ctx.guild.id, vc, NS(members=people)
        await cog.play_next(ctx)
        song = cog.current[guild.id]
        await self.awards_minute("2026-12-21 12:00", guild, minutes=2)
        for members, current in ((bots, song), (people, {**song, "live": True}), (people, {**song, "clip": 15}),
                                 (people, None)):
            vc.channel.members, cog.current[guild.id] = members, current
            await self.awards_minute("2026-12-21 12:02", guild)
        vc.channel.members, cog.current[guild.id] = people, song
        vc.pause()
        await self.awards_minute("2026-12-21 12:06", guild)
        guild.voice_client = None
        await self.awards_minute("2026-12-21 12:07", guild)
        self.assertEqual(self.counted(guild), [{}, {}, {"Μπαλάντα": 2}])

    async def test_awards_are_posted_every_sunday_evening(self):
        guild = self.server(self.person(1), self.person(2))
        send = guild.system_channel.send
        await self.awards_minute("2026-12-21 12:00", guild)
        settings.save(f"voice_{guild.id}", {1: 724, 2: 724})
        guild.voice_channels[0].members.pop()
        guild.afk_channel.members = [self.person(2)]
        await self.awards_minute("2026-12-27 17:59", guild)
        send.assert_not_awaited()
        settings.save(f"songs_{guild.id}", {"Μπαλάντα": 60, "b": 59})
        guild.voice_channels[0].members, guild.afk_channel.members = [], []
        await self.awards_minute("2026-12-27 18:00", guild, minutes=2)
        send.assert_awaited_once()
        for line in ("voice: <@1>, 12 h 5 min", "king: <@2>, 1 min", "song: **Μπαλάντα**, 1 h 0 min"):
            self.assertIn(line, send.call_args.args[0])
        self.assertEqual(self.counted(guild), [{}, {}, {}])
        guild.voice_channels[0].members = [self.person(2)]
        await self.awards_minute("2027-01-03 17:59", guild)
        send.assert_awaited_once()
        await self.awards_minute("2027-01-03 18:00", guild)
        self.assertIn("voice: <@2>, 2 min", send.call_args.args[0])
        self.assertEqual(send.await_count, 2)

    async def test_awards_missed_while_the_bot_was_off_are_posted_later(self):
        guild = self.server(self.person(1))
        await self.awards_minute("2026-12-21 12:00", guild)
        for _ in range(2):
            await self.restart()
            await self.awards_minute("2026-12-29 09:00", guild)
            guild.system_channel.send.assert_awaited_once()

    async def test_new_server_gets_no_awards_before_its_first_sunday(self):
        guild = self.server(self.person(1))
        await self.awards_minute("2026-12-27 18:30", guild, minutes=2)
        guild.system_channel.send.assert_not_awaited()
        self.assertEqual(self.counted(guild)[0], {1: 2})
        await self.awards_minute("2027-01-03 18:00", guild)
        guild.system_channel.send.assert_awaited_once()

    async def test_refused_awards_are_not_tried_every_minute(self):
        guild, other = self.server(self.person(1)), self.server(self.person(1))
        await self.awards_minute("2026-12-21 12:00", guild, other)
        send = guild.system_channel.send
        send.side_effect = discord.HTTPException(MagicMock(status=403), "Missing Permissions")
        await self.awards_minute("2026-12-27 18:00", guild, other)
        other.system_channel.send.assert_awaited_once()
        self.assertTrue(send.await_count)
        send.reset_mock()
        await self.awards_minute("2026-12-27 18:01", guild, other)
        send.assert_not_awaited()

    async def test_awards_without_a_channel_or_a_winner(self):
        silent, gone, empty = self.server(self.person(1)), self.server(self.person(1)), self.server()
        await self.awards_minute("2026-12-21 12:00", silent, gone, empty)
        for guild in (silent, gone):
            guild.voice_channels[0].members = []
        silent.system_channel, gone.get_member = None, lambda _: None
        await self.awards_minute("2026-12-27 18:00", silent, gone, empty)
        for guild in (gone, empty):
            guild.system_channel.send.assert_not_awaited()
        self.assertEqual([self.counted(guild)[0] for guild in (silent, gone)], [{}, {}])

    async def test_awards_wait_for_an_unavailable_server(self):
        """During a reconnect a server has no members, so everybody would lose their award"""
        guild = self.server(self.person(1))
        await self.awards_minute("2026-12-21 12:00", guild)
        guild.unavailable = True
        await self.awards_minute("2026-12-27 18:00", guild)
        guild.system_channel.send.assert_not_awaited()
        guild.unavailable = False
        await self.awards_minute("2026-12-27 18:01", guild)
        guild.system_channel.send.assert_awaited_once()

    async def test_awards_picture(self):
        guild = self.server(self.person(1), self.person(2, avatar=(0, 0, 0, 0)))
        await self.awards_minute("2026-12-21 12:00", guild)
        guild.voice_channels[0].members, guild.afk_channel.members = [self.person(1)], [self.person(2)]
        await self.awards_minute("2026-12-21 12:01", guild)
        settings.save(f"songs_{guild.id}", {"Μπαλάντα": 60})
        await self.awards_minute("2026-12-27 18:00", guild)
        picture = Image.open(guild.system_channel.send.call_args.kwargs["file"].fp).convert("RGB")
        self.assertEqual(picture.width, 3 * 300)
        self.assertEqual(picture.getpixel((150, 130)), (255, 0, 0))
        self.assertNotEqual(picture.getpixel((55, 35)), (255, 0, 0))  # round
        self.assertGreater(max(picture.getpixel((450, 130))), 100)  # not black behind a transparent picture

    async def test_awards_are_posted_without_a_failed_picture(self):
        refused = discord.HTTPException(MagicMock(status=403), "Missing Permissions")
        threads = []

        def broken(panels):
            threads.append(threading.current_thread())
            raise OSError("font")

        async def no_files(text, file=None):
            if file:
                raise refused

        for problem in ("profile picture", "drawing", "attaching"):
            guild = self.server(self.person(1))
            await self.awards_minute("2026-12-21 12:00", guild)
            if problem == "profile picture":
                guild.get_member(1).display_avatar.replace.return_value.read.side_effect = refused
            if problem == "attaching":
                guild.system_channel.send.side_effect = no_files
            with patch("cogs.Awards.draw", broken) if problem == "drawing" else contextlib.nullcontext():
                await self.awards_minute("2026-12-27 18:00", guild)
            self.assertIn("<@1>", guild.system_channel.send.call_args.args[0])
            self.assertIsNone(guild.system_channel.send.call_args.kwargs.get("file"))
        self.assertEqual(len(threads), 1)
        self.assertIsNot(threads[0], threading.main_thread())

    async def test_awards_command_shows_this_week_so_far(self):
        guild = self.server(self.person(1), self.person(2))
        cog, ctx = self.bot.get_cog("Awards"), MagicMock(send=AsyncMock(), guild=guild)
        self.assertIn("Nothing", await self.run_command(cog, ctx, "awards"))
        settings.save(f"voice_{guild.id}", {1: 59, 2: 5, 3: 99})  # 3 has left the server
        text = await self.run_command(cog, ctx, "awards")
        self.assertIn("voice: <@1>, 59 min", text)
        self.assertNotIn("song", text)
        self.assertNotIn("king", text)
        self.assertIs(ctx.send.call_args.kwargs["allowed_mentions"].users, False)
        self.assertEqual(self.counted(guild)[0], {1: 59, 2: 5, 3: 99})
        with self.assertRaises(commands.NoPrivateMessage):
            for check in self.bot.get_command("awards").checks:
                check(MagicMock(guild=None))

    async def upload_intro(self, ctx, data=b"sound", kind="audio/mpeg"):
        ctx.message.attachments = [NS(size=len(data), content_type=kind, read=AsyncMock(return_value=data))]
        return await self.run_command(self.bot.get_cog("Intro"), ctx, "intro")

    async def intros(self, *titles):
        """Music cog that plays the first title, and a member with an entrance sound: (cog, ctx, vc, sound file)"""
        cog, ctx, vc = self.music(*titles)
        self.bot.loop = asyncio.get_running_loop()
        ctx.guild.voice_client = vc
        ctx.author = NS(id=5, bot=False, guild=ctx.guild, voice=ctx.author.voice)
        await self.upload_intro(ctx)
        await cog.play_next(ctx)
        return cog, ctx, vc, pathlib.Path(sys.modules["cogs.Music"].MUSIC_DIR, str(ctx.guild.id), ".intros", "5")

    async def change_channel(self, member, before, after):
        await self.bot.get_cog("Intro").on_voice_state_update(member, NS(channel=before), NS(channel=after))

    async def test_intro_is_saved_and_deleted(self):
        cog, ctx, vc, path = await self.intros()
        intro = self.bot.get_cog("Intro")
        self.assertIn("first 10 seconds", ctx.send.call_args.args[0])
        self.assertEqual(path.read_bytes(), b"sound")
        self.assertEqual(cog.saved_songs(ctx.guild.id), [])
        await self.upload_intro(ctx, b"new", "video/mp4")
        self.assertEqual(path.read_bytes(), b"new")
        ctx.message.attachments = []
        self.assertIn("You have one", await self.run_command(intro, ctx, "intro"))
        await self.run_command(intro, ctx, "intro", "off")
        self.assertFalse(path.exists())
        self.assertIn("You have none", await self.run_command(intro, ctx, "intro"))
        with self.assertRaises(commands.NoPrivateMessage):
            for check in self.bot.get_command("intro").checks:
                check(MagicMock(guild=None))

    async def test_refused_intro_keeps_the_old_one(self):
        cog, ctx, vc, path = await self.intros()
        for refusal, reason in (
                (patch("cogs.Intro.MAX_INTRO_BYTES", 4), "5 MB"),
                (patch("cogs.Music.MAX_LIBRARY_BYTES", 9), "full"),
                (patch("pathlib.Path.write_bytes", side_effect=OSError("disk")), "couldn't save")):
            with refusal:
                self.assertIn(reason, await self.upload_intro(ctx, b"other"))
        self.assertIn("not a sound file", await self.upload_intro(ctx, b"other", None))
        self.assertEqual([p.read_bytes() for p in path.parent.iterdir()], [b"sound"])

    async def test_intro_plays_over_the_song(self):
        cog, ctx, vc, path = await self.intros("a")
        cog.volumes[ctx.guild.id] = 40
        with patch("discord.FFmpegPCMAudio", side_effect=self.ffmpeg) as ffmpeg:
            await self.change_channel(ctx.author, None, vc.channel)
        ffmpeg.assert_called_once_with(
            str(path), before_options=sys.modules["cogs.Music"].FILE_OPTIONS, options="-vn -t 10")
        interlude = vc.source
        self.assertIsInstance(interlude, discord.AudioSource)
        self.assertIs(interlude.song, vc.played[0])
        self.assertEqual([(c.url, c.volume) for c in interlude.clips], [(str(path), 0.4)])
        ctx.author.id = 6
        await self.upload_intro(ctx)
        await self.change_channel(ctx.author, None, vc.channel)
        self.assertIs(vc.source, interlude)
        self.assertEqual(len(interlude.clips), 2)
        self.assertEqual(len(vc.played), 1)
        await self.run_command(cog, ctx, "skip")
        for source in (interlude.song, *interlude.clips):
            source.cleanup.assert_called_once_with()

    async def test_intro_plays_only_for_people_who_arrive(self):
        cog, ctx, vc, path = await self.intros("a")
        person, song = ctx.author, vc.source
        await self.change_channel(NS(id=5, bot=True, guild=ctx.guild), None, vc.channel)
        await self.change_channel(NS(id=7, bot=False, guild=ctx.guild), None, vc.channel)  # has no sound
        await self.change_channel(person, vc.channel, vc.channel)
        await self.change_channel(person, None, "another")
        await self.change_channel(person, vc.channel, None)
        vc.is_connected.return_value = False
        await self.change_channel(person, None, vc.channel)
        vc.is_connected.return_value = True
        vc.pause()
        await self.change_channel(person, None, vc.channel)
        self.assertTrue(vc.is_paused())
        vc.resume()
        cog.current[ctx.guild.id]["clip"] = 15  # !guess
        await self.change_channel(person, None, vc.channel)
        del cog.current[ctx.guild.id]["clip"]
        ctx.guild.voice_client = None
        await self.change_channel(person, None, vc.channel)
        ctx.guild.voice_client = vc
        self.assertIs(vc.source, song)
        await self.change_channel(person, None, vc.channel)
        self.assertEqual(len(vc.source.clips), 1)

    async def test_intro_plays_once_a_minute(self):
        cog, ctx, vc, path = await self.intros("a")
        played = self.bot.get_cog("Intro").played
        for seconds, clips in ((0, 1), (0, 1), (55, 1), (10, 2)):
            played.update({key: when - seconds for key, when in played.items()})
            await self.change_channel(ctx.author, None, vc.channel)
            self.assertEqual(len(vc.source.clips), clips)

    async def test_song_asked_for_during_a_lone_intro_plays_after_it(self):
        for voice_drop in (False, True):
            cog, ctx, vc, path = await self.intros()
            await self.change_channel(ctx.author, None, vc.channel)
            self.assertEqual([s.url for s in vc.source.clips], [str(path)])
            with patch.object(cog, "search_youtube", return_value={"url": "song", "title": "song"}):
                self.assertIn("Queued", await self.play(cog, ctx, "song"))
            if not voice_drop:  # after one, discord.py still counts the ended sound as playing
                vc.stop()
            vc.play.call_args.kwargs["after"](None)
            await asyncio.sleep(0.01)
            self.assertEqual([s.url for s in vc.played[1:]], ["song"])
            self.assertTrue(vc.is_playing())

    async def test_two_people_arrive_while_nothing_plays(self):
        cog, ctx, vc, path = await self.intros()
        await self.change_channel(ctx.author, None, vc.channel)
        ctx.author.id = 6
        await self.upload_intro(ctx)
        await self.change_channel(ctx.author, None, vc.channel)
        self.assertEqual([pathlib.Path(clip.url).name for clip in vc.source.clips], ["5", "6"])
        self.assertEqual(len(vc.played), 1)
        self.assertEqual(vc.source.song.read(), b"")

    async def test_intro_waits_until_music_was_used(self):
        cog, ctx, vc, path = await self.intros()
        cog.contexts.clear()
        await self.change_channel(ctx.author, None, vc.channel)
        self.assertEqual(vc.played, [])

    async def test_failed_intro_does_not_stop_the_music(self):
        cog, ctx, vc, path = await self.intros("a")
        with patch("discord.FFmpegPCMAudio", side_effect=OSError("no ffmpeg")), patch("builtins.print") as log:
            await self.change_channel(ctx.author, None, vc.channel)
        self.assertIn("no ffmpeg", log.call_args.args[0])
        self.assertIs(vc.source, vc.played[0])
        self.assertTrue(vc.is_playing())

    async def test_commands_during_a_lone_intro(self):
        cog, ctx, vc, listener = self.clickable("a")
        await cog.play_next(ctx)
        cog.current[ctx.guild.id]["started"] -= 60
        vc.stop()
        await cog.play_next(ctx)
        ctx.author = NS(id=5, bot=False, guild=ctx.guild)
        await self.upload_intro(ctx)
        await self.change_channel(ctx.author, None, vc.channel)
        for name in ("pause", "loop", "nowplaying", "resume"):
            self.assertIn("Nothing is", await self.run_command(cog, ctx, name))
            self.assertTrue(vc.is_playing(), name)
            self.assertFalse(cog.looping, name)
        for name in ("pause", "skip", "loop", "stop"):
            await self.click(ctx, f"music:{name}", 1, listener)
        self.assertTrue(vc.is_playing())
        self.assertFalse(cog.looping)
        await self.run_command(cog, ctx, "volume", 40)
        self.assertEqual(vc.source.volume, 0.4)
        await self.run_command(cog, ctx, "skip")
        self.assertFalse(vc.is_playing())

    async def test_interlude(self):
        class Sound(discord.AudioSource):
            def __init__(self, *frames):
                self.frames, self.volume, self.cleanup = list(frames), 1, MagicMock()

            def read(self):
                return self.frames.pop(0) if self.frames else b""

        clips, song = [Sound(b"1"), Sound(), Sound(b"2")], Sound(b"3", b"4")
        interlude = sys.modules["cogs.Intro"].Interlude(clips[0], song)
        interlude.clips += clips[1:]
        interlude.volume = 0.4
        self.assertEqual([s.volume for s in (song, *clips)], [0.4] * 4)
        self.assertEqual([interlude.read() for _ in range(3)], [b"1", b"2", b"3"])
        self.assertEqual([s.cleanup.call_count for s in (song, *clips)], [0, 1, 1, 1])
        interlude.clips.append(late := Sound(b"5"))
        self.assertEqual([interlude.read() for _ in range(3)], [b"5", b"4", b""])
        interlude.cleanup()
        self.assertEqual([s.cleanup.call_count for s in (song, *clips, late)], [1] * 5)

    async def test_awards_can_be_switched_off(self):
        settings.save("awards_off", {(guild := self.server(self.person(1))).id: 1})
        await self.restart()
        other, cog = self.server(self.person(1)), self.bot.get_cog("Awards")
        await self.awards_minute("2026-12-21 12:00", guild, other, minutes=2)
        ctx = MagicMock(send=AsyncMock(), guild=guild)
        self.assertIn("voice: <@1>, 2 min", await self.run_command(cog, ctx, "awards"))
        await self.awards_minute("2026-12-27 18:00", guild, other)
        guild.system_channel.send.assert_not_awaited()
        other.system_channel.send.assert_awaited_once()
        self.assertEqual(self.counted(guild)[0], {})  # the week ends all the same
        await self.awards_minute("2026-12-28 12:00", guild)
        del cog.off[guild.id]
        await self.awards_minute("2027-01-03 18:00", guild)
        self.assertIn("voice: <@1>, 2 min", guild.system_channel.send.call_args.args[0])

    async def stats_minutes(self, day, *guilds, minutes=1, messages=(), seconds=60):
        """Send messages of (server, person), then run the check of the statistics"""
        cog, start = self.bot.get_cog("Stats"), datetime.fromisoformat(f"{day}Z").timestamp()
        cog.every_minute.cancel()
        self.bot.loop, self.bot.on_message = asyncio.get_running_loop(), AsyncMock()
        await asyncio.sleep(0.01)  # the first runs of the other cogs, which must not see these servers
        with patch.object(type(self.bot), "guilds", guilds), patch("cogs.Stats.time.time") as clock:
            for minute in range(minutes):
                clock.return_value = start + minute * seconds
                for guild, person in messages:
                    self.say(NS(guild=guild, channel=None), "hi", person)
                await asyncio.sleep(0)
                await cog.every_minute.coro(cog)

    @staticmethod
    def hour(day):
        return int(datetime.fromisoformat(f"{day}Z").timestamp()) // 3600

    async def test_stats_check_runs_every_minute(self):
        loop = self.bot.get_cog("Stats").every_minute
        self.assertTrue(loop.is_running())
        self.assertEqual(loop.minutes, 1)
        self.bot.get_cog("Stats").cog_unload()
        await asyncio.sleep(0.01)
        self.assertFalse(loop.is_running())

    async def test_stats_count_people_per_hour_and_server(self):
        guild, other = self.server(self.person(1), self.person(9, bot=True)), self.server(self.person(1))
        guild.stage_channels[0].members, guild.afk_channel.members = [self.person(3)], [self.person(4)]
        first, second = self.hour("2026-12-21 12:00"), self.hour("2026-12-21 13:00")
        await self.stats_minutes("2026-12-21 12:58", guild, other, minutes=3, messages=[(guild, 1), (guild, 2)])
        for restarted in (False, True):
            if restarted:
                await self.restart()
            cog = self.bot.get_cog("Stats")
            self.assertEqual(cog.hours(guild.id, 0), [(first, 4, 4), (second, 2, 2)])
            self.assertEqual(cog.hours(guild.id, second), [(second, 2, 2)])
            self.assertEqual(cog.hours(guild.id, 0, 1), [(first, 2, 2), (second, 1, 1)])
            self.assertEqual(cog.hours(guild.id, 0, 4), [])  # only AFK
            self.assertEqual(cog.members(guild.id, 0), {1: (3, 3, 0), 2: (3, 0, 0), 3: (0, 3, 0), 4: (0, 0, 3)})
            self.assertEqual(cog.members(guild.id, second), {1: (1, 1, 0), 2: (1, 0, 0), 3: (0, 1, 0), 4: (0, 0, 1)})
            self.assertEqual(cog.last_active(guild.id), {1: second, 2: second, 3: second})
            self.assertEqual(cog.since(guild.id), first)
            self.assertEqual(cog.members(other.id, 0), {1: (0, 3, 0)})
        self.assertEqual((cog.hours(1, 0), cog.members(1, 0), cog.last_active(1), cog.since(1)), ([], {}, {}, None))

    async def test_stats_count_only_messages_of_people_in_servers(self):
        self.bot.loop, self.bot.on_message = asyncio.get_running_loop(), AsyncMock()
        ctx, kinds = NS(guild=NS(id=5), channel=None), discord.MessageType
        self.say(ctx, "secret", 1)
        self.say(ctx, "an answer", 1, type=kinds.reply)
        self.say(ctx, "", 2, type=kinds.new_member)
        self.say(ctx, "", 2, type=kinds.poll_result)
        self.say(ctx, "beep", 3, bot=True)
        self.say(NS(guild=None, channel=None), "private", 1)
        await asyncio.sleep(0)
        self.assertEqual(self.bot.get_cog("Stats").members(5, 0), {1: (2, 0, 0)})  # at once, not after a minute
        await self.restart()
        self.assertEqual(self.bot.get_cog("Stats").members(5, 0), {1: (2, 0, 0)})
        self.assertNotIn(b"secret", pathlib.Path(settings.FOLDER, "stats.db").read_bytes())

    async def test_stats_go_on_in_the_same_hour_after_a_restart(self):
        guild = self.server(self.person(1))
        for minute in ("12:10", "12:20"):
            await self.stats_minutes(f"2026-12-21 {minute}", guild, minutes=2, messages=[(guild, 1)])
            await self.restart()
        self.assertEqual(self.bot.get_cog("Stats").hours(guild.id, 0), [(self.hour("2026-12-21 12:00"), 4, 4)])

    async def test_stats_do_not_count_the_time_the_computer_slept(self):
        """discord.py runs every missed minute at once afterwards"""
        guild = self.server(self.person(1))
        await self.stats_minutes("2026-12-21 12:00", guild)
        await self.stats_minutes("2026-12-21 20:00", guild, minutes=480, seconds=0.001)
        await self.stats_minutes("2026-12-21 20:01", guild)
        # A clock that was wrong and is set back must not stop the count
        await self.stats_minutes("2026-12-21 15:00", guild)
        self.assertEqual(self.bot.get_cog("Stats").members(guild.id, 0), {1: (0, 4, 0)})

    async def test_stats_wait_for_an_unavailable_server(self):
        guild, broken, other = self.server(self.person(1)), self.server(self.person(1)), self.server(self.person(1))
        guild.unavailable, broken.voice_channels = True, None
        await self.stats_minutes("2026-12-21 12:00", guild, broken, other, minutes=2)
        cog = self.bot.get_cog("Stats")
        self.assertEqual([cog.members(server.id, 0) for server in (guild, broken, other)], [{}, {}, {1: (0, 2, 0)}])

    async def test_stats_survive_a_full_disk(self):
        guild = self.server(*(NS(id=person, bot=False) for person in range(1, 400)))
        cog = self.bot.get_cog("Stats")
        cog.db.execute("pragma main.max_page_count = 1")  # SQLite then says that the disk is full
        await self.stats_minutes("2026-12-21 12:00", guild, minutes=2)
        self.assertEqual(cog.db.execute("select count(*) from main.activity").fetchone(), (0,))
        self.assertEqual(cog.members(guild.id, 0), {person: (0, 2, 0) for person in range(1, 400)})
        cog.db.execute("pragma main.max_page_count = 1000000")
        await self.stats_minutes("2026-12-21 12:02", guild)
        await self.restart()
        self.assertEqual(self.bot.get_cog("Stats").members(guild.id, 0), {person: (0, 3, 0) for person in range(1, 400)})

    async def test_damaged_stats_are_put_aside(self):
        guild = self.server(*(NS(id=person, bot=False) for person in range(1, 2000)))
        path = pathlib.Path(settings.FOLDER, "stats.db")
        await self.stats_minutes("2026-12-21 12:00", guild)
        good = path.read_bytes()
        middle = len(good) // 2 // 4096 * 4096
        for damaged in (b"garbage" * 1000, b"x", good[:middle], good[:middle] + b"\xff" * 4096 + good[middle + 4096:]):
            await self.asyncTearDown()
            path.write_bytes(damaged)
            await self.restart()
            self.assertEqual(pathlib.Path(f"{path}.bad").read_bytes(), damaged)
            self.assertEqual(self.bot.get_cog("Stats").members(guild.id, 0), {})
            await self.stats_minutes("2026-12-21 12:01", guild)
            await self.restart()
            self.assertEqual(len(self.bot.get_cog("Stats").members(guild.id, 0)), 1999)

    async def test_stats_count_without_a_file(self):
        blocked = pathlib.Path(settings.FOLDER, "file")
        blocked.write_text("not a folder")
        with patch("settings.FOLDER", str(blocked)):
            await self.restart()
            guild = self.server(self.person(1))
            await self.stats_minutes("2026-12-21 12:00", guild, minutes=2, messages=[(guild, 1)])
        self.assertEqual(self.bot.get_cog("Stats").members(guild.id, 0), {1: (2, 2, 0)})

    async def test_a_busy_file_is_not_put_aside(self):
        await self.asyncTearDown()
        path, impatient = pathlib.Path(settings.FOLDER, "stats.db"), functools.partial(sqlite3.connect, timeout=0)
        with contextlib.closing(sqlite3.connect(path)) as other, patch("sqlite3.connect", impatient), \
                patch("pathlib.Path.replace") as put_aside:
            other.execute("begin exclusive")
            await self.restart()
        put_aside.assert_not_called()

    async def test_stats_are_kept_for_years(self):
        guild = self.server(self.person(1))
        for day in ("2023-03-01 12:00", "2026-12-21 12:00"):
            await self.stats_minutes(day, guild)
        await self.restart()
        cog = self.bot.get_cog("Stats")
        self.assertEqual(cog.members(guild.id, 0), {1: (0, 2, 0)})
        self.assertEqual(cog.since(guild.id), self.hour("2023-03-01 12:00"))

    async def test_stats_of_the_version_before_are_kept(self):
        await self.asyncTearDown()
        path, first = pathlib.Path(settings.FOLDER, "stats.db"), self.hour("2025-12-01 12:00")
        path.unlink()
        with contextlib.closing(sqlite3.connect(path)) as old, old:
            old.execute("""create table if not exists main.activity (
    guild integer, member integer, hour integer, messages integer, voice integer, afk integer,
    primary key (guild, member, hour)) without rowid""")
            old.executemany("insert into activity values (5, ?, ?, ?, ?, ?)", [(1, first, 2, 3, 0), (2, first + 24, 0, 0, 7)])
        await self.restart()
        cog = self.bot.get_cog("Stats")
        self.assertFalse(pathlib.Path(f"{path}.bad").exists())
        self.assertEqual((cog.members(5, 0), cog.since(5)), ({1: (2, 3, 0), 2: (0, 0, 7)}, first))
        self.assertEqual(cog.days(5, 0, history=True), [(1, first // 24, 2, 3, 0), (2, first // 24 + 1, 0, 0, 7)])
        self.assertIsNone(cog.top_song(5, 2025))

    async def test_stats_per_day(self):
        cog, noon = self.bot.get_cog("Stats"), self.hour("2026-12-21 12:00")
        for hour, person, counts in ((noon, 1, (1, 2, 0)), (noon + 11, 1, (4, 0, 0)), (noon + 12, 1, (0, 1, 0)),
                                     (noon + 12, 2, (0, 0, 9))):
            with patch("cogs.Stats.time.time", return_value=hour * 3600 + 5):
                cog.add(5, person, *counts)
        with cog.db:
            cog.db.execute("insert into main.history values (5, 1, ?, 7, 0, 0), (6, 1, ?, 1, 0, 0)", (noon - 1, noon - 1))
        day = noon // 24
        self.assertEqual(cog.days(5, 0), [(1, day, 5, 2, 0), (1, day + 1, 0, 1, 0), (2, day + 1, 0, 0, 9)])
        self.assertEqual(cog.days(5, noon + 11, noon + 12), [(1, day, 4, 0, 0)])  # without the hour of the end
        self.assertEqual(cog.days(5, 0, noon + 1, history=True), [(1, day, 8, 2, 0)])
        self.assertEqual((cog.since(5), cog.members(5, 0)[1]), (noon, (5, 3, 0)))  # only what was counted live

    async def test_badges_go_to_the_best_people(self):
        cog, noon = self.bot.get_cog("Stats"), self.hour("2026-12-21 12:00")
        guild = self.server(*map(self.person, (1, 2, 3)), self.person(9, bot=True))
        points = self.bot.get_cog("Guess").scores(guild.id)

        def badges(*hours, **more):
            return [(member.id, *rest) for member, *rest in cog.holders(guild, *hours, **more)]

        self.assertEqual(badges(0), [])
        for hour, person, counts in (
                (noon, 3, (1234, 0, 0)), (noon, 2, (1, 1864, 0)), (noon + 24, 2, (1, 0, 0)), (noon + 48, 2, (0, 1, 0)),
                *((noon + 24 * day, 1, (0, 0, 1265)) for day in range(4)),  # being away is not being active
                (noon + 72, 3, (0, 1, 0)),
                (noon, 4, (9999, 9999, 9999)), (noon + 24, 9, (9999, 9999, 9999))):  # not there any more, a bot
            with patch("cogs.Stats.time.time", return_value=hour * 3600):
                cog.add(guild.id, person, *counts)
        points.update({1: 1, 3: 1, 4: 50})
        self.assertEqual(badges(0), [
            (3, "💬", "Most messages", "1,234 messages"), (2, "🎙️", "Most time in voice", "31 h 5 min"),
            (2, "📆", "Most days active", "3 days"),
            (3, "🎯", "Most !guess points", "1 point"),  # a tie, but person 3 writes more
            (1, "😴", "AFK king", "84 h 20 min")])
        self.assertEqual(badges(noon, noon + 1)[2], (3, "📆", "Most days active", "1 day"))
        self.assertEqual(badges(noon + 24)[0], (2, "💬", "Most messages", "1 message"))
        # Nobody writes on that day, so the time in voice decides, and there is no badge for nothing
        points.update({1: 7, 2: 7, 3: 7})
        self.assertEqual(badges(noon + 72), [(3, "🎙️", "Most time in voice", "1 min"), (3, "📆", "Most days active", "1 day"),
                                             (3, "🎯", "Most !guess points", "7 points"), (1, "😴", "AFK king", "21 h 5 min")])
        with cog.db:
            cog.db.execute("insert into main.history values (?, 1, ?, 5000, 0, 0)", (guild.id, noon - 48))
        self.assertEqual(badges(0)[0][0], 3)
        self.assertEqual(badges(0, history=True)[0], (1, "💬", "Most messages", "5,000 messages"))

    async def test_stats_count_the_songs_that_each_person_hears(self):
        music, ctx, vc = self.music("Μπαλάντα")
        guild, people = self.server(), [NS(id=1, bot=False), NS(id=2, bot=False), NS(id=9, bot=True)]
        guild.id, guild.voice_client, vc.channel = ctx.guild.id, vc, NS(members=people)
        await music.play_next(ctx)
        song = music.current[guild.id]
        await self.stats_minutes("2026-12-31 23:58", guild, minutes=3)
        vc.channel.members = people[1:]
        await self.stats_minutes("2027-01-01 00:01", guild)
        for number, other in enumerate(({**song, "live": True}, {**song, "clip": 15}, None)):
            music.current[guild.id] = other
            await self.stats_minutes(f"2027-01-01 00:1{number}", guild)
        music.current[guild.id] = {**song, "title": "Zorba"}
        await self.stats_minutes("2027-01-01 00:20", guild)
        vc.pause()
        await self.stats_minutes("2027-01-01 00:30", guild, minutes=5)
        for restarted in (False, True):
            if restarted:
                await self.restart()
            cog = self.bot.get_cog("Stats")
            self.assertEqual([cog.top_song(guild.id, 2026, person) for person in (None, 1, 2, 9)],
                             [("Μπαλάντα", 4), ("Μπαλάντα", 2), ("Μπαλάντα", 2), None])
            self.assertEqual([cog.top_song(guild.id, 2027, person) for person in (None, 1, 2)],
                             [("Μπαλάντα", 3), ("Μπαλάντα", 1), ("Μπαλάντα", 2)])
            self.assertIsNone(cog.top_song(guild.id + 1000, 2026))

    def old_server(self, number=None):
        """A real server of discord.py: channels 1 to 4 are text, voice, stage and forum, 5 is a thread in 1.
        Discord's side is not real: self.written is {channel id: messages}, and self.refused what it does instead of answering."""
        number, http = number or 10**18 + 100 * next(guild_ids), self.bot.http
        if not hasattr(self, "written"):
            self.written, self.archived, self.refused, self.asked = {}, {}, {}, []

        async def answer(channel_id, before):
            await asyncio.sleep(0)
            self.asked.append(channel_id)
            if channel_id in self.refused:
                await self.refused[channel_id]()

        async def logs_from(channel_id, limit, before=None, after=None, around=None):
            await answer(channel_id, before)
            found = sorted((m for m in self.written.get(channel_id, ()) if not after or int(m["id"]) > after),
                           key=lambda m: int(m["id"]))
            # Discord begins at the given end, but the newest one always comes first
            found = found[:limit] if after else [m for m in found if not before or int(m["id"]) < before][-limit:]
            return found[::-1]

        async def get_public_archived_threads(channel_id, before=None, limit=50):
            await answer(channel_id, before)
            found = sorted((thread for thread in self.archived.get(channel_id, ())
                            if not before or thread["thread_metadata"]["archive_timestamp"] < before),
                           key=lambda thread: thread["thread_metadata"]["archive_timestamp"], reverse=True)
            return {"threads": found[:limit], "has_more": len(found) > limit}

        http.logs_from, http.get_public_archived_threads = logs_from, get_public_archived_threads
        self.bot._connection._add_guild_from_data({
            "id": number, "name": "Παρέα", "unavailable": False, "roles": [], "members": [],
            "channels": [{"id": number + offset, "type": kind, "name": name, "position": offset, "permission_overwrites": [],
                          "bitrate": 64000, "user_limit": 0}
                         for offset, kind, name in ((1, 0, "general"), (2, 2, "Σαλόνι"), (3, 13, "Stage"), (4, 15, "Forum"))],
            "threads": [self.thread(number + 5, number + 1)]})
        return self.bot.get_guild(number)

    @staticmethod
    def thread(number, parent, archived=None):
        return {"id": number, "parent_id": parent, "guild_id": parent // 100 * 100, "owner_id": 1, "name": "thread", "type": 11,
                "message_count": 1, "member_count": 1,
                "thread_metadata": {"archived": bool(archived), "auto_archive_duration": 60,
                                    "archive_timestamp": f"{archived or '2026-12-01'}T00:00:00+00:00"}}

    def write(self, channel_id, person, day, kind=0, bot=False, count=1):
        """Write messages in the past, one millisecond after the other"""
        messages = self.written.setdefault(channel_id, [])
        first = discord.utils.time_snowflake(datetime.fromisoformat(f"{day}Z")) + len(messages)
        messages.extend(
            {"id": str(first + (number << 22)), "type": kind, "content": "secret", "edited_timestamp": None,
             "author": {**self.user_data(person), "bot": bot}} for number in range(count))

    async def read_old(self, day):
        """Run the hourly check for old messages. Returns the lines of the log."""
        cog, log = self.bot.get_cog("Stats"), []
        with patch("cogs.Stats.time.time", return_value=datetime.fromisoformat(f"{day}Z").timestamp()), \
                patch("builtins.print", log.append):
            await cog.every_hour.coro(cog)
        return log

    async def until_asked(self):
        """Wait until the bot asks Discord for something"""
        async with asyncio.timeout(5):
            while not self.asked:
                await asyncio.sleep(0)

    def old(self, guild):
        """The stored old messages: {(person, hour): number}"""
        return {(person, hour): number for person, hour, number in self.bot.get_cog("Stats").db.execute(
            "select member, hour, messages from main.history where guild = ?", (guild.id,))}

    async def test_old_messages_are_counted(self):
        guild, kinds = self.old_server(), discord.MessageType
        text, voice, stage, forum, thread = (guild.id + offset for offset in range(1, 6))
        self.write(text, 1, "2025-12-31 23:59:59.900", count=350)  # 100 of them last year, and more than two answers of Discord
        self.write(text, 2, "2026-05-05 12:00", kind=kinds.reply.value)
        self.write(text, 2, "2026-05-05 12:00:01", kind=kinds.new_member.value)
        self.write(text, 8, "2026-05-05 12:00:02", bot=True)
        self.write(text, 3, "2026-12-27 09:59:59.900", count=300)  # 200 of them after the counting began
        for channel in (voice, stage, thread):
            self.write(channel, 4, "2026-07-01 10:00")
        # More threads than discord.py asks for by default, each archived on another day
        self.archived = {parent: [self.thread(parent * 1000 + number, parent, str(datetime(2026, 1, 1) + timedelta(number))[:10])
                                  for number in range(130)] for parent in (text, forum)}
        for old in (*self.archived[text], *self.archived[forum]):
            self.write(old["id"], 5, "2026-08-01 10:00")
        with patch("cogs.Stats.time.time", return_value=self.hour("2026-12-27 10:00") * 3600 + 5):
            self.bot.get_cog("Stats").add(guild.id, 3, messages=200)
        log = await self.read_old("2026-12-27 15:30")
        self.assertEqual(self.old(guild), {(1, self.hour("2026-01-01 00:00")): 250, (2, self.hour("2026-05-05 12:00")): 1,
                                           (3, self.hour("2026-12-27 09:00")): 100, (4, self.hour("2026-07-01 10:00")): 3,
                                           (5, self.hour("2026-08-01 10:00")): 260})
        self.assertEqual(len(log), 1)
        self.assertRegex(log[0], "Παρέα.* 614 .* 265 .* 0 ")
        self.assertEqual(self.bot.get_cog("Stats").read, {guild.id})
        self.assertEqual(self.bot.get_cog("Stats").since(guild.id), self.hour("2026-12-27 10:00"))
        # Once is enough, also after a restart
        for restarted in (False, True):
            if restarted:
                await self.restart()
                self.old_server(guild.id)
            self.asked.clear()
            self.assertEqual((await self.read_old("2026-12-27 16:30"), self.asked), ([], []))
            self.assertEqual(self.bot.get_cog("Stats").read, {guild.id})
        self.assertNotIn(b"secret", pathlib.Path(settings.FOLDER, "stats.db").read_bytes())

    async def test_old_messages_before_anything_was_counted(self):
        guild, silent = self.old_server(), self.old_server()
        self.write(guild.id + 1, 1, "2026-12-31 23:59:59.900", count=200)
        self.assertEqual(len(await self.read_old("2026-12-31 23:59:59")), 2)
        self.assertEqual((self.old(guild), self.old(silent)), ({}, {}))
        self.assertEqual(self.bot.get_cog("Stats").read, {guild.id, silent.id})  # no messages is an answer too
        # Another start, now in the hour after them
        await self.restart()
        self.old_server(guild.id)
        await self.read_old("2027-01-01 00:59")
        self.assertEqual(self.old(guild), {})
        await self.restart()
        self.old_server(guild.id)
        await self.read_old("2027-01-01 01:00")
        self.assertEqual(self.old(guild), {(1, self.hour("2027-01-01 00:00")): 100})

    def refuse(self, status, code=0):
        async def answer():
            raise {403: discord.Forbidden, 404: discord.NotFound, 503: discord.DiscordServerError}[status](
                NS(status=status, reason="no"), {"code": code, "message": "line 1\nline 2"})
        return answer

    async def test_old_messages_where_the_bot_may_not_read(self):
        guild = self.old_server()
        text, voice, stage, forum, thread = (guild.id + offset for offset in range(1, 6))
        for channel in (text, voice, stage, thread):
            self.write(channel, channel - guild.id, "2026-07-01 10:00")
        self.refused = {text: self.refuse(403), forum: self.refuse(403), thread: self.refuse(404)}
        log = await self.read_old("2026-12-27 10:30")
        self.assertEqual({person for person, _ in self.old(guild)}, {2, 3})
        self.assertRegex(log[0], " 2 .* 2 .* 3 ")
        self.assertEqual(self.bot.get_cog("Stats").read, {guild.id})

    async def test_old_messages_are_all_stored_or_none(self):
        guild, other = self.old_server(), self.old_server()
        cog, one = self.bot.get_cog("Stats"), {(1, self.hour("2026-07-01 10:00")): 1}
        for server in (guild, other):
            self.write(server.id + 1, 1, "2026-07-01 10:00")
        self.refused = {guild.id + 3: self.refuse(503)}
        log = await self.read_old("2026-12-27 10:30")
        self.assertEqual((self.old(guild), self.old(other), cog.read), ({}, one, {other.id}))
        self.assertEqual([("Stage" in line, "503" in line, "\n" in line) for line in log if "Error" in line], [(True, True, False)])
        self.refused = {guild.id + 3: AsyncMock(side_effect=TimeoutError)}
        self.assertIn("TimeoutError", str(await self.read_old("2026-12-27 11:30")))
        self.refused = {}
        for person in range(2, 2000):
            self.write(guild.id + 2, person, "2026-07-01 10:00")
        cog.db.execute("pragma main.max_page_count = 1")  # SQLite then says that the disk is full
        self.assertIn("full", str(await self.read_old("2026-12-27 12:30")))
        self.assertEqual((self.old(guild), cog.read), ({}, {other.id}))
        cog.db.execute("pragma main.max_page_count = 1000000")
        await self.read_old("2026-12-27 13:30")
        self.assertEqual((len(self.old(guild)), set(self.old(guild).values()), cog.read), (1999, {1}, {guild.id, other.id}))

    async def test_old_messages_of_a_server_that_goes_away_meanwhile(self):
        """Every channel is refused then, and that must not look like a finished server"""
        state = self.bot._connection
        for gone in (True, False):
            guild, other = self.old_server(), self.old_server()

            async def leave():
                state.parsers["GUILD_DELETE"]({"id": guild.id} if gone else {"id": guild.id, "unavailable": True})
                await self.refuse(403)()

            self.refused = {guild.id + 2: leave} | {guild.id + offset: self.refuse(403) for offset in (3, 4, 5)}
            for server in (guild, other):
                self.write(server.id + 1, 1, "2026-07-01 10:00")
            log = await self.read_old("2026-12-27 10:30")
            self.assertEqual((self.old(guild), len(self.old(other))), ({}, 1))
            self.assertNotIn(guild.id, self.bot.get_cog("Stats").read)
            self.assertEqual(len(log), 2)
            self.asked.clear()
            await self.read_old("2026-12-27 11:30")
            self.assertEqual(self.asked, [])
            self.refused = {}
            self.old_server(guild.id)
            await self.read_old("2026-12-27 12:30")
            self.assertEqual(len(self.old(guild)), 1)

    async def test_everything_goes_on_while_old_messages_are_read(self):
        guild, person, answer = self.old_server(), self.person(7), asyncio.Event()
        cog, before, after = self.bot.get_cog("Stats"), self.hour("2026-12-27 10:00"), self.hour("2026-12-27 11:00")
        self.write(guild.id + 1, 1, "2026-12-27 09:30")
        self.refused = {guild.id + 1: answer.wait}  # Discord is slow
        reading = asyncio.create_task(self.read_old("2026-12-27 10:59:30"))
        await self.until_asked()
        # Meanwhile a minute is counted, and people write in channels that are read later
        guild_in_voice = self.server(person)
        guild_in_voice.id = guild.id
        for time_of_day, author in (("10:59:40", 1), ("11:00:05", 2)):
            await self.stats_minutes(f"2026-12-27 {time_of_day}", guild_in_voice, messages=[(guild, author)])
            self.write(guild.id + 2, author, f"2026-12-27 {time_of_day}")
        self.assertFalse(reading.done())
        answer.set()
        await reading
        self.assertEqual(cog.members(guild.id, 0), {1: (1, 0, 0), 2: (1, 0, 0), 7: (0, 1, 0)})
        self.assertEqual(self.old(guild), {(1, before - 1): 1})
        self.assertEqual(cog.hours(guild.id, 0), [(before, 1, 1), (after, 1, 0)])

    async def test_a_thread_that_moves_while_old_messages_are_read(self):
        guild = self.old_server()
        text, forum, active, sleeping = guild.id + 1, guild.id + 4, guild.id + 5, guild.id + 6
        self.write(active, 1, "2026-07-01 10:00")
        self.write(sleeping, 2, "2026-07-01 10:00")

        async def move():
            """One is archived before Discord is asked for the archived ones, and the other one is opened again"""
            self.refused = {}
            self.archived = {text: [self.thread(active, text, "2026-12-27")]}
            for thread in (self.archived[text][0], self.thread(sleeping, forum)):
                self.bot._connection.parsers["THREAD_UPDATE"](thread)

        self.refused = {text: move}
        await self.read_old("2026-12-27 10:30")
        self.assertEqual(set(self.old(guild).items()), {((person, self.hour("2026-07-01 10:00")), 1) for person in (1, 2)})

    async def test_old_messages_are_read_when_the_bot_is_ready(self):
        guild, cog = self.old_server(), self.bot.get_cog("Stats")
        self.assertEqual(cog.every_hour.hours, 1)
        await asyncio.sleep(0.01)
        self.assertEqual(self.asked, [])
        self.bot._ready.set()
        for _ in range(100):
            await asyncio.sleep(0)
        self.assertEqual(cog.read, {guild.id})
        cog.cog_unload()
        await asyncio.sleep(0.01)
        self.assertFalse(cog.every_hour.is_running())
        await self.restart()  # while it waits for Discord
        self.old_server(guild.id)
        self.refused = {guild.id + 1: asyncio.Event().wait}
        self.asked.clear()
        self.bot._ready.set()
        await self.until_asked()
        self.bot.get_cog("Stats").cog_unload()
        await asyncio.sleep(0.01)
        self.assertFalse(self.bot.get_cog("Stats").every_hour.is_running())

    def wrapped_server(self, *people, counts=(), old=(), songs=(), icon=True):
        """A server with an icon and with (time, person, messages, voice, AFK) and (year, person, title, minutes) in the database"""
        guild, stats = self.server(*map(self.person, people)), self.bot.get_cog("Stats")
        guild.icon = self.person(0, avatar=(0, 0, 255, 255)).display_avatar if icon else None
        with stats.db:
            for table, rows in (("activity", counts), ("history", old)):
                stats.db.executemany(f"insert into main.{table} values (?, ?, ?, ?, ?, ?)", [
                    (guild.id, person, self.hour(day), *numbers) for day, person, *numbers in rows])
            stats.db.executemany("insert into main.songs values (?, ?, ?, ?, ?)", [
                (guild.id, person, year, title, minutes) for year, person, title, minutes in songs])
        stats.read.add(guild.id)
        return guild

    @staticmethod
    def time_is(day):
        return patch("cogs.Wrapped.discord.utils.utcnow", return_value=datetime.fromisoformat(f"{day}+00:00"))

    async def wrapped(self, day, guild, who=None):
        """Person 1 types !wrapped: (text, what was given to the drawing or None)"""
        ctx = MagicMock(send=AsyncMock(), guild=guild, author=guild.get_member(1))
        with self.time_is(day), patch("cogs.Wrapped.draw", return_value=BytesIO(b"png")) as draw:
            text = await self.run_command(self.bot.get_cog("Wrapped"), ctx, "wrapped", who)
        ctx.send.assert_awaited_once()
        pinged = ctx.send.call_args.kwargs["allowed_mentions"]
        self.assertEqual((pinged.everyone, pinged.roles, pinged.users), (False, False, False))
        self.assertEqual("file" in ctx.send.call_args.kwargs, draw.called)
        return text, draw.call_args and draw.call_args.args

    @staticmethod
    def lit(days):
        return {number: count for number, count in enumerate(days) if count}

    async def test_wrapped_of_a_person(self):
        title = "**Μπαλ_άντα** [x](https://a.b) <@2>"
        guild = self.wrapped_server(1, 2, 3, songs=[(2027, 1, title, 125), (2027, 2, "Zorba", 500), (2026, 1, "old", 999)], counts=[
            ("2026-12-31 23:00", 1, 70, 70, 0), ("2028-01-01 00:00", 1, 70, 70, 0),  # other years
            ("2027-02-10 12:00", 1, 1200, 30, 0), ("2027-02-10 20:00", 1, 34, 0, 0), ("2027-11-05 23:00", 1, 0, 1835, 0),
            ("2027-11-06 12:00", 1, 0, 0, 6),  # being away is not being active
            ("2027-03-01 00:00", 2, 5000, 0, 0), ("2027-03-01 00:00", 3, 1234, 1864, 7),
            ("2027-03-01 00:00", 4, 9999, 9999, 99)])  # has left the server
        text, (year, face, days, numbers, winners) = await self.wrapped("2028-01-15 12:00", guild)
        self.assertEqual(text.split("\n"), [
            "🎁 **Wrapped 2027** of <@1>", "💬 1,234 messages, 2nd of 3", "🎙️ 31 h 5 min in voice, 1st of 2",
            "📆 2 days active, best month: November",
            r"🎵 Most heard song: **\*\*Μπαλ\_άντα\*\* \[x](https://a.b) <@2>**, 2 h 5 min",
            "🏅 🎙️ Most time in voice, 📆 Most days active"])
        self.assertEqual((year, len(days), self.lit(days)), (2027, 365, {40: 1264, 308: 1835}))
        self.assertNotIn(None, days)
        self.assertEqual(numbers, [("1,234", "messages"), ("31", "hours in voice"), ("2", "days active"), ("Nov", "best month")])
        self.assertEqual(Image.open(BytesIO(face)).getpixel((9, 9)), (255, 0, 0, 255))
        self.assertFalse(winners)
        text, (*_, numbers, _) = await self.wrapped("2028-01-15 12:00", guild, guild.get_member(2))
        self.assertIn("of <@2>\n💬 5,000 messages, 1st of 3\n🎙️ 0 min in voice\n📆 1 day active, best month: March\n", text)
        self.assertEqual(numbers[1:3], [("0", "minutes in voice"), ("1", "day active")])
        self.assertIn("1,234 messages, 2nd of 3", (await self.wrapped("2028-01-15 12:00", guild, guild.get_member(3)))[0])

    async def test_wrapped_places(self):
        rank = sys.modules["cogs.Wrapped"].rank
        self.assertEqual([rank(range(200), 200 - place) for place in (1, 2, 3, 4, 11, 12, 13, 21, 112, 199)], [
            f", {place} of 199" for place in ("1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "112th", "199th")])
        self.assertEqual(rank([5, 0], 0), "")

    async def test_wrapped_when_only_messages_cover_the_year(self):
        """Voice of the last five days must not outshine the year"""
        guild = self.wrapped_server(1, 2, old=[("2026-03-02 10:00", 1, 20, 0, 0)], songs=[(2026, 1, "Zorba", 3)], counts=[
            ("2026-12-27 12:00", 1, 0, 300, 0), ("2026-12-28 09:00", 1, 2, 100, 0), ("2026-12-28 09:00", 2, 0, 61, 0)])
        text, (_, _, days, numbers, _) = await self.wrapped("2026-12-31 20:00", guild)
        self.assertIn("**Wrapped 2026** of", text)
        self.assertIn("\n🎙️ 6 h 40 min in voice since 27 December, 1st of 2\n📆 3 days active, best month: March\n", text)
        self.assertIn("**Zorba**, 3 min since I started counting songs", text)
        self.assertEqual(self.lit(days), {60: 20, 360: 1, 361: 2})  # a day with only voice is still not a quiet day
        self.assertEqual(numbers, [("22", "messages"), ("6", "hours in voice\nsince 27 Dec"), ("3", "days active"), ("Mar", "best month")])
        text, (_, _, days, numbers, _) = await self.wrapped("2026-12-31 20:00", guild, "server")
        self.assertIn("7 h 41 min in voice since 27 December\n", text)
        self.assertIn("Most messages: <@1>, 22 messages", text)
        self.assertEqual(self.lit(days), {60: 20, 360: 1, 361: 2})
        _, (_, _, days, numbers, _) = await self.wrapped("2026-12-31 20:00", guild, guild.get_member(2))
        self.assertEqual((self.lit(days), numbers[1], numbers[3][0]), ({361: 1}, ("1", "hour in voice\nsince 27 Dec"), "Dec"))
        first = self.wrapped_server(1, counts=[("2026-01-01 23:00", 1, 1, 5, 0)])  # counted from the first day on
        text, (_, _, days, numbers, _) = await self.wrapped("2026-12-31 20:00", first)
        self.assertNotIn("since", text + numbers[1][1])
        self.assertEqual((self.lit(days), numbers[:2]), ({0: 6}, [("1", "message"), ("5", "minutes in voice")]))
        only_old = self.wrapped_server(1, old=[("2026-03-02 10:00", 1, 20, 0, 0)])  # nothing counted live yet
        self.assertIn("0 min in voice since 31 December\n", (await self.wrapped("2026-12-31 20:00", only_old))[0])

    async def test_wrapped_of_the_server(self):
        guild = self.wrapped_server(1, 2, songs=[(2027, 1, "Zorba", 70), (2027, 2, "Zorba", 50), (2027, 4, "b", 100)], counts=[
            ("2026-12-27 12:00", 1, 0, 1, 0), ("2027-06-01 12:00", 1, 1000, 0, 0), ("2027-06-01 13:00", 2, 5, 90, 0),
            ("2027-06-02 12:00", 1, 1, 0, 0), ("2027-07-01 12:00", 4, 3000, 60, 0)])  # person 4 has left the server
        text, (year, face, days, numbers, winners) = await self.wrapped("2027-12-31 20:00", guild, "server")
        self.assertEqual(text.split("\n"), [
            "🎁 **Wrapped 2027** of this server", "💬 4,006 messages", "🎙️ 2 h 30 min in voice", "📆 3 days active, best month: July",
            "🎵 Most heard song: **Zorba**, 2 h 0 min", "💬 Most messages: <@1>, 1,001 messages",
            "🎙️ Most time in voice: <@2>, 1 h 30 min", "📆 Most days active: <@1>, 2 days", "Type `!wrapped` for your own."])
        self.assertEqual((year, self.lit(days)), (2027, {151: 1095, 152: 1, 181: 3060}))
        self.assertEqual(numbers, [("4,006", "messages"), ("2", "hours in voice"), ("3", "days active"), ("Jul", "best month")])
        self.assertEqual(Image.open(BytesIO(face)).getpixel((9, 9)), (0, 0, 255, 255))
        self.assertEqual([label for _, label in winners], ["Most messages", "Most time in voice", "Most days active"])
        self.assertEqual({Image.open(BytesIO(picture)).getpixel((9, 9)) for picture, _ in winners}, {(255, 0, 0, 255)})
        guild.icon = None
        self.assertIsNone((await self.wrapped("2027-12-31 20:00", guild, "server"))[1][1])

    async def test_wrapped_takes_the_last_year_until_the_end_of_january(self):
        guild = self.wrapped_server(1, counts=[("2026-07-01 12:00", 1, 5, 0, 0), ("2027-01-01 00:00", 1, 7, 0, 0),
                                               ("2028-02-29 23:00", 1, 8, 0, 0)])
        for day, name, messages, came, length in (
                ("2026-12-30 23:59", "2026 so far", 5, 364, 365), ("2026-12-31 00:00", "2026", 5, 365, 365),
                ("2027-01-01 00:00", "2026", 5, 365, 365), ("2027-01-31 23:59", "2026", 5, 365, 365),
                ("2027-02-01 00:00", "2027 so far", 7, 32, 365), ("2028-03-01 00:00", "2028 so far", 8, 61, 366),
                ("2029-01-31 23:59", "2028", 8, 366, 366)):
            text, (year, _, days, _, _) = await self.wrapped(day, guild)
            self.assertIn(f"**Wrapped {name}** of <@1>\n💬 {messages} messages", text)
            self.assertEqual((year, len(days), days.count(None)), (int(name[:4]), length, length - came))
            self.assertNotIn(None, days[:came])

    async def test_wrapped_without_anything(self):
        guild = self.wrapped_server(1, 2, counts=[("2026-12-27 12:00", 1, 1, 1, 0), ("2026-12-27 12:00", 2, 0, 0, 9)])
        self.bot.get_cog("Guess").scores(guild.id)[1] = 5
        for day, who, answer in (("2026-12-31 20:00", guild.get_member(2), "📭 Nothing counted for <@2> in 2026."),
                                 ("2027-02-01 12:00", None, "📭 Nothing counted for <@1> in 2027."),
                                 ("2027-02-01 12:00", "server", "📭 Nothing counted in 2027.")):
            self.assertEqual(await self.wrapped(day, guild, who), (answer, None))

    async def test_wrapped_says_when_old_messages_are_missing(self):
        guild = self.wrapped_server(1, counts=[("2026-12-27 12:00", 1, 1, 1, 0)])
        self.assertNotIn("still", (await self.wrapped("2026-12-28 12:00", guild))[0])
        self.bot.get_cog("Stats").read.clear()
        self.assertIn("still reading", (await self.wrapped("2026-12-28 12:00", guild))[0])
        # The next year needs no old messages
        with (db := self.bot.get_cog("Stats").db):
            db.execute("insert into main.activity values (?, 1, ?, 1, 0, 0)", (guild.id, self.hour("2027-05-01 12:00")))
        self.assertNotIn("still", (await self.wrapped("2027-06-01 12:00", guild))[0])

    async def test_wrapped_command(self):
        command, guild = self.bot.get_command("wrapped"), self.server(self.person(1))
        param, ctx = command.params["who"], MagicMock(guild=guild)
        with self.assertRaises(commands.NoPrivateMessage):
            for check in command.checks:
                check(MagicMock(guild=None))
        self.assertEqual(await commands.run_converters(ctx, param.converter, "server", param), "server")
        ctx.guild.get_member = {123456789012345678: (member := MagicMock(discord.Member))}.get
        self.assertIs(await commands.run_converters(ctx, param.converter, "<@123456789012345678>", param), member)
        self.assertTrue(command.cooldown_after_parsing)  # or a mistyped name uses up the turn
        for name in ("wrapped", "badges"):
            cooldown = self.bot.get_command(name)._buckets
            self.assertEqual((cooldown._cooldown.rate, cooldown._cooldown.per, cooldown._type), (1, 15, commands.BucketType.user))

    async def wrapped_check(self, day, *guilds):
        """Run the check for the post of 31 December once"""
        cog = self.bot.get_cog("Wrapped")
        with patch.object(type(self.bot), "guilds", guilds), self.time_is(day):
            await cog.every_five_minutes.coro(cog)

    async def test_wrapped_check_runs_every_five_minutes(self):
        loop, guild = self.bot.get_cog("Wrapped").every_five_minutes, self.wrapped_server(1, counts=[("2026-12-27 12:00", 1, 1, 1, 0)])
        self.assertEqual(loop.minutes, 5)
        with patch.object(type(self.bot), "guilds", [guild]), self.time_is("2026-12-31 18:00"):
            await asyncio.sleep(0.05)
            guild.system_channel.send.assert_not_awaited()  # not before the bot is ready
            self.bot._ready.set()
            for _ in range(500):
                if not guild.system_channel.send.called:
                    await asyncio.sleep(0.01)
        guild.system_channel.send.assert_awaited_once()
        self.assertTrue(loop.is_running())
        self.bot.get_cog("Wrapped").cog_unload()
        await asyncio.sleep(0.01)
        self.assertFalse(loop.is_running())

    async def test_wrapped_is_posted_on_31_december(self):
        guild = self.wrapped_server(1, 2, songs=[(2026, 1, "<@2>", 5)], counts=[
            ("2026-12-27 12:00", 1, 5, 5, 0), ("2026-12-27 12:00", 2, 1, 0, 0), ("2027-05-01 12:00", 2, 1, 0, 0)])
        send, saved = guild.system_channel.send, []
        send.side_effect = lambda *_, **__: saved.append(settings.load("wrapped_posted"))
        for day in ("2026-12-27 18:00", "2026-12-31 17:59"):
            await self.wrapped_check(day, guild)
        send.assert_not_awaited()
        await self.wrapped_check("2026-12-31 18:00", guild)
        send.assert_awaited_once()
        self.assertIn("**Wrapped 2026** of this server\n💬 6 messages", send.call_args.args[0])
        self.assertIn("Most messages: <@1>, 5 messages", send.call_args.args[0])
        self.assertEqual(Image.open(send.call_args.kwargs["file"].fp).width, 1100)
        # Person 1 has three badges, but Discord refuses a list with somebody twice. A title pings nobody.
        self.assertEqual(send.call_args.kwargs["allowed_mentions"].to_dict()["users"], [1])
        self.assertEqual(send.call_args.kwargs["allowed_mentions"].to_dict()["parse"], [])
        for day in ("2026-12-31 18:05", "2027-01-07 17:55", "2027-12-31 17:59"):
            await self.wrapped_check(day, guild)
            await self.restart()
            self.bot.get_cog("Stats").read.add(guild.id)
        send.assert_awaited_once()
        await self.wrapped_check("2027-12-31 18:00", guild)
        self.assertIn("**Wrapped 2027** of this server\n💬 1 message\n", send.call_args.args[0])
        self.assertEqual(saved, [{guild.id: 2026}, {guild.id: 2027}])  # already before sending

    async def test_wrapped_missed_while_the_bot_was_off_is_posted_within_a_week(self):
        for day, posts in (("2027-01-07 17:59", 1), ("2027-01-07 18:00", 0)):
            guild = self.wrapped_server(1, counts=[("2026-12-27 12:00", 1, 1, 1, 0)])
            await self.wrapped_check(day, guild)
            self.assertEqual(guild.system_channel.send.await_count, posts)

    async def test_wrapped_waits_for_a_server_that_is_not_ready(self):
        away, unread, other = (self.wrapped_server(1, counts=[("2026-12-27 12:00", 1, 1, 1, 0)]) for _ in range(3))
        away.unavailable = True
        self.bot.get_cog("Stats").read.discard(unread.id)
        for _ in range(2):
            await self.wrapped_check("2026-12-31 18:00", away, unread, other)
            self.assertEqual([guild.system_channel.send.await_count for guild in (away, unread, other)], [0, 0, 1])
        away.unavailable = False
        self.bot.get_cog("Stats").read.add(unread.id)
        await self.wrapped_check("2027-01-02 12:00", away, unread, other)
        self.assertEqual([guild.system_channel.send.await_count for guild in (away, unread, other)], [1, 1, 1])

    async def test_wrapped_is_not_posted_everywhere(self):
        counts = [("2026-12-27 12:00", 1, 1, 1, 0)]
        off, silent, refused, other = (self.wrapped_server(1, counts=counts) for _ in range(4))
        empty = self.wrapped_server(1, counts=[("2026-12-27 12:00", 1, 0, 0, 5)])
        self.bot.get_cog("Awards").off[off.id] = 1
        silent.system_channel = None
        refused.system_channel.send.side_effect = discord.HTTPException(MagicMock(status=403), "Missing Permissions")
        await self.wrapped_check("2026-12-31 18:00", off, silent, empty, refused, other)
        other.system_channel.send.assert_awaited_once()
        self.assertEqual(settings.load("wrapped_posted"), {guild.id: 2026 for guild in (off, silent, empty, refused, other)})
        refused.system_channel.send.reset_mock()
        self.bot.get_cog("Awards").off.clear()
        await self.wrapped_check("2026-12-31 18:05", off, silent, empty, refused, other)
        for guild in (off, empty, refused):
            guild.system_channel.send.assert_not_awaited()

    async def test_wrapped_is_sent_without_a_failed_picture(self):
        problem = discord.HTTPException(MagicMock(status=403), "Missing Permissions")
        threads = []

        def broken(*_):
            threads.append(threading.current_thread())
            raise OSError("font")

        async def no_files(text, file=None, **_):
            if file:
                raise problem

        for failed in ("profile picture", "drawing", "attaching"):
            guild = self.wrapped_server(1, counts=[("2026-12-27 12:00", 1, 1, 1, 0)])
            ctx, cog = MagicMock(send=AsyncMock(), guild=guild, author=guild.get_member(1)), self.bot.get_cog("Wrapped")
            if failed == "profile picture":
                ctx.author.display_avatar.replace.return_value.read.side_effect = problem
            if failed == "attaching":
                ctx.send.side_effect = guild.system_channel.send.side_effect = no_files
            with patch("cogs.Wrapped.draw", broken) if failed == "drawing" else contextlib.nullcontext():
                with self.time_is("2026-12-31 18:00"):
                    await self.run_command(cog, ctx, "wrapped", None)
                await self.wrapped_check("2026-12-31 18:00", guild)
            for send, pinged in ((ctx.send, False), (guild.system_channel.send, [1])):
                self.assertIn("1 message", send.call_args.args[0])
                self.assertIsNone(send.call_args.kwargs.get("file"))
                self.assertEqual(bool(send.call_args.kwargs["view"]), bool(pinged))  # the button stays
                users = send.call_args.kwargs["allowed_mentions"].users
                self.assertEqual(users and [person.id for person in users], pinged)
        self.assertEqual(len(threads), 2)
        self.assertNotIn(threading.main_thread(), threads)

    async def test_wrapped_picture(self):
        draw, red = sys.modules["cogs.Wrapped"].draw, self.person(1, avatar=(255, 0, 0, 255)).display_avatar.replace().read.return_value
        numbers = [("1,234,567", "messages"), ("123,456", "hours in voice\nsince 27 Dec"), ("366", "days active"), ("Sep", "best month")]

        def shades(year, days):
            """The colour in the middle of each day's square, in the order of the days"""
            picture = Image.open(draw(year, None, days, numbers)).convert("RGB")
            self.assertEqual(picture.size, (1100, 700))
            first = datetime(year, 1, 1).weekday()
            left = (1100 - ((first + len(days) - 1) // 7 * 19 + 16)) // 2
            return [picture.getpixel((left + place // 7 * 19 + 8, 247 + place % 7 * 19)) for place in range(first, first + len(days))]

        found = shades(2027, [*range(100), 5, 5, *[0] * 100, *[None] * 163])
        self.assertEqual(len(set(found[1:100])), 5)
        brightness = [sum(colour) for colour in found[1:100]]
        self.assertEqual(brightness, sorted(brightness))
        self.assertEqual(found[100:102], [found[5]] * 2)
        quiet, coming = found[0], found[-1]
        self.assertEqual(found[102:], [quiet] * 100 + [coming] * 163)
        self.assertEqual(len({quiet, coming, *found}), 7)
        self.assertEqual(shades(2026, [0] * 200 + [3] + [0] * 164)[199:202], [quiet, found[99], quiet])  # one day shines
        # 54 weeks, the most there can be: a leap year that starts on a Sunday
        self.assertEqual(shades(2040, [3] + [0] * 364 + [3])[::365], [found[99]] * 2)
        for face, winners, height in ((red, [], 700), (None, [(red, "Most time in voice")] * 5, 900)):
            picture = Image.open(draw(2028, face, [1] * 366, numbers, winners)).convert("RGB")
            self.assertEqual(picture.size, (1100, height))
            # Nothing reaches the edge, not even with long numbers
            ground = picture.getpixel((0, 0))
            for x in (20, 1080):
                self.assertEqual({picture.getpixel((x, y)) for y in range(460, height)}, {ground})
            self.assertEqual(picture.getpixel((110, 60)) == (255, 0, 0), bool(face))
            self.assertEqual(picture.getpixel((50, 42)), ground)  # round

    def chat_channel(self, guild, number, name, *writers):
        """A channel of the server where the bot (0) and these people may write"""
        may = discord.Permissions(send_messages=True)
        channel = MagicMock(id=number, guild=guild, mention=f"<#{number}>", send=AsyncMock())
        channel.name = name
        channel.permissions_for = lambda member: may if member is guild.me or member.id in writers else discord.Permissions.none()
        self.channels = {**getattr(self, "channels", {}), number: channel}
        return channel

    def private_server(self, *people, writers=(1, 2, 3), **options):
        """A server with a #general, where people can get private messages"""
        guild = self.wrapped_server(*people, **options)
        guild.system_channel, guild.text_channels = self.chat_channel(guild, 77, "general", *writers), []
        for person in people:
            member = guild.get_member(person)
            member.guild, member.send = guild, AsyncMock()
        return guild

    async def press_button(self, post, day, person, channel=None):
        """Click the button under a post of the given day the way discord.py passes it on. In a private message there is
        no server. Returns the interaction."""
        view, sent = post.kwargs["view"], discord.utils.time_snowflake(datetime.fromisoformat(f"{day}+00:00"))
        message = discord.Message(state=self.bot._connection, channel=channel or MagicMock(guild=None), data={
            "id": sent, "author": self.user_data(9), "content": post.args[0], "components": view.to_components(),
            "attachments": [], "embeds": [], "edited_timestamp": None, "type": 0, "pinned": False, "mention_everyone": False,
            "tts": False, "mentions": [], "mention_roles": [], "flags": 0})
        custom_id = view.children[0].custom_id
        click = MagicMock(guild=channel and channel.guild, user=person, client=self.bot, message=message, channel=channel,
                          data={"custom_id": custom_id}, response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock())
        self.bot.get_channel, before = self.channels.get, asyncio.all_tasks()
        with self.assertNoLogs("discord.ui"):  # discord.py only logs errors in a click
            self.bot._connection._view_store.dispatch_view(2, custom_id, click)
            clicks = asyncio.all_tasks() - before
            self.assertEqual(len(clicks), 1)
            await asyncio.gather(*clicks)
        return click

    def told(self, click):
        """What only the person who clicked sees"""
        (said,) = click.followup.send.await_args_list + click.response.send_message.await_args_list
        self.assertTrue(said.kwargs["ephemeral"])
        return said.args[0]

    async def test_button_sends_your_wrapped_as_a_private_message(self):
        guild = self.private_server(1, 2, counts=[("2026-12-27 12:00", 1, 5, 5, 0), ("2026-12-27 12:00", 2, 3, 0, 0)])
        general, member = guild.system_channel, guild.get_member(2)
        await self.wrapped_check("2026-12-31 18:00", guild)
        post, = general.send.await_args_list
        self.assertIsNone(post.kwargs["view"].timeout)
        await self.restart()
        with self.time_is("2027-02-05 12:00"):  # the post is about 2026, also when somebody clicks later
            click = await self.press_button(post, "2026-12-31 18:00", member, general)
            again = await self.press_button(post, "2026-12-31 18:00", member, general)
        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)  # drawing takes longer than a click may
        self.assertIn("Sent", self.told(click))
        self.assertIn("⏳", self.told(again))
        member.send.assert_awaited_once()
        text, options = member.send.call_args.args[0], member.send.call_args.kwargs
        self.assertIn("**Wrapped 2026** of <@2>\n💬 3 messages, 2nd of 2\n", text)
        self.assertIn("forward this message", text)
        self.assertEqual(Image.open(options["file"].fp).size, (1100, 700))
        self.assertEqual(options["view"].children[0].item.label, "Share in #general")
        self.assertEqual(options["view"].children[0].custom_id, "wrapped:share:77:2026")
        guild.get_member(1).send.assert_not_awaited()  # nobody gets a message without asking
        general.send.assert_awaited_once()
        self.assertIn("Sent", self.told(await self.press_button(post, "2026-12-31 18:00", guild.get_member(1), general)))
        cooldown = self.bot.get_cog("Wrapped").clicks._cooldown
        self.assertEqual((cooldown.rate, cooldown.per), (1, 15))

    async def test_wrapped_dm_command(self):
        guild = self.private_server(1, 2, counts=[("2026-12-27 12:00", 1, 5, 5, 0)])
        for person, answer in ((1, "Sent"), (2, "📭 Nothing counted for <@2> in 2026.")):
            ctx = MagicMock(send=AsyncMock(), guild=guild, author=guild.get_member(person), channel=guild.system_channel)
            with self.time_is("2026-12-31 20:00"):
                self.assertIn(answer, await self.run_command(self.bot.get_cog("Wrapped"), ctx, "wrapped", "dm"))
            self.assertIs(ctx.send.call_args.kwargs["allowed_mentions"].users, False)
            self.assertEqual(ctx.author.send.await_count, person == 1)
        param = self.bot.get_command("wrapped").params["who"]
        self.assertEqual(await commands.run_converters(MagicMock(), param.converter, "dm", param), "dm")

    async def test_only_the_wrapped_of_a_server_has_the_button(self):
        guild = self.private_server(1, counts=[("2026-12-27 12:00", 1, 5, 5, 0)])
        for who, button in (("server", "wrapped:mine"), (None, None)):
            ctx = MagicMock(send=AsyncMock(), guild=guild, author=guild.get_member(1))
            with self.time_is("2026-12-31 20:00"):
                await self.run_command(self.bot.get_cog("Wrapped"), ctx, "wrapped", who)
            view = ctx.send.call_args.kwargs["view"]
            self.assertEqual(view and view.children[0].custom_id, button)

    async def test_somebody_who_takes_no_private_messages(self):
        guild = self.private_server(1, counts=[("2026-12-27 12:00", 1, 5, 5, 0)])
        member, ctx = guild.get_member(1), MagicMock(send=AsyncMock(), guild=guild, channel=guild.system_channel)
        ctx.author, member.send.side_effect = member, discord.Forbidden(MagicMock(status=403), "Cannot send messages to this user")
        with self.time_is("2026-12-31 20:00"):
            await self.run_command(self.bot.get_cog("Wrapped"), ctx, "wrapped", "server")
            answer = self.told(await self.press_button(ctx.send.call_args, "2026-12-31 20:00", member, guild.system_channel))
            self.assertIn("Privacy Settings", answer)
            self.assertEqual(await self.run_command(self.bot.get_cog("Wrapped"), ctx, "wrapped", "dm"), answer)
            for problem in (discord.HTTPException(MagicMock(status=503), ""), OSError("no connection")):
                member.send.side_effect = problem
                answer = await self.run_command(self.bot.get_cog("Wrapped"), ctx, "wrapped", "dm")
                self.assertIn("❌", answer)
                self.assertNotIn("Privacy", answer)

    async def private_wrapped(self, guild, here=None):
        """Person 1 gets their year as a private message"""
        cog, member = self.bot.get_cog("Wrapped"), guild.get_member(1)
        ctx = MagicMock(send=AsyncMock(), guild=guild, author=member, channel=here or guild.system_channel)
        with self.time_is("2026-12-31 20:00"):
            await self.run_command(cog, ctx, "wrapped", "dm")
        return member.send.call_args

    async def test_share_a_private_wrapped(self):
        guild = self.private_server(1, 2, counts=[("2026-12-27 12:00", 1, 5, 5, 0), ("2027-02-01 12:00", 1, 9, 9, 0)])
        post, general = await self.private_wrapped(guild), guild.system_channel
        general.send.assert_not_awaited()  # only when they want to
        await self.restart()
        with self.time_is("2027-02-05 12:00"):
            clicks = [await self.press_button(post, "2026-12-31 20:00", guild.get_member(1)) for _ in range(2)]
        general.send.assert_awaited_once()  # two quick clicks, one post
        text, options = general.send.call_args.args[0], general.send.call_args.kwargs
        self.assertIn("**Wrapped 2026** of <@1>\n💬 5 messages", text)
        self.assertNotIn("forward", text)
        self.assertIsNone(options["view"])
        self.assertEqual(options["allowed_mentions"].to_dict()["parse"], [])
        self.assertIs(options["allowed_mentions"].users, False)
        self.assertEqual(Image.open(options["file"].fp).size, (1100, 700))
        clicks[0].response.defer.assert_awaited_once_with()
        clicks[0].edit_original_response.assert_awaited_once_with(view=None)
        self.assertIn("Shared in <#77>", self.told(clicks[0]))
        clicks[1].response.defer.assert_awaited_once_with()
        clicks[1].followup.send.assert_not_awaited()

    async def test_share_is_refused(self):
        guild = self.private_server(1, counts=[("2026-12-27 12:00", 1, 5, 5, 0)])
        post, general, member = await self.private_wrapped(guild), guild.system_channel, guild.get_member(1)
        people, allowed = guild.get_member, general.permissions_for

        async def refused():
            with self.time_is("2026-12-31 20:05"):
                click = await self.press_button(post, "2026-12-31 20:00", member)
            self.assertIn("❌", self.told(click))
            click.edit_original_response.assert_not_awaited()  # the button stays

        guild.get_member = {}.get  # has left the server
        await refused()
        guild.get_member, general.permissions_for = people, lambda member: discord.Permissions.none()
        await refused()
        del self.channels[77]
        await refused()
        self.channels[77], general.permissions_for = general, allowed
        general.send.assert_not_awaited()
        for problem in (discord.Forbidden(MagicMock(status=403), "Missing Permissions"), OSError("no connection")):
            general.send.side_effect = problem
            await refused()
        general.send.side_effect = None
        with self.time_is("2026-12-31 20:05"):  # and works once the problem is gone
            self.assertIn("Shared", self.told(await self.press_button(post, "2026-12-31 20:00", member)))

    async def test_share_goes_where_both_may_write(self):
        guild = self.private_server(1, counts=[("2026-12-27 12:00", 1, 5, 5, 0)])
        guild.text_channels, chat = [], self.chat_channel(guild, 88, "παρέα" * 20, 1)
        self.assertEqual((await self.private_wrapped(guild, chat)).kwargs["view"].children[0].item.label, "Share in #general")
        # The bot posts where only it may write
        welcome = guild.system_channel = self.chat_channel(guild, 78, "welcome")
        guild.text_channels = [welcome, self.chat_channel(guild, 79, "rules"), self.chat_channel(guild, 80, "talk", 1),
                               self.chat_channel(guild, 81, "games", 1)]
        self.assertEqual((await self.private_wrapped(guild)).kwargs["view"].children[0].item.label, "Share in #talk")
        guild.text_channels = []
        post = await self.private_wrapped(guild, chat)
        self.assertEqual(post.kwargs["view"].children[0].item.label, ("Share in #" + "παρέα" * 20)[:80])  # as long as Discord allows
        with self.time_is("2026-12-31 20:05"):
            self.assertIn("<#88>", self.told(await self.press_button(post, "2026-12-31 20:00", guild.get_member(1))))
        chat.send.assert_awaited_once()
        chat.permissions_for = lambda member: discord.Permissions(send_messages=member is not guild.me)
        self.assertIsNone((await self.private_wrapped(guild, chat)).kwargs["view"])
        guild.system_channel = None
        thread = MagicMock(discord.Thread, id=99)
        thread.name, thread.permissions_for = "x", lambda member: discord.Permissions(send_messages_in_threads=True)
        self.assertEqual((await self.private_wrapped(guild, thread)).kwargs["view"].children[0].item.label, "Share in #x")
        thread.permissions_for = lambda member: discord.Permissions(send_messages=True)
        self.assertIsNone((await self.private_wrapped(guild, thread)).kwargs["view"])

    async def test_badges_command(self):
        guild = self.wrapped_server(1, 2, counts=[
            ("2026-12-01 11:00", 2, 99, 0, 0), ("2026-12-01 12:00", 1, 5, 0, 0), ("2026-12-30 12:00", 2, 1, 65, 0)],
            old=[("2026-12-01 13:00", 2, 99, 0, 0)])
        ctx = MagicMock(send=AsyncMock(), guild=guild)

        async def badges(day):
            with self.time_is(day):
                return await self.run_command(self.bot.get_cog("Wrapped"), ctx, "badges")

        self.assertEqual((await badges("2026-12-31 12:30")).split("\n"), [
            "🏅 **Badges of the last month**", "💬 Most messages: <@1>, 5 messages", "🎙️ Most time in voice: <@2>, 1 h 5 min",
            "📆 Most days active: <@1>, 1 day"])
        self.assertIs(ctx.send.call_args.kwargs["allowed_mentions"].users, False)
        self.assertIn("\n-# Counted since 1 December", await badges("2026-12-31 10:59"))
        self.assertIn("Nothing", await badges("2027-03-01 12:00"))
        with self.assertRaises(commands.NoPrivateMessage):
            for check in self.bot.get_command("badges").checks:
                check(MagicMock(guild=None))

    @staticmethod
    def user_data(number):
        return {"id": str(number), "username": f"user{number}", "discriminator": "0", "avatar": None}

    def event_server(self, start, *people, interested=(), guild_id=None):
        """A real server of discord.py with a channel and an event, made from what Discord sends"""
        guild_id = guild_id or next(guild_ids)
        self.bot._connection._add_guild_from_data({
            "id": guild_id, "name": "Παρέα", "unavailable": False, "roles": [],
            "channels": [{"id": guild_id * 1000, "type": 0, "name": "general", "position": 0, "permission_overwrites": []}],
            "members": [{"user": self.user_data(person), "roles": [], "joined_at": None, "flags": 0} for person in people],
            "guild_scheduled_events": [self.event_data(guild_id, start)]})
        self.interested = {**getattr(self, "interested", {}), guild_id: sorted(interested)}
        self.bot.http.request, guild = self.discord_answers, self.bot.get_guild(guild_id)
        return guild, guild.scheduled_events[0], guild.text_channels[0]

    @staticmethod
    def event_data(guild_id, start, status=1):
        return {"id": guild_id * 1000 + 1, "guild_id": guild_id, "name": "Βραδιά ταινίας @everyone", "status": status,
                "scheduled_start_time": f"{start}+00:00", "privacy_level": 2, "entity_type": 3, "channel_id": None,
                "entity_metadata": {"location": "Cinema"}}

    async def discord_answers(self, route, params=None, json=None):
        if route.path.endswith("/users"):
            people = [person for person in self.interested[route.guild_id] if person < params.get("before", 2 ** 64)]
            return [{"user": self.user_data(person)} for person in people[:params["limit"]]]
        self.assertEqual((route.method, route.path), ("POST", "/channels/{channel_id}/messages"))
        self.posts = [*getattr(self, "posts", []), (route.channel_id, json["content"], json["allowed_mentions"])]
        if route.channel_id == getattr(self, "refused", None):
            raise discord.Forbidden(MagicMock(status=403), "Missing Access")
        return {"id": "1", "channel_id": route.channel_id, "author": self.user_data(1), "content": "", "attachments": [],
                "timestamp": "2026-12-21T12:00:00+00:00", "edited_timestamp": None, "tts": False, "embeds": [],
                "mention_everyone": False, "mentions": [], "mention_roles": [], "pinned": False, "type": 0}

    async def events_minute(self, day, minutes=1):
        """Run the check of the reminders. Returns the posts since the last time."""
        cog, self.posts = self.bot.get_cog("Events"), []
        cog.every_minute.cancel()
        for minute in range(minutes):
            now = datetime.fromisoformat(f"{day}Z") + timedelta(minutes=minute)
            with patch("cogs.Events.discord.utils.utcnow", return_value=now):
                await cog.every_minute.coro(cog)
        return self.posts

    async def remind(self, event, channel, day="2026-12-21 12:00"):
        with patch("cogs.Events.discord.utils.utcnow", return_value=datetime.fromisoformat(f"{day}Z")):
            return self.bot.get_cog("Events").remind(event, channel)

    async def test_reminders_are_checked_every_minute(self):
        loop = self.bot.get_cog("Events").every_minute
        self.assertTrue(loop.is_running())
        self.assertEqual(loop.minutes, 1)
        self.bot.get_cog("Events").cog_unload()
        await asyncio.sleep(0.01)
        self.assertFalse(loop.is_running())

    async def test_reminder_an_hour_before_an_event(self):
        servers = [self.event_server(f"2026-12-22T{hour}:00:00", 5, 6, 8, interested=(5, 6, 7)) for hour in (20, 21)]
        for guild, event, channel in servers:
            self.assertFalse(self.bot.get_cog("Events").has_reminder(event.id))
            self.assertEqual(await self.remind(event, channel), "")
        await self.restart()
        cog = self.bot.get_cog("Events")
        guild, event, channel = servers[0]
        self.assertTrue(cog.has_reminder(event.id))
        self.assertEqual(await self.events_minute("2026-12-22 18:59"), [])  # not logged in yet
        for hour, (guild, *_) in zip((20, 21), servers):
            self.event_server(f"2026-12-22T{hour}:00:00", 5, 6, 8, interested=(5, 6, 7), guild_id=guild.id)
        self.assertEqual(await self.events_minute("2026-12-22 18:59"), [])
        (where, text, mentions), = await self.events_minute("2026-12-22 19:00", minutes=59)
        self.assertEqual(where, channel.id)
        for part in ("Βραδιά ταινίας", event.url, f"<t:{int(event.start_time.timestamp())}:R>", "<@5> <@6>"):
            self.assertIn(part, text)
        self.assertNotIn("<@7>", text)  # has left the server
        self.assertEqual((mentions["parse"], mentions["users"]), ([], [5, 6]))
        self.assertFalse(cog.has_reminder(event.id))
        self.assertEqual(settings.load("reminders"), {servers[1][1].id: servers[1][2].id})

    async def test_reminder_follows_an_event_that_is_moved(self):
        guild, event, channel = self.event_server("2026-12-22T20:00:00")
        await self.remind(event, channel)
        tell = self.bot._connection.parsers["GUILD_SCHEDULED_EVENT_UPDATE"]
        tell(self.event_data(guild.id, "2026-12-23T20:00:00"))
        self.assertEqual(await self.events_minute("2026-12-22 19:30"), [])
        tell(self.event_data(guild.id, "2026-12-22T20:00:00"))
        self.assertEqual(len(await self.events_minute("2026-12-22 19:31")), 1)
        tell(self.event_data(guild.id, "2026-12-23T20:00:00"))
        self.assertEqual(await self.events_minute("2026-12-23 19:30"), [])  # only once

    async def test_no_reminder_for_an_event_that_is_over_or_cancelled(self):
        for what, day in (("running", "2026-12-22 19:30"), ("finished", "2026-12-21 13:00"), ("cancelled", "2026-12-21 13:00"),
                          ("deleted", "2026-12-21 13:00"), ("missed", "2026-12-22 20:00")):
            guild, event, channel = self.event_server("2026-12-22T20:00:00")
            await self.remind(event, channel)
            if status := {"running": 2, "finished": 3, "cancelled": 4}.get(what):
                self.bot._connection.parsers["GUILD_SCHEDULED_EVENT_UPDATE"](
                    self.event_data(guild.id, "2026-12-22T20:00:00", status))
            if what == "deleted":
                self.bot._connection.parsers["GUILD_SCHEDULED_EVENT_DELETE"](self.event_data(guild.id, "2026-12-22T20:00:00"))
            with self.subTest(what):
                self.assertEqual(await self.events_minute(day), [])
                self.assertFalse(self.bot.get_cog("Events").has_reminder(event.id))
                self.assertEqual(settings.load("reminders"), {})

    async def test_reminder_waits_for_an_unavailable_server(self):
        guild, event, channel = self.event_server("2026-12-22T20:00:00")
        state = self.bot._connection
        await self.remind(event, channel)
        state.parsers["GUILD_DELETE"]({"id": guild.id, "unavailable": True})
        self.assertEqual(await self.events_minute("2026-12-22 19:10"), [])
        # After a new login every server is empty until Discord sends it
        state.parsers["READY"]({"user": self.user_data(1), "application": {"id": 1, "flags": 0},
                                "guilds": [{"id": guild.id, "unavailable": True}, {"id": 999, "unavailable": True}]})
        state._ready_task.cancel()
        self.event_server("2026-12-22T21:00:00", guild_id=999)
        self.assertEqual(await self.events_minute("2026-12-22 19:11"), [])
        self.assertTrue(self.bot.get_cog("Events").has_reminder(event.id))
        self.event_server("2026-12-22T20:00:00", guild_id=guild.id)
        self.assertEqual(len(await self.events_minute("2026-12-22 19:12")), 1)

    async def test_reminder_of_a_new_event_that_discord_did_not_tell_yet(self):
        guild, event, channel = self.event_server("2026-12-22T20:00:00")
        made = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
        event = NS(id=discord.utils.time_snowflake(made), start_time=event.start_time)
        await self.remind(event, channel)
        await self.events_minute("2026-12-21 12:01")
        self.assertTrue(self.bot.get_cog("Events").has_reminder(event.id))
        await self.events_minute("2026-12-21 13:01")
        self.assertFalse(self.bot.get_cog("Events").has_reminder(event.id))

    async def test_refused_reminder_is_not_tried_every_minute(self):
        servers = [self.event_server("2026-12-22T20:00:00", 5, interested=[5]) for _ in range(3)]
        for guild, event, channel in servers:
            await self.remind(event, channel)
        self.refused = servers[0][2].id
        servers[1][0]._channels.clear()  # its channel was deleted
        with patch.object(self.bot, "fetch_channel", AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Channel"))):
            posts = await self.events_minute("2026-12-22 19:00", minutes=3)
        self.assertEqual([where for where, *_ in posts], [servers[0][2].id, servers[2][2].id])

    async def test_reminder_that_is_removed_while_another_one_is_posted(self):
        first, second = (self.event_server("2026-12-22T20:00:00") for _ in range(2))
        for guild, event, channel in (first, second):
            await self.remind(event, channel)
        sent = AsyncMock(side_effect=lambda *_, **__: self.bot.get_cog("Events").remind(second[1], None))
        with patch.object(type(first[2]), "send", sent), patch.object(self.bot, "fetch_channel", AsyncMock()) as fetched:
            await self.events_minute("2026-12-22 19:00")
        sent.assert_awaited_once()
        fetched.assert_not_awaited()
        self.assertEqual(settings.load("reminders"), {})

    async def test_reminder_for_two_hundred_people_fits_in_a_message(self):
        people = range(10 ** 18, 10 ** 18 + 200)
        guild, event, channel = self.event_server("2026-12-22T20:00:00", *people, interested=people)
        await self.remind(event, channel)
        (_, text, mentions), = await self.events_minute("2026-12-22 19:00")
        self.assertLessEqual(len(text), 2000)
        names = [f"<@{person}>" for person in people]
        shown = text.splitlines()[-1].split()
        self.assertGreater(len(shown), 75)
        self.assertEqual(shown, names[:len(shown)])
        self.assertLessEqual(len(mentions["users"]), 100)  # Discord refuses more
        self.assertLessEqual({f"<@{person}>" for person in mentions["users"][:len(shown)]}, set(names))

    async def test_no_reminder_within_the_hour_and_none_after_changing_your_mind(self):
        guild, event, channel = self.event_server("2026-12-22T20:00:00")
        cog = self.bot.get_cog("Events")
        for refused in ((channel, "2026-12-22 19:00"), (None, "2026-12-21 12:00")):
            self.assertEqual(await self.remind(event, channel), "")
            answer = await self.remind(event, *refused)
            self.assertEqual("hour" in answer, bool(refused[0]))
            self.assertFalse(cog.has_reminder(event.id))
            self.assertEqual(settings.load("reminders"), {})
        with patch("pathlib.Path.write_text", side_effect=OSError("disk")):
            self.assertIn("until the bot restarts", await self.remind(event, channel))
        self.assertTrue(cog.has_reminder(event.id))
    PASSWORD = "Σουσάμι άνοιξε 7"
    BOT, NIKOS, MARIA, ROBOT, STRANGER = (9 * 10**17 + i for i in range(5))

    def page_server(self, name, *people):
        """A server as discord.py makes it from Discord's data. The bot may do everything there, without being administrator."""
        number = 10**18 + 100 * next(guild_ids)

        def channel(offset, kind, title, **deny):
            deny = [{"id": str(number), "type": 0, "allow": "0", "deny": str(discord.Permissions(**deny).value)}]
            return {"id": str(number + offset), "type": kind, "name": title, "position": offset, "permission_overwrites": deny,
                    "bitrate": 64000, "user_limit": 0}

        def role(offset, title):
            return {"id": str(number + offset), "name": title, "permissions": "0", "position": offset, "color": 0,
                    "colors": {"primary_color": 0, "secondary_color": None, "tertiary_color": None},
                    "hoist": False, "managed": False, "mentionable": False}

        voices = {self.NIKOS: 1, self.MARIA: 3, self.ROBOT: 2}
        silent = dict.fromkeys(("deaf", "mute", "self_deaf", "self_mute", "self_video", "suppress"), False)
        guild = discord.Guild(state=self.bot._connection, data={
            "id": str(number), "name": name, "afk_channel_id": str(number + 3),
            "roles": [role(0, "@everyone"), role(20, "Bot"), role(21, "Κιθάρα"), role(22, "Gamer")],
            "channels": [channel(1, 2, "Σαλόνι"), channel(2, 2, "Kitchen", connect=True), channel(3, 2, "Away"),
                         channel(4, 13, "Stage"),
                         channel(11, 0, "general"), channel(12, 0, "secret", view_channel=True),
                         channel(13, 0, "rules", send_messages=True),
                         channel(14, 0, "quiet", send_polls=True, mention_everyone=True, read_message_history=True)],
            "members": [{"user": self.page_user(person), "joined_at": "2024-05-01T10:00:00+00:00", "deaf": False, "mute": False,
                         "flags": 0,
                         "roles": [str(number + offset) for offset in ((20,) if person == self.BOT else (21, 22))]}
                        for person in (self.BOT, *people)],
            "voice_states": [{"user_id": str(person), "channel_id": str(number + voices[person]), "session_id": "x", **silent}
                             for person in people if person in voices]})
        self.bot._connection._add_guild(guild)
        self.allow(guild)
        return guild

    def page_user(self, person):
        name = {self.BOT: "Βοηθός", self.NIKOS: "Νίκος", self.MARIA: "maria", self.ROBOT: "Robot",
                self.STRANGER: "Stranger"}[person]
        return {"id": str(person), "username": f"user{person}", "global_name": name, "discriminator": "0", "avatar": None,
                "bot": person in (self.BOT, self.ROBOT)}

    @staticmethod
    def allow(guild, **changes):
        """Give the role of the bot every permission except administrator and these given as False"""
        permissions = discord.Permissions.all()
        permissions.update(administrator=False, **changes)
        guild.get_role(guild.id + 20)._permissions = permissions.value

    async def new_dashboard(self, password=PASSWORD):
        with patch.dict("os.environ", {} if password is None else {"DASHBOARD_PASSWORD": password}), patch("threading.Thread"):
            if password is None:
                os.environ.pop("DASHBOARD_PASSWORD", None)
            await self.bot.reload_extension("cogs.Dashboard")
        self.browser = self.new_browser()

    def new_browser(self):
        return self.bot.get_cog("Dashboard").flask_app.test_client()

    async def dashboard(self):
        """The web page of a bot in two servers, with somebody who is logged in. Only Discord's side is not real."""
        self.bot.loop, self.bot._ready, self.log = asyncio.get_running_loop(), asyncio.Event(), []
        self.bot._ready.set()
        patcher = patch("builtins.print", lambda *texts, **options: self.log.append(" ".join(map(str, texts))))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bot._connection.user = discord.ClientUser(state=self.bot._connection, data=self.page_user(self.BOT))
        self.now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        self.fake_discord()
        await self.new_dashboard()
        guild = self.page_server("Παρέα", self.NIKOS, self.MARIA, self.ROBOT)
        other = self.page_server("another", self.STRANGER)
        self.assertEqual(await self.web("/login", {"password": self.PASSWORD}), (200, {}))
        return guild, other

    def fake_discord(self):
        """Discord's side: the scheduled events are in self.planned, and every request that changes something in self.sent"""
        self.sent, self.planned, self.lists, self.refusals, http = [], {}, 0, {}, self.bot.http

        def refuse(name):
            if name in self.refusals:
                raise self.refusals[name]

        async def get_scheduled_events(guild_id, with_counts):
            self.lists += 1
            refuse("list")
            return [event if with_counts else {**event, "user_count": 0}
                    for event in self.planned.values() if event["guild_id"] == str(guild_id)]

        async def get_scheduled_event(guild_id, event_id, with_counts):
            if str(event_id) not in self.planned:
                raise discord.NotFound(NS(status=404, reason="no"), {"code": 10070, "message": "Unknown Guild Scheduled Event"})
            return self.planned[str(event_id)]

        async def create_guild_scheduled_event(guild_id, *, reason, **payload):
            refuse("event")
            self.sent.append(payload)
            return self.planned[str(self.plan(guild_id, **payload))]

        async def edit_scheduled_event(guild_id, event_id, *, reason, **payload):
            refuse("event")
            self.sent.append(payload)
            return self.planned[str(event_id)] | payload

        async def get_scheduled_event_users(guild_id, event_id, limit, with_member, before=None, after=None):
            self.assertEqual(guild_id, int(self.planned[str(event_id)]["guild_id"]))
            self.assertEqual(limit, 100)  # as many as there are, not the number from a minute ago
            return [{"user": self.page_user(person)} for person in (self.STRANGER, self.NIKOS)]

        async def send_message(channel_id, *, params):
            refuse("message")
            self.sent.append((channel_id, params.payload))
            return {"id": "1", "type": 0, "content": "", "author": self.page_user(self.BOT), "attachments": [], "embeds": [],
                    "tts": False,
                    "edited_timestamp": None, "pinned": False, "mention_everyone": False, "mentions": [], "mention_roles": []}

        for fake in (get_scheduled_events, get_scheduled_event, create_guild_scheduled_event, edit_scheduled_event,
                     get_scheduled_event_users, send_message):
            setattr(http, fake.__name__, fake)

    def plan(self, guild_id, hours=24, **data):
        """An event that is already in Discord, by default in the first voice channel tomorrow. Returns its id."""
        number = 5 * 10**17 + next(guild_ids)
        data = {"id": str(number), "guild_id": str(guild_id), "channel_id": str(guild_id + 1), "creator_id": str(self.BOT),
                "name": "Movie night", "description": None, "scheduled_start_time": self.at(hours), "scheduled_end_time": None,
                "privacy_level": 2, "status": 1, "entity_type": 2, "entity_id": None, "entity_metadata": None,
                "user_count": 3} | data
        self.planned[str(number)] = data
        # What discord.py keeps has no numbers of people
        kept = {key: value for key, value in data.items() if key != "user_count"}
        self.bot._connection.parse_guild_scheduled_event_create(kept)
        return number

    def at(self, hours):
        """A time as the page sends it, so many hours from now"""
        return (self.now + timedelta(hours=hours)).isoformat().replace("+00:00", ".000Z")

    async def press(self, guild, path, **body):
        """Use the page: (status, message, state)"""
        status, answer = await self.web(f"/api/servers/{guild.id}/{path}", body)
        self.assertEqual("server" in answer, status == 200)
        return status, answer["message"], answer.get("server")

    def evening(self, **changes):
        """What the page sends for a new event"""
        return {"name": "Βραδιά ταινίας", "description": "", "start": self.at(24), "end": None, "channel": None,
                "location": None,
                "announce": None, "remind": False} | changes

    async def web(self, path, body=None, browser=None, **options):
        """What the page gets for a GET, or for a POST when there is a body: (status, answer)"""
        browser = browser or self.browser
        if body is not None:
            options = {"json": body, "method": "POST"} | options
        answer = await asyncio.to_thread(browser.open, path, **options)
        self.headers = answer.headers
        self.assertIn("default-src 'none'; script-src 'self'; style-src 'self';", answer.headers["Content-Security-Policy"])
        if answer.status_code >= 400:
            self.assertEqual(list(answer.get_json()), ["message"])
        return answer.status_code, answer.get_json(silent=True)

    async def test_page_needs_a_login(self):
        guild, other = await self.dashboard()
        old = self.browser
        self.assertEqual(await self.web("/api/servers"),
                         (200, [{"id": str(other.id), "name": "another"}, {"id": str(guild.id), "name": "Παρέα"}]))
        await self.new_dashboard()  # as after a restart
        forged = self.new_browser()
        forged.set_cookie("session", "eyJ1c2VyIjp0cnVlfQ.aU8AAA.AAAAAAAAAAAAAAAAAAAAAAAAAAA")
        old_cookie = self.new_browser()
        old_cookie.set_cookie("session", old.get_cookie("session").value)
        rules, checked = self.bot.get_cog("Dashboard").flask_app.url_map, 0
        for rule in rules.iter_rules():
            if rule.endpoint in ("home", "login", "logout", "static"):
                continue
            path = re.sub(r"<any\((\w+)[^>]*>", r"\1", rule.rule)
            path = path.replace("<guild_id>", str(guild.id)).replace("<member_id>", str(self.NIKOS))
            for browser in (self.new_browser(), forged, old_cookie):
                self.assertEqual((await self.web(path, {} if "POST" in rule.methods else None, browser))[0], 401, path)
            checked += 1
        self.assertGreater(checked, 5)
        self.assertEqual((await self.web("/api/nonsense"))[0], 404)

    async def test_page_password(self):
        await self.dashboard()
        await self.new_dashboard()
        for wrong in ("", "Σουσάμι άνοιξε", self.PASSWORD + " ", self.PASSWORD.upper(), None, True, 7, [self.PASSWORD], {},
                      "\ud800"):
            self.bot.get_cog("Dashboard").wrong.clear()
            self.assertEqual(await self.web("/login", {"password": wrong}), (403, {"message": "Wrong password."}), repr(wrong))
            self.assertEqual((await self.web("/api/servers"))[0], 401)
        self.assertEqual((await self.web("/login", {}))[0], 403)
        self.assertEqual(await self.web("/login", {"password": self.PASSWORD}), (200, {}))
        self.assertEqual((await self.web("/api/servers"))[0], 200)
        self.assertEqual(await self.web("/logout", {}), (200, {}))
        self.assertEqual((await self.web("/api/servers"))[0], 401)
        self.assertNotIn("Σουσάμι", str(self.log))

    async def test_page_without_a_long_password_lets_nobody_in(self):
        await self.dashboard()
        for password in (None, "", " " * 11, "elevenchars", "ω" * 11):
            await self.new_dashboard(password)
            for typed in (password, "", None):
                status, answer = await self.web("/login", {"password": typed})
                self.assertEqual(status, 403, repr(password))
                self.assertRegex(answer["message"], "DASHBOARD_PASSWORD.*12.*restart")
            self.assertEqual((await self.web("/api/servers"))[0], 401)
        await self.new_dashboard("twelve chars")
        self.assertEqual((await self.web("/login", {"password": "twelve chars"}))[0], 200)

    async def try_password(self, address, password="wrong", later=0, **options):
        """Log in through the proxy, which adds the real address at the end"""
        with patch("cogs.Dashboard.time.time", return_value=datetime.now().timestamp() + later):
            status, answer = await self.web("/login", {"password": password}, self.new_browser(),
                                            headers={"X-Forwarded-For": address}, **options)
        return status, answer.get("message")

    async def test_page_slows_down_guessing_from_one_address(self):
        await self.dashboard()
        for forged in range(5):
            self.assertEqual((await self.try_password(f"10.0.0.{forged}, 1.2.3.4"))[0], 403)
        self.assertIn("1.2.3.4", self.log[-1])
        for password in ("wrong", self.PASSWORD):
            status, message = await self.try_password("9.9.9.9, 1.2.3.4", password, later=10 * 60)
            self.assertEqual(status, 429)
            self.assertRegex(message, r"\b5 min")
        self.assertEqual((await self.try_password('"x, 1.2.3.4'))[0], 429)  # a quotation mark does not hide the address
        self.assertEqual((await self.try_password("1.2.3.5", self.PASSWORD))[0], 200)
        self.assertEqual((await self.try_password("1.2.3.4", self.PASSWORD, later=15 * 60 + 1))[0], 200)

    async def test_page_slows_down_guessing_from_everywhere(self):
        await self.dashboard()
        for number in range(100):
            self.assertEqual((await self.try_password(f"{number} " + "x" * 900))[0], 403)
        for number in range(3):
            self.assertEqual((await self.try_password(f"1.2.3.{number}", self.PASSWORD))[0], 429)
        self.assertEqual((await self.web("/api/servers"))[0], 200)
        self.assertLessEqual(len(self.bot.get_cog("Dashboard").wrong), 100)
        self.assertLess(max(map(len, self.log)), 200)
        self.assertEqual((await self.try_password("1.2.3.4", self.PASSWORD, later=15 * 60 + 1))[0], 200)
        await self.try_password("1.2.3.4", later=15 * 60 + 1)
        self.assertEqual(len(self.bot.get_cog("Dashboard").wrong), 1)

    async def test_page_cookie(self):
        await self.dashboard()
        for scheme, secure in (("https", True), ("http", False)):
            browser = self.new_browser()
            await self.web("/login", {"password": self.PASSWORD}, browser, headers={"X-Forwarded-Proto": scheme})
            cookie = self.headers["Set-Cookie"]
            self.assertIn("HttpOnly", cookie)
            self.assertIn("SameSite=Lax", cookie)
            self.assertEqual("Secure" in cookie, secure)
        for days, status in ((6.9, 200), (7.1, 401)):
            with patch("cogs.Dashboard.time.time", return_value=datetime.now().timestamp() + days * 24 * 60 * 60):
                self.assertEqual((await self.web("/api/servers"))[0], status)
                self.assertNotIn("Set-Cookie", self.headers)

    async def test_page_log_out_or_a_new_login_ends_a_copied_cookie_too(self):
        await self.dashboard()
        copied, other_login = self.new_browser(), self.new_browser()
        await self.web("/login", {"password": self.PASSWORD}, other_login)
        for path, body in (("/logout", {}), ("/login", {"password": self.PASSWORD})):
            copied.set_cookie("session", self.browser.get_cookie("session").value)
            self.assertEqual((await self.web("/api/servers", browser=copied))[0], 200)
            self.assertEqual(await self.web(path, body), (200, {}))
            self.assertEqual((await self.web("/api/servers", browser=copied))[0], 401)
            self.assertIn('data-in="no"', (await asyncio.to_thread(copied.get, "/")).text)
            await self.web("/login", {"password": self.PASSWORD})
        self.assertEqual((await self.web("/api/servers", browser=other_login))[0], 200)
        self.assertEqual((await self.web("/logout", {}, copied))[0], 200)  # twice is no error

    async def test_page_takes_only_json(self):
        await self.dashboard()
        password = {"password": self.PASSWORD}
        for options, status in (({"data": password}, 415), ({"data": '{"password": 1}', "content_type": "text/plain"}, 415),
                                ({"data": "{"}, 400), ({"json": [password]}, 400), ({"data": "null"}, 400),
                                ({"data": "[" * 19_000}, 400),
                                ({"json": {"password": "x" * 20_000}}, 413)):
            if isinstance(options.get("data"), str):
                options = {"content_type": "application/json"} | options
            for path in ("/login", "/logout"):
                self.assertEqual((await self.web(path, method="POST", **options))[0], status, str(options)[:60])
        self.assertEqual((await self.web("/api/servers"))[0], 200)
        self.assertEqual((await self.web("/login"))[0], 405)

    async def test_page_headers(self):
        await self.dashboard()
        for path in ("/", "/api/servers", "/api/servers/1", "/static/nothing.js"):
            await self.web(path)
            self.assertIn("form-action 'none'; frame-ancestors 'none'", self.headers["Content-Security-Policy"])
            self.assertEqual(self.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(self.headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(self.headers.get("Cache-Control") == "no-store", "static" not in path)

    async def test_page_state(self):
        guild, other = await self.dashboard()
        settings.save("onthisday", {guild.id: guild.id + 11})
        number = self.plan(guild.id, description="Bring *popcorn*", scheduled_end_time=self.at(26))
        elsewhere = self.plan(guild.id, 2, status=2, entity_type=3, channel_id=None, entity_metadata={"location": "Πλατεία"})
        self.plan(guild.id, status=3), self.plan(guild.id, status=4), self.plan(other.id)
        self.bot.get_cog("AutoAFK").afk_timeouts[guild.id] = 30
        self.bot.get_cog("OnThisDay").channels[guild.id] = guild.id + 11
        self.bot.get_cog("Awards").off[guild.id] = 1
        self.bot.get_cog("Events").reminders[number] = guild.id + 11
        status, state = await self.web(f"/api/servers/{guild.id}")
        utc = {hours: self.at(hours).replace(".000Z", "+00:00") for hours in (2, 24, 26)}
        self.assertEqual((status, state), (200, {
            "name": "Παρέα", "people": 2,
            "in_voice": [{"channel": "Σαλόνι", "people": ["Νίκος"]}, {"channel": "Away", "people": ["maria"]}],
            "events": [
                {"id": str(elsewhere), "name": "Movie night", "description": "", "start": utc[2], "end": None, "channel": None,
                 "location": "Πλατεία", "running": True, "interested": 3,
                 "url": f"https://discord.com/events/{guild.id}/{elsewhere}", "reminder": False},
                {"id": str(number), "name": "Movie night", "description": "Bring *popcorn*", "start": utc[24], "end": utc[26],
                 "channel": str(guild.id + 1),
                 "location": None, "running": False, "interested": 3, "url": f"https://discord.com/events/{guild.id}/{number}",
                 "reminder": True}],
            "voice_channels": [{"id": str(guild.id + offset), "name": name}
                               for offset, name in ((1, "Σαλόνι"), (2, "Kitchen"), (3, "Away"), (4, "Stage"))],
            "text_channels": [{"id": str(guild.id + offset), "name": name} for offset, name in ((11, "general"), (14, "quiet"))],
            "may": {"events": True, "everyone": True, "polls": True},
            "settings": {"afk_timeout": 30, "afk_channel": "Away", "memory_channel": str(guild.id + 11), "awards": False}}))
        self.allow(guild, create_events=False, mention_everyone=False, send_polls=False)
        for kept in self.bot.get_cog("AutoAFK").afk_timeouts, self.bot.get_cog("OnThisDay").channels, self.bot.get_cog("Awards").off:
            del kept[guild.id]
        guild._afk_channel_id = None
        status, state = await self.web(f"/api/servers/{guild.id}")
        self.assertEqual(state["may"], {"events": False, "everyone": False, "polls": False})
        self.assertEqual(state["settings"], {"afk_timeout": 3, "afk_channel": None, "memory_channel": None, "awards": True})

    async def test_page_cannot_reach_into_another_server(self):
        guild, other = await self.dashboard()
        mine, theirs = self.plan(guild.id), self.plan(other.id)
        self.assertEqual((await self.web(f"/api/servers/{guild.id}/events/{mine}/people"))[0], 200)
        for path in (f"events/{theirs}/people", "events/1/people", f"members/{self.STRANGER}?days=7",
                     f"members/{self.ROBOT}?days=7", "members/x?days=7"):
            self.assertEqual((await self.web(f"/api/servers/{guild.id}/{path}"))[0], 404, path)
        for path in (f"events/{theirs}", f"events/{theirs}/start", f"events/{theirs}/cancel", f"events/0{mine}/start",
                     "events/x/end"):
            self.assertEqual((await self.press(guild, path, **self.evening(location="Park", end=self.at(25))))[0], 404, path)
        for server in ("1", "x", f"0{guild.id}", f"+{guild.id}", "-1", "9" * 5000):
            self.assertEqual((await self.web(f"/api/servers/{server}"))[0], 404, server[:9])
            self.assertEqual((await self.web(f"/api/servers/{server}/settings", {"awards": False}))[0], 404, server[:9])
        # A channel of the other server, of the wrong kind, a number instead of text, and nonsense
        poll = {"question": "When?", "answers": ["Friday", "Sunday"], "days": 1, "multiple": False}
        for channel in (str(other.id + 11), str(guild.id + 1), guild.id + 11, "", "x", True, [str(guild.id + 11)], {}):
            for path, body in (("message", {"text": "hi", "everyone": False}), ("poll", poll)):
                self.assertEqual((await self.press(guild, path, channel=channel, **body))[0], 400, channel)
            self.assertEqual((await self.press(guild, "settings", memory_channel=channel))[0], 400, channel)
            self.assertEqual((await self.press(guild, "events",
                                               **self.evening(channel=str(guild.id + 1), announce=channel)))[0], 400, channel)
        for channel in (str(other.id + 1), str(guild.id + 11), guild.id + 1, "", True, {}):
            for path in ("events", f"events/{mine}"):
                self.assertEqual((await self.press(guild, path, **self.evening(channel=channel)))[0], 400, channel)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.bot.get_cog("OnThisDay").channels, {})

    async def test_page_creates_events(self):
        guild, other = await self.dashboard()
        places = (({"channel": str(guild.id + 1)}, {"entity_type": 2, "channel_id": guild.id + 1}),
                  ({"channel": str(guild.id + 4), "end": self.at(26)},
                   {"entity_type": 1, "channel_id": guild.id + 4, "scheduled_end_time": self.at(26)}),
                  ({"location": " Πλατεία ", "end": self.at(26), "description": "Με ποπ κορν"},
                   {"entity_type": 3, "entity_metadata": {"location": "Πλατεία"}, "scheduled_end_time": self.at(26),
                    "description": "Με ποπ κορν"}))
        for place, wanted in places:
            status, message, state = await self.press(guild, "events", **self.evening(**place))
            self.assertEqual(status, 200, message)
            self.assertIn("Βραδιά ταινίας", message)
            self.assertEqual({key: value.replace("+00:00", ".000Z") if "time" in key else value
                              for key, value in self.sent.pop().items()},
                             {"name": "Βραδιά ταινίας", "scheduled_start_time": self.at(24), "privacy_level": 2} | wanted)
            self.assertEqual(self.sent, [])
        self.assertEqual([event["name"] for event in state["events"]], ["Βραδιά ταινίας"] * 3)
        self.assertEqual(sum("Βραδιά" in line and "Παρέα" in line for line in self.log), 3)

    async def test_page_refuses_events_that_make_no_sense(self):
        guild, other = await self.dashboard()
        room = {"channel": str(guild.id + 1)}
        number = self.plan(guild.id)
        for wrong in ({"name": ""}, {"name": "  "}, {"name": "x" * 101}, {"name": None}, {"name": 5},
                      {"description": "x" * 1001}, {"description": None},
                      {"start": self.at(-1)}, {"start": None}, {"start": ""}, {"start": "tomorrow"}, {"start": 1800000000},
                      {"start": True}, {"start": [self.at(1)]},
                      {"start": self.at(24).rstrip("Z")}, {"start": "2030-02-30T10:00:00Z"},
                      {"start": "9999-12-31T23:59:59-10:00"}, {"start": "0001-01-01T00:00:00+10:00"},
                      {"end": self.at(24)}, {"end": self.at(23)}, {"end": "later"}, {"end": False}, {"end": ""},
                      {"channel": None}, {"location": "Park", "end": self.at(25)}, {"channel": None, "location": "Park"},
                      {"channel": None, "location": "  ", "end": self.at(25)},
                      {"channel": None, "location": "x" * 101, "end": self.at(25)},
                      {"channel": None, "location": 5, "end": self.at(25)},
                      {"remind": 1}, {"remind": None}, {"remind": "yes"}, {"remind": True}):
            for path in ("events", f"events/{number}"):
                status, message, _ = await self.press(guild, path, **self.evening(**room | wrong))
                self.assertEqual(status, 400, (path, wrong, message))
        self.assertEqual(self.sent, [])

    async def test_page_announces_and_reminds(self):
        guild, other = await self.dashboard()
        room, reminders = {"channel": str(guild.id + 1), "announce": str(guild.id + 11)}, self.bot.get_cog("Events")
        for remind in (False, True):
            status, message, state = await self.press(guild, "events", **self.evening(**room, remind=remind))
            _, (channel, post) = self.sent
            self.assertEqual((channel, post["content"], post["allowed_mentions"]),
                             (guild.id + 11, state["events"][-1]["url"], {"parse": []}))
            self.assertEqual(state["events"][-1]["reminder"], remind)
            self.sent.clear()
        status, message, state = await self.press(guild, "events",
                                                  **self.evening(**room, remind=True, start=self.at(0.9), name="Soon"))
        self.assertIn("no reminder", message)
        self.assertEqual([(event["name"], event["reminder"]) for event in state["events"]][0], ("Soon", False))
        # Refused before there is an event
        self.sent.clear()
        for offset in (12, 13):
            self.assertEqual((await self.press(guild, "events",
                                               **self.evening(**room | {"announce": str(guild.id + offset)})))[0], 403)
        self.assertEqual(self.sent, [])
        # Refused by Discord after the event was made: whoever tries again would make a second one
        self.refusals["message"] = self.no(403, 50013, "Missing Permissions")
        status, message, state = await self.press(guild, "events", **self.evening(**room))
        self.assertEqual((status, len(state["events"])), (200, 4))
        self.assertRegex(message, "created.*could not.*general.*Missing Permissions")

    async def test_page_changes_events(self):
        guild, other = await self.dashboard()
        number, reminders = self.plan(guild.id), self.bot.get_cog("Events")
        # From voice to elsewhere and back; discord.py leaves the kind out if it is not told
        status, message, state = await self.press(guild, f"events/{number}",
                                                  **self.evening(start=self.at(48), end=self.at(50), location="Park",
                                                                 description="x"))
        self.assertEqual(status, 200, message)
        payload = self.sent.pop()
        self.assertEqual((payload["entity_type"], payload["channel_id"], payload["entity_metadata"]),
                         (3, None, {"location": "Park"}))
        self.assertEqual((payload["name"], payload["description"]), ("Βραδιά ταινίας", "x"))
        self.planned[str(number)] |= {"entity_type": 3, "channel_id": None, "entity_metadata": {"location": "Park"},
                                      "scheduled_end_time": self.at(50)}
        self.assertEqual((await self.press(guild, f"events/{number}", **self.evening(channel=str(guild.id + 4))))[0], 200)
        payload = self.sent.pop()
        self.assertEqual((payload["entity_type"], payload["channel_id"], payload["entity_metadata"],
                          payload["scheduled_end_time"], payload["description"]),
                         (1, guild.id + 4, None, None, None))
        # The reminder stays where it was, and can be taken away
        reminders.reminders[number] = guild.id + 11
        body = self.evening(channel=str(guild.id + 1))
        del body["announce"]
        for remind in (True, False):
            status, message, state = await self.press(guild, f"events/{number}", **body | {"remind": remind})
            self.assertEqual((status, state["events"][0]["reminder"]), (200, remind))
        self.assertTrue(all(isinstance(request, dict) for request in self.sent))  # nothing was posted
        # The bot posted the reminder while the window was open, which has no field for a channel
        status, message, _ = await self.press(guild, f"events/{number}", **body | {"remind": True})
        self.assertEqual((status, "Untick" in message), (400, True), message)

    async def test_page_changes_a_running_event(self):
        """Its start is over, but it can still get another name or end"""
        guild, other = await self.dashboard()
        number = self.plan(guild.id, -1, status=2)
        body = self.evening(channel=str(guild.id + 1), start=self.at(-1), end=self.at(1))
        self.assertEqual((await self.press(guild, f"events/{number}", **body))[0], 200)
        self.assertNotIn("scheduled_start_time", self.sent.pop())
        for wrong in ({"start": self.at(-2)}, {"end": self.at(-0.5)}):
            self.assertEqual((await self.press(guild, f"events/{number}", **body | wrong))[0], 400)
        self.assertEqual(self.sent, [])

    async def test_page_starts_ends_and_cancels_events(self):
        guild, other = await self.dashboard()
        for status, allowed in ((1, {"start": 2, "cancel": 4}), (2, {"end": 3})):
            for action in ("start", "end", "cancel"):
                number = self.plan(guild.id, status=status)
                self.bot.get_cog("Dashboard").fetched.clear()  # as if the page had shown it already
                answer, message, _ = await self.press(guild, f"events/{number}/{action}")
                self.assertEqual((answer, self.sent),
                                 ((200, [{"status": allowed[action]}]) if action in allowed else (409, [])),
                                 (status, action, message))
                self.sent.clear()
        # Somebody ended it in Discord a moment ago
        number = self.plan(guild.id, status=2)
        self.bot.get_cog("Dashboard").fetched.clear()
        await self.web(f"/api/servers/{guild.id}")
        self.planned[str(number)] = self.planned[str(number)] | {"status": 3}
        self.assertEqual((await self.press(guild, f"events/{number}/end"))[0], 409)
        number = self.plan(guild.id)
        self.assertIn(str(number), str(await self.web(f"/api/servers/{guild.id}")))
        del self.planned[str(number)]
        self.assertEqual((await self.press(guild, f"events/{number}/start"))[0], 404)
        self.assertNotIn(str(number), str(await self.web(f"/api/servers/{guild.id}")))
        self.assertEqual((await self.press(guild, f"events/{number}/delete"))[0], 404)

    async def test_page_forgets_the_events_from_before_a_change(self):
        """Another open page reads itself again while the change runs"""
        guild, other = await self.dashboard()
        ask, read, go_on = self.bot.http.get_scheduled_event, self.bot.http.get_scheduled_events, asyncio.Event()

        async def slowly(*details, **options):
            events = await read(*details, **options)
            self.bot.http.get_scheduled_events = read
            await go_on.wait()
            return events

        for listed in (read, slowly):
            number, pages = self.plan(guild.id), []
            self.bot.get_cog("Dashboard").fetched.clear()
            go_on.clear()

            async def meanwhile(*details, **options):
                self.bot.http.get_scheduled_events = listed
                pages.append(asyncio.create_task(self.web(f"/api/servers/{guild.id}")))
                await (pages[0] if listed is read else asyncio.sleep(0.3))
                event = await ask(*details, **options)
                self.planned[str(number)] = event | {"status": 4}
                return event

            self.bot.http.get_scheduled_event = meanwhile
            status, message, state = await self.press(guild, f"events/{number}/cancel")
            self.assertEqual((status, state["events"]), (200, []))
            go_on.set()
            self.assertIn(str(number), str(await pages[0]))
            self.assertNotIn(str(number), str(await self.web(f"/api/servers/{guild.id}")))

    async def test_page_asks_for_the_permission_that_an_event_needs(self):
        guild, other = await self.dashboard()
        mine, theirs = self.plan(guild.id), self.plan(guild.id, creator_id=str(self.NIKOS))
        voice, elsewhere = {"channel": str(guild.id + 1)}, {"location": "Park", "end": self.at(25)}
        for missing, path, place, name in ((["create_events"], "events", voice, "Create Events"),
                                           (["create_events"], "events", elsewhere, "Create Events"),
                                           (["create_events"], f"events/{mine}", voice, None),
                                           (["manage_events"], "events", voice, None),
                                           (["manage_events"], f"events/{mine}", voice, None),
                                           (["manage_events"], f"events/{theirs}", voice, "Manage Events"),
                                           (["manage_events"], f"events/{theirs}/cancel", {}, "Manage Events"),
                                           (["manage_events"], f"events/{mine}/cancel", {}, None),
                                           (["create_events", "manage_events"], f"events/{mine}/start", {}, "Manage Events"),
                                           ([], "events", {"channel": str(guild.id + 2)}, "Connect")):
            self.allow(guild, **dict.fromkeys(missing, False))
            status, message, _ = await self.press(guild, path, **self.evening(**place))
            self.assertEqual(status, 403 if name else 200, (missing, path, message))
            self.assertIn(name or "", message)

    async def test_page_asks_discord_for_the_interested_once_a_minute(self):
        guild, other = await self.dashboard()
        number = self.plan(guild.id)

        async def interested(later=0):
            with patch("cogs.Dashboard.time.time", return_value=datetime.now().timestamp() + later):
                return [event["interested"] for event in (await self.web(f"/api/servers/{guild.id}"))[1]["events"]]

        for later, lists in ((0, 1), (50, 1), (61, 2)):
            self.assertEqual((await interested(later), self.lists), ([3], lists))
        # Without the numbers when Discord does not answer, and not again at once
        self.refusals["list"] = self.no(500, 0, "")
        for later, lists in ((130, 3), (150, 3)):
            self.assertEqual((await interested(later), self.lists), ([0], lists))
        self.refusals.clear()
        await self.press(guild, f"events/{number}/start")
        self.assertEqual(self.lists, 4)
        self.assertEqual(await self.web(f"/api/servers/{guild.id}/events/{number}/people"), (200, ["Stranger", "Νίκος"]))

    async def test_page_writes_messages(self):
        guild, other = await self.dashboard()
        channel = str(guild.id + 11)
        for text, everyone, content, mentions in (("  Καλησπέρα @everyone <@1>\n", False, "Καλησπέρα @everyone <@1>", []),
                                                  ("x" * 2000, False, "x" * 2000, []),
                                                  ("Movie at 9", True, "@everyone Movie at 9", ["everyone"]),
                                                  ("Hey @everyone!", True, "Hey @everyone!", ["everyone"])):
            status, message, _ = await self.press(guild, "message", channel=channel, text=text, everyone=everyone)
            self.assertEqual(status, 200, message)
            self.assertIn("general", message)
            sent, payload = self.sent.pop()
            self.assertEqual((sent, payload["content"], payload["allowed_mentions"]),
                             (guild.id + 11, content, {"parse": mentions}))
        self.assertNotIn("Movie at 9", str(self.log))
        for wrong in ({"text": ""}, {"text": " \n"}, {"text": "x" * 2001}, {"text": None}, {"text": ["x"]}, {"everyone": 1},
                      {"everyone": None}, {"everyone": "true"},
                      {"text": "x" * 1995, "everyone": True}):
            self.assertEqual((await self.press(guild, "message",
                                               **{"channel": channel, "text": "x", "everyone": False} | wrong))[0], 400, wrong)
        quiet = str(guild.id + 14)
        for offset, everyone, name in ((12, False, "View Channel"), (13, False, "Send Messages"),
                                       (14, True, "Mention Everyone")):
            status, message, _ = await self.press(guild, "message", channel=str(guild.id + offset), text="x", everyone=everyone)
            self.assertEqual(status, 403)
            self.assertIn(name, message)
        self.assertEqual(self.sent, [])

    async def test_page_starts_polls(self):
        guild, other = await self.dashboard()
        good = {"channel": str(guild.id + 11), "question": "Ποια μέρα;", "answers": ["Παρασκευή", " Σάββατο "], "days": 2,
                "multiple": True}
        status, message, _ = await self.press(guild, "poll", **good)
        self.assertEqual(status, 200, message)
        channel, payload = self.sent.pop()
        poll = payload["poll"]
        self.assertEqual((channel, poll["question"]["text"], poll["duration"], poll["allow_multiselect"],
                          [a["poll_media"]["text"] for a in poll["answers"]]),
                         (guild.id + 11, "Ποια μέρα;", 48, True, ["Παρασκευή", "Σάββατο"]))
        for wrong in ({"question": ""}, {"question": "x" * 301}, {"question": 5}, {"answers": ["a"]}, {"answers": ["a"] * 11},
                      {"answers": ["a", " "]},
                      {"answers": ["a", "b" * 56]}, {"answers": "ab"}, {"answers": ["a", 5]}, {"answers": {"a": 1, "b": 2}},
                      {"answers": None},
                      {"days": 0}, {"days": 33}, {"days": 1.5}, {"days": "1"}, {"days": True}, {"days": None}, {"multiple": 1},
                      {"multiple": None}):
            self.assertEqual((await self.press(guild, "poll", **good | wrong))[0], 400, wrong)
        status, message, _ = await self.press(guild, "poll", **good | {"channel": str(guild.id + 14)})
        self.assertEqual(status, 403)
        self.assertIn("Create Polls", message)
        self.assertEqual((await self.press(guild, "poll",
                                           **good | {"days": 32, "answers": ["x" * 55] * 10, "question": "x" * 300}))[0], 200)
        self.assertEqual(len(self.sent), 1)

    async def test_page_changes_settings(self):
        guild, other = await self.dashboard()
        channel = guild.id + 11
        status, message, state = await self.press(guild, "settings", afk_timeout=45, memory_channel=str(channel), awards=False)
        self.assertEqual((status, state["settings"]),
                         (200, {"afk_timeout": 45, "afk_channel": "Away", "memory_channel": str(channel), "awards": False}))
        self.assertRegex(message, "45")
        self.assertIn("#general", message)
        self.assertIn("wrapped", message)  # the same switch
        self.assertNotIn("*", message)
        self.assertNotIn("UTC", message)  # the page says it in the visitor's own time
        self.assertEqual([settings.load(name) for name in ("afk_timeouts", "onthisday", "awards_off")],
                         [{guild.id: 45}, {guild.id: channel}, {guild.id: 1}])
        for wrong in ({}, {"volume": 5}, {"afk_timeout": 0}, {"afk_timeout": 1441}, {"afk_timeout": True}, {"afk_timeout": "5"},
                      {"afk_timeout": 5.0},
                      {"afk_timeout": None}, {"awards": 1}, {"awards": None}, {"awards": True, "afk_timeout": 0}):
            self.assertEqual((await self.press(guild, "settings", **wrong))[0], 400, wrong)
        self.assertEqual((await self.press(guild, "settings", memory_channel=str(guild.id + 14)))[0], 403)
        status, message, state = await self.press(guild, "settings", memory_channel=None)
        self.assertEqual(state["settings"], {"afk_timeout": 45, "afk_channel": "Away", "memory_channel": None, "awards": False})
        self.assertEqual((await self.press(guild, "settings", awards=True))[2]["settings"]["awards"], True)
        self.assertEqual([settings.load(name) for name in ("afk_timeouts", "onthisday", "awards_off")],
                         [{guild.id: 45}, {}, {}])
        with patch("pathlib.Path.write_text", side_effect=OSError("disk")):
            self.assertIn("until the bot restarts", (await self.press(guild, "settings", awards=False))[1])

    async def test_page_statistics(self):
        guild, other = await self.dashboard()
        now = int(self.now.timestamp()) // 3600
        for server, person, hours_ago, messages, voice, afk in (
                (guild, self.NIKOS, 0, 2, 30, 0), (guild, self.MARIA, 0, 1, 0, 5), (guild, self.NIKOS, 5 * 24, 0, 60, 0),
                (guild, self.NIKOS, 20 * 24, 7, 0, 0), (guild, self.MARIA, 20 * 24, 10, 0, 0),
                (guild, self.NIKOS, 200 * 24, 1, 0, 0), (guild, 77, 1, 4, 0, 0), (other, self.STRANGER, 300 * 24, 9, 9, 9)):
            with patch("time.time", return_value=(now - hours_ago) * 3600 + 5):
                self.bot.get_cog("Stats").add(server.id, person, messages, voice, afk)
        self.bot.get_cog("Guess").scores(guild.id)[self.MARIA] = 4
        with self.bot.get_cog("Stats").db as db:  # an old message is only for the wrapped
            db.execute("insert into main.history values (?, ?, ?, 1000, 0, 0)", (guild.id, self.MARIA, now))
        status, stats = await self.web(f"/api/servers/{guild.id}/stats?days=7")
        self.assertEqual((status, stats["since"], stats["hours"]),
                         (200, now - 200 * 24, [[now - 5 * 24, 0, 60], [now - 1, 4, 0], [now, 3, 30]]))
        avatar = stats["members"][0].pop("avatar")
        self.assertTrue(avatar.startswith("https://cdn.discordapp.com/"), avatar)
        self.assertEqual(stats["members"][0], {"id": str(self.NIKOS), "name": "Νίκος", "joined": "2024-05-01T10:00:00+00:00",
                                               "messages": 2, "voice": 90, "afk": 0, "last": now, "points": 0,
                                               "badges": [["💬", "Most messages"], ["🎙️", "Most time in voice"],
                                                          ["📆", "Most days active"]]})
        self.assertEqual([(m["name"], m["afk"], m["points"], m["badges"]) for m in stats["members"][1:]],
                         [("maria", 5, 4, [["🎯", "Most !guess points"], ["😴", "AFK king"]])])
        for days, messages in ((30, 9), (365, 10)):
            stats = (await self.web(f"/api/servers/{guild.id}/stats?days={days}"))[1]
            self.assertEqual(stats["members"][0]["messages"], messages)
            self.assertEqual(["".join(emoji for emoji, _ in m["badges"]) for m in stats["members"]], ["🎙️📆", "💬🎯😴"])
        self.assertEqual(await self.web(f"/api/servers/{guild.id}/members/{self.NIKOS}?days=30"),
                         (200,
                          {"hours": [[now - 20 * 24, 7, 0], [now - 5 * 24, 0, 60], [now, 2, 30]],
                           "roles": ["Gamer", "Κιθάρα"]}))
        for days in ("", "0", "8", "x", "07", "-7", "7.0"):
            for path in ("stats", f"members/{self.NIKOS}"):
                self.assertEqual((await self.web(f"/api/servers/{guild.id}/{path}?days={days}"))[0], 400, days)
        empty = (await self.web(f"/api/servers/{self.page_server('new', self.MARIA).id}/stats?days=7"))[1]
        self.assertEqual((empty["since"], empty["hours"], empty["members"][0]["last"], empty["members"][0]["voice"],
                          empty["members"][0]["badges"]), (None, [], None, 0, []))

    async def test_page_explains_every_badge(self):
        await self.dashboard()
        page = (await asyncio.to_thread(self.browser.get, "/")).get_data(as_text=True)
        self.assertEqual([label for _, emoji, label in sys.modules["cogs.Stats"].BADGES if f"{emoji} {label}" not in page], [])

    @staticmethod
    def no(status, code, text):
        """The error that discord.py raises when Discord refuses"""
        kind = discord.Forbidden if status == 403 else discord.HTTPException
        return kind(NS(status=status, reason="no"), {"code": code, "message": text})

    async def test_page_explains_what_went_wrong(self):
        guild, other = await self.dashboard()
        body = {"channel": str(guild.id + 11), "text": "hi", "everyone": False}
        for error, status, text in ((self.no(403, 50013, "Missing Permissions"), 403, "Missing Permissions"),
                                    (self.no(400, 50035, "Invalid Form Body"), 502, "Invalid Form Body"),
                                    (discord.HTTPException(NS(status=502, reason="no"), "<html>cloud</html>"), 502, "problem"),
                                    (RuntimeError("secret detail"), 500, "log")):
            self.refusals["message"] = error
            answer, message, _ = await self.press(guild, "message", **body)
            self.assertEqual(answer, status)
            self.assertIn(text, message)
            self.assertNotRegex(message, "secret|html")
        self.assertIn("secret detail", str(self.log))
        guild.unavailable = True
        self.assertEqual((await self.web(f"/api/servers/{guild.id}"))[0], 503)
        self.bot._ready.clear()
        self.assertEqual((await self.web("/api/servers"))[0], 503)
        self.assertEqual((await self.web("/"))[0], 200)

    async def test_page_does_not_wait_forever(self):
        guild, other = await self.dashboard()
        slow, wait = asyncio.Event(), concurrent.futures.Future.result

        async def send_message(channel_id, *, params):
            await slow.wait()

        self.bot.http.send_message = send_message
        with patch("concurrent.futures.Future.result", lambda future, seconds=None: wait(future, seconds and seconds / 600)):
            status, message, _ = await self.press(guild, "message", channel=str(guild.id + 11), text="hi", everyone=False)
        self.assertEqual(status, 504)
        self.assertIn("still working on it", message)
        with patch.object(self.bot._connection, "create_message"):
            slow.set()
            await asyncio.sleep(0.05)
        self.assertIn("general", self.log[-1])  # it was not given up

    async def test_commands_are_never_slash_commands(self):
        self.assertEqual(self.bot.tree.get_commands(), [])


if __name__ == "__main__":
    unittest.main()
