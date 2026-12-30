"""Database layer for the fuel cog.

Postgres-backed Fuelio log storage (fuel_vehicles + fuel_logs), sharing the
same credentials plumbing as the carinfo cog (Red config, asyncio.to_thread
around synchronous psycopg2).

Dedupe on import: rows carrying a Fuelio UniqueId are matched on it;
rows without one fall back to (date, odometer, fuel) content matching.
Re-importing the same export is a no-op.
"""

import asyncio

import discord
from discord import ui
import psycopg2
from psycopg2.extras import RealDictCursor

FUEL_DB_NOT_SET_UP = (
    "🔧 The fuel database isn't set up yet — the bot owner needs to run "
    "`?fuelsetup` first."
)


class FuelDatabaseNotConfigured(Exception):
    """Raised when DB credentials are missing from the cog config."""


class FuelDatabase:
    """Postgres access for fuel logs. Credentials come from Red config."""

    def __init__(self, config):
        self._config = config
        self._schema_ready = False

    # --- config / connection -------------------------------------------------

    async def con_info(self):
        return {
            "host": await self._config.db_host(),
            "port": await self._config.db_port(),
            "dbname": await self._config.db_name(),
            "user": await self._config.db_user(),
            "password": await self._config.db_password(),
        }

    async def is_configured(self):
        info = await self.con_info()
        return all(info[k] for k in ("host", "port", "dbname", "user"))

    async def reset(self):
        """Clear cached state (call after changing credentials)."""
        self._schema_ready = False

    def _connect(self, info):
        return psycopg2.connect(**info)

    def _with_cursor(self, info, fn):
        conn = self._connect(info)
        try:
            with conn:  # commits on success, rolls back on exception
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    return fn(cur)
        finally:
            conn.close()

    async def _run(self, fn):
        """Ensure the schema exists, then run fn(cur) in a worker thread."""
        info = await self.con_info()
        if not all(info[k] for k in ("host", "port", "dbname", "user")):
            raise FuelDatabaseNotConfigured
        if not self._schema_ready:
            await self._ensure_schema(info)
            self._schema_ready = True
        return await asyncio.to_thread(self._with_cursor, info, fn)

    async def _ensure_schema(self, info):
        def _create(cur):
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS fuel_vehicles (
                    id          SERIAL PRIMARY KEY,
                    user_id     BIGINT      NOT NULL,
                    name        TEXT        NOT NULL,
                    nickname    TEXT,
                    make        TEXT,
                    model       TEXT,
                    year        INTEGER,
                    vin         TEXT,
                    plate       TEXT,
                    dist_unit   TEXT        NOT NULL DEFAULT 'mi',
                    fuel_unit   TEXT        NOT NULL DEFAULT 'gal',
                    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                    UNIQUE (user_id, name)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS fuel_logs (
                    id             SERIAL PRIMARY KEY,
                    user_id        BIGINT       NOT NULL,
                    vehicle_id     INTEGER      NOT NULL
                        REFERENCES fuel_vehicles(id) ON DELETE CASCADE,
                    log_date       DATE         NOT NULL,
                    odometer       NUMERIC(12,1),
                    fuel_amount    NUMERIC(10,3) NOT NULL,
                    is_full        BOOLEAN      NOT NULL DEFAULT TRUE,
                    is_missed      BOOLEAN      NOT NULL DEFAULT FALSE,
                    total_price    NUMERIC(10,2),
                    price_per_unit NUMERIC(10,4),
                    station        TEXT,
                    notes          TEXT,
                    fuel_type      INTEGER,
                    source_uid     TEXT,
                    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now()
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_fuel_logs_user "
                "ON fuel_logs (user_id, vehicle_id, log_date)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_fuel_logs_uid "
                "ON fuel_logs (user_id, vehicle_id, source_uid)"
            )

        await asyncio.to_thread(self._with_cursor, info, _create)

    # --- vehicles --------------------------------------------------------------

    async def upsert_vehicle(self, user_id, name, vehicle):
        """Insert or refresh a vehicle row. Returns its id.

        `vehicle` is the parsed Vehicle-section dict (nickname, make, model,
        year, vin, plate, dist_unit, fuel_unit).
        """
        def q(cur):
            cur.execute(
                "SELECT id FROM fuel_vehicles WHERE user_id = %s AND name = %s",
                (user_id, name),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    """
                    UPDATE fuel_vehicles
                    SET nickname = %s, make = %s, model = %s, year = %s,
                        vin = %s, plate = %s, dist_unit = %s, fuel_unit = %s
                    WHERE id = %s
                    """,
                    (
                        vehicle.get("nickname") or None,
                        vehicle.get("make") or None,
                        vehicle.get("model") or None,
                        vehicle.get("year"),
                        vehicle.get("vin") or None,
                        vehicle.get("plate") or None,
                        vehicle.get("dist_unit") or "mi",
                        vehicle.get("fuel_unit") or "gal",
                        row["id"],
                    ),
                )
                return row["id"]
            cur.execute(
                """
                INSERT INTO fuel_vehicles
                    (user_id, name, nickname, make, model, year, vin, plate,
                     dist_unit, fuel_unit)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    user_id, name,
                    vehicle.get("nickname") or None,
                    vehicle.get("make") or None,
                    vehicle.get("model") or None,
                    vehicle.get("year"),
                    vehicle.get("vin") or None,
                    vehicle.get("plate") or None,
                    vehicle.get("dist_unit") or "mi",
                    vehicle.get("fuel_unit") or "gal",
                ),
            )
            return cur.fetchone()["id"]

        return await self._run(q)

    async def get_user_vehicles(self, user_id):
        def q(cur):
            cur.execute(
                """
                SELECT id, name, nickname, make, model, year, vin, plate,
                       dist_unit, fuel_unit
                FROM fuel_vehicles WHERE user_id = %s
                ORDER BY name
                """,
                (user_id,),
            )
            return cur.fetchall()

        return await self._run(q)

    # --- logs -------------------------------------------------------------------

    async def import_logs(self, user_id, vehicle_id, logs):
        """Insert log rows, skipping duplicates. Returns (inserted, skipped).

        Dedupe key: source_uid when present, else (date, odometer, fuel).
        """
        inserted = skipped = 0

        def q(cur):
            nonlocal inserted, skipped
            for log in logs:
                if log.get("uid"):
                    cur.execute(
                        """
                        SELECT 1 FROM fuel_logs
                        WHERE user_id = %s AND vehicle_id = %s
                          AND source_uid = %s
                        """,
                        (user_id, vehicle_id, log["uid"]),
                    )
                else:
                    cur.execute(
                        """
                        SELECT 1 FROM fuel_logs
                        WHERE user_id = %s AND vehicle_id = %s
                          AND log_date = %s
                          AND odometer IS NOT DISTINCT FROM %s
                          AND fuel_amount = %s
                        """,
                        (
                            user_id, vehicle_id, log["date"],
                            log.get("odometer"), log.get("fuel"),
                        ),
                    )
                if cur.fetchone():
                    skipped += 1
                    continue
                cur.execute(
                    """
                    INSERT INTO fuel_logs
                        (user_id, vehicle_id, log_date, odometer, fuel_amount,
                         is_full, is_missed, total_price, price_per_unit,
                         station, notes, fuel_type, source_uid)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        user_id, vehicle_id, log["date"], log.get("odometer"),
                        log.get("fuel"), log.get("is_full", True),
                        log.get("is_missed", False), log.get("total_price"),
                        log.get("price_per_unit"), log.get("station"),
                        log.get("notes"), log.get("fuel_type"),
                        log.get("uid"),
                    ),
                )
                inserted += 1

        await self._run(q)
        return inserted, skipped

    async def fetch_recent_imports(self, user_id, limit=10):
        """Recent import batches for one user, newest first.

        One import_logs call runs inside a single transaction, so every row
        it inserts carries the same created_at — that timestamp is the batch
        identity. Returns [(created_at, vehicle_name, row_count, first, last)].
        """
        def q(cur):
            cur.execute(
                """
                SELECT l.created_at, v.name, COUNT(*) AS row_count,
                       MIN(l.log_date) AS first_date, MAX(l.log_date) AS last_date
                FROM fuel_logs l
                JOIN fuel_vehicles v ON v.id = l.vehicle_id
                WHERE l.user_id = %s
                GROUP BY l.created_at, v.name
                ORDER BY l.created_at DESC
                LIMIT %s
                """,
                (user_id, limit),
            )
            return cur.fetchall()

        return await self._run(q)

    async def delete_import_batch(self, user_id, batch_time):
        """Delete every row one import inserted. Returns the row count."""
        def q(cur):
            cur.execute(
                "DELETE FROM fuel_logs WHERE user_id = %s AND created_at = %s",
                (user_id, batch_time),
            )
            return cur.rowcount

        return await self._run(q)

    async def fetch_user_logs(self, user_id, vehicle_id=None):
        """Logs (date-ordered) joined with their vehicle's units.

        Returns (logs, vehicles) where logs carry vehicle_id and
        vehicles is {vehicle_id: vehicle_row}.
        """
        def q(cur):
            if vehicle_id is not None:
                cur.execute(
                    """
                    SELECT l.id, l.vehicle_id, l.log_date, l.odometer,
                           l.fuel_amount, l.is_full, l.is_missed,
                           l.total_price, l.price_per_unit, l.station,
                           l.notes, l.fuel_type, l.source_uid
                    FROM fuel_logs l
                    JOIN fuel_vehicles v ON v.id = l.vehicle_id
                    WHERE l.user_id = %s AND l.vehicle_id = %s
                    ORDER BY l.log_date, l.odometer NULLS LAST
                    """,
                    (user_id, vehicle_id),
                )
            else:
                cur.execute(
                    """
                    SELECT l.id, l.vehicle_id, l.log_date, l.odometer,
                           l.fuel_amount, l.is_full, l.is_missed,
                           l.total_price, l.price_per_unit, l.station,
                           l.notes, l.fuel_type, l.source_uid
                    FROM fuel_logs l
                    JOIN fuel_vehicles v ON v.id = l.vehicle_id
                    WHERE l.user_id = %s
                    ORDER BY l.vehicle_id, l.log_date, l.odometer NULLS LAST
                    """,
                    (user_id,),
                )
            rows = cur.fetchall()
            cur.execute(
                """
                SELECT id, name, nickname, dist_unit, fuel_unit
                FROM fuel_vehicles WHERE user_id = %s
                """,
                (user_id,),
            )
            vehicles = {r["id"]: r for r in cur.fetchall()}
            return rows, vehicles

        return await self._run(q)

    async def fetch_all_fuel_data(self):
        """Every log row + vehicle units, grouped for the board.

        Returns {user_id: {vehicle_id: {"name", "dist_unit", "fuel_unit",
        "logs": [...]}}}.
        """
        def q(cur):
            cur.execute(
                """
                SELECT l.user_id, l.vehicle_id, l.log_date, l.odometer,
                       l.fuel_amount, l.is_full, l.is_missed, l.total_price,
                       v.name AS vehicle_name, v.dist_unit, v.fuel_unit
                FROM fuel_logs l
                JOIN fuel_vehicles v ON v.id = l.vehicle_id
                ORDER BY l.user_id, l.vehicle_id, l.log_date,
                         l.odometer NULLS LAST
                """
            )
            grouped = {}
            for r in cur.fetchall():
                user = grouped.setdefault(
                    r["user_id"], {"vehicles": {}, "name": r["vehicle_name"]}
                )
                veh = user["vehicles"].setdefault(
                    r["vehicle_id"],
                    {
                        "name": r["vehicle_name"],
                        "dist_unit": r["dist_unit"],
                        "fuel_unit": r["fuel_unit"],
                        "logs": [],
                    },
                )
                veh["logs"].append(
                    {
                        "date": r["log_date"],
                        "odometer": float(r["odometer"])
                        if r["odometer"] is not None else None,
                        "fuel": float(r["fuel_amount"]),
                        "is_full": r["is_full"],
                        "is_missed": r["is_missed"],
                        "total_price": float(r["total_price"])
                        if r["total_price"] is not None else None,
                    }
                )
            return grouped

        return await self._run(q)

    # --- owner tools -----------------------------------------------------------

    async def table_counts(self):
        def q(cur):
            cur.execute(
                """
                SELECT (SELECT count(*) FROM fuel_vehicles) AS vehicles,
                       (SELECT count(*) FROM fuel_logs) AS logs
                """
            )
            return cur.fetchone()

        return await self._run(q)

    async def test_connection(self):
        info = await self.con_info()
        if not all(info[k] for k in ("host", "port", "dbname", "user")):
            raise FuelDatabaseNotConfigured

        def q(cur):
            cur.execute("SELECT version() AS v")
            return cur.fetchone()["v"]

        return await asyncio.to_thread(self._with_cursor, info, q)


#**********************************************************************************************
# Owner-only UI: the ?fuelsetup panel and the credentials setup modal.
#**********************************************************************************************


class FuelDbPanel(discord.ui.View):
    """Buttons for ?fuelsetup. Only the member who opened it may click them."""

    def __init__(self, cog, owner_id):
        super().__init__(timeout=300)
        self.cog = cog
        self.owner_id = owner_id

    async def _check_owner(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This panel is owner-only.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(
        label="Set up / change credentials", style=discord.ButtonStyle.primary
    )
    async def setup_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return
        await interaction.response.send_modal(FuelDatabaseSetup(self.cog))

    @discord.ui.button(label="Test connection", style=discord.ButtonStyle.secondary)
    async def test_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            version = await self.cog.db.test_connection()
            await interaction.followup.send(
                f"✅ Connected! {version}", ephemeral=True
            )
        except FuelDatabaseNotConfigured:
            await interaction.followup.send(
                "No credentials saved yet — use the setup button.", ephemeral=True
            )
        except Exception as e:
            await interaction.followup.send(
                f"❌ Connection failed: {e}", ephemeral=True
            )

    @discord.ui.button(label="Status", style=discord.ButtonStyle.secondary)
    async def status_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            if not await self.cog.db.is_configured():
                await interaction.followup.send(
                    "⚠️ No credentials saved yet. Use the setup button.",
                    ephemeral=True,
                )
                return
            info = await self.cog.db.con_info()
            counts = await self.cog.db.table_counts()
            await interaction.followup.send(
                "📊 **Fuel database status**\n"
                f"Host: `{info['host']}:{info['port']}`\n"
                f"Database: `{info['dbname']}`\n"
                f"User: `{info['user']}`\n"
                f"Vehicles: {counts['vehicles']} | Fill-ups: {counts['logs']}",
                ephemeral=True,
            )
        except FuelDatabaseNotConfigured:
            await interaction.followup.send(
                "No credentials saved yet — use the setup button.", ephemeral=True
            )
        except Exception as e:
            await interaction.followup.send(
                f"❌ Status check failed: {e}", ephemeral=True
            )


def _undo_confirm_text(batch):
    ts, name, rows, first, last = batch
    return (
        f"Undo the **{name}** import?\n"
        f"That removes the **{rows}** row(s) it added — "
        f"logs {first:%Y-%m-%d} → {last:%Y-%m-%d}, "
        f"imported <t:{int(ts.timestamp())}:f>."
    )


class FuelUndoView(discord.ui.View):
    """?fuelundo: pick one of your recent imports to remove."""

    def __init__(self, cog, user_id, batches):
        super().__init__(timeout=300)
        self.cog = cog
        self.user_id = user_id
        self.batches = batches

        options = []
        for i, (ts, name, rows, first, last) in enumerate(batches):
            options.append(
                discord.SelectOption(
                    label=f"{name} · +{rows} rows"[:100],
                    description=f"logs {first:%Y-%m-%d} → {last:%Y-%m-%d}"[:100],
                    value=str(i),
                )
            )
        select = discord.ui.Select(
            placeholder="Pick an import to undo…", options=options
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This panel is for the person who ran the command.",
                ephemeral=True,
            )
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction):
        if not await self._check(interaction):
            return
        batch = self.batches[int(interaction.data["values"][0])]
        await interaction.response.edit_message(
            content=_undo_confirm_text(batch),
            view=FuelUndoConfirm(self.cog, self.user_id, batch),
        )


class FuelUndoConfirm(discord.ui.View):
    """Danger-step confirmation for an import undo."""

    def __init__(self, cog, user_id, batch):
        super().__init__(timeout=300)
        self.cog = cog
        self.user_id = user_id
        self.batch = batch

    async def _check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This panel is for the person who ran the command.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Yes, delete it", style=discord.ButtonStyle.danger)
    async def yes_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check(interaction):
            return
        ts, name, rows, first, last = self.batch
        try:
            removed = await self.cog.db.delete_import_batch(self.user_id, ts)
        except FuelDatabaseNotConfigured:
            await interaction.response.send_message(
                FUEL_DB_NOT_SET_UP, ephemeral=True
            )
            return
        await interaction.response.edit_message(
            content=(
                f"🗑️ Removed **{removed}** row(s) from the **{name}** import. "
                "Stats recompute automatically — if that was a mistake, "
                "re-import the CSV with `?fuelimport`."
            ),
            view=None,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check(interaction):
            return
        await interaction.response.edit_message(
            content="Cancelled — nothing was touched.", view=None
        )


class FuelDatabaseSetup(discord.ui.Modal, title="Fuel DB Setup"):
    """Modal for setting the database connection. Persists to Red config."""

    def __init__(self, cog):
        super().__init__()
        self.cog = cog

    db_host = ui.TextInput(label="Database host", placeholder="Ex. 127.0.0.1", required=True)
    db_port = ui.TextInput(label="Database port", placeholder="Ex. 5432", required=True)
    db_name = ui.TextInput(label="Database name", placeholder="Ex. mydatabase", required=True)
    db_user = ui.TextInput(label="Database user", placeholder="Ex. tiffany", required=True)
    db_password = ui.TextInput(
        label="Database password", placeholder="Password", required=True,
        style=discord.TextStyle.short,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        host = self.db_host.value.strip()
        port = self.db_port.value.strip()
        name = self.db_name.value.strip()
        user = self.db_user.value.strip()
        password = self.db_password.value

        if not port.isdigit():
            await interaction.followup.send(
                "❌ Port must be a number. Open setup again and retry.",
                ephemeral=True,
            )
            return

        # Save the new credentials first, so they're never lost...
        cfg = self.cog.config
        await cfg.db_host.set(host)
        await cfg.db_port.set(port)
        await cfg.db_name.set(name)
        await cfg.db_user.set(user)
        await cfg.db_password.set(password)
        await self.cog.db.reset()

        # ...then test them and report both results.
        try:
            version = await self.cog.db.test_connection()
            await interaction.followup.send(
                f"✅ Saved and connected! {version}", ephemeral=True
            )
        except Exception as e:
            await interaction.followup.send(
                f"⚠️ Credentials saved, but the connection test failed: {e}",
                ephemeral=True,
            )