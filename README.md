# STO Streamer Meter

A small live DPS meter for **Star Trek Online** — built for solo play, carriers and anyone making videos. It floats over your game, shows your damage as you fight, and gives you a ranked post-fight breakdown of every damage source (with **per-source DPS**) you can copy straight into a video description or guide.

- Tracks **only the character you're logged in as** — team damage is ignored. Pets show as `pet · ability`.
- Works with any account and any character. No setup, no typing your name in.
- Free, open source (MIT). Everything stays on your PC.

![Carrier Command Chrome](docs/carrier-command-chrome.png)

## Download and run (Windows)

1. Download **`STOStreamerMeter.exe`** from the [latest release](../../releases/latest).
2. Put it in any folder you like and double-click it.
3. In STO, **type `/CombatLog 1` in the chat box** (see below — this is the one manual step).
4. Fight something. Numbers move.

If Windows SmartScreen says "Windows protected your PC", click **More info → Run anyway**. The exe isn't code-signed (that costs money); the full source is right here if you'd rather check it or [run it with Python](#run-from-source).

## The one thing you have to do: `/CombatLog 1`

STO only writes the combat log the meter reads when logging is on, and the game turns it off every time you log in. **Each time you log into a character, type this in the game chat:**

```
/CombatLog 1
```

If the meter sits on "waiting…" while you're clearly dealing damage, this is almost always why. (Tip: a keybind such as `F11 "CombatLog 1"` in STO's keybind settings makes it one key press.)

Also set STO to **Borderless Window** (Settings → Graphics). Overlays can't draw on top of Exclusive Fullscreen — that's a game limitation, not the meter.

## What you see

| Field | Meaning |
|---|---|
| **BEST** | Your peak burst DPS this run |
| **LIVE** | Burst DPS right now (clears when you stop hitting) |
| **SUSTAINED** | Whole-run DPS — freezes about 20 seconds after your last hit |
| **Graph** | DPS over the last 30 seconds |
| **Damage bars** | Live damage for your ship and each hangar pet, or individual abilities |
| Footer | Run timer and your captain name |

Buttons: **RESET** saves the current fight and clears the meter · **LOG** opens the fight breakdown · **HISTORY** opens saved fights · **FADE** makes it see-through · **LOCK** freezes its position · **SETTINGS** changes the theme, size, and opacity.

Drag the meter to move it, or drag its bottom-right corner to resize it. Right-click for more options. Close it with the **×** in the top-right corner.

**LOG** starts as **BIG DOGS**: each craft totaled, so a drone ship or hangar pet is one number — its weapons, torpedoes, and procs (including Hellbore) rolled together. Click a craft to open the pieces that made that number. Click again to close. **Copy** pastes the craft totals and the pieces under each one.

## History, comparisons, and fight cards

Finished fights are saved automatically on your PC. In **HISTORY**, you can reopen or rename a fight, compare two builds, and see each captain's personal records.

Choose **Fight card** to save a PNG image or copy it to your clipboard.

![Fight card](docs/fight-card.png)

## Themes

![Available themes](docs/themes.png)

## Using it in OBS

The meter also serves a page at **http://127.0.0.1:8765/**. In OBS add a **Browser Source** with that URL for a clean overlay that doesn't depend on the floating window. Add `?scale=1.5` to the address to enlarge the overlay. If you upgraded from an earlier version, refresh the Browser Source in OBS. (You can turn the floating window off in `config.json` with `"float_window": false`.)

## Settings

The first run creates `config.json` next to the exe. Useful ones:

| Setting | What it does |
|---|---|
| `float_window` | `false` to hide the floating window (OBS page still works) |
| `idle_reset_seconds` | How long after your last hit the run freezes (default 20) |
| `spike_window_seconds` | Window used for BEST / LIVE (default 5) |
| `port` | Port for the OBS page (default 8765) |
| `sto_live_path` | Only if the meter can't find your game: the folder that contains your STO `Live` folder |
| `player_character` | Override the detected character (or run with `--prompt`) |

## Troubleshooting

- **"Could not find a combat log yet"** — log into STO, type `/CombatLog 1`, fight something, then start the meter again. Installed on an unusual drive or folder? Set `sto_live_path` in `config.json`.
- **"Could not detect the logged-in captain"** — log into a character at least once so STO records it, or run `STOStreamerMeter.exe --prompt` and type the character name.
- **Meter says "waiting…" in a fight** — you haven't typed `/CombatLog 1` since logging in.
- **Nothing visible over the game** — STO must be in Borderless Window.

## What it does and doesn't do

- It reads the combat log file STO writes on your own PC (`...\Star Trek Online\Live\logs\GameClient\combatlog_*.log`) and STO's local preferences file to learn which character you're logged in as.
- It does **not** touch the game's memory, inject anything, or send keystrokes to the game.
- Fight history stays on your PC in the `data` folder next to the meter. OBS uses the local `127.0.0.1` page.
- At startup, the meter checks GitHub for a newer release. This check sends no combat data and can be turned off in **SETTINGS**. Updates are never installed automatically.
- Not affiliated with or endorsed by Cryptic Studios, Perfect World or Paramount.

## Run from source

Needs Windows and [Python 3.10+](https://www.python.org/downloads/) (tick "Add python.exe to PATH"). Install the required package as shown below.

```
git clone https://github.com/ThePodocasts-dev/sto-dps-meter.git
cd sto-dps-meter
py -3 -m pip install -r requirements.txt
run.bat
```

To build the exe yourself: `build_exe.bat`.

## Feedback

Found a bug or want something added? Open an [issue](../../issues).
