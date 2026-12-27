# Discord_Bot

A simple Discord Bot that you can either invite to your server or copy the code and modify it to make it your own \
Feel free to do both  :wink::upside_down_face:
## :monocle_face: Features 

- Docker
- Clear chat
- Polls: `!poll Question | answer | answer`
- `!who` asks "Who is most likely to ...?" as a poll, with up to 5 random people as answers
- Custom Status
- Hand-made memes
- New Help command
- One `!play` command for radio, saved songs, attached sound files and YouTube
- Everything the bot saves (songs, settings, points, statistics) is in `app/music`; mount a volume at `/app/app/music` to keep it after an update
- Music controls: queue, pause, loop and volume
- Buttons under the current song, and a menu of radio stations and saved songs when you type `!play`
- `!guess` plays the first 15 seconds of a saved song, and the first to type its name gets a point; `!top` shows the points
- Entrance sounds: attach a sound file to `!intro`, and the bot plays its first 10 seconds when you join its voice channel
- Leaves the voice channel after 5 minutes without people in it
- Moves members who are muted for 3 minutes to the server's AFK channel; `!set_afk_timeout` changes the time
- Weekly awards every Sunday evening: most time in voice, AFK king and top song; `!awards` shows who leads so far
- Badges for the last month: `!badges` shows who has the most messages, time in voice, active days, `!guess` points and AFK time
- `!wrapped` shows your year in a picture, `!wrapped @member` somebody else's and `!wrapped server` that of the whole server, which the bot also posts on 31 December
- `!wrapped dm`, or the button under the wrapped of the server, sends you yours as a private message. There you can share it in the server with one click, or forward it to a friend
- Welcomes new members and gives theme roles
- `!onthisday` shows something posted in the channel on this date in an earlier year; `!onthisday on` does it every day
- Dashboard: a web page with a password, to plan events, see who is around, write as the bot and change its settings

## :bookmark_tabs: Roadmap
- Play music from spotify
- Auto responds with AI
- Revoke deleted messages


## :rocket: Deployment

1. Copy `app/.env.example` to `app/.env` and fill in your bot token. Never commit `app/.env`.
2. In the Discord Developer Portal, under **Bot**, turn on **Server Members Intent** and **Message Content Intent**. The bot cannot start without them.
3. Run the command

```
docker build -f DOCKERFILE -t elas_app:latest . && docker run -d --env-file app/.env -p 8080:8080 -v elas-music:/app/app/music --restart always --name elas-app-container elas_app:latest
```

| Variable | Needed | Meaning |
| --- | --- | --- |
| `DISCORD_TOKEN` | yes | Your bot token from the Discord Developer Portal |
| `DASHBOARD_PORT` | no | Port of the web page, 8080 if not set. Change `-p` to match |
| `DASHBOARD_PASSWORD` | for the dashboard | Password of the web page, at least 12 characters. Nobody can log in without it |

### Dashboard

1. Set `DASHBOARD_PASSWORD` in the same place as `DISCORD_TOKEN`, with at least 12 characters, and restart the bot. A restart logs everyone out. With the Docker command above, `docker restart` keeps the old password: run `docker stop elas-app-container && docker rm elas-app-container` and then that command again. Nothing saved is lost, because it is in the volume.
2. Give the bot's role the permissions **Create Events** and **Manage Events** in your server. Without them it cannot plan events.
3. Open the page (`http://localhost:8080`, or the address of your server) and log in. On the internet, use it only behind HTTPS, or others can read the password on its way.

Whoever knows the password manages every server the bot is in, so share it only with people you trust with all of them.

For the statistics, the bot counts how many messages each member writes and how many minutes they spend in voice and in the AFK channel, per hour, and how long each person heard which song, per year. The numbers are in the database `stats.db` in `app/music` and stay there until somebody deletes them. It never keeps the text of a message or where it was written.

It counts from the day this version runs. At its first start in a server, it also reads this year's older messages there once, in the channels it can read, and keeps only how many each member wrote per hour. They count for `!wrapped`, not on the page. Time in voice and songs from before that day are not known.


## :desktop_computer: Built with

- [Python](https://www.python.org/)
- [Discord.py](https://discordpy.readthedocs.io/)
- [Docker](https://www.docker.com/)


## :black_nib: Authors

Gerasimos Kanellatos
- [github.com/GerasimosKan](https://github.com/GerasimosKan)
## :hammer_and_wrench: Support

For support, DM me on [Discord](https://discord.com/channels/@me/917786010161655818)


## 
<p align="center">
  Developed with ❤️ in Greece
</p>
