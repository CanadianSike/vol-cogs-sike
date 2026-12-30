from .carinfo import CarInfo

# Register the cog under the lowercase package name: discord.py's get_cog()
# (used by `?help <cog>` and `[p]unload <cog>`) is case-sensitive, and the
# class name "CarInfo" would make the lowercase form silently fail.
# Config paths key off the class name, so existing settings stay put.
CarInfo.__cog_name__ = "carinfo"


async def setup(bot):
    await bot.add_cog(CarInfo(bot))
