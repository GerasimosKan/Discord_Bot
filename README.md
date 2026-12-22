# Discord_Bot

A simple Discord Bot that you can either invite to your server or copy the code and modify it to make it your own \
Feel free to do both  :wink::upside_down_face:
## :monocle_face: Features 

- Docker
- Clear chat
- Custom Status
- Hand-made memes
- New Help command
- One `!play` command for radio, saved songs, attached sound files and YouTube
- Attached sound files are saved in `app/music`; mount a volume at `/app/app/music` to keep them after an update
- Music controls: queue, pause, loop and volume
- Welcomes new members and gives theme roles

## :bookmark_tabs: Roadmap
- Play music from spotify
- Web GUI Control (On works)
- Auto responds with AI
- Revoke deleted messages


## :rocket: Deployment

Just run the command 
> docker build -t elas_app:latest . && docker run -d -p 8949:8949 --restart always --name elas-app-container elas_app:latest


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
