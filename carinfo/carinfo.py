"""Carinfo cog — per-member garage tracking backed by PostgreSQL.

Commands:
  ?caradd      add a car to your garage (interactive flow — brand, model, tune, mods)
  ?garage      show your garage: cars, mods, tune status
  ?carremove   scrap a car from your garage (with confirmation)
  ?carrev      update a car's tune revision (hybrid: prefix and /)
  ?cartune     set whether a car is currently tuned (hybrid: prefix and /)
  ?carmodadd   add mods to one of your cars (interactive menu, or by hand)
  ?carmoddel   remove mods from one of your cars (menu, or by hand)
  ?db          owner-only database management panel
"""

import discord
from discord import ui, app_commands
from redbot.core import commands, Config

from .carmodels_obj import UserCarInfo, CarAddStart, ScrapConfirm, ModPicker, _car_label, _car_emoji
from .database_obj import (
    CarDatabase,
    DatabaseNotConfigured,
    DB_NOT_SET_UP,
    DbPanel,
    normalize_revision,
)


class CarInfo(commands.Cog):
    """Track your garage: cars, mods, and tune revisions per member."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier=1478474716, force_registration=True
        )
        self.config.register_global(
            db_host="",
            db_port="5432",
            db_name="",
            db_user="",
            db_password=""
        )
        self.db = CarDatabase(self.config)

    # --- helpers ----------------------------------------------------------

    async def _resolve_car(self, user_id, query):
        """Find one of the member's cars by model name (or 'model engine').

        Returns (car_dict, None) on success or (None, error_message) on
        failure. Matching ignores case and spacing, so "mazda3" finds
        "Mazda 3".
        """
        cars = await self.db.get_cars(user_id)
        if not cars:
            return None, "Your garage is empty. Add a car with `?caradd`!"

        def norm(s):
            return "".join(s.lower().split())

        q = norm(query)
        hits = [
            c for c in cars
            if norm(c["model"]) == q
            or norm(f'{c["model"]} {c["engine_size"]}') == q
        ]
        if not hits:
            hits = [c for c in cars if q in norm(c["model"])]
        if not hits:
            return None, f"No car matching **{query}** in your garage. Check `?garage`."
        if len(hits) > 1:
            listing = "\n".join(
                f"• {c['vendor']} {c['model']} {c['engine_size']}" for c in hits
            )
            return None, (
                f"Multiple cars match **{query}**:\n{listing}\n"
                "Be more specific — use the full model name."
            )
        return hits[0], None

    # --- commands ----------------------------------------------------------

    @commands.command(name="caradd")
    async def caradd(self, ctx):
        """Add a car to your garage (interactive — private flow)."""
        grab_user = UserCarInfo(ctx.author.id, self.db)
        view = CarAddStart(car_obj=grab_user)
        await ctx.send(
            "Click **Start** to add a car — the brand/model/engine dropdowns "
            "will be private (only you will see them).",
            view=view,
        )

    @commands.command(name="garage", aliases=["carlist"])
    async def garage(self, ctx):
        """Show your garage: cars, mods, and tune status."""
        try:
            cars = await self.db.get_cars(ctx.author.id)
            mods = await self.db.get_car_mods(ctx.author.id)
        except DatabaseNotConfigured:
            return await ctx.send(DB_NOT_SET_UP)

        if not cars:
            return await ctx.send(
                "Your garage is empty. You should add some cars! `?caradd`"
            )

        blocks = []
        tuned_count = 0
        for car in cars:
            label = _car_label(car)
            emoji = _car_emoji(car)
            if car["is_tuned"]:
                tuned_count += 1
                rev = car["tune_revision"]
                if rev and rev != "N/A":
                    status = f"{emoji} **{label}** — Tuned · REV {rev}"
                else:
                    status = f"{emoji} **{label}** — Tuned"
            else:
                status = f"{emoji} **{label}** — Not tuned"
            car_mods = mods.get(car["id"], [])
            if car_mods:
                mod_text = ", ".join(car_mods)
                if len(mod_text) > 800:
                    mod_text = mod_text[:797] + "…"
                status += f"\n🔧 *{mod_text}*"
            blocks.append(status)

        n = len(cars)
        plural = "s" if n != 1 else ""
        if tuned_count == n:
            summary = f"{n} car{plural} · all tuned"
        elif tuned_count == 0:
            summary = f"{n} car{plural} · none tuned"
        else:
            summary = f"{n} cars · {tuned_count} tuned"

        embed = discord.Embed(
            title=f"🚗 {ctx.author.display_name}'s Garage",
            description="\n\n".join(blocks),
            color=discord.Color.blurple(),
        )
        embed.set_thumbnail(url=ctx.author.display_avatar.url)
        embed.set_footer(text=summary)
        await ctx.send(embed=embed)

    @commands.command(name="carremove")
    async def carremove(self, ctx):
        """Remove a car from your garage (with confirmation)."""
        try:
            cars = await self.db.get_cars(ctx.author.id)
        except DatabaseNotConfigured:
            return await ctx.send(DB_NOT_SET_UP)

        if not cars:
            return await ctx.send("Your garage is empty. You should add some cars!")

        options = [
            discord.SelectOption(
                label=_car_label(car)[:100],
                description=(
                    f"Tuned — REV {car['tune_revision']}"
                    if car["is_tuned"]
                    else "Not tuned"
                )[:100],
                value=str(car["id"]),
            )
            for car in cars
        ]
        select = ui.Select(
            placeholder="Choose a car to remove...",
            options=options,
            min_values=1,
            max_values=1,
        )

        async def select_callback(interaction: discord.Interaction):
            if interaction.user.id != ctx.author.id:
                return await interaction.response.send_message(
                    "This isn't your garage flow — run `?carremove` yourself.",
                    ephemeral=True,
                )
            car_id = int(select.values[0])
            car = next(c for c in cars if c["id"] == car_id)
            label = _car_label(car)
            await interaction.response.edit_message(
                content=f"Scrap **{label}** and send it to Harold?",
                view=ScrapConfirm(self.db, ctx.author.id, car_id, label),
            )

        select.callback = select_callback
        view = ui.View()
        view.add_item(select)
        await ctx.send("Choose a car to scrap from your garage:", view=view)

    @commands.hybrid_command(
        name="carrev", description="Update the tune revision of one of your cars!"
    )
    @app_commands.describe(
        model_name='The model of your car. Ex. "Mazda3".',
        new_revision='The new revision version. Ex. "1.0", "1.1", "2.3" (the "v" is optional)',
    )
    async def carrev(self, ctx: commands.Context, model_name: str, new_revision: str):
        async with ctx.typing():  # Needed for "/" commands to work in this context
            try:
                new_revision = normalize_revision(new_revision)
            except ValueError as e:
                return await ctx.send(f"\u274c {e}\nEx. `?carrev Mazda3 1.1`")
            try:
                car, err = await self._resolve_car(ctx.author.id, model_name)
                if err:
                    return await ctx.send(err)
                updated = await self.db.update_revision(
                    ctx.author.id, car["id"], new_revision
                )
                if updated:
                    await ctx.send(
                        f"✅ Successfully updated **{car['model']}** to revision "
                        f"**{new_revision}**!"
                    )
                else:
                    await ctx.send("❌ Could not update that car — check `?garage`.")
            except DatabaseNotConfigured:
                await ctx.send(DB_NOT_SET_UP)

    @commands.hybrid_command(
        name="cartune", description="Set whether one of your cars is currently tuned!"
    )
    @app_commands.describe(
        model_name='The model of your car. Ex. "Mazda3".',
        tuned='yes/no — is the car tuned right now?',
    )
    async def cartune(self, ctx: commands.Context, model_name: str, tuned: str):
        answer = tuned.strip().lower()
        if answer in ("yes", "y", "on", "true", "tuned"):
            want = True
        elif answer in ("no", "n", "off", "false", "untuned"):
            want = False
        else:
            return await ctx.send(
                "Please answer yes or no. Ex. `?cartune Mazda3 yes`"
            )
        async with ctx.typing():
            try:
                car, err = await self._resolve_car(ctx.author.id, model_name)
                if err:
                    return await ctx.send(err)
                await self.db.set_tuned(ctx.author.id, car["id"], want)
                if want:
                    await ctx.send(
                        f"✅ **{car['model']}** marked as tuned. Keep the revision "
                        f"current with `?carrev {car['model']} <rev>`!"
                    )
                else:
                    await ctx.send(f"**{car['model']}** marked as not tuned.")
            except DatabaseNotConfigured:
                await ctx.send(DB_NOT_SET_UP)

    @commands.command(name="carmodadd")
    async def carmodadd(self, ctx, model_name: str = None, *, mod_name: str = None):
        """Add mods to one of your cars.

        ?carmodadd                          — menu: pick a car, then mods
        ?carmodadd Mazda3                   — menu for that car
        ?carmodadd Mazda3 Custom Mod Name   — add by hand
        """
        # manual path (car AND mod given) — unchanged behaviour
        if model_name and mod_name:
            try:
                car, err = await self._resolve_car(ctx.author.id, model_name)
                if err:
                    return await ctx.send(err)
                added = await self.db.add_mod(ctx.author.id, car["id"], mod_name)
                if added:
                    await ctx.send(f"🔧 Added **{mod_name}** to your **{car['model']}**.")
                else:
                    await ctx.send(
                        f"**{mod_name}** is already listed on your **{car['model']}**."
                    )
            except DatabaseNotConfigured:
                await ctx.send(DB_NOT_SET_UP)
            return

        # interactive path
        try:
            cars = await self.db.get_cars(ctx.author.id)
        except DatabaseNotConfigured:
            return await ctx.send(DB_NOT_SET_UP)
        if not cars:
            return await ctx.send(
                "Your garage is empty. You should add some cars! `?caradd`"
            )

        if model_name:
            # car named on the command line — go straight to its mod menu
            car, err = await self._resolve_car(ctx.author.id, model_name)
            if err:
                return await ctx.send(err)
            view = ModPicker(self.db, ctx.author.id, car, [], "add")
            return await ctx.send(
                f"Pick mods to add to **{_car_label(car)}**:", view=view
            )

        # no arguments — car dropdown first
        options = [
            discord.SelectOption(
                label=_car_label(car)[:100],
                description=(
                    f"Tuned — REV {car['tune_revision']}"
                    if car["is_tuned"]
                    else "Not tuned"
                )[:100],
                value=str(car["id"]),
            )
            for car in cars
        ]
        select = ui.Select(
            placeholder="Choose a car...",
            options=options,
            min_values=1,
            max_values=1,
        )

        async def select_callback(interaction: discord.Interaction):
            if interaction.user.id != ctx.author.id:
                return await interaction.response.send_message(
                    "This isn't your garage flow — run `?carmodadd` yourself.",
                    ephemeral=True,
                )
            car_id = int(select.values[0])
            car = next(c for c in cars if c["id"] == car_id)
            await interaction.response.edit_message(
                content=f"Pick mods to add to **{_car_label(car)}** (multi-select):",
                view=ModPicker(self.db, ctx.author.id, car, [], "add"),
            )

        select.callback = select_callback
        view = ui.View()
        view.add_item(select)
        await ctx.send("Choose a car to mod:", view=view)

    @commands.command(name="carmoddel")
    async def carmoddel(self, ctx, model_name: str = None, *, mod_name: str = None):
        """Remove mods from one of your cars.

        ?carmoddel                          — menu: pick a car, then mods
        ?carmoddel Mazda3                   — menu for that car
        ?carmoddel Mazda3 Custom Mod Name   — remove by hand
        """
        # manual path (car AND mod given) — unchanged behaviour
        if model_name and mod_name:
            try:
                car, err = await self._resolve_car(ctx.author.id, model_name)
                if err:
                    return await ctx.send(err)
                removed = await self.db.delete_mod(ctx.author.id, car["id"], mod_name)
                if removed:
                    await ctx.send(
                        f"🗑️ Removed **{mod_name}** from your **{car['model']}**."
                    )
                else:
                    await ctx.send(
                        f"No mod matching **{mod_name}** on your **{car['model']}**."
                    )
            except DatabaseNotConfigured:
                await ctx.send(DB_NOT_SET_UP)
            return

        # interactive path
        try:
            cars = await self.db.get_cars(ctx.author.id)
            mods = await self.db.get_car_mods(ctx.author.id)
        except DatabaseNotConfigured:
            return await ctx.send(DB_NOT_SET_UP)
        if not cars:
            return await ctx.send(
                "Your garage is empty. You should add some cars! `?caradd`"
            )

        if model_name:
            # car named on the command line — go straight to its mod menu
            car, err = await self._resolve_car(ctx.author.id, model_name)
            if err:
                return await ctx.send(err)
            car_mods = mods.get(car["id"], [])
            if not car_mods:
                return await ctx.send(
                    f"**{_car_label(car)}** has no mods yet — add some with `?carmodadd`."
                )
            view = ModPicker(self.db, ctx.author.id, car, car_mods, "del")
            return await ctx.send(
                f"Pick mods to remove from **{_car_label(car)}**:", view=view
            )

        # no arguments — car dropdown first (only cars that have mods)
        modded_cars = [c for c in cars if mods.get(c["id"])]
        if not modded_cars:
            return await ctx.send(
                "None of your cars have mods yet — add some with `?carmodadd`."
            )
        options = [
            discord.SelectOption(
                label=_car_label(car)[:100],
                description=(
                    f"Tuned — REV {car['tune_revision']}"
                    if car["is_tuned"]
                    else "Not tuned"
                )[:100],
                value=str(car["id"]),
            )
            for car in modded_cars
        ]
        select = ui.Select(
            placeholder="Choose a car...",
            options=options,
            min_values=1,
            max_values=1,
        )

        async def select_callback(interaction: discord.Interaction):
            if interaction.user.id != ctx.author.id:
                return await interaction.response.send_message(
                    "This isn't your garage flow — run `?carmoddel` yourself.",
                    ephemeral=True,
                )
            car_id = int(select.values[0])
            car = next(c for c in cars if c["id"] == car_id)
            car_mods = mods.get(car_id, [])
            if not car_mods:
                return await interaction.response.edit_message(
                    content=(
                        f"**{_car_label(car)}** has no mods — add some with "
                        "`?carmodadd`."
                    ),
                    view=ui.View(),
                )
            await interaction.response.edit_message(
                content=f"Pick mods to remove from **{_car_label(car)}**:",
                view=ModPicker(self.db, ctx.author.id, car, car_mods, "del"),
            )

        select.callback = select_callback
        view = ui.View()
        view.add_item(select)
        await ctx.send("Choose a car to un-mod:", view=view)

    # --- owner tools ---------------------------------------------------------

    @commands.command(name="db", hidden=True)
    @commands.is_owner()
    async def db(self, ctx):
        """Owner-only database management panel."""
        await ctx.send(
            "Database management — the form below opens privately "
            "(only you can see it):",
            view=DbPanel(self, ctx.author.id),
        )