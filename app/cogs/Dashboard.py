"""The web page: whoever knows the password manages every server the bot is in"""
import asyncio
import hmac
import logging
import os
import secrets
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord
from discord.ext import commands
from flask import Flask, abort, jsonify, render_template, request, session
from flask.sessions import SecureCookieSessionInterface
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

import settings

PASSWORD_LENGTH = 12
# After so many wrong passwords from one address, or from everywhere, nobody can try for a while
WRONG_FROM_ONE, WRONG_FROM_ALL, WRONG_SECONDS = 5, 100, 15 * 60

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' https://cdn.discordapp.com; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class Sessions(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return request.is_secure


def pick(things, wanted):
    """The one with this id. Ids are text on the page, because JavaScript would round the numbers."""
    return next((thing for thing in things if str(thing.id) == wanted), None)


def need(allowed, *names):
    """Refuse with the name of a permission that the bot does not have"""
    for name in names:
        if not getattr(allowed, name):
            abort(403, f"The bot needs the permission “{name.replace('_', ' ').title()}” for this.")


def text(value, name, most, least=1):
    value = value.strip() if isinstance(value, str) else None
    if value is None or not least <= len(value) <= most:
        abort(400, f"The {name} must have {least} to {most} characters.")
    return value


def whole(value, name, most):
    if type(value) is not int or not 1 <= value <= most:  # isinstance would take true for 1
        abort(400, f"The {name} must be a whole number from 1 to {most}.")
    return value


def yes_or_no(value, name):
    if not isinstance(value, bool):
        abort(400, f"“{name}” must be true or false.")
    return value


def moment(value, name):
    try:
        when = datetime.fromisoformat(value)
        if when.tzinfo:
            return when.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    abort(400, f"The {name} is not a valid time.")


def reason(error):
    """What Discord said. When it is down, that is a whole page."""
    return f"Discord says: {error.text[:300]}" if getattr(error, "code", 0) else "Discord has a problem right now."


class Dashboard(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.password = os.getenv("DASHBOARD_PASSWORD", "")
        self.wrong = []  # (time, address) of each wrong password
        self.login_lock = threading.Lock()
        self.logins = set()  # one random text for each login, so that logging out ends copies of its cookie too
        self.fetched = {}  # guild id -> [time, scheduled events or None if Discord did not answer]
        # Internet scanners would flood the log with one line per request
        logging.getLogger("werkzeug").setLevel(logging.WARNING)

        # Define the path for the dashboard folder
        dashboard_folder = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'dashboard'))

        self.flask_app = Flask(__name__,
                            template_folder=os.path.join(dashboard_folder, 'templates'),
                            static_folder=os.path.join(dashboard_folder, 'static'))
        self.flask_app.session_interface = Sessions()
        # The visitor's address and https, as the proxy in front saw them
        self.flask_app.wsgi_app = ProxyFix(self.flask_app.wsgi_app, x_for=1, x_proto=1)
        self.flask_app.config.update(
            SECRET_KEY=secrets.token_bytes(32),  # a restart logs everyone out
            SESSION_COOKIE_SAMESITE="Lax",
            PERMANENT_SESSION_LIFETIME=timedelta(days=7),
            SESSION_REFRESH_EACH_REQUEST=False,
            MAX_CONTENT_LENGTH=20_000,
        )
        self.add_checks(self.flask_app)
        self.add_routes(self.flask_app)
        self.start_flask_server()

    def add_checks(self, app):
        @app.before_request
        def check():
            if session.get("login") not in self.logins and request.endpoint not in (None, "home", "login", "logout", "static"):
                abort(401, "Log in again.")
            # Other sites cannot send JSON without asking first, so they cannot use somebody's login
            try:
                if request.method == "POST" and not isinstance(request.get_json(), dict):
                    abort(400)
            except RecursionError:  # thousands of brackets
                abort(400)

        @app.after_request
        def protect(response):
            response.headers.update(HEADERS)
            if request.endpoint != "static":
                response.headers["Cache-Control"] = "no-store"
            return response

        @app.errorhandler(HTTPException)
        def refused(error):
            return jsonify(message=error.description), error.code

        @app.errorhandler(discord.HTTPException)
        def refused_by_discord(error):
            return jsonify(message=reason(error)), 403 if isinstance(error, discord.Forbidden) else 502

        @app.errorhandler(Exception)
        def failed(error):
            print(f"Error on the dashboard: {''.join(traceback.format_exception(error))}")
            return jsonify(message="Something went wrong. The bot's log says what."), 500

    def add_routes(self, app):
        @app.route('/')
        def home():
            # The page is up before the bot has logged in
            bot_name = self.bot.user.name if self.bot.user else "Discord Bot"
            return render_template('index.html', bot_name=bot_name, logged_in=session.get("login") in self.logins,
                                   password_set=len(self.password) >= PASSWORD_LENGTH)

        @app.post("/login")
        def login():
            # The proxy adds the address at the end. A quotation mark from the visitor makes ProxyFix miss it.
            address = (request.headers.get("X-Forwarded-For") or str(request.remote_addr)).rpartition(",")[2].strip()
            self.check_password(request.get_json().get("password"), address[:45])
            self.logins.discard(session.get("login"))  # an earlier login in this browser
            session["login"] = secrets.token_urlsafe()
            self.logins.add(session["login"])
            session.permanent = True  # for the days set above, not until the browser closes
            return {}

        @app.post("/logout")
        def logout():
            self.logins.discard(session.get("login"))
            session.clear()
            return {}

        @app.get("/api/servers")
        def servers():
            return self.ask(self.servers)

        @app.get("/api/servers/<guild_id>")
        def server(guild_id):
            return self.ask(self.answer, self.state, guild_id)

        @app.get("/api/servers/<guild_id>/events/<event_id>/people")
        def people(guild_id, event_id):
            return self.ask(self.answer, self.interested, guild_id, event_id)

        def first_hour():
            days = request.args.get("days")
            if days not in ("7", "30", "365"):
                abort(400, "The days must be 7, 30 or 365.")
            return int(time.time()) // 3600 - int(days) * 24

        @app.get("/api/servers/<guild_id>/stats")
        def stats(guild_id):
            return self.ask(self.answer, self.stats, guild_id, first_hour())

        @app.get("/api/servers/<guild_id>/members/<member_id>")
        def member(guild_id, member_id):
            return self.ask(self.answer, self.member, guild_id, member_id, first_hour())

        changes = {"events": self.save_event, "message": self.write, "poll": self.start_poll, "settings": self.change_settings}

        @app.post("/api/servers/<guild_id>/<any(events, message, poll, settings):action>")
        def change(guild_id, action):
            return self.ask(self.answer, self.change, guild_id, changes[action], request.get_json())

        @app.post("/api/servers/<guild_id>/events/<event_id>")
        def change_event(guild_id, event_id):
            return self.ask(self.answer, self.change, guild_id, self.save_event, request.get_json(), event_id)

        @app.post("/api/servers/<guild_id>/events/<event_id>/<any(start, end, cancel):action>")
        def move_event(guild_id, event_id, action):
            return self.ask(self.answer, self.change, guild_id, self.move_event, event_id, action)

    def start_flask_server(self):
        def run_flask():
            port = int(os.getenv("DASHBOARD_PORT", "8080"))
            self.flask_app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)

        flask_thread = threading.Thread(target=run_flask)
        flask_thread.daemon = True
        flask_thread.start()

    def check_password(self, typed, address):
        if len(self.password) < PASSWORD_LENGTH:
            abort(403, f"Nobody can log in yet. Set DASHBOARD_PASSWORD to at least {PASSWORD_LENGTH} characters "
                       "and restart the bot.")
        with self.login_lock:
            now = time.time()
            self.wrong = [(when, who) for when, who in self.wrong if now - when < WRONG_SECONDS]
            from_here = [(when, who) for when, who in self.wrong if who == address]
            for wrong, most in (from_here, WRONG_FROM_ONE), (self.wrong, WRONG_FROM_ALL):
                if len(wrong) >= most:
                    minutes = int(wrong[0][0] + WRONG_SECONDS - now) // 60 + 1
                    abort(429, f"Too many wrong passwords. Try again in {minutes} min.")
            # surrogatepass, because JSON can hold half a character
            if not isinstance(typed, str) or not hmac.compare_digest(
                    *(password.encode("utf-8", "surrogatepass") for password in (typed, self.password))):
                self.wrong.append((now, address))
                print(f"Dashboard: wrong password from {address!r}")
                abort(403, "Wrong password.")

    def ask(self, question, *details):
        """Run one of the functions below in the bot's loop, because the page has its own threads"""
        if not self.bot.is_ready():
            abort(503, "The bot is starting. Try again in a moment.")
        try:
            return asyncio.run_coroutine_threadsafe(question(*details), self.bot.loop).result(60)
        except TimeoutError:
            abort(504, "Discord is slow and the bot is still working on it. Look again in a minute before you repeat it.")

    async def servers(self):
        return [{"id": str(guild.id), "name": guild.name}
                for guild in sorted(self.bot.guilds, key=lambda guild: guild.name.casefold())]

    async def answer(self, question, guild_id, *details):
        guild = pick(self.bot.guilds, guild_id) or abort(404, "The bot is not in this server.")
        if guild.unavailable:
            abort(503, "Discord has a problem with this server. Try again later.")
        return await question(guild, *details)

    async def change(self, guild, action, *details):
        message = await action(guild, *details)
        self.fetched.pop(guild.id, None)  # another open page may have asked for the events meanwhile
        # repr, so that a name cannot begin a new line in the log
        print(f"Dashboard, {guild.name!r}: {message!r}")
        return {"message": message, "server": await self.state(guild)}

    async def state(self, guild):
        afk, memories, awards, reminders = map(self.bot.get_cog, ("AutoAFK", "OnThisDay", "Awards", "Events"))
        allowed, memory = guild.me.guild_permissions, memories.channels.get(guild.id)
        rooms, writing = [*guild.voice_channels, *guild.stage_channels], discord.Permissions(view_channel=True, send_messages=True)
        in_voice = [{"channel": room.name, "people": [member.display_name for member in room.members if not member.bot]}
                    for room in rooms]
        return {
            "name": guild.name,
            "people": sum(not member.bot for member in guild.members),
            "in_voice": [room for room in in_voice if room["people"]],
            "events": [{
                "id": str(event.id), "name": event.name, "description": event.description or "",
                "start": event.start_time.isoformat(), "end": event.end_time and event.end_time.isoformat(),
                "channel": event.channel_id and str(event.channel_id), "location": event.location,
                "running": event.status is discord.EventStatus.active, "interested": event.user_count,
                "url": event.url, "reminder": reminders.has_reminder(event.id),
            } for event in sorted(await self.events(guild), key=lambda event: event.start_time)],
            "voice_channels": [{"id": str(room.id), "name": room.name} for room in rooms],
            "text_channels": [{"id": str(channel.id), "name": channel.name} for channel in guild.text_channels
                              if channel.permissions_for(guild.me) >= writing],
            "may": {"events": allowed.create_events, "everyone": allowed.mention_everyone, "polls": allowed.send_polls},
            "settings": {
                "afk_timeout": afk.get_timeout(guild.id), "afk_channel": guild.afk_channel and guild.afk_channel.name,
                "memory_channel": memory and str(memory), "awards": guild.id not in awards.off,
            },
        }

    async def events(self, guild):
        """The planned and running events. discord.py does not know who is interested, so ask Discord once a minute."""
        when, found = self.fetched.get(guild.id, (0, None))
        if time.time() - when > 60:
            kept = self.fetched[guild.id] = [time.time(), found]  # for whoever asks while Discord answers
            try:
                found = await guild.fetch_scheduled_events()
            except Exception as e:
                print(f"Error reading the events of {guild.name!r}: {e}")
                found = None
            kept[:] = time.time(), found  # not in self.fetched any more if there was a change meanwhile
        return [event for event in (guild.scheduled_events if found is None else found)
                if event.status in (discord.EventStatus.scheduled, discord.EventStatus.active)]

    async def find_event(self, guild, event_id):
        return pick(await self.events(guild), event_id) or abort(404, "This event is over or was cancelled.")

    async def interested(self, guild, event_id):
        event = await self.find_event(guild, event_id)
        # One request gives 100 people. discord.py would ask for the same ones again after that.
        people = [guild.get_member(user.id) or user async for user in event.users(limit=100)]
        return sorted((person.display_name for person in people), key=str.casefold)

    async def stats(self, guild, first_hour):
        stats, points = self.bot.get_cog("Stats"), self.bot.get_cog("Guess").scores(guild.id)
        counts, last = stats.members(guild.id, first_hour), stats.last_active(guild.id)
        holders = stats.holders(guild, first_hour)
        return {
            "since": stats.since(guild.id),
            "hours": stats.hours(guild.id, first_hour),
            "members": [{
                "id": str(member.id), "name": member.display_name,
                "avatar": member.display_avatar.replace(size=64, format="png").url,
                "joined": member.joined_at and member.joined_at.isoformat(),
                **dict(zip(("messages", "voice", "afk"), counts.get(member.id, (0, 0, 0)))),
                "last": last.get(member.id), "points": points.get(member.id, 0),
                "badges": [(emoji, label) for holder, emoji, label, _ in holders if holder == member],
            } for member in guild.members if not member.bot],
        }

    async def member(self, guild, member_id, first_hour):
        people = [member for member in guild.members if not member.bot]
        member = pick(people, member_id) or abort(404, "This person is not in the server.")
        return {"hours": self.bot.get_cog("Stats").hours(guild.id, first_hour, member.id),
                "roles": [role.name for role in reversed(member.roles) if not role.is_default()]}

    @staticmethod
    def text_channel(guild, wanted, *names):
        """A channel where the bot may write and use these permissions"""
        channel = pick(guild.text_channels, wanted) or abort(400, "There is no such text channel.")
        need(channel.permissions_for(guild.me), "view_channel", "send_messages", *names)
        return channel

    @staticmethod
    def event_permission(guild, event=None):
        """Discord lets everyone who may create events also change their own"""
        mine = not event or event.creator_id == guild.me.id and guild.me.guild_permissions.create_events
        return "create_events" if mine else "manage_events"

    async def save_event(self, guild, data, event_id=None):
        """Create an event, or change the one with this id"""
        event = event_id and await self.find_event(guild, event_id)
        reminders, now = self.bot.get_cog("Events"), discord.utils.utcnow()
        name, description = text(data.get("name"), "name", 100), text(data.get("description"), "description", 1000, 0)
        start = moment(data.get("start"), "start")
        end = None if data.get("end") is None else moment(data["end"], "end")
        # The start of a running event is over, and Discord does not take it again
        moved = not event or abs(start - event.start_time) >= timedelta(minutes=1)
        if moved and start <= now:
            abort(400, "The start must be in the future.")
        if end and end <= max(start, now):
            abort(400, "The end must be in the future and after the start.")

        if (data.get("channel") is None) == (data.get("location") is None):
            abort(400, "Choose a voice channel or write another place.")
        if data.get("channel") is None:
            # discord.py forgets to send the kind when it only gets a location
            place = {"entity_type": discord.EntityType.external, "location": text(data["location"], "place", 100)}
            need(guild.me.guild_permissions, self.event_permission(guild, event))
            if not end:
                abort(400, "An event outside of the voice channels needs an end.")
        else:
            rooms = (*guild.voice_channels, *guild.stage_channels)
            room = pick(rooms, data["channel"]) or abort(400, "There is no such voice channel.")
            place = {"channel": room}
            need(room.permissions_for(guild.me), self.event_permission(guild, event), "view_channel", "connect")

        announce = None if data.get("announce") is None else self.text_channel(guild, data["announce"])
        remind = yes_or_no(data.get("remind"), "remind")
        if remind and not announce and not (event and reminders.has_reminder(event.id)):
            abort(400, "This event has no reminder any more. Untick it and save again." if event
                  else "Choose where to announce the event, because the reminder is posted there.")

        fields = {"name": name, "end_time": end, **place, **({"start_time": start} if moved else {})}
        if event:
            event = await event.edit(**fields, description=description or None)
        else:
            event = await guild.create_scheduled_event(**fields, description=description or discord.utils.MISSING,
                                                       privacy_level=discord.PrivacyLevel.guild_only)
        message = f"“{name}” is {'changed' if event_id else 'created'}."
        if announce or not remind:
            message += reminders.remind(event, announce if remind else None)
        if announce:
            # Not an error: whoever tries again would make a second event
            try:
                await announce.send(event.url, allowed_mentions=discord.AllowedMentions.none())
                message += f" It is announced in #{announce.name}."
            except Exception as e:
                message += f" But the bot could not announce it in #{announce.name}. {reason(e)}"
        return message

    async def move_event(self, guild, event_id, action):
        event = await self.find_event(guild, event_id)
        need(guild.me.guild_permissions, self.event_permission(guild, event))
        self.fetched.pop(guild.id, None)
        # Somebody may have changed or deleted it in Discord within the last minute
        try:
            event = await guild.fetch_scheduled_event(event.id)
        except discord.NotFound:
            abort(404, "This event is over or was cancelled.")
        wanted, done = {"start": ("scheduled", "has started"), "cancel": ("scheduled", "is cancelled"),
                        "end": ("active", "has ended")}[action]
        if event.status is not discord.EventStatus[wanted]:
            abort(409, "This event was already started, ended or cancelled, or it has not begun.")
        await getattr(event, action)()
        return f"“{event.name}” {done}."

    async def write(self, guild, data):
        everyone = yes_or_no(data.get("everyone"), "everyone")
        content = text(data.get("text"), "message", 2000)
        channel = self.text_channel(guild, data.get("channel"), *["mention_everyone"] * everyone)
        if everyone and "@everyone" not in content:
            content = text(f"@everyone {content}", "message with its ping", 2000)
        mentions = discord.AllowedMentions.none()
        mentions.everyone = everyone
        await channel.send(content, allowed_mentions=mentions)
        return f"The message is sent to #{channel.name}."

    async def start_poll(self, guild, data):
        answers = data.get("answers")
        if not isinstance(answers, list) or not 2 <= len(answers) <= 10:
            abort(400, "Give 2 to 10 answers.")
        poll = discord.Poll(text(data.get("question"), "question", 300), timedelta(days=whole(data.get("days"), "days", 32)),
                            multiple=yes_or_no(data.get("multiple"), "multiple"))
        for answer in answers:
            poll.add_answer(text=text(answer, "answer", 55))
        channel = self.text_channel(guild, data.get("channel"), "create_polls")
        await channel.send(poll=poll, allowed_mentions=discord.AllowedMentions.none())
        return f"The poll is in #{channel.name}."

    async def change_settings(self, guild, data):
        afk, memories, awards = map(self.bot.get_cog, ("AutoAFK", "OnThisDay", "Awards"))
        # Check everything before changing anything
        if not data or data.keys() - {"afk_timeout", "memory_channel", "awards"}:
            abort(400, "There is no such setting.")
        if "afk_timeout" in data:
            whole(data["afk_timeout"], "minutes", 1440)
        if "awards" in data:
            yes_or_no(data["awards"], "awards")
        wanted = data.get("memory_channel")
        channel = None if wanted is None else self.text_channel(guild, wanted, "read_message_history")
        answers = []

        async def send(answer):
            # The page shows the hour in the visitor's own time
            answers.append(answer.replace("*", "").replace(" here every day at 10:00 UTC", f" in #{channel} every day"))

        ctx = SimpleNamespace(guild=guild, channel=channel, send=send)  # as if somebody typed the command there
        if "afk_timeout" in data:
            await afk.set_timeout(ctx, data["afk_timeout"])
        if "memory_channel" in data:
            await (memories.turn_on if channel else memories.turn_off)(ctx)
        if "awards" in data:
            awards.off.pop(guild.id, None)
            if not data["awards"]:
                awards.off[guild.id] = 1
            problem = settings.save("awards_off", awards.off)
            answers.append(f"The weekly awards and the wrapped are {'on' if data['awards'] else 'off'}.{problem}")
        return " ".join(answers)


async def setup(bot):
    await bot.add_cog(Dashboard(bot))
