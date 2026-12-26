import discord
from discord.ext import commands


class CustomHelp(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def send_embed(self, ctx, embed):
        try:
            await ctx.send(embed=embed)
        except discord.Forbidden:
            await ctx.author.send(
                f"Hey, seems like I can't send any message in {ctx.channel.name} on {ctx.guild.name}\n"
                f"May you inform the server team about this issue? :slight_smile: ",
                embed=embed,
            )

    @commands.command(name="help", help="Display information about available commands.")
    async def custom_help(self, ctx, *args):
        prefix = "!"  # Change this to your command prefix

        if not args:
            emb = discord.Embed(
                title="Command Help",
                description=f"Use `{prefix}help <command>` for more details on a specific command.",
                color=discord.Color.blue(),
            )

            for cog in self.bot.cogs:
                cogs_commands = [
                    command
                    for command in self.bot.get_cog(cog).get_commands()
                    if not command.hidden
                ]

                if cogs_commands:
                    # One field per cog: Discord rejects fields over 1024 characters
                    emb.add_field(
                        name=f"{cog} Commands",
                        value="\n".join(
                            f"`{prefix}{command.name}` - {command.help}"
                            for command in cogs_commands
                        ),
                        inline=False,
                    )

        else:
            command = self.bot.get_command(" ".join(args))
            if command:
                emb = discord.Embed(
                    title=f"Help for {command.qualified_name}",
                    description=command.help,
                    color=discord.Color.green(),
                )
                emb.add_field(
                    name="Usage", value=f"`{prefix}{command.qualified_name} {command.signature}`"
                )
                if command.aliases:
                    emb.add_field(
                        name="Aliases",
                        value=", ".join(f"`{alias}`" for alias in command.aliases),
                    )
            else:
                emb = discord.Embed(
                    title="Command Not Found",
                    description=f"No command named `{' '.join(args)}` found.",
                    color=discord.Color.red(),
                )

        await self.send_embed(ctx, emb)


async def setup(bot):
    await bot.add_cog(CustomHelp(bot))