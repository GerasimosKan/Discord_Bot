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
- Everything the bot saves (songs, settings, points) is in `app/music`; mount a volume at `/app/app/music` to keep it after an update
- Music controls: queue, pause, loop and volume
- Buttons under the current song, and a menu of radio stations and saved songs when you type `!play`
- `!guess` plays the first 15 seconds of a saved song, and the first to type its name gets a point; `!top` shows the points
- Entrance sounds: attach a sound file to `!intro`, and the bot plays its first 10 seconds when you join its voice channel
- Leaves the voice channel after 5 minutes without people in it
- Moves members who are muted for 3 minutes to the server's AFK channel; `!set_afk_timeout` changes the time
- Weekly awards every Sunday evening: most time in voice, AFK king and top song; `!awards` shows who leads so far
- Welcomes new members and gives theme roles
- `!onthisday` shows something posted in the channel on this date in an earlier year; `!onthisday on` does it every day

## :bookmark_tabs: Roadmap
- Play music from spotify
- Web GUI Control (On works)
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
