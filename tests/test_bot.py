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

    async def test_failed_song_is_skipped(self):
        cog = self.bot.get_cog("Music")
        vc = MagicMock()
        vc.is_playing.return_value = False
        ctx = MagicMock(send=AsyncMock(), voice_client=vc)
        cog.queues[ctx.guild.id] = [{"url": "a", "title": "bad"}, {"url": "b", "title": "good"}]
        with patch("discord.FFmpegOpusAudio.from_probe", AsyncMock(side_effect=[OSError("x"), "src"])):
            await cog.play_next(ctx)
        self.assertEqual(vc.play.call_args.args, ("src",))
        self.assertIn("good", ctx.send.call_args.args[0])

    async def test_stop_while_song_is_loading(self):
        cog = self.bot.get_cog("Music")
        loading, release = asyncio.Event(), asyncio.Event()

        async def probe(*args, **kwargs):
            loading.set()
            await release.wait()
            return "src"

        vc = MagicMock()
        vc.is_playing.return_value = False
        ctx = MagicMock(send=AsyncMock(), voice_client=vc)
        cog.queues[ctx.guild.id] = [{"url": "a", "title": "a"}, {"url": "b", "title": "b"}]
        with patch("discord.FFmpegOpusAudio.from_probe", probe):
            playing = asyncio.create_task(cog.play_next(ctx))
            await loading.wait()
            stopping = asyncio.create_task(cog.stop.callback(cog, ctx))
            await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(asyncio.gather(playing, stopping), 5)
        self.assertEqual([c[0] for c in vc.method_calls if c[0] in ("play", "stop")], ["play", "stop"])
        self.assertEqual(cog.queues[ctx.guild.id], [])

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
