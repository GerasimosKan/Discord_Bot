import asyncio
import os
import random
import re
from datetime import timedelta
from io import BytesIO
import discord
from discord.ext import commands
from PIL import Image
import aiohttp


WHO_QUESTIONS = [f"Who is most likely to {deed}?" for deed in (
    "become famous",
    "survive a zombie apocalypse",
    "win a game show",
    "adopt every stray cat in the neighbourhood",
    "laugh at their own joke before finishing it",
    "talk to a dog as if it were an old friend",
    "live on a small island and love it",
    "plan a surprise party",
    "know the lyrics to every song",
    "cook a feast for the whole server",
    "move to a cabin in the mountains",
    "travel around the world with just a backpack",
    "write a best-selling book",
    "be picked first for a quiz team",
    "befriend a stranger on the bus",
    "invent something we all end up using",
    "give the best advice",
    "star in their own cooking show",
    "find a shortcut that takes twice as long",
    "keep a plant alive for twenty years",
    "cheer everyone up on a bad day",
    "start a dance in the middle of a party",
    "be the first one on Mars",
    "remember everyone's birthday",
    "build the best sandcastle",
    "name their car",
    "take a hundred photos of one sunset",
    "beat everyone at a board game",
    "open a little café by the sea",
    "tell the best story around a campfire",
)]


class Commands(commands.Cog):
    """List of custom commands"""

    def __init__(self, bot):
        self.bot = bot

    # Revoke Command
    @commands.command(title="Revoke", description=f"Revoke channels messages")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def revoke(self, ctx, limit: int):
        """Revokes a specified number of messages in the channel."""
        if not 1 <= limit <= 100:
            await ctx.send("Please provide a number between 1 and 100.")
            return

        try:
            await ctx.message.delete()
            deleted = await ctx.channel.purge(limit=limit)
            await ctx.send(f"Deleted {len(deleted)} message(s).", delete_after=5)
        except discord.Forbidden:
            await ctx.send("I do not have the permissions to delete messages.")
        except discord.HTTPException:
            await ctx.send("Failed to delete messages.")

    # Purge Command
    @commands.command(
        aliases=["delete", "del"],
        title="Purge",
        description="Purges channel messages"
    )
    @commands.guild_only()
    async def purge(self, ctx, amount: int = 13):
        """Purges a specified number of messages, without exceeding the requested amount."""
        try:
            if not ctx.permissions.manage_messages:
                await ctx.send(
                    f":no_entry_sign: {ctx.author.mention}, you do not have permission to use this command."
                )
                return

            if amount < 1:
                await ctx.send(":warning: Amount must be at least 1.")
                return
            amount = min(amount, 13)

            await asyncio.sleep(1)
            deleted_messages = await ctx.channel.purge(limit=amount + 1)

            await ctx.send(
                f":white_check_mark: {ctx.author.mention}, successfully purged {len(deleted_messages) - 1} messages! :wastebasket:",
                delete_after=3,
            )

        except discord.DiscordException as e:
            await ctx.send(f":x: An error occurred: {str(e)}")
        except Exception as e:
            print(f"Error in purge command: {type(e).__name__} - {e}")

    # Poll Command
    @commands.command(
        help="Start a poll for one day: `!poll Question | answer | answer`. With only a question, people vote yes or no.",
        usage="<question> | [answer] | [answer]"
    )
    @commands.guild_only()
    @commands.has_permissions(send_polls=True)
    @commands.bot_has_permissions(send_polls=True)
    async def poll(self, ctx, *, question):
        # Polls show plain text, so turn the codes of mentions and server emoji into names.
        # Only after splitting, because a name can contain a |
        names = commands.clean_content(fix_channel_mentions=True)
        question, *answers = [re.sub(r"<a?(:\w+:)\d+>", r"\1", await names.convert(ctx, part)).strip()
                              for part in question.split("|")]
        answers = [answer for answer in answers if answer] or ["Yes", "No"]
        if not 1 <= len(question) <= 300:
            return await ctx.send("❌ Start with a question of at most 300 characters: `!poll Question | answer | answer`")
        if not 2 <= len(answers) <= 10 or max(map(len, answers)) > 55:
            return await ctx.send("❌ Give 2 to 10 answers of at most 55 characters each, with `|` between them.")
        poll = discord.Poll(question, timedelta(days=1))
        for answer in answers:
            poll.add_answer(text=answer)
        await ctx.send(poll=poll)

    # Who Command
    @commands.command(help="Ask who is most likely to do something, as a poll with up to 5 random people as answers.")
    @commands.has_permissions(send_polls=True)
    @commands.bot_has_permissions(send_polls=True)
    @commands.guild_only()
    async def who(self, ctx):
        # permissions_for also works in threads
        people = [member for member in ctx.guild.members
                  if not member.bot and ctx.channel.permissions_for(member).read_messages]
        if len(people) < 2:
            return await ctx.send("❌ I need at least 2 people who can read this channel.")
        poll = discord.Poll(random.choice(WHO_QUESTIONS), timedelta(days=1))
        for member in random.sample(people, min(5, len(people))):
            poll.add_answer(text=member.display_name)
        await ctx.send(poll=poll)

    # MyID Command
    @commands.command(aliases=["id", "ID"])
    async def my_id(self, ctx):
        """Blepeis tin tautotita sou"""
        try:
            img = Image.open("./images/id.jpg")
            author = ctx.message.author
            
            # Get avatar URL with fallback to default avatar
            avatar_url = str(author.avatar.url) if author.avatar else str(author.default_avatar.url)
            
            # Create a new session for this request
            async with aiohttp.ClientSession() as session:
                async with session.get(avatar_url) as resp:
                    if resp.status == 200:
                        pfp = Image.open(BytesIO(await resp.read()))
                    else:
                        await ctx.send("Failed to download avatar image.")
                        return

            pfp = pfp.convert("RGBA").resize((178, 180))
            img.paste(pfp, (119, 63), pfp)
            
            # Save to bytes instead of file
            with BytesIO() as image_binary:
                img.save(image_binary, 'JPEG')
                image_binary.seek(0)
                await ctx.send(file=discord.File(fp=image_binary, filename='MyID.jpg'))
                
        except Exception as e:
            await ctx.send(f"An error occurred: {type(e).__name__} - {e}")

    # Ptixio Command
    @commands.command(aliases=["paper", "ptixio"])
    async def certificate(self, ctx):
        """Ptixio"""
        try:
            img = Image.open("./images/paper.png")
            author = ctx.message.author
            
            # Get avatar URL with fallback to default avatar
            avatar_url = str(author.avatar.url) if author.avatar else str(author.default_avatar.url)
            
            # Create a new session for this request
            async with aiohttp.ClientSession() as session:
                async with session.get(avatar_url) as resp:
                    if resp.status == 200:
                        pfp = Image.open(BytesIO(await resp.read()))
                    else:
                        await ctx.send("Failed to download avatar image.")
                        return

            pfp = pfp.convert("RGBA").resize((200, 200))
            img.alpha_composite(pfp, (430, 253))
            
            # Save to bytes instead of file
            with BytesIO() as image_binary:
                img.save(image_binary, 'PNG')
                image_binary.seek(0)
                await ctx.send(file=discord.File(fp=image_binary, filename='paper.png'))
                
        except Exception as e:
            await ctx.send(f"An error occurred: {type(e).__name__} - {e}")

async def setup(bot):
    await bot.add_cog(Commands(bot))