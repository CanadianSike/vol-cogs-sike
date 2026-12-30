"""Database layer for the carinfo cog.

Postgres-backed garage storage (cars + car mods). Credentials live in the
cog's Red config — the bot owner sets them with !db. All queries run through
asyncio.to_thread because psycopg2 is synchronous.
"""

import asyncio
import re

import discord
from discord import ui
import psycopg2
from psycopg2.extras import RealDictCursor

# Shown to members when the bot owner hasn't configured the DB yet.
DB_NOT_SET_UP = (
    "🔧 The garage database isn't set up yet — the bot owner needs to run "
    "`!db` first."
)


class DatabaseNotConfigured(Exception):
    """Raised when DB credentials are missing from the cog config."""


# Tune revisions are stored canonically as "X.Y" ("1.0", "1.1", "2.3").
# Members may type "v1", "V 1.0", "rev 2.3" etc. — normalize_revision()
# folds all of those into the canonical form. Non-version sentinels
# (empty, N/A, unset) pass through in canonical form.
_REV_PREFIX = re.compile(
    r"^(?:rev(?:ision)?|ver(?:sion)?|r|v)[\s.\-_]*", re.IGNORECASE
)
_REV_NUM = re.compile(r"^(\d{1,3})(?:\.(\d{1,3}))?$")


def normalize_revision(value):
    """Canonicalise a tune revision to 'X.Y' form.

    'v1'/'V 1'/'1' -> '1.0'; 'rev 1.1'/'VERSION 2.3' -> '1.1'/'2.3'.
    Sentinels ('', 'n/a', 'unset') come back in canonical form;
    anything that isn't a version number raises ValueError.
    """
    if value is None:
        return None
    text = str(value).strip()
    low = text.lower()
    if low in ("", "n/a", "na", "n.a."):
        return "N/A"
    if low == "unset":
        return "unset"
    body = _REV_PREFIX.sub("", text, count=1).strip()
    m = _REV_NUM.match(body)
    if not m:
        raise ValueError(
            f"'{value}' isn't a tune version — use forms like 1.0, 1.1, 2.3 "
            "(the 'v' is optional)"
        )
    return f"{int(m.group(1))}.{int(m.group(2) or 0)}"


class CarDatabase:
    """Postgres access for the garage. Credentials come from Red config."""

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
            raise DatabaseNotConfigured
        if not self._schema_ready:
            await self._ensure_schema(info)
            self._schema_ready = True
        return await asyncio.to_thread(self._with_cursor, info, fn)

    async def _ensure_schema(self, info):
        def _create(cur):
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS cars (
                    id            SERIAL PRIMARY KEY,
                    user_id       BIGINT      NOT NULL,
                    vendor        TEXT        NOT NULL,
                    model         TEXT        NOT NULL,
                    engine_size   TEXT        NOT NULL,
                    is_tuned      BOOLEAN     NOT NULL DEFAULT FALSE,
                    tune_revision TEXT,
                    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS car_mods (
                    id         SERIAL PRIMARY KEY,
                    car_id     INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
                    mod_name   TEXT    NOT NULL,
                    UNIQUE (car_id, mod_name)
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_cars_user ON cars (user_id)"
            )

        await asyncio.to_thread(self._with_cursor, info, _create)

    # --- cars ----------------------------------------------------------------

    async def get_cars(self, user_id):
        def q(cur):
            cur.execute(
                """
                SELECT id, vendor, model, engine_size, is_tuned, tune_revision
                FROM cars WHERE user_id = %s
                ORDER BY vendor, model, engine_size
                """,
                (user_id,),
            )
            return cur.fetchall()

        return await self._run(q)

    async def get_car_mods(self, user_id):
        """Return {car_id: [mod_name, ...]} for all of a user's cars."""

        def q(cur):
            cur.execute(
                """
                SELECT car_id, mod_name FROM car_mods
                JOIN cars ON cars.id = car_mods.car_id
                WHERE cars.user_id = %s
                ORDER BY mod_name
                """,
                (user_id,),
            )
            mods = {}
            for row in cur.fetchall():
                mods.setdefault(row["car_id"], []).append(row["mod_name"])
            return mods

        return await self._run(q)

    async def add_car(self, user_id, vendor, model, engine_size, is_tuned, tune_revision):
        """Insert a car. Returns 1 if added, 0 if already in the garage."""
        tune_revision = normalize_revision(tune_revision)

        def q(cur):
            cur.execute(
                """
                SELECT 1 FROM cars
                WHERE user_id = %s AND vendor = %s AND model = %s
                  AND engine_size = %s
                """,
                (user_id, vendor, model, engine_size),
            )
            if cur.fetchone():
                return 0  # duplicate — same car already listed
            cur.execute(
                """
                INSERT INTO cars (user_id, vendor, model, engine_size,
                                  is_tuned, tune_revision)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (user_id, vendor, model, engine_size, is_tuned, tune_revision),
            )
            return 1

        return await self._run(q)

    async def delete_car(self, user_id, car_id):
        def q(cur):
            cur.execute(
                "DELETE FROM cars WHERE id = %s AND user_id = %s",
                (car_id, user_id),
            )
            return cur.rowcount

        return await self._run(q)

    async def update_revision(self, user_id, car_id, revision):
        revision = normalize_revision(revision)
        def q(cur):
            cur.execute(
                """
                UPDATE cars SET tune_revision = %s, is_tuned = TRUE
                WHERE id = %s AND user_id = %s
                """,
                (revision, car_id, user_id),
            )
            return cur.rowcount

        return await self._run(q)

    async def set_tuned(self, user_id, car_id, tuned):
        def q(cur):
            if tuned:
                cur.execute(
                    """
                    UPDATE cars
                    SET is_tuned = TRUE,
                        tune_revision = COALESCE(NULLIF(tune_revision, 'N/A'),
                                                 'unset')
                    WHERE id = %s AND user_id = %s
                    """,
                    (car_id, user_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE cars SET is_tuned = FALSE, tune_revision = 'N/A'
                    WHERE id = %s AND user_id = %s
                    """,
                    (car_id, user_id),
                )
            return cur.rowcount

        return await self._run(q)

    # --- mods ----------------------------------------------------------------

    async def add_mod(self, user_id, car_id, mod_name):
        """Add a mod (case-insensitive). Returns 1 added, 0 duplicate/not-owner."""

        def q(cur):
            cur.execute(
                "SELECT 1 FROM cars WHERE id = %s AND user_id = %s",
                (car_id, user_id),
            )
            if not cur.fetchone():
                return 0  # car doesn't exist or isn't theirs
            cur.execute(
                """
                SELECT 1 FROM car_mods
                WHERE car_id = %s AND LOWER(mod_name) = LOWER(%s)
                """,
                (car_id, mod_name),
            )
            if cur.fetchone():
                return 0  # duplicate
            cur.execute(
                "INSERT INTO car_mods (car_id, mod_name) VALUES (%s, %s)",
                (car_id, mod_name),
            )
            return 1

        return await self._run(q)

    async def delete_mod(self, user_id, car_id, mod_name):
        def q(cur):
            cur.execute(
                """
                DELETE FROM car_mods
                WHERE car_id = %s AND LOWER(mod_name) = LOWER(%s)
                  AND car_id IN (SELECT id FROM cars WHERE id = %s AND user_id = %s)
                """,
                (car_id, mod_name, car_id, user_id),
            )
            return cur.rowcount

        return await self._run(q)

    # --- owner tools -----------------------------------------------------------

    async def table_counts(self):
        def q(cur):
            cur.execute(
                """
                SELECT (SELECT count(*) FROM cars) AS cars,
                       (SELECT count(*) FROM car_mods) AS mods
                """
            )
            return cur.fetchone()

        return await self._run(q)

    async def test_connection(self):
        info = await self.con_info()
        if not all(info[k] for k in ("host", "port", "dbname", "user")):
            raise DatabaseNotConfigured

        def q(cur):
            cur.execute("SELECT version() AS v")
            return cur.fetchone()["v"]

        return await asyncio.to_thread(self._with_cursor, info, q)


#**********************************************************************************************
# Owner-only UI: the !db panel and the credentials setup modal.
#**********************************************************************************************


class DbPanel(discord.ui.View):
    """Buttons for !db. Only the member who opened the panel may click them."""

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
        await interaction.response.send_modal(DatabaseSetup(self.cog))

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
        except DatabaseNotConfigured:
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
                "📊 **Database status**\n"
                f"Host: `{info['host']}:{info['port']}`\n"
                f"Database: `{info['dbname']}`\n"
                f"User: `{info['user']}`\n"
                f"Cars: {counts['cars']} | Mods: {counts['mods']}",
                ephemeral=True,
            )
        except DatabaseNotConfigured:
            await interaction.followup.send(
                "No credentials saved yet — use the setup button.", ephemeral=True
            )
        except Exception as e:
            await interaction.followup.send(
                f"❌ Status check failed: {e}", ephemeral=True
            )


class DatabaseSetup(discord.ui.Modal, title="Database Setup"):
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