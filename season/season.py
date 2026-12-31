"""Season modes: admin-uploaded emoji packs, toggled per server.

Packs are zips uploaded by admins (?season upload) and stored on the bot host
under season/packs/ — never committed to git. Toggling a pack on uploads its
emojis rate-limit-safe and records the created ids; toggling off deletes
exactly those. Collisions with existing server emojis go through a
fix-now (rename dialog) / fix-later (auto-rename) flow. While a season is
active the cog applies per-guild nickname flair, keyword reactions, and
message decoration — all driven by the pack's optional manifest.json.
"""
import asyncio
import re
from typing import List, Optional

import discord
from redbot.core import commands, Config

from .packs import (
    PackError,
    delete_pack,
    ensure_dirs,
    guild_state,
    list_packs,
    load_state,
    read_pack_images,
    save_pack,
    save_state,
    sanitize_name,
)

TIER_LIMITS = {0: 50, 1: 100, 2: 150, 3: 250}
CREATE_DELAY = 1.0        # seconds between emoji creates (per-guild rate limits)
DELETE_DELAY = 0.6        # seconds between emoji deletes
MAX_RENAME_FIELDS = 5     # modal input cap for the fix-now rename dialog
FLOW_TIMEOUT = 180.0      # seconds the collision A/B buttons stay live
PANEL_BUTTON_TTL = 60.0   # seconds panel buttons stay live before auto-removal


class Season(commands.Cog):
    """Admin-uploaded seasonal emoji packs with per-server toggles."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=1478474718)
        self.config.register_global(admin_roles=[])
        self.state = load_state()
        self._panel_view: Optional[discord.ui.View] = None
        self._panel_removal_tasks: dict = {}
        self._unloaded = False

    # ---------------------------------------------------------------- utils

    async def _admin_role_ids(self) -> List[int]:
        return list(await self.config.admin_roles())

    async def _is_admin(self, user) -> bool:
        if await self.bot.is_owner(user):
            return True
        roles = set(await self._admin_role_ids())
        return bool(roles) and any(r.id in roles for r in getattr(user, "roles", []))

    def _gs(self, guild_id) -> dict:
        return guild_state(self.state, guild_id)

    def _manifest(self, pack_name: str) -> dict:
        return list_packs().get(pack_name, {})

    def _deco(self, pack_name: str) -> Optional[str]:
        m = self._manifest(pack_name)
        deco = m.get("nickname") or m.get("decorate")
        return deco.strip() if isinstance(deco, str) and deco.strip() else None

    def _active_decos(self, gs: dict) -> List[str]:
        out = []
        for pack in gs.get("active", []):
            d = self._deco(pack)
            if d and d not in out:
                out.append(d)
        return out

    def _decorate(self, text: str, gs: Optional[dict]) -> str:
        if gs is None:
            return text
        decos = self._active_decos(gs)
        return f"{text} {' '.join(decos)}" if decos else text

    async def _say(self, channel, text: str, gs: Optional[dict] = None,
                   interaction: Optional[discord.Interaction] = None):
        """Announce to a channel, or ephemerally via an interaction fallback."""
        text = self._decorate(text, gs)
        try:
            if channel is not None:
                await channel.send(text)
            elif interaction is not None:
                await interaction.followup.send(text)
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------- commands

    @commands.group(name="season", invoke_without_command=True)
    async def season(self, ctx):
        """Season modes — admin-uploaded emoji packs, toggled per server."""
        if ctx.guild is None:
            await ctx.send("Server commands only.")
            return
        packs = list_packs()
        if not packs:
            await ctx.send("No packs stored yet. An admin can upload one: `?season upload` with a zip attached.")
            return
        gs = self._gs(ctx.guild.id)
        lines = []
        for name in sorted(packs):
            display = packs[name].get("name") or name
            on = name in gs["active"]
            count = len(gs.get("pack_emojis", {}).get(name, []))
            state = f"🟢 ON ({count} emojis)" if on else "⚪ off"
            lines.append(f"{'🟢' if on else '⚪'} **{display}** (`{name}`) — {state}")
        await ctx.send("**Season packs:**\n" + "\n".join(lines))

    @season.command(name="upload")
    async def season_upload(self, ctx):
        """Store a season pack — attach the zip to the command message."""
        if ctx.guild is None:
            await ctx.send("Server commands only.")
            return
        if not await self._is_admin(ctx.author):
            await ctx.send("❌ You need the season admin role (or be the owner) for that.")
            return
        att = next((a for a in ctx.message.attachments if a.filename.lower().endswith(".zip")), None)
        if att is None:
            await ctx.send("Attach the pack zip to your message — e.g. `?season upload` with **christmas.zip** attached.")
            return
        try:
            data = await att.read()
            pack_name = save_pack(att.filename, data)
        except PackError as e:
            await ctx.send(f"❌ {e}")
            return
        except OSError:
            await ctx.send("❌ Could not store the pack (disk error).")
            return
        try:
            _manifest, images = read_pack_images(pack_name)
        except PackError as e:
            await ctx.send(f"❌ {e}")
            return
        display = self._manifest(pack_name).get("name") or pack_name
        existing = {e.name.lower() for e in ctx.guild.emojis}
        collisions = [n for (n, _, _) in images if n.lower() in existing]
        msg = f"✅ Pack **{display}** (`{pack_name}`) stored — {len(images)} emojis."
        if collisions:
            msg += f"\n⚠️ {len(collisions)} name(s) already exist on this server — turning it on will offer rename options."
        await ctx.send(msg)
        self._register_panel_view()
        await self._refresh_panel(ctx.guild)

    @season.command(name="setup")
    async def season_setup(self, ctx):
        """Post (or refresh) the season toggle panel in this channel."""
        if ctx.guild is None:
            await ctx.send("Server commands only.")
            return
        if not await self._is_admin(ctx.author):
            await ctx.send("❌ You need the season admin role (or be the owner) for that.")
            return
        packs = list_packs()
        if not packs:
            await ctx.send("No packs stored yet — upload one with `?season upload` first.")
            return
        gs = self._gs(ctx.guild.id)
        embed = self._panel_embed(ctx.guild, gs, packs)
        msg = None
        if gs.get("panel_message_id") and gs.get("panel_channel_id"):
            try:
                old_ch = ctx.guild.get_channel(int(gs["panel_channel_id"]))
                if old_ch is not None:
                    msg = await old_ch.fetch_message(int(gs["panel_message_id"]))
            except (discord.NotFound, discord.HTTPException, ValueError):
                msg = None
        if msg is None:
            msg = await ctx.channel.send(embed=embed, view=self._panel_view)
            gs["panel_message_id"] = msg.id
            gs["panel_channel_id"] = ctx.channel.id
        else:
            await msg.edit(embed=embed, view=self._panel_view)
            gs["panel_channel_id"] = ctx.channel.id
        self._schedule_panel_expiry(ctx.guild.id, msg)
        save_state(self.state)

    @season.command(name="on")
    async def season_on(self, ctx, pack: str):
        """Turn a season pack on (uploads its emojis)."""
        if ctx.guild is None:
            await ctx.send("Server commands only.")
            return
        if not await self._is_admin(ctx.author):
            await ctx.send("❌ You need the season admin role (or be the owner) for that.")
            return
        gs = self._gs(ctx.guild.id)
        await self._turn_on(ctx.guild, gs, sanitize_name(pack), ctx.channel, ctx.author)
        await self._refresh_panel(ctx.guild)

    @season.command(name="off")
    async def season_off(self, ctx, pack: str):
        """Turn a season pack off (deletes the emojis it added)."""
        if ctx.guild is None:
            await ctx.send("Server commands only.")
            return
        if not await self._is_admin(ctx.author):
            await ctx.send("❌ You need the season admin role (or be the owner) for that.")
            return
        gs = self._gs(ctx.guild.id)
        await self._turn_off(ctx.guild, gs, sanitize_name(pack), ctx.channel)
        await self._refresh_panel(ctx.guild)

    @season.command(name="stop")
    async def season_stop(self, ctx):
        """Turn every season off in this server and remove the panel."""
        if ctx.guild is None:
            await ctx.send("Server commands only.")
            return
        if not await self._is_admin(ctx.author):
            await ctx.send("❌ You need the season admin role (or be the owner) for that.")
            return
        gs = self._gs(ctx.guild.id)
        for pack in list(gs["active"]):
            await self._turn_off(ctx.guild, gs, pack, None)
        mid, cid = gs.get("panel_message_id"), gs.get("panel_channel_id")
        if mid and cid:
            try:
                ch = ctx.guild.get_channel(int(cid))
                if ch is not None:
                    await (await ch.fetch_message(int(mid))).delete()
            except (discord.NotFound, discord.HTTPException, ValueError):
                pass
        gs["panel_message_id"] = None
        gs["panel_channel_id"] = None
        save_state(self.state)
        await ctx.send("🌙 All seasons off; panel removed.")

    @season.command(name="delete")
    async def season_delete(self, ctx, pack: str):
        """Delete a stored pack — removes its emojis from every server + the zip."""
        if ctx.guild is None:
            await ctx.send("Server commands only.")
            return
        if not await self._is_admin(ctx.author):
            await ctx.send("❌ You need the season admin role (or be the owner) for that.")
            return
        pack = sanitize_name(pack)
        if pack not in list_packs():
            await ctx.send(f"❌ Unknown pack `{pack}` — run `?season` to see what's stored.")
            return
        removed = 0
        for gid, gs in list(self.state.get("guilds", {}).items()):
            if pack not in gs.get("active", []):
                continue
            guild = self.bot.get_guild(int(gid)) if str(gid).isdigit() else None
            if guild is not None:
                for eid in gs.get("pack_emojis", {}).get(pack, []):
                    emoji = guild.get_emoji(int(eid)) if str(eid).isdigit() else None
                    if emoji is None:
                        continue
                    try:
                        await emoji.delete()
                        removed += 1
                    except discord.HTTPException:
                        pass
                    await asyncio.sleep(DELETE_DELAY)
                await self._apply_nickname(guild)
            gs["active"].remove(pack)
            gs.get("pack_emojis", {}).pop(pack, None)
        save_state(self.state)
        try:
            delete_pack(pack)
        except OSError:
            await ctx.send("❌ Could not delete the pack file (disk error).")
            return
        self._register_panel_view()
        await self._refresh_panel(ctx.guild)
        msg = f"🗑️ Deleted pack **{pack}**"
        if removed:
            msg += f" — removed {removed} emoji(s) across servers"
        await ctx.send(msg + ".")

    @season.command(name="setrole")
    @commands.is_owner()
    async def season_setrole(self, ctx, action: str, role: discord.Role = None):
        """Manage season admin roles — `setrole add|remove <role>` or `setrole list`."""
        action = action.lower()
        roles = list(await self.config.admin_roles())
        if action == "list":
            if not roles:
                await ctx.send("No admin roles configured — only the owner can manage seasons.")
                return
            names = []
            for rid in roles:
                r = ctx.guild.get_role(rid) if ctx.guild else None
                names.append(r.mention if r else f"`{rid}`")
            await ctx.send("**Season admin roles:** " + ", ".join(names))
            return
        if role is None:
            await ctx.send("Usage: `?season setrole add|remove <role>` or `?season setrole list`")
            return
        if action == "add":
            if role.id not in roles:
                roles.append(role.id)
                await self.config.admin_roles.set(roles)
                await ctx.send(f"✅ {role.mention} can now manage seasons.")
            else:
                await ctx.send("That role already has season admin.")
        elif action == "remove":
            if role.id in roles:
                roles.remove(role.id)
                await self.config.admin_roles.set(roles)
                await ctx.send(f"🗑️ Removed season admin from {role.mention}.")
            else:
                await ctx.send("That role isn't a season admin.")
        else:
            await ctx.send("Use `add`, `remove`, or `list`.")

    # ---------------------------------------------------------------- panel

    def _panel_embed(self, guild, gs: dict, packs: dict) -> discord.Embed:
        lines = []
        for name in sorted(packs):
            display = packs[name].get("name") or name
            on = name in gs.get("active", [])
            count = len(gs.get("pack_emojis", {}).get(name, []))
            status = f"ON — {count} emojis live" if on else "off"
            lines.append(f"{'🟢' if on else '⚪'} **{display}** — {status}")
        embed = discord.Embed(
            title="🎛️ Season modes",
            description="\n".join(lines) or "No packs stored.",
            color=discord.Color.green(),
        )
        embed.set_footer(text=f"{guild.name} · toggle below · seasons stack")
        return embed

    def _make_panel_callback(self, pack_name: str):
        async def callback(interaction: discord.Interaction):
            if self._unloaded:
                await interaction.response.send_message("Season cog is unloaded.", ephemeral=True)
                return
            guild = interaction.guild
            if guild is None:
                await interaction.response.send_message("Server commands only.")
                return
            if not await self._is_admin(interaction.user):
                await interaction.response.send_message("❌ You need the season admin role for that.")
                return
            await interaction.response.defer()
            gs = self._gs(guild.id)
            if pack_name in gs["active"]:
                await self._turn_off(guild, gs, pack_name, None, interaction=interaction)
            else:
                await self._turn_on(guild, gs, pack_name, None, interaction.user, interaction=interaction)
            await self._refresh_panel(guild)
        return callback

    async def _offall_callback(self, interaction: discord.Interaction):
        if self._unloaded:
            await interaction.response.send_message("Season cog is unloaded.", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("Server commands only.")
            return
        if not await self._is_admin(interaction.user):
            await interaction.response.send_message("❌ You need the season admin role for that.")
            return
        await interaction.response.defer()
        gs = self._gs(guild.id)
        active = list(gs["active"])
        if not active:
            await interaction.followup.send("No seasons are on.")
            return
        for pack in active:
            await self._turn_off(guild, gs, pack, None, interaction=interaction)
        await self._refresh_panel(guild)

    def _build_panel_view(self) -> discord.ui.View:
        view = discord.ui.View(timeout=None)
        packs = list_packs()
        for name in sorted(packs):
            display = str(packs[name].get("name") or name)[:64]
            btn = discord.ui.Button(label=display, custom_id=f"season:toggle:{name}",
                                    style=discord.ButtonStyle.primary)
            btn.callback = self._make_panel_callback(name)
            view.add_item(btn)
        if packs:
            off = discord.ui.Button(label="Off all", custom_id="season:offall",
                                    style=discord.ButtonStyle.danger, emoji="🚫")
            off.callback = self._offall_callback
            view.add_item(off)
        return view

    def _register_panel_view(self):
        if self._unloaded:
            return
        self._panel_view = self._build_panel_view()
        try:
            self.bot.add_view(self._panel_view)
        except (ValueError, discord.HTTPException):
            pass

    async def _refresh_panel(self, guild):
        gs = self._gs(guild.id)
        mid, cid = gs.get("panel_message_id"), gs.get("panel_channel_id")
        if not mid or not cid:
            return
        try:
            ch = guild.get_channel(int(cid))
            if ch is None:
                return
            msg = await ch.fetch_message(int(mid))
            await msg.edit(embed=self._panel_embed(guild, gs, list_packs()), view=self._panel_view)
            self._schedule_panel_expiry(guild.id, msg)
        except (discord.NotFound, discord.HTTPException, ValueError):
            if mid:
                gs["panel_message_id"] = None
                save_state(self.state)

    def _schedule_panel_expiry(self, guild_id, msg):
        """Strip the panel's buttons PANEL_BUTTON_TTL seconds after the last post/refresh."""
        old = self._panel_removal_tasks.get(guild_id)
        if old is not None and not old.done():
            old.cancel()

        async def _strip():
            try:
                await asyncio.sleep(PANEL_BUTTON_TTL)
            except asyncio.CancelledError:
                return
            try:
                await msg.edit(view=None)  # view=None removes the buttons
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
            finally:
                self._panel_removal_tasks.pop(guild_id, None)

        self._panel_removal_tasks[guild_id] = asyncio.create_task(_strip())

    # --------------------------------------------------------------- toggle

    async def _turn_on(self, guild, gs: dict, pack_name: str, channel, user,
                       interaction: Optional[discord.Interaction] = None):
        if pack_name not in list_packs():
            await self._say(channel, f"❌ Unknown pack `{pack_name}` — run `?season` to see what's stored.",
                            gs, interaction)
            return
        if pack_name in gs["active"]:
            await self._say(channel, f"**{pack_name}** is already on.", gs, interaction)
            return
        try:
            _manifest, images = read_pack_images(pack_name)
        except PackError as e:
            await self._say(channel, f"❌ {e}", gs, interaction)
            return
        limit = TIER_LIMITS.get(guild.premium_tier, 50)
        if len(guild.emojis) >= limit:
            await self._say(channel, f"❌ Emoji slots full: {len(guild.emojis)}/{limit} "
                                     f"(boost tier {guild.premium_tier}). Free some up first.", gs, interaction)
            return
        existing = {e.name.lower() for e in guild.emojis}
        collisions = [n for (n, _, _) in images if n.lower() in existing]
        if collisions:
            await self._collision_flow(guild, gs, pack_name, images, collisions, channel, user, interaction)
            return
        await self._upload_pack(guild, gs, pack_name, images, {}, channel, interaction)

    async def _turn_off(self, guild, gs: dict, pack_name: str, channel,
                        interaction: Optional[discord.Interaction] = None):
        if pack_name not in gs["active"]:
            await self._say(channel, f"**{pack_name}** is not on.", gs, interaction)
            return
        ids = gs.get("pack_emojis", {}).get(pack_name, [])
        deleted = skipped = 0
        for eid in ids:
            emoji = guild.get_emoji(int(eid)) if str(eid).isdigit() else None
            if emoji is None:
                skipped += 1
                continue
            try:
                await emoji.delete()
                deleted += 1
            except discord.HTTPException:
                skipped += 1
            await asyncio.sleep(DELETE_DELAY)
        gs["active"].remove(pack_name)
        gs.get("pack_emojis", {}).pop(pack_name, None)
        save_state(self.state)
        await self._apply_nickname(guild)
        msg = f"🌙 **{pack_name}** mode off — {deleted} emoji(s) removed."
        if skipped:
            msg += f" ({skipped} already gone)"
        await self._say(channel, msg, gs, interaction)

    # ------------------------------------------------------------ collisions

    async def _collision_flow(self, guild, gs, pack_name, images, collisions,
                              channel, user, interaction):
        if channel is None and interaction is not None:
            channel = interaction.channel
        if channel is None:
            channel = guild.system_channel or next(iter(guild.text_channels), None)
        if channel is None:
            await self._say(None, f"❌ **{pack_name}** has {len(collisions)} name collisions but nowhere to warn — "
                                  "run `?season on` from a channel instead.", gs, interaction)
            return
        requester_id = user.id
        preview = ", ".join(f"`{c}`" for c in collisions[:8])
        more = f" +{len(collisions) - 8} more" if len(collisions) > 8 else ""
        warning = (
            f"⚠️ **{pack_name}**: {len(collisions)} emoji name(s) already exist here — {preview}{more}.\n"
            f"How should I handle the collisions? (expires in {int(FLOW_TIMEOUT / 60)} min)"
        )

        async def _allowed_click(interaction2: discord.Interaction) -> bool:
            if interaction2.user.id == requester_id or await self.bot.is_owner(interaction2.user):
                return True
            await interaction2.response.send_message("❌ Only whoever triggered this can use it.")
            return False

        async def fix_later(interaction2: discord.Interaction):
            if not await _allowed_click(interaction2):
                return
            taken = {n.lower() for (n, _, _) in images} | {e.name.lower() for e in guild.emojis}
            renames = {}
            for old in collisions:
                cand, i = f"{old}_2", 2
                while cand.lower() in taken:
                    i += 1
                    cand = f"{old}_{i}"
                taken.add(cand.lower())
                renames[old] = cand
            await interaction2.response.send_message(
                f"⏩ Auto-renaming {len(collisions)} emojis, then uploading…")
            view.stop()
            await self._upload_pack(guild, gs, pack_name, images, renames, channel, None)

        async def fix_now(interaction2: discord.Interaction):
            if not await _allowed_click(interaction2):
                return
            if len(collisions) > MAX_RENAME_FIELDS:
                await interaction2.response.send_message(
                    f"❌ {len(collisions)} collisions — too many to rename one-by-one (max {MAX_RENAME_FIELDS}). "
                    "Use **Fix later** (auto-rename) or split the pack.")
                return
            modal = self._rename_modal(guild, gs, pack_name, images, collisions, channel, interaction2)
            await interaction2.response.send_modal(modal)

        view = discord.ui.View(timeout=FLOW_TIMEOUT)
        b1 = discord.ui.Button(label="🔧 Fix now — rename", style=discord.ButtonStyle.success)
        b1.callback = fix_now
        b2 = discord.ui.Button(label="⏩ Fix later — auto-rename", style=discord.ButtonStyle.secondary)
        b2.callback = fix_later
        view.add_item(b1)
        view.add_item(b2)
        if interaction is not None:
            # resolve the triggering interaction with the public warning + buttons
            await interaction.followup.send(warning, view=view)
        else:
            warn = await channel.send(warning)
            await warn.edit(view=view)

    def _rename_modal(self, guild, gs, pack_name, images, collisions, channel, trigger_interaction):
        cog = self

        class RenameModal(discord.ui.Modal, title="Rename colliding emojis"):
            async def on_submit(self, interaction: discord.Interaction):
                taken = {e.name.lower() for e in guild.emojis}
                renames = {}
                for i, old in enumerate(collisions):
                    new = sanitize_name(self.children[i].value)
                    if len(new) < 2:
                        await interaction.response.send_message(
                            f"❌ `{old}`: new name needs 2+ chars (a-z, 0-9, _). Run `?season on {pack_name}` to retry.")
                        return
                    if new.lower() in taken:
                        await interaction.response.send_message(
                            f"❌ `{new}` is taken (existing emoji or another rename). Run `?season on {pack_name}` to retry.")
                        return
                    taken.add(new.lower())
                    renames[old] = new
                await interaction.response.send_message(
                    f"🔧 Renaming {len(renames)} emojis, then uploading…")
                await cog._upload_pack(guild, gs, pack_name, images, renames, channel, None)

            async def on_timeout(self):
                try:
                    await channel.send(f"⚠️ Rename dialog timed out — **{pack_name}** stays off.")
                except discord.HTTPException:
                    pass

        modal = RenameModal()
        taken = {e.name.lower() for e in guild.emojis} | {n.lower() for (n, _, _) in images}
        for i, old in enumerate(collisions):
            cand, k = f"{old}_2", 2
            while cand.lower() in taken:
                k += 1
                cand = f"{old}_{k}"
            taken.add(cand.lower())
            modal.add_item(discord.ui.TextInput(
                label=f"{old} → new name (suggested: {cand})",
                custom_id=f"rn{i}", value=cand, min_length=2, max_length=32, required=True))
        return modal

    # ---------------------------------------------------------------- upload

    async def _upload_pack(self, guild, gs, pack_name, images, renames, channel,
                           interaction):
        display = self._manifest(pack_name).get("name") or pack_name
        created: List[int] = []
        failed: List[str] = []
        for (name, data, _anim) in images:
            final = renames.get(name, name)
            try:
                emoji = await guild.create_custom_emoji(name=final, image=data)
                created.append(emoji.id)
            except discord.RateLimited as e:
                await asyncio.sleep(min(getattr(e, "retry_after", 2.0) + 0.5, 10.0))
                try:
                    emoji = await guild.create_custom_emoji(name=final, image=data)
                    created.append(emoji.id)
                except discord.HTTPException as e2:
                    failed.append(f"{final}: {getattr(e2, 'status', 'error')}")
                    if getattr(e2, "status", None) == 403:
                        break
            except discord.HTTPException as e:
                failed.append(f"{final}: {getattr(e, 'status', 'error')}")
                if getattr(e, "status", None) == 403:
                    break
            await asyncio.sleep(CREATE_DELAY)

        if created:
            gs["active"].append(pack_name)
            gs["pack_emojis"][pack_name] = created
            save_state(self.state)
            await self._apply_nickname(guild)
            msg = f"🎉 **{display}** mode ON — {len(created)} emoji(s) added."
            if failed:
                msg += f"\n⚠️ {len(failed)} failed: " + "; ".join(failed[:4]) + ("…" if len(failed) > 4 else "")
        else:
            msg = f"❌ **{display}** upload failed — nothing added."
            if failed:
                msg += f"\n⚠️ First error: {failed[0]} (check the bot has **Create Expressions** permission)."
        await self._say(channel, msg, gs, interaction)

    # ------------------------------------------------------------- behavior

    async def _apply_nickname(self, guild):
        """Per-guild nickname flair from active seasons' manifest decos."""
        me = guild.me
        if me is None or self._unloaded:
            return
        gs = self._gs(guild.id)
        if not gs.get("nick_captured"):
            gs["nick_base"] = me.nick
            gs["nick_captured"] = True
            save_state(self.state)
        decos = self._active_decos(gs)
        if decos:
            target = f"{gs.get('nick_base') or me.name} {' '.join(decos[:3])}"
        else:
            target = gs.get("nick_base")  # None restores no-nickname
        try:
            if (me.nick or None) != (target or None):
                await me.edit(nick=target)
        except (discord.Forbidden, discord.HTTPException):
            pass  # missing Change Nickname — skip silently

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Keyword reactions from active seasons' packs."""
        try:
            if self._unloaded or message.author.bot or message.guild is None:
                return
            gs = self.state["guilds"].get(str(message.guild.id))
            if not gs or not gs.get("active") or not message.content:
                return
            content = message.content.lower()
            guild_emojis = {e.name.lower(): e for e in message.guild.emojis}
            for pack in gs["active"]:
                m = self._manifest(pack)
                keywords = m.get("keywords")
                if not isinstance(keywords, list) or not keywords:
                    continue
                if not any(re.search(rf"\b{re.escape(str(kw).strip().lower())}\b", content)
                           for kw in keywords if str(kw).strip()):
                    continue
                reactions = m.get("reactions")
                if not isinstance(reactions, list) or not reactions:
                    try:
                        reactions = [n for (n, _, _) in read_pack_images(pack)[1][:2]]
                    except PackError:
                        reactions = []
                added = 0
                for r in reactions[:2]:
                    r = str(r)
                    emoji = guild_emojis.get(r.lower())
                    target = emoji if emoji is not None else (r if len(r) <= 16 else None)
                    if target is None:
                        continue
                    try:
                        await message.add_reaction(target)
                        added += 1
                    except discord.HTTPException:
                        break
                if added:
                    break  # one season per message
        except Exception:
            pass  # never let the listener break message flow

    # ------------------------------------------------------------- lifecycle

    async def cog_load(self):
        ensure_dirs()
        self._unloaded = False
        self._register_panel_view()
        for gid, gs in list(self.state.get("guilds", {}).items()):
            if gs.get("active") and str(gid).isdigit():
                guild = self.bot.get_guild(int(gid))
                if guild is not None:
                    await self._apply_nickname(guild)

    async def cog_unload(self):
        # discord.py 2.7 has no remove_view; the flag makes stale panel
        # buttons respond inertly instead of touching a dead cog.
        self._unloaded = True
        self._panel_view = None
        for task in self._panel_removal_tasks.values():
            if not task.done():
                task.cancel()
        self._panel_removal_tasks.clear()