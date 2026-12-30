# vol-cogs-sike

Cogs for [Red-DiscordBot](https://reddiscordbot.com). Home of the garage + fuel stack, plus the upstream Flip-volunteers collection this fork started from.

**Requires:** Red 3.5+ · Python 3.11 for `fuel` (3.9 for `carinfo`) · a PostgreSQL database for the garage/fuel cogs (`psycopg2-binary` is the only pip dependency).

## Contents

| Cog | Author | What it is |
|---|---|---|
| [carinfo](#carinfo) | CanadianSike | Garage tracker — cars, mods & tune revisions per member (PostgreSQL) |
| [fuel](#fuel) | CanadianSike | Fuelio CSV import + mileage competition (PostgreSQL) |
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
| `?carrev <model> <rev>` | Update a car's tune revision — e.g. `?carrev Mazda3 1.1`. Hybrid: also works as `/carrev` |
| `?cartune <model> <yes\|no>` | Mark a car tuned / untuned. Hybrid: also works as `/cartune` |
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
