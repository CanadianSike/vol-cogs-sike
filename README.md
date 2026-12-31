# vol-cogs-sike

Red-DiscordBot cogs — a fork of [Flip-volunteers/vol-cogs](https://github.com/Flip-volunteers/vol-cogs) with garage, fuel & emoji-pack cogs added.

**Requires:** Red 3.5+ · Python 3.11 for `fuel` (3.9 for `carinfo`) · a PostgreSQL database for the garage/fuel cogs (`psycopg2-binary` is the only pip dependency).

## Contents

| Cog | Author | What it is |
|---|---|---|
| [carinfo](#carinfo) | CanadianSike | Garage tracker — cars, mods & tune revisions per member (PostgreSQL) |
| [fuel](#fuel) | CanadianSike | Fuelio CSV import + mileage competition (PostgreSQL) |
| [emojimanager](#emojimanager) | CanadianSike | Admin-uploaded emoji packs toggled per server — flair, reactions & decorations |
| [imagechecker](#imagechecker) | Flip-volunteers | Perceptual-hash image spam detection |
| [MessageMover](#messagemover) | Flip-volunteers | Right-click "move message to channel" |
| [eventcog](#eventcog) | TrustyJAID (mod by CanadianSike) | Admin-approved member events |
| [ModlogKillcount](#modlogkillcount) | Griever | Tally mod actions from the modlog |

## Install

```text
[p]repo add vol-cogs-sike https://github.com/CanadianSike/vol-cogs-sike
[p]cog install vol-cogs-sike carinfo fuel
[p]load carinfo fuel
```

Owner setup first: `?db` (carinfo) and `?fuelsetup` (fuel) open credential panels for the shared PostgreSQL connection.

---

## carinfo

Garage tracker: members add their cars, log mods and tune revisions, and browse the garage. All state lives in PostgreSQL, scoped per Discord user.

### Commands

| Command | What it does |
|---|---|
| `?caradd` | Add a car — guided make → model → year flow with buttons and dropdowns, ending in a yes/no prompt to add mods right away |
| `?garage` *(alias `?carlist`)* | List your cars: body-style emoji, mods, tune revision, tuned status |
| `?carremove` | Remove a car from your garage (confirm step) |
| `?carrev <model> <rev>` | Update a car's tune revision — e.g. `?carrev Mazda3 1.1` |
| `?cartune <model> <yes\|no>` | Mark a car tuned / untuned |
| `?carmodadd` | Add a mod — picker menu, no typing required |
| `?carmoddel` | Remove a mod — picker menu |
| `?db` | Owner-only (hidden): PostgreSQL credentials panel |

Details: tune revisions are stored normalized (`1.0`, `1.1`, `2.3` …); mods come from a vendor/model catalog with a UNIQUE constraint per car; removing a car cascades its mods.

---

## fuel

Fuel-economy tracking built around real [Fuelio](https://fuelioapp.com) CSV exports. Import your logbook and the bot computes per-tank economy — full-to-full segments, partial fills folded into the next tank, missed fill-ups breaking the chain — and runs a server-wide mileage competition.

- **Dedupe:** rows match on Fuelio `UniqueId` (content-match fallback for exports without one), scoped per user + vehicle. Re-importing the same export is a no-op, so weekly re-exports of your whole history are safe — stats never double-count.
- **Undo:** `?fuelundo` removes exactly one import batch. Each import runs as one transaction, so its rows share a timestamp and can be deleted as a unit.
- **Privacy:** latitude/longitude from exports is deliberately discarded at ingest.
- **Validated:** economy math matches Fuelio's own MPG column — 143/143 tanks on real exports, zero mismatches.

### Commands

| Command | What it does |
|---|---|
| `?fuelimport` *(alias `?fuelio`)* | Import a Fuelio CSV export — attach the file to your message, or reply to a message that carries it |
| `?fuel` | Recent fill-ups + summary across your vehicles |
| `?fuelstats [vehicle]` *(alias `?fuelstat`)* | Per-vehicle economy: avg / best / worst tank, spend, distance |
| `?fuelboard [avg\|best\|spend]` *(alias `?fuelcomp`)* | Server leaderboard — avg MPG, best tank, or total spend (3 tanks minimum to qualify) |
| `?fuelundo` | Undo one of your recent imports — pick the batch from a menu, confirm |
| `?fuelsetup` | Owner-only (hidden): fuel DB credentials panel |

---

## emojimanager

Admin-uploaded emoji packs, toggled per server. An admin uploads a zip of emoji images with `?emoji upload`; it's stored on the bot host (never committed to git) and toggled on/off from a button panel or commands. While a pack is on, the cog can add per-guild nickname flair, keyword reactions, and message decoration driven by the pack's optional `manifest.json`.

- **Packs are plain zips:** png/gif/jpg images (≤ 256 KiB each, ≤ 50 per pack). Emoji names come from the filenames (`party_popper.gif` → `:party_popper:`), and a single wrapper folder is flattened automatically.
- **Toggle-off is clean:** turning a pack off deletes exactly the emojis the bot created — never anything a human added.
- **Panel buttons expire:** the toggle panel's buttons remove themselves after a minute of inactivity; `?emoji setup` brings them back.

### Commands

| Command | What it does |
|---|---|
| `?emoji upload` | Store a pack — attach the zip to your message (admin) |
| `?emoji setup` | Post or refresh the toggle panel in this channel (admin) |
| `?emoji on <pack>` | Turn a pack on — uploads its emojis (admin) |
| `?emoji off <pack>` | Turn a pack off — deletes the emojis it added (admin) |
| `?emoji stop` | Turn every pack off and remove the panel (admin) |
| `?emoji delete <pack>` | Delete a stored pack — removes its emojis everywhere plus the zip (admin) |
| `?emoji setrole add\|remove\|list` | Owner-only: manage which roles may run the above |

The group also answers to `?emojimanager …` (alias).

---

## imagechecker

This uses [perceptual hashing](https://www.hackerfactor.com/blog/index.php?/archives/432-Looks-Like-It.html) to "see" image files uploaded and punish users if they match any disallowed images. This is most useful for fighting against prolific crypto/MrBeast/AndrewTate style spam. Quick Basic setup is:

1. `[p]repo add vol-cogs-sike https://github.com/CanadianSike/vol-cogs-sike`
2. `[p]cog install vol-cogs-sike imagechecker`
3. `[p]load imagechecker`
4. `[p]imgcheckcmds setmodlogchannel somechannelIDhere` (set this to a channel for notifications it muted/banned someone)
5. `[p]imgcheckcmds setpunish timeout 1d` — auto-apply a 1-day timeout for any users it detects attempting to share images

From there, you can use the `[p]addimages` command combined with uploading image files to have it scan attached files and add them to the detection list.
Only those with moderation or manage message permissions will be able to add/remove items to the detection system.

See `[p]help imgcheckcmds` for configuration options and other potentially useful commands.

---

## MessageMover

A simple message-mover cog for Red that lets moderators and anyone with a set role "move" messages to another channel they have access to, via a right-click context-menu action.
Red needs the ability to manage/remove webhooks in order to synthetically "clone" a user's message to another channel.

Quick and basic setup:

1. Be sure that the bot has **Manage Webhooks**, **Manage Messages** and **Manage Channels** permissions.
2. `[p]repo add vol-cogs-sike https://github.com/CanadianSike/vol-cogs-sike`
3. `[p]cog install vol-cogs-sike MessageMover`
4. `[p]load MessageMover`
5. `[p]slash enablecog MessageMover`
6. `[p]slash sync`
7. `[p]moveset addrole RoleIDHere` — swapping RoleIDHere with whatever Discord role should be able to move messages. By default admins and those with "manage messages" permissions can move messages.

After about a minute or so, the new setting should be visible when you right-click a message, under the "apps" section of the context menu.

---

## eventcog

*(original by TrustyJAID, modified by CanadianSike)* Lets members set up and host events that admins approve. Stores user IDs for tracking user-created events. See the cog for its command set.

## ModlogKillcount

*(by Griever)* `[p]killcount` — moderators tally modlog actions per moderator to see who has the most actions.
