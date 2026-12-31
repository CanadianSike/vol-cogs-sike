from .season import Season

# Register the cog under the lowercase package name so `?help season` and
# [p]unload season resolve; config paths key off the class name.
Season.__cog_name__ = "season"


async def setup(bot):
    await bot.add_cog(Season(bot))