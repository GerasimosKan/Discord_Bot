import discord
from discord.ext import commands
from flask import Flask, render_template
import logging
import threading
import os

class Dashboard(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # Internet scanners would flood the log with one line per request
        logging.getLogger("werkzeug").setLevel(logging.WARNING)
        
        # Define the path for the dashboard folder
        dashboard_folder = os.path.join(os.path.dirname(__file__), '..', 'dashboard')

        self.flask_app = Flask(__name__,
                            template_folder=os.path.join(dashboard_folder, 'templates'))

        @self.flask_app.route('/')
        def home():
            # The page is up before the bot has logged in
            bot_name = self.bot.user.name if self.bot.user else "Discord Bot"
            return render_template('index.html', bot_name=bot_name)
        self.start_flask_server()

    def start_flask_server(self):
        def run_flask():
            port = int(os.getenv("DASHBOARD_PORT", "8080"))
            self.flask_app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)

        flask_thread = threading.Thread(target=run_flask)
        flask_thread.daemon = True
        flask_thread.start()

async def setup(bot):
    await bot.add_cog(Dashboard(bot))