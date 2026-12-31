"""UI views + data holder for the !caradd garage flow.

Every view here belongs to one member's flow: only the member who ran the
command may click it, and the flow always ends in exactly one confirmation.
"""

import discord
from discord import ui

from .database_obj import DatabaseNotConfigured, DB_NOT_SET_UP, normalize_revision


class UserCarInfo:
    """Place holder for one member's in-progress car entry."""

    def __init__(self, user_id, db=None):
        self.user_id = user_id
        self.db = db
        self.vendor = None
        self.model = None
        self.engine_size = None
        self.is_tuned = None
        self.tune_revision = None


async def _save_car_entry(interaction, car_obj):
    """Save the in-progress car; reports the result in exactly one message.

    On a successful add, follows up with the mods yes/no prompt.
    The caller must defer(ephemeral=True) first.
    """
    try:
        added = await car_obj.db.add_car(
            car_obj.user_id, car_obj.vendor, car_obj.model,
            car_obj.engine_size, car_obj.is_tuned, car_obj.tune_revision,
        )
    except DatabaseNotConfigured:
        await interaction.followup.send(DB_NOT_SET_UP, ephemeral=True)
        return False
    if added:
        await interaction.followup.send(
            f"✅ **{car_obj.vendor} {car_obj.model} {car_obj.engine_size}** "
            "added to your garage!",
            ephemeral=True,
        )
        await _offer_mods(interaction, car_obj)
    else:
        await interaction.followup.send(
            "That car is already in your garage — nothing added.",
            ephemeral=True,
        )
    return True


async def _offer_mods(interaction, car_obj):
    """After a fresh add: ask (ephemerally) whether to mod the car right away.

    The car now exists in the DB, so look up its id — vendor+model+engine
    is unique per user — and hand ModPicker a real car dict.
    """
    cars = await car_obj.db.get_cars(car_obj.user_id)
    car = next(
        (
            c for c in cars
            if c["vendor"] == car_obj.vendor
            and c["model"] == car_obj.model
            and c["engine_size"] == car_obj.engine_size
        ),
        None,
    )
    if car is None:
        return
    await interaction.followup.send(
        content=f"🔧 Want to add mods to **{_car_label(car)}** now?",
        view=AddModsPrompt(car_obj, car),
        ephemeral=True,
    )


class GarageView(discord.ui.View):
    """Base for the !caradd flow views — only the invoking member may click."""

    def __init__(self, car_obj, timeout=600):
        super().__init__(timeout=timeout)
        self.car = car_obj

    async def _check_member(self, interaction):
        if interaction.user.id != self.car.user_id:
            await interaction.response.send_message(
                "This isn't your garage flow — run `?caradd` for your own car.",
                ephemeral=True,
            )
            return False
        return True

    async def _reject_and_reset(self, interaction):
        """A non-owner poked one of the dropdowns. Tell them off (only they
        see it) AND re-render the shared message from the owner's saved state,
        so their pick doesn't stick on screen for everyone. Red prefix
        commands can't post ephemeral flow messages, so this is the best we
        can do about stray selections."""
        await interaction.response.send_message(
            "This isn't your garage flow — run `?caradd` for your own car.",
            ephemeral=True,
        )
        try:
            await interaction.message.edit(view=type(self)(self.car))
        except discord.HTTPException:
            pass
        return False

    async def _close_flow(self, interaction):
        """Strip the buttons from the flow message once it's done."""
        try:
            await interaction.message.edit(view=discord.ui.View())
        except discord.HTTPException:
            pass


#*************************************************************************************************
# Brand selection
#*************************************************************************************************
class CarBrands(GarageView):
    @discord.ui.button(label="Mazda", style=discord.ButtonStyle.primary)
    async def mazda_callback(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_member(interaction):
            return
        self.car.vendor = "Mazda"
        await interaction.response.edit_message(
            content="Pick your model and engine:", view=MazdaList(self.car)
        )

    @discord.ui.button(label="Toyota", style=discord.ButtonStyle.primary)
    async def toyota_callback(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_member(interaction):
            return
        self.car.vendor = "Toyota"
        await interaction.response.edit_message(
            content="Pick your Toyota model:", view=ToyotaList(self.car)
        )

    @discord.ui.button(label="Volkswagen", style=discord.ButtonStyle.primary)
    async def vw_callback(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_member(interaction):
            return
        self.car.vendor = "Volkswagen"
        await interaction.response.edit_message(
            content="Pick your Volkswagen model:", view=VWList(self.car)
        )


#*************************************************************************************************
# Private flow gate — ?caradd posts this one public message; the real dropdowns
# go out ephemerally so only the invoking member ever sees (or fumbles) them.
#*************************************************************************************************
class CarAddStart(GarageView):
    """Public 'click to start' gate for ?caradd.

    A prefix command has no interaction, so it can't post an ephemeral flow
    message directly. This view is the one public message: when the owner
    clicks Start (which *is* an interaction), the actual brand/model/engine
    dropdowns are sent ephemerally — invisible to everyone else, so nobody
    can watch or stray-pick their way through someone else's garage flow.
    """

    @discord.ui.button(label="Start", style=discord.ButtonStyle.success, emoji="🚗")
    async def start_callback(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.car.user_id:
            await interaction.response.send_message(
                "This isn't your garage flow — run `?caradd` for your own car.",
                ephemeral=True,
            )
            return
        # Owner clicked: hand them the real flow, privately.
        await interaction.response.send_message(
            "Pick your car brand:", view=CarBrands(self.car), ephemeral=True
        )
        # Retire the public start button so it can't be re-clicked or poked.
        try:
            await interaction.message.edit(
                content="Flow started — the selection dropdowns are only visible to you.",
                view=discord.ui.View(),
            )
        except discord.HTTPException:
            pass


#*************************************************************************************************
# Mazda model + engine selection
#*************************************************************************************************
# Engine options per model — generation-aware. MZR-era and Skyactiv-era cars
# are separate entries and every engine is tagged with its family, so an MZR
# motor is never confused with a Skyactiv one. Changing the model resets the
# engine pick (the old engine may not fit the new model).
MAZDA_MODEL_DESC = {
    "Mazda 2 (MZR · 2007-14)": "DY/DE — 1.3/1.5 L MZR",
    "Mazda 2 (Skyactiv · 2014+)": "DJ — Skyactiv-G/D",
    "Mazda 3 (Skyactiv · 2014+)": "BM/BP — Skyactiv-G/D motors",
    "Mazda 3 (MZR · 2004-13)": "BK/BL — MZR motors, Mazdaspeed 3",
    "Mazda 6 (Skyactiv · 2013-24)": "GJ — Skyactiv-G/D motors",
    "Mazda 6 (MZR · 2003-12)": "GG/GH — MZR motors, Mazdaspeed 6",
    "Miata (Skyactiv · ND 2016+)": "ND chassis — Skyactiv-G",
    "Miata (MZR · NC 2006-15)": "NC chassis — 1.8/2.0 L MZR",
    "MX-30": "Electric crossover",
    "MPV (2000-06)": "LW — FWD minivan, Duratec V6",
    "Mazda 5 (CR · 2006-10)": "CR — compact MPV, 2.3L MZR",
    "Mazda 5 (CW · 2012-15)": "CW — compact MPV, 2.5L MZR",
    "CX-3": "Subcompact SUV",
    "CX-30": "CX-3's big brother",
    "CX-5": "Compact SUV",
    "CX-50": "Midsize SUV",
    "CX-7 (2007-12)": "ER — midsize crossover, MZR turbo",
    "CX-70": "Two-row CX-90 sibling",
    "CX-9": "Full-size 3-row SUV",
    "CX-90": "Full-size 3-row SUV",
}
MAZDA_ENGINES = {
    "Mazda 2 (MZR · 2007-14)": [
        ("1.3L MZR", "ZJ-VE · naturally aspirated"),
        ("1.5L MZR", "ZY-VE · naturally aspirated"),
    ],
    "Mazda 2 (Skyactiv · 2014+)": [
        ("1.5L Skyactiv-G", "gasoline"),
        ("1.5L Skyactiv-D", "turbo diesel"),
    ],
    "Mazda 3 (Skyactiv · 2014+)": [
        ("2.0L Skyactiv-G", "gasoline"),
        ("2.5L Skyactiv-G", "gasoline"),
        ("2.5L Turbo Skyactiv-G", "turbocharged gasoline"),
        ("1.8L Skyactiv-D", "turbo diesel"),
        ("2.2L Skyactiv-D", "SH-VPTR · turbo diesel"),
    ],
    "Mazda 3 (MZR · 2004-13)": [
        ("2.0L MZR", "LF · naturally aspirated"),
        ("2.5L MZR", "L5-VE · naturally aspirated"),
        ("2.3L Turbo MZR", "L3-VDT DISI · Mazdaspeed 3"),
        ("2.0L MZR-CD", "RF · turbo diesel · Europe"),
        ("2.2L MZR-CD", "R2 · turbo diesel · Europe"),
    ],
    "Mazda 6 (Skyactiv · 2013-24)": [
        ("2.5L Skyactiv-G", "gasoline"),
        ("2.2L Skyactiv-D", "turbo diesel"),
    ],
    "Mazda 6 (MZR · 2003-12)": [
        ("2.3L MZR", "L3 · naturally aspirated"),
        ("2.5L MZR", "L5-VE · naturally aspirated"),
        ("3.0L V6", "naturally aspirated"),
        ("3.7L V6", "Ford Duratec V6 · naturally aspirated"),
        ("2.3L Turbo MZR", "L3-VDT DISI · Mazdaspeed 6"),
        ("2.0L MZR-CD", "RF · turbo diesel · Europe"),
        ("2.2L MZR-CD", "R2 · turbo diesel · Europe"),
    ],
    "Miata (MZR · NC 2006-15)": [
        ("1.8L MZR", "L8-DE · naturally aspirated · Europe"),
        ("2.0L MZR", "LF · naturally aspirated"),
    ],
    "Miata (Skyactiv · ND 2016+)": [
        ("1.5L Skyactiv-G", "gasoline"),
        ("2.0L Skyactiv-G", "gasoline"),
    ],
    "MX-30": [
        ("Electric", "battery electric"),
    ],
    "MPV (2000-06)": [
        ("2.5L V6", "Ford Duratec · 170 hp"),
        ("3.0L V6", "Ford Duratec · 200 hp"),
    ],
    "Mazda 5 (CR · 2006-10)": [
        ("2.3L MZR", "L3-VE · naturally aspirated"),
    ],
    "Mazda 5 (CW · 2012-15)": [
        ("2.5L MZR", "L5-VE · naturally aspirated"),
    ],
    "CX-3": [
        ("2.0L Skyactiv-G", "gasoline"),
    ],
    "CX-30": [
        ("2.0L Skyactiv-G", "gasoline"),
    ],
    "CX-5": [
        ("2.5L Skyactiv-G", "gasoline"),
        ("2.5L Turbo Skyactiv-G", "turbocharged gasoline"),
        ("2.2L Skyactiv-D", "turbo diesel"),
    ],
    "CX-50": [
        ("2.5L Skyactiv-G", "gasoline"),
        ("2.5L Turbo Skyactiv-G", "turbocharged gasoline"),
    ],
    "CX-7 (2007-12)": [
        ("2.3L Turbo MZR", "L3-VDT DISI · 244 hp"),
        ("2.5L MZR", "L5-VE · naturally aspirated"),
        ("2.2L MZR-CD", "R2 · turbo diesel · Europe"),
    ],
    "CX-70": [
        ("3.3L Turbo I6", "e-Skyactiv G · mild hybrid"),
        ("2.5L PHEV", "plug-in hybrid"),
        ("3.3L Turbo Diesel I6", "e-Skyactiv D"),
    ],
    "CX-9": [
        ("2.5L Turbo Skyactiv-G", "turbocharged gasoline"),
    ],
    "CX-90": [
        ("3.3L Turbo I6", "e-Skyactiv G · mild hybrid"),
        ("2.5L PHEV", "plug-in hybrid"),
        ("3.3L Turbo Diesel I6", "e-Skyactiv D"),
    ],
}


class MazdaList(GarageView):
    """Mazda model + engine selection.

    Generation-aware: MZR-era and Skyactiv-era cars are separate entries and
    every engine is tagged with its family. Built dynamically (like
    ToyotaList) — the engine dropdown only shows engines that fit the selected
    model, and changing the model resets the engine pick.
    """

    def __init__(self, car_obj):
        super().__init__(car_obj)

        model_select = discord.ui.Select(
            placeholder="Select your Model",
            options=[
                discord.SelectOption(
                    label=model,
                    description=desc,
                    default=(model == car_obj.model),
                )
                for model, desc in MAZDA_MODEL_DESC.items()
            ],
        )
        model_select.callback = self._on_model
        self.model_select = model_select
        self.add_item(model_select)

        engines = MAZDA_ENGINES.get(car_obj.model)
        if engines:
            engine_select = discord.ui.Select(
                placeholder=f"Select engine size — {car_obj.model}",
                options=[
                    discord.SelectOption(
                        label=label,
                        description=blurb,
                        default=(label == car_obj.engine_size),
                    )
                    for label, blurb in engines
                ],
            )
            engine_select.callback = self._on_engine
            self.engine_select = engine_select
            self.add_item(engine_select)

        back = discord.ui.Button(
            label="Go back", style=discord.ButtonStyle.secondary
        )
        back.callback = self._on_back
        self.add_item(back)

        if engines:
            confirm = discord.ui.Button(
                label="Confirm", style=discord.ButtonStyle.success
            )
            confirm.callback = self._on_confirm
            self.add_item(confirm)

    async def _on_model(self, interaction):
        if not await self._check_member(interaction):
            return
        picked = self.model_select.values[0]
        if picked != self.car.model:
            self.car.model = picked
            self.car.engine_size = None  # old engine may not fit the new model
        await interaction.response.edit_message(
            content=f"**{picked}** selected — pick an engine size:",
            view=MazdaList(self.car),
        )

    async def _on_engine(self, interaction):
        if not await self._check_member(interaction):
            return
        self.car.engine_size = self.engine_select.values[0]
        await interaction.response.defer()  # Stops the spinner; no extra message

    async def _on_back(self, interaction):
        if not await self._check_member(interaction):
            return
        await interaction.response.edit_message(
            content="Pick your car brand:", view=CarBrands(self.car)
        )

    async def _on_confirm(self, interaction):
        if not await self._check_member(interaction):
            return
        if self.car.model is None or self.car.engine_size is None:
            await interaction.response.send_message(
                "Please select both a model and an engine.", ephemeral=True
            )
            return
        await interaction.response.edit_message(
            content="Are you currently tuned?", view=IsTunedButtons(self.car)
        )


#*************************************************************************************************
# Toyota model + engine selection
#*************************************************************************************************
# Engine options per model — the engine dropdown only offers engines that
# actually fit the selected model, and changing the model resets the pick.
TOYOTA_MODEL_DESC = {
    "GR Corolla": "Hot hatch — 3-cylinder turbo",
    "Corolla": "Compact sedan/hatchback",
    "Tacoma": "Midsize pickup",
    "4Runner": "Half SUV, half truck, all problem child",
    "Corolla (AE86 · 1984-87)": "Hachi-roku — RWD twin-cam, the Initial D car",
    "Supra (A80 · 1993-98)": "2JZ inline-six — the twin-turbo legend",
    "MR2 (AW11 · 1985-89)": "Mid-engine original — light, silly, wonderful",
    "MR2 (W20 · 1991-95)": "The turbo one — 3S-GTE, 200 hp",
    "Celica (T200 · 1994-99)": "Four round headlamps — ST and GT",
    "Camry (XV10 · 1992-96)": "Wide-body midsize — 5S-FE four or V6",
    "Cressida (X80 · 1989-92)": "RWD 7M-GE inline-six — the last Cressida",
    "Land Cruiser (80 Series · 1991-97)": "Solid-axle overland legend — FJ80 then FZJ80",
    "Celica (T230 · 2000-05)": "VVTL-i GT-S — the last Celica",
    "MR2 Spyder (ZZW30 · 2000-05)": "The last MR2 — soft top, mid-engine",
    "86 (ZN6 · 2012-21)": "Scion FR-S / 86 — the RWD boxer icon",
    "GR86 (ZN8 · 2022+)": "The current one — 2.4L, 228 hp",
}
TOYOTA_ENGINES = {
    "GR Corolla": ["1.6L Turbo"],
    "Corolla": ["1.8L", "2.0L"],
    "Tacoma": ["2.4L Turbo", "3.5L V6"],
    "4Runner": ["2.4L Turbo", "4.0L V6"],
    "Corolla (AE86 · 1984-87)": ["1.6L 4A-GE (GT-S)", "1.6L 4A-C (SR5)"],
    "Supra (A80 · 1993-98)": ["3.0L (2JZ-GE)", "3.0L Twin-Turbo (2JZ-GTE)"],
    "MR2 (AW11 · 1985-89)": ["1.6L (4A-GE)", "1.6L Supercharged (4A-GZE)"],
    "MR2 (W20 · 1991-95)": ["2.2L (5S-FE)", "2.0L Turbo (3S-GTE)"],
    "Celica (T200 · 1994-99)": ["1.8L (7A-FE ST)", "2.2L (5S-FE GT)"],
    "Camry (XV10 · 1992-96)": ["2.2L (5S-FE)", "3.0L V6"],
    "Cressida (X80 · 1989-92)": ["3.0L (7M-GE)"],
    "Land Cruiser (80 Series · 1991-97)": ["4.0L (3F-E)", "4.5L (1FZ-FE)"],
    "Celica (T230 · 2000-05)": ["1.8L 1ZZ-FE (GT)", "1.8L 2ZZ-GE VVTL-i (GT-S)"],
    "MR2 Spyder (ZZW30 · 2000-05)": ["1.8L 1ZZ-FE"],
    "86 (ZN6 · 2012-21)": ["2.0L Boxer (FA20)"],
    "GR86 (ZN8 · 2022+)": ["2.4L Boxer (FA24)"],
}


class ToyotaList(GarageView):
    """Toyota model + engine selection.

    Built dynamically (same pattern as MazdaList): the engine dropdown only
    shows engines for the currently selected model. Before a model is picked
    there is no engine dropdown and no Confirm.
    """

    def __init__(self, car_obj):
        super().__init__(car_obj)

        model_select = discord.ui.Select(
            placeholder="Select your Model",
            options=[
                discord.SelectOption(
                    label=model,
                    description=desc,
                    default=(model == car_obj.model),
                )
                for model, desc in TOYOTA_MODEL_DESC.items()
            ],
        )
        model_select.callback = self._on_model
        self.model_select = model_select
        self.add_item(model_select)

        engines = TOYOTA_ENGINES.get(car_obj.model)
        if engines:
            engine_select = discord.ui.Select(
                placeholder=f"Select engine size — {car_obj.model}",
                options=[
                    discord.SelectOption(
                        label=e, description=f"{e} engine option"
                    )
                    for e in engines
                ],
            )
            engine_select.callback = self._on_engine
            self.engine_select = engine_select
            self.add_item(engine_select)

        back = discord.ui.Button(
            label="Go back", style=discord.ButtonStyle.secondary
        )
        back.callback = self._on_back
        self.add_item(back)

        if engines:
            confirm = discord.ui.Button(
                label="Confirm", style=discord.ButtonStyle.success
            )
            confirm.callback = self._on_confirm
            self.add_item(confirm)

    async def _on_model(self, interaction):
        if not await self._check_member(interaction):
            return
        picked = self.model_select.values[0]
        if picked != self.car.model:
            self.car.model = picked
            self.car.engine_size = None  # old engine may not fit the new model
        await interaction.response.edit_message(
            content=f"**{picked}** selected — pick an engine size:",
            view=ToyotaList(self.car),
        )

    async def _on_engine(self, interaction):
        if not await self._check_member(interaction):
            return
        self.car.engine_size = self.engine_select.values[0]
        await interaction.response.defer()  # Stops the spinner; no extra message

    async def _on_back(self, interaction):
        if not await self._check_member(interaction):
            return
        await interaction.response.edit_message(
            content="Pick your car brand:", view=CarBrands(self.car)
        )

    async def _on_confirm(self, interaction):
        if not await self._check_member(interaction):
            return
        if self.car.model is None or self.car.engine_size is None:
            await interaction.response.send_message(
                "Please select both a model and an engine.", ephemeral=True
            )
            return
        await interaction.response.edit_message(
            content="Are you currently tuned?", view=IsTunedButtons(self.car)
        )


#*************************************************************************************************
# Volkswagen model + engine selection
#*************************************************************************************************
VW_MODEL_DESC = {
    "Golf (Mk2 · 1985-92)": "GTI-era hot hatch — 8v then 16v",
    "Golf (Mk3 · 1993-99)": "GTI 8v or VR6 — US never got the 16v",
    "Jetta (Mk2 · 1985-92)": "GLI 16v — the budget hot-sedan era",
    "Jetta (Mk3 · 1993-99)": "Wolfsburg Edition era — GLX VR6",
    "Corrado (1990-94)": "G60 supercharged, then VR6 SLC",
    "Passat (B3 · 1990-94)": "The 16v that brought Passat to America",
    "Scirocco (Mk2 · 1982-88)": "The last wedge — 16V from '86.5",
    "Golf (Mk4 · 1999-05)": "The 1.8T GTI era — plus the R32",
    "Jetta (Mk4 · 1999-05)": "1.8T-era sedan — GLX VR6 too",
    "Golf GTI (Mk5 · 2006-09)": "200-hp 2.0T — the GTI returns",
    "Rabbit (Mk5 · 2006-09)": "The 2.5 five-cylinder US Golf",
}
VW_ENGINES = {
    "Golf (Mk2 · 1985-92)": ["1.8L 8v", "1.8L 16v (GTI)", "2.0L 16v (GTI)"],
    "Golf (Mk3 · 1993-99)": ["2.0L 8v", "2.8L VR6 (GTI)"],
    "Jetta (Mk2 · 1985-92)": ["1.8L 8v", "1.8L 16v (GLI)", "2.0L 16v (GLI)"],
    "Jetta (Mk3 · 1993-99)": ["2.0L 8v", "2.8L VR6 (GLX)"],
    "Corrado (1990-94)": ["1.8L Supercharged (G60)", "2.8L VR6 (SLC)"],
    "Passat (B3 · 1990-94)": ["2.0L 16v", "2.8L VR6"],
    "Scirocco (Mk2 · 1982-88)": ["1.8L 8v", "1.8L 16v"],
    "Golf (Mk4 · 1999-05)": ["2.0L 8v", "1.8T (GTI)", "2.8L VR6", "3.2L VR6 (R32)"],
    "Jetta (Mk4 · 1999-05)": ["2.0L 8v", "1.8T", "2.8L VR6"],
    "Golf GTI (Mk5 · 2006-09)": ["2.0T FSI"],
    "Rabbit (Mk5 · 2006-09)": ["2.5L 5-cyl"],
}


class VWList(GarageView):
    """Volkswagen model + engine selection.

    Built dynamically (same pattern as ToyotaList): the engine dropdown only
    shows engines for the currently selected model. Before a model is picked
    there is no engine dropdown and no Confirm.
    """

    def __init__(self, car_obj):
        super().__init__(car_obj)

        model_select = discord.ui.Select(
            placeholder="Select your Model",
            options=[
                discord.SelectOption(
                    label=model,
                    description=desc,
                    default=(model == car_obj.model),
                )
                for model, desc in VW_MODEL_DESC.items()
            ],
        )
        model_select.callback = self._on_model
        self.model_select = model_select
        self.add_item(model_select)

        engines = VW_ENGINES.get(car_obj.model)
        if engines:
            engine_select = discord.ui.Select(
                placeholder=f"Select engine size — {car_obj.model}",
                options=[
                    discord.SelectOption(
                        label=e, description=f"{e} engine option"
                    )
                    for e in engines
                ],
            )
            engine_select.callback = self._on_engine
            self.engine_select = engine_select
            self.add_item(engine_select)

        back = discord.ui.Button(
            label="Go back", style=discord.ButtonStyle.secondary
        )
        back.callback = self._on_back
        self.add_item(back)

        if engines:
            confirm = discord.ui.Button(
                label="Confirm", style=discord.ButtonStyle.success
            )
            confirm.callback = self._on_confirm
            self.add_item(confirm)

    async def _on_model(self, interaction):
        if not await self._check_member(interaction):
            return
        picked = self.model_select.values[0]
        if picked != self.car.model:
            self.car.model = picked
            self.car.engine_size = None  # old engine may not fit the new model
        await interaction.response.edit_message(
            content=f"**{picked}** selected — pick an engine size:",
            view=VWList(self.car),
        )

    async def _on_engine(self, interaction):
        if not await self._check_member(interaction):
            return
        self.car.engine_size = self.engine_select.values[0]
        await interaction.response.defer()  # Stops the spinner; no extra message

    async def _on_back(self, interaction):
        if not await self._check_member(interaction):
            return
        await interaction.response.edit_message(
            content="Pick your car brand:", view=CarBrands(self.car)
        )

    async def _on_confirm(self, interaction):
        if not await self._check_member(interaction):
            return
        if self.car.model is None or self.car.engine_size is None:
            await interaction.response.send_message(
                "Please select both a model and an engine.", ephemeral=True
            )
            return
        await interaction.response.edit_message(
            content="Are you currently tuned?", view=IsTunedButtons(self.car)
        )



#*************************************************************************************************
# Tune status
#*************************************************************************************************
class IsTunedButtons(GarageView):
    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success)
    async def yes_callback(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_member(interaction):
            return
        self.car.is_tuned = True
        await interaction.response.send_modal(TuneRevisionInput(self.car))
        # Close the flow message so the buttons can't be re-clicked while
        # the modal is open. Cancelling the modal means starting !caradd over.
        await self._close_flow(interaction)

    @discord.ui.button(label="No", style=discord.ButtonStyle.danger)
    async def no_callback(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_member(interaction):
            return
        self.car.is_tuned = False
        self.car.tune_revision = "N/A"
        await interaction.response.defer(ephemeral=True)
        saved = await _save_car_entry(interaction, self.car)
        if saved:
            await self._close_flow(interaction)


class TuneRevisionInput(discord.ui.Modal, title="Tune Revision Input"):
    """Modal for inputting tune revision."""

    def __init__(self, car_obj):
        super().__init__()
        self.car = car_obj

    tune_revision = ui.TextInput(
        label="Tune Revision",
        placeholder="Enter your tune revision (e.g. 1.0, 1.1, 2.3 — the 'v' is optional)",
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction):
        try:
            self.car.tune_revision = normalize_revision(
                self.tune_revision.value
            )
        except ValueError as e:
            await interaction.response.defer(ephemeral=True)
            await interaction.followup.send(
                f"\u274c {e}.\nRun `?caradd` again to try once more.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        await _save_car_entry(interaction, self.car)


#*************************************************************************************************
# Post-save mods prompt (!caradd)
#*************************************************************************************************
class AddModsPrompt(GarageView):
    """Yes/no after the car is saved — jump straight into the mod picker."""

    def __init__(self, car_obj, saved_car):
        super().__init__(car_obj)
        self.saved_car = saved_car

    @discord.ui.button(label="Yes, add mods", style=discord.ButtonStyle.success)
    async def yes_callback(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_member(interaction):
            return
        await interaction.response.edit_message(
            content=(
                f"Pick mods to add to **{_car_label(self.saved_car)}** "
                "(multi-select):"
            ),
            view=ModPicker(self.car.db, self.car.user_id, self.saved_car, [], "add"),
        )

    @discord.ui.button(label="No thanks", style=discord.ButtonStyle.secondary)
    async def no_callback(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_member(interaction):
            return
        self.stop()
        await interaction.response.edit_message(
            content="All set! Add mods later with `?carmodadd`.",
            view=discord.ui.View(),
        )


#*************************************************************************************************
# Scrap confirmation (!carremove)
#*************************************************************************************************
class ScrapConfirm(discord.ui.View):
    """Confirm-or-cancel view for scrapping a car."""

    def __init__(self, db, user_id, car_id, label, timeout=120):
        super().__init__(timeout=timeout)
        self.db = db
        self.user_id = user_id
        self.car_id = car_id
        self.label = label

    async def _check_member(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This isn't your garage flow.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Yes, scrap it", style=discord.ButtonStyle.danger)
    async def scrap(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_member(interaction):
            return
        try:
            deleted = await self.db.delete_car(self.user_id, self.car_id)
        except DatabaseNotConfigured:
            await interaction.response.send_message(DB_NOT_SET_UP, ephemeral=True)
            return
        self.stop()
        if deleted:
            await interaction.response.edit_message(
                content=f"🔧 **{self.label}** has been sent to Harold for scrap. ⚰️",
                view=discord.ui.View(),
            )
        else:
            await interaction.response.edit_message(
                content="Hmm, that car's already gone.",
                view=discord.ui.View(),
            )

    @discord.ui.button(label="No, keep it", style=discord.ButtonStyle.secondary)
    async def keep(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_member(interaction):
            return
        self.stop()
        await interaction.response.edit_message(
            content=f"Kept **{self.label}**. Harold is disappointed.",
            view=discord.ui.View(),
        )


#*************************************************************************************************
# Mod catalog + picker (?carmodadd / ?carmoddel)
#*************************************************************************************************
def _car_label(car):
    """'Mazda 3 2.5L' — the vendor is dropped when the model already
    starts with it, so 'Mazda' + 'Mazda 3' doesn't render as
    'Mazda Mazda 3'."""
    vendor = (car.get("vendor") or "").strip()
    model = (car.get("model") or "").strip()
    engine = (car.get("engine_size") or "").strip()
    if vendor and model.lower().startswith(vendor.lower()):
        name = model
    elif vendor:
        name = f"{vendor} {model}"
    else:
        name = model
    return f"{name} {engine}".strip()


# Body-style emoji for garage lines: 🏎️ performance, 🛻 pickup, 🚙 SUV,
# 🚗 everything else. First keyword match wins (order matters: sports
# names like 'GR Corolla' must be checked before generic fallbacks).
_EMOJI_RULES = [
    # (keywords, emoji)
    (("gr corolla", "gr86", "gr yaris", "supra", "mx-5", "mx5", "miata",
      "86", "brz", "type r", "sti", "lancer evolution", "evo", "civic si",
      "veloster n", "focus rs", "golf r", "mr2", "celica", "corrado",
      "scirocco", "gti"), "🏎️"),
    (("tacoma", "tundra", "hilux", "ranger", "frontier", "ridgeline",
      "f-150", "f150", "f-250", "f250", "f-350", "silverado", "sierra",
      "ram 1500", "ram 2500", "ram 3500", "gladiator", "canyon",
      "colorado", "raptor"), "🛻"),
    (("4runner", "cx-", "rav4", "cr-v", "crv", "highlander", "land cruiser",
      "prado", "sequoia", "explorer", "escape", "pilot", "passport", "mdx",
      "rx ", " nx", " gx", " lx", "xc", "q5", "q7", "q3", "glc", "gle",
      "x3", "x5", "x6", "macan", "cayenne", "rogue", "murano", "tucson",
      "sorento", "sportage", "cherokee", "wrangler", "bronco", "tahoe",
      "suburban", "escalade", "durango", "corolla cross"), "🚙"),
]


def _car_emoji(car):
    """Body-style emoji for a garage line (see _EMOJI_RULES)."""
    model = (car.get("model") or "").lower()
    for keywords, emoji in _EMOJI_RULES:
        if any(k in model for k in keywords):
            return emoji
    return "🚗"


# Common mods for the garage menu, as (name, category) pairs. Category is
# shown as the option description. Discord allows max 25 options per
# select — keep the list at or under that (the picker slices defensively).
MOD_CATALOG = [
    ("Custom Tune", "engine management"),
    ("Standalone ECU", "engine management"),
    ("Turbo Kit", "forced induction"),
    ("Supercharger", "forced induction"),
    ("Downpipe", "forced induction"),
    ("Front-Mount Intercooler", "forced induction"),
    ("High-Pressure Fuel Pump", "fuel system"),
    ("Upgraded Injectors", "fuel system"),
    ("Cold Air Intake", "intake"),
    ("Cat-Back Exhaust", "exhaust"),
    ("Axle-Back Exhaust", "exhaust"),
    ("Headers", "exhaust"),
    ("Coilovers", "suspension"),
    ("Lowering Springs", "suspension"),
    ("Sway Bars", "suspension"),
    ("Strut Tower Bar", "chassis"),
    ("Big Brake Kit", "brakes"),
    ("Limited-Slip Differential", "drivetrain"),
    ("Upgraded Clutch", "drivetrain"),
    ("Short Shift Kit", "drivetrain"),
    ("Wheels and Tires", "wheels and tires"),
]


class ModPicker(discord.ui.View):
    """Multi-select menu of mods for one car.

    mode='add': options come from MOD_CATALOG; picked mods are added.
    mode='del': options come from the car's current mods; picked mods
    are removed. Only the invoking member may use it; the result is
    reported ephemerally and the menu is then disabled, same as the
    caradd flow.
    """

    def __init__(self, db, user_id, car, mod_names, mode, timeout=300):
        super().__init__(timeout=timeout)
        self.db = db
        self.user_id = user_id
        self.car = car
        self.mode = mode
        if mode == "add":
            options = [
                discord.SelectOption(
                    label=name[:100], description=cat[:100], value=name
                )
                for name, cat in MOD_CATALOG[:25]
            ]
            placeholder = "Select mods to add (pick as many as you like)..."
        else:
            options = [
                discord.SelectOption(label=name[:100], value=name)
                for name in (mod_names or [])[:25]
            ]
            placeholder = "Select mods to remove..."
        self.select = discord.ui.Select(
            placeholder=placeholder,
            options=options,
            min_values=1,
            max_values=len(options),
        )
        self.select.callback = self._on_select
        self.add_item(self.select)

    async def _check_member(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This isn't your garage flow — run the command yourself.",
                ephemeral=True,
            )
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction):
        if not await self._check_member(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        label = _car_label(self.car)
        try:
            if self.mode == "add":
                added, dupes = [], []
                for name in self.select.values:
                    if await self.db.add_mod(self.user_id, self.car["id"], name):
                        added.append(name)
                    else:
                        dupes.append(name)
                if added:
                    msg = (
                        "\U0001f527 Added **" + ", ".join(added)
                        + "** to your **" + label + "**."
                    )
                else:
                    msg = "Nothing added — those are all already on the car."
                if dupes:
                    msg += "\nAlready listed: **" + ", ".join(dupes) + "**."
            else:
                removed = []
                for name in self.select.values:
                    if await self.db.delete_mod(self.user_id, self.car["id"], name):
                        removed.append(name)
                if removed:
                    msg = (
                        "\U0001f5d1\ufe0f Removed **" + ", ".join(removed)
                        + "** from your **" + label + "**."
                    )
                else:
                    msg = "Hmm, those mods were already gone."
        except DatabaseNotConfigured:
            await interaction.followup.send(DB_NOT_SET_UP, ephemeral=True)
            return
        await interaction.followup.send(msg, ephemeral=True)
        try:
            await interaction.message.edit(view=discord.ui.View())
        except discord.HTTPException:
            pass
        self.stop()
