from .fuel import Fuel

# Register the cog under the lowercase package name so `?help fuel` and
# [p]unload fuel resolve; config paths key off the class name.
Fuel.__cog_name__ = "fuel"


async def setup(bot):
    await bot.add_cog(Fuel(bot))