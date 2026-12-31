from .emojimanager import EmojiManager

# Register the cog under the lowercase package name so `?help emojimanager` and
# [p]unload emojimanager resolve; config paths key off the class name.
EmojiManager.__cog_name__ = "emojimanager"


async def setup(bot):
    await bot.add_cog(EmojiManager(bot))