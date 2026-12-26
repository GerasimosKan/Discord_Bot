"""Run from the app folder: python -m unittest discover -s ../tests"""
import asyncio
import contextlib
import itertools
import pathlib
import sys
import tempfile
import threading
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

    async def test_all_cogs_load(self):
        self.assertEqual(len(self.bot.cogs), 12)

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
        self.assertNotIn(b"/static/", page.data)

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
        files = [p for p in folder.rglob("*") if p.is_file()]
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

    def say(self, ctx, text, user=7, bot=False, channel=None):
        author = NS(id=user, bot=bot, mention=f"<@{user}>")
        self.bot.dispatch("message", NS(content=text, author=author, channel=channel or ctx.channel))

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

    async def test_commands_are_never_slash_commands(self):
        self.assertEqual(self.bot.tree.get_commands(), [])


if __name__ == "__main__":
    unittest.main()
