"""Fuel cog — Fuelio CSV import + mileage competition.

Commands:
  ?fuelimport   import a Fuelio CSV export (attach the file)
  ?fuel         recent fill-ups + summary for your vehicles
  ?fuelstats    per-vehicle economy stats (avg / best / worst / spend)
  ?fuelboard    server leaderboard: avg mpg, best tank, or total spend
  ?fuelundo     undo one of your recent imports (pick it from a menu)
  ?fuelsetup    owner-only database panel
"""

import discord

from redbot.core import commands, Config

from .fuel_parser import (
    FuelioParseError,
    MPGE_KWH,
    compute_tanks,
    economy_display,
    parse_fuelio_csv,
    summarize,
    vehicle_display_name,
)
from .fuel_db import (
    FuelDatabase,
    FuelDatabaseNotConfigured,
    FuelDbPanel,
    FuelUndoView,
    FUEL_DB_NOT_SET_UP,
)

MIN_TANKS_FOR_BOARD = 3
MAX_BOARD_ROWS = 10
MAX_CSV_BYTES = 8 * 1024 * 1024  # Fuelio exports are tiny; this is generous


def _fmt_date(d):
    return f"{d:%b} {d.day}, {d.year}" if d else "?"


def _fmt_miles(x):
    return f"{x:,.1f}" if x is not None else "?"


def _fmt_money(x):
    return f"${x:,.2f}" if x is not None else "?"


def _mpg_str(mpg, fuel_unit):
    """Economy figure in the vehicle's native units."""
    if mpg is None:
        return "—"
    if fuel_unit == "L":
        # L/100km is the metric convention; invert for display
        return f"{235.215 / mpg:.1f} L/100km"
    if fuel_unit == "kWh":
        return f"{mpg:.1f} mi/kWh"
    return f"{mpg:.1f} MPG"


class Fuel(commands.Cog):
    """Fuelio fuel-log import and mileage competition."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier=1478474717, force_registration=True
        )
        self.config.register_global(
            db_host="",
            db_port="5432",
            db_name="",
            db_user="",
            db_password="",
        )
        self.db = FuelDatabase(self.config)

    # --- helpers ----------------------------------------------------------

    async def _get_attachments(self, ctx):
        """CSV attachments on this message, or on the message it replies to."""
        atts = list(ctx.message.attachments)
        if not atts and ctx.message.reference and ctx.message.reference.resolved:
            atts = list(ctx.message.reference.resolved.attachments)
        return [
            a for a in atts
            if a.filename.lower().endswith(".csv") and a.size <= MAX_CSV_BYTES
        ]

    async def _import_one(self, ctx, attachment):
        """Parse + store one CSV. Returns (vehicle_name, report_dict, error)."""
        raw = await attachment.read()
        text = raw.decode("utf-8-sig", errors="replace")
        parsed = parse_fuelio_csv(text)
        vehicle = parsed["vehicle"]
        name = vehicle_display_name(vehicle)

        vehicle_id = await self.db.upsert_vehicle(ctx.author.id, name, vehicle)
        inserted, skipped = await self.db.import_logs(
            ctx.author.id, vehicle_id, parsed["logs"]
        )

        # Recompute stats from what's now stored (dedupe may have changed things)
        logs, vehicles = await self.db.fetch_user_logs(ctx.author.id, vehicle_id)
        veh = vehicles.get(vehicle_id, {"dist_unit": "mi", "fuel_unit": "gal"})
        rows = [
            {
                "date": r["log_date"],
                "odometer": float(r["odometer"]) if r["odometer"] is not None else None,
                "fuel": float(r["fuel_amount"]),
                "is_full": r["is_full"],
                "is_missed": r["is_missed"],
                "total_price": float(r["total_price"]) if r["total_price"] is not None else None,
            }
            for r in logs
        ]
        tanks = compute_tanks(rows, veh["dist_unit"], veh["fuel_unit"])
        stats = summarize(rows, tanks, veh["dist_unit"], veh["fuel_unit"])

        report = {
            "name": name,
            "inserted": inserted,
            "skipped": skipped,
            "parse_skipped": parsed["skipped_rows"],
            "stats": stats,
            "fuel_unit": veh["fuel_unit"],
        }
        return name, report, None

    # --- commands -----------------------------------------------------------

    @commands.command(name="fuelimport", aliases=["fuelio"])
    async def fuelimport(self, ctx):
        """Import a Fuelio CSV export — attach the file to your message."""
        atts = await self._get_attachments(ctx)
        if not atts:
            await ctx.reply(
                "📎 Attach a Fuelio **CSV export** to your message "
                "(or reply to a message that has one) and run `?fuelimport` again.\n"
                "Fuelio app → Settings → Backup & transfer → Export CSV."
            )
            return

        await ctx.defer()
        lines = []
        for att in atts[:5]:  # sanity cap
            try:
                name, report, _ = await self._import_one(ctx, att)
            except FuelioParseError as e:
                lines.append(f"❌ **{att.filename}**: {e}")
                continue
            except FuelDatabaseNotConfigured:
                await ctx.reply(FUEL_DB_NOT_SET_UP)
                return
            except Exception as e:  # noqa: BLE001 — report, don't crash
                lines.append(f"❌ **{att.filename}**: import failed ({e})")
                continue

            s = report["stats"]
            is_ev = report["fuel_unit"] == "kWh"
            vol_word = "charges" if is_ev else "fill-ups"
            icon = "⚡" if is_ev else "⛽"
            lines.append(
                f"✅ **{name}** — {report['inserted']} {vol_word} added, "
                f"{report['skipped']} duplicate(s) skipped"
            )
            if report["parse_skipped"]:
                lines.append(
                    f"⚠️ {report['parse_skipped']} row(s) couldn't be parsed "
                    "(missing date or volume)"
                )
            if s["first_date"]:
                lines.append(
                    f"📅 {_fmt_date(s['first_date'])} → {_fmt_date(s['last_date'])} · "
                    f"{s['fillups']} {vol_word} · {s['tanks']} tank(s) computed"
                )
            if s["avg_mpg"]:
                lines.append(
                    f"{icon} Avg {_mpg_str(s['avg_mpg'], report['fuel_unit'])} · "
                    f"spent {_fmt_money(s['total_spend'])}"
                )
        await ctx.reply("\n".join(lines) if lines else "Nothing to import.")

    @commands.command(name="fuel")
    async def fuel(self, ctx):
        """Your recent fill-ups and quick summary."""
        try:
            vehicles = await self.db.get_user_vehicles(ctx.author.id)
        except FuelDatabaseNotConfigured:
            await ctx.reply(FUEL_DB_NOT_SET_UP)
            return
        if not vehicles:
            await ctx.reply(
                "No fuel logs yet — import a Fuelio CSV with `?fuelimport`."
            )
            return

        await ctx.defer()
        embed = discord.Embed(
            title=f"⛽ {ctx.author.display_name}'s fuel",
            color=discord.Color.orange(),
        )
        for veh in vehicles:
            logs, _ = await self.db.fetch_user_logs(ctx.author.id, veh["id"])
            rows = [
                {
                    "date": r["log_date"],
                    "odometer": float(r["odometer"]) if r["odometer"] is not None else None,
                    "fuel": float(r["fuel_amount"]),
                    "is_full": r["is_full"],
                    "is_missed": r["is_missed"],
                    "total_price": float(r["total_price"]) if r["total_price"] is not None else None,
                }
                for r in logs
            ]
            tanks = compute_tanks(rows, veh["dist_unit"], veh["fuel_unit"])
            stats = summarize(rows, tanks, veh["dist_unit"], veh["fuel_unit"])

            unit = "mi" if veh["dist_unit"] != "km" else "km"
            vol_unit = "kWh" if veh["fuel_unit"] == "kWh" else "gal"
            recent = []
            for r, t in list(zip(rows, tanks))[-5:]:
                flag = ""
                if r["is_missed"]:
                    flag = " ⚠️missed"
                elif not r["is_full"]:
                    flag = " ◽partial"
                mpg = economy_display(t["mpg"], veh["fuel_unit"]) if t else "—"
                recent.append(
                    f"`{_fmt_date(r['date'])}` — {_fmt_miles(r['odometer'])} {unit}, "
                    f"{r['fuel']:.2f} {vol_unit}{flag} — {mpg}"
                )
            value = "\n".join(recent) if recent else f"*no {'charges' if veh['fuel_unit'] == 'kWh' else 'fill-ups'} yet*"
            if stats["avg_mpg"]:
                value += (
                    f"\n— avg **{_mpg_str(stats['avg_mpg'], veh['fuel_unit'])}** "
                    f"over {stats['tanks']} tank(s), {_fmt_money(stats['total_spend'])} spent"
                )
            embed.add_field(
                name=f"🚗 {veh['name']}",
                value=value[:1024],
                inline=False,
            )
        await ctx.reply(embed=embed)

    @commands.command(name="fuelstats", aliases=["fuelstat"])
    async def fuelstats(self, ctx, vehicle: str = None):
        """Detailed economy stats — optionally filter by vehicle name."""
        try:
            vehicles = await self.db.get_user_vehicles(ctx.author.id)
        except FuelDatabaseNotConfigured:
            await ctx.reply(FUEL_DB_NOT_SET_UP)
            return
        if not vehicles:
            await ctx.reply(
                "No fuel logs yet — import a Fuelio CSV with `?fuelimport`."
            )
            return

        if vehicle:
            needle = vehicle.lower()
            vehicles = [v for v in vehicles if needle in v["name"].lower()]
            if not vehicles:
                await ctx.reply(f"No vehicle matching **{vehicle}** in your fuel logs.")
                return

        await ctx.defer()
        embed = discord.Embed(
            title="📊 Fuel stats", color=discord.Color.blurple()
        )
        embed.set_footer(text=f"requested by {ctx.author.display_name}")
        for veh in vehicles:
            logs, _ = await self.db.fetch_user_logs(ctx.author.id, veh["id"])
            rows = [
                {
                    "date": r["log_date"],
                    "odometer": float(r["odometer"]) if r["odometer"] is not None else None,
                    "fuel": float(r["fuel_amount"]),
                    "is_full": r["is_full"],
                    "is_missed": r["is_missed"],
                    "total_price": float(r["total_price"]) if r["total_price"] is not None else None,
                }
                for r in logs
            ]
            tanks = compute_tanks(rows, veh["dist_unit"], veh["fuel_unit"])
            s = summarize(rows, tanks, veh["dist_unit"], veh["fuel_unit"])
            unit = "mi" if veh["dist_unit"] != "km" else "km"

            lines = [
                f"**{'Charges' if veh['fuel_unit'] == 'kWh' else 'Fill-ups'}:** {s['fillups']} ({s['tanks']} tanks computed)",
                f"**Period:** {_fmt_date(s['first_date'])} → {_fmt_date(s['last_date'])}",
            ]
            if s["avg_mpg"]:
                lines.append(
                    f"**Avg:** {_mpg_str(s['avg_mpg'], veh['fuel_unit'])} · "
                    f"**Best:** {_mpg_str(s['best_mpg'], veh['fuel_unit'])} · "
                    f"**Worst:** {_mpg_str(s['worst_mpg'], veh['fuel_unit'])}"
                )
            if s["first_odo"] is not None and s["last_odo"] is not None:
                lines.append(
                    f"**Driven:** {_fmt_miles(s['last_odo'] - s['first_odo'])} {unit} "
                    f"({ _fmt_miles(s['first_odo'])} → {_fmt_miles(s['last_odo'])})"
                )
            lines.append(
                f"**Fuel:** {s['total_fuel_gal']:.1f} "
                f"{'kWh' if veh['fuel_unit'] == 'kWh' else 'gal'} · "
                f"**Spent:** {_fmt_money(s['total_spend'])}"
            )
            embed.add_field(name=f"🚗 {veh['name']}", value="\n".join(lines), inline=False)
        await ctx.reply(embed=embed)

    @commands.command(name="fuelboard", aliases=["fuelcomp"])
    async def fuelboard(self, ctx, mode: str = "avg"):
        """Leaderboard — `?fuelboard`, `?fuelboard best`, or `?fuelboard spend`."""
        mode = (mode or "avg").lower()
        if mode not in ("avg", "best", "spend"):
            await ctx.reply("Modes: `?fuelboard` (avg MPG), `?fuelboard best`, `?fuelboard spend`.")
            return

        try:
            grouped = await self.db.fetch_all_fuel_data()
        except FuelDatabaseNotConfigured:
            await ctx.reply(FUEL_DB_NOT_SET_UP)
            return
        if not grouped:
            await ctx.reply("No fuel data yet — nobody has imported a Fuelio CSV.")
            return

        await ctx.defer()
        entries = []  # (user_id, avg_mpg, best_mpg, spend, tanks)
        for user_id, data in grouped.items():
            total_dist = total_fuel = 0.0
            best = None
            spend = 0.0
            tank_count = 0
            for veh in data["vehicles"].values():
                rows = veh["logs"]
                is_ev = veh["fuel_unit"] == "kWh"
                tanks = compute_tanks(rows, veh["dist_unit"], veh["fuel_unit"])
                for r, t in zip(rows, tanks):
                    spend += r["total_price"] or 0.0
                    if t:
                        total_dist += t["dist_mi"]
                        # Normalize energy to gallon-equivalents for MPGe comparison
                        energy = t["fuel_gal"] / MPGE_KWH if is_ev else t["fuel_gal"]
                        total_fuel += energy
                        tank_count += 1
                        # EV economy in MPGe (mi/kWh × 33.7) for fair comparison
                        eff = t["mpg"] * MPGE_KWH if is_ev else t["mpg"]
                        if best is None or eff > best:
                            best = eff
            if tank_count < MIN_TANKS_FOR_BOARD and mode != "spend":
                continue
            avg = (total_dist / total_fuel) if total_fuel > 0 else None
            entries.append((user_id, avg, best, spend, tank_count))

        if mode == "best":
            entries = [e for e in entries if e[2] is not None]
            entries.sort(key=lambda e: e[2], reverse=True)
            title = "🏆 Best single tank"
        elif mode == "spend":
            entries = [e for e in entries if e[3] > 0]
            entries.sort(key=lambda e: e[3], reverse=True)
            title = "💸 Total fuel spend"
        else:
            entries = [e for e in entries if e[1] is not None]
            entries.sort(key=lambda e: e[1], reverse=True)
            title = "⛽ Average MPG"

        if not entries:
            await ctx.reply(
                "No eligible entries yet (need at least "
                f"{MIN_TANKS_FOR_BOARD} computed tanks)."
            )
            return

        # Resolve display names
        lines = []
        medals = ["🥇", "🥈", "🥉"]
        for i, (user_id, avg, best, spend, tanks) in enumerate(entries[:MAX_BOARD_ROWS]):
            user = self.bot.get_user(user_id)
            if user is None:
                try:
                    user = await self.bot.fetch_user(user_id)
                except Exception:  # noqa: BLE001
                    user = None
            name = user.display_name if user else f"User {user_id}"
            medal = medals[i] if i < 3 else f"**{i + 1}.**"
            if mode == "best":
                detail = f"best tank **{best:.1f} MPG** · {tanks} tanks"
            elif mode == "spend":
                detail = f"**{_fmt_money(spend)}** · {tanks} tanks"
            else:
                detail = f"**{avg:.1f} MPG** avg · {tanks} tanks"
            lines.append(f"{medal} {name} — {detail}")

        embed = discord.Embed(title=title, description="\n".join(lines),
                              color=discord.Color.gold())
        # Show the requester's own rank if they didn't make the top
        own_id = ctx.author.id
        if own_id not in [e[0] for e in entries[:MAX_BOARD_ROWS]]:
            rank = next((i for i, e in enumerate(entries) if e[0] == own_id), None)
            if rank is not None:
                embed.set_footer(text=f"you're #{rank + 1} of {len(entries)}")
        await ctx.reply(embed=embed)

    @commands.command(name="fuelundo")
    async def fuelundo(self, ctx):
        """Undo one of your recent imports (pick it from the menu)."""
        try:
            batches = await self.db.fetch_recent_imports(ctx.author.id)
        except FuelDatabaseNotConfigured:
            await ctx.reply(FUEL_DB_NOT_SET_UP)
            return
        if not batches:
            await ctx.reply(
                "Nothing to undo — no imports yet. "
                "Attach a Fuelio CSV with `?fuelimport`."
            )
            return
        await ctx.reply(
            "Pick an import to undo:",
            view=FuelUndoView(self, ctx.author.id, batches),
            ephemeral=True,
        )

    @commands.command(name="fuelsetup", hidden=True)
    @commands.is_owner()
    async def fuelsetup(self, ctx):
        """Owner-only: fuel database credentials panel."""
        await ctx.send(
            "🔧 **Fuel database** — credentials are shared with the garage DB "
            "(same Postgres). Use the buttons below.",
            view=FuelDbPanel(self, ctx.author.id),
        )