# arc-to-cra: the full guide

The short version is in the [README](../README.md).

**Cra 1.0.2 and later:** you probably don't need this tool. Cra 1.0.2's own import also brings your
whole history, on top of the Cmd-T memory, archive and switches Cra 1.0.1 brings. Use Cra's own
import: Import from Arc or Dia... in the Cra menu. On Cra 1.0.2 and later every writing step refuses
(exit 3) and says so, and `doctor` and `check` print the same note. arc2cra is for Cra 1.0.1 and
older.

`arc2cra` moves the rest of your Arc data into [Cra](https://github.com/VictorKildahl/cra), on your
own Mac.

Cra's own Arc import is good. It brings your spaces, tabs, passwords, cookies, extensions, the
addresses you typed and the newest 1,500 archived tabs (from Cra 1.0.1, the newest 10,000). From Cra
1.0.1 it also brings Arc's Cmd-T memory and, with Settings ticked, 10 of the 12 Arc settings the
`habits` step knows. It leaves a few things out. This tool brings those over, one step at a time.
Every step is a dry run first, makes a full backup, and can be undone.

This is an unofficial tool. It is not affiliated with The Browser Company or Cra.

Tested with Cra 0.1.71, 1.0.0 and 1.0.1. Refuses safely on anything else. Updates are best effort; pull requests welcome.

## What this is

Five writing steps, each one optional:

| Step | What it brings into Cra | What it changes in Cra's folder |
|---|---|---|
| `history` | Your full browsing history from Arc: every page and visit, not only the addresses you typed. Cmd-T and the History page (Cmd-Y) then know your old pages. | `Chromium/Default/History` |
| `archive` | The archived tabs older than the newest 1,500 that Cra's import kept, with their icons. From Cra 1.0.1 Cra's import keeps the newest 10,000, so there is usually nothing left. | `archive.json`, new icon files in `Favicons/` |
| `cmdt` | Arc's Cmd-T memory: which result you picked for what you typed. Cra's import brings it from 1.0.1. | `commandbar.json` |
| `icons` | Site icons for the pages in your history. Optional, cosmetic (shows on the History page only). | `Chromium/Default/Favicons` |
| `habits` | Arc settings that Cra's import leaves at Cra's defaults (Peek, the Little Window hotkey, Tidy Tabs and a few more), each one a yes or no. From 1.0.1, with Settings ticked, Cra's import brings all but folder previews and ChatGPT in the Command Bar. | `settings.json`, and Cra's update channel if you ask |

Four read-only commands help around them: `doctor`, `copy`, `check` and `recheck`. And `undo` puts
back what any step changed.

Here is part of what `check` prints on the made-up data the tests use. Your numbers will be much
larger:

```
What each step would bring:
  history: 4 of Arc's 7 pages and 9 of its 12 visits are not in Cra.
  archive: 3 archived tabs are past the 1,500 Cra's import keeps; 2 of them are missing from Cra.
  cmdt: 7 Cmd-T picks read; 4 usable keys, 1 already in Cra; 3 would be added (Cra keeps 500 at most).
  icons: 6 of Arc's page icons could be added now, 6 after the history step. [optional, cosmetic (shows on the History page only)]
  habits: 2 Arc settings differ from Cra's.
WARNING: Two ad blockers are on: Cra's own and uBlock Origin. Keep one (the habits step asks which).
```

The tool only ever prints counts like these. It never prints a web address, a page title, a search
term or a domain.

## Who it is for, and what you need

It is for you if you used Arc on a Mac, moved to Cra, and miss your old history, your older archived
tabs or your Cmd-T habits.

You need:

- **macOS** with **Cra** installed.
- **Arc's data**: either Arc still installed with its data folder, or a copy made earlier with this
  tool's `copy` command. The tool reads files, not the Arc app, so a copy keeps working after Arc is
  gone.
- **python3**, 3.9 or newer. The one Apple ships is enough (`/usr/bin/python3`; if it is missing,
  `xcode-select --install` installs it). There is nothing else to install: the tool uses only
  Python's standard library.
- **Disk space** for backups. Every dry run backs up the files its step would change, and History can
  be several GB. `doctor` checks free space.

Only your first (Default) profile is covered, in both browsers.

If macOS stops Terminal from reading Arc's folder, turn on Terminal under System Settings, Privacy &
Security, Full Disk Access. Then run `copy` again.

## Safety design

The tool changes files that Cra depends on. So it is careful, in the same way for every step:

- **Dry run by default.** Nothing in Cra's folder changes unless you add `--go`. And `--go` only
  works after a dry run that saw the same inputs and options, and only if the plan's counts are the
  same as that dry run's.
- **Browsers quit.** It refuses while Cra or Arc runs. It checks the process list and Chromium's lock
  file in Cra's folder. This holds even when `--cra-dir` names a copy of Cra's folder, because the
  tool cannot prove which folder a running Cra uses.
- **Full backup first.** It copies every file it will change into a run folder, with SHA-256 checksums
  (a fingerprint of each file's bytes). It checks the backup against the live file.
- **Never in place.** It builds the new file in the run folder from the backup copy, never from the
  live file. Then it checks the result. For the databases that means SQLite's own integrity check,
  the expected row counts, and a hash over the rows of Cra's it must not touch.
- **Atomic swap.** It copies the result next to the target, checks the hash, and swaps it in with one
  rename. A file is either the old one or the new one, never half of each. Then it reads it back.
- **Refuses odd states.** That means a leftover `.corrupt` file (Cra's sign that it could not read a
  file), an unfinished database (a "hot journal" or a non-empty `-wal` file), a link instead of a
  file, or a leftover from an earlier run that stopped half way.
- **Undo written first.** Before the swap it writes `UNDO.txt` in the run folder, with the exact undo
  command. It prints that command when it is done, and on any failure after the swap.
- **Counts only.** Output and logs hold counts, versions, hashes, setting names and the tool's own
  folder paths. Never an address, title, search term or domain. A last check stops any output that
  looks like a web address.
- **No network. No Keychain.** It never goes online, never reads the Keychain, and never decrypts
  anything.
- **Isolated Python.** It runs under `python3 -I` (isolated mode: Python ignores your environment
  variables, your own packages and the current folder).
- **Version gates.** It refuses Cra versions and file formats it does not know. See
  [Tested versions](#tested-versions).

Run folders hold your data: a backup is a whole copy of your history. They go to `~/Downloads/arc2cra/`
by default, and the Arc copy goes to `~/Downloads/arc-export/`. Both are outside this repository.
Keep them private. Delete them once you have used Cra for a while and are happy.

## Quick start

Download this repository and open Terminal in its folder:

```
cd path/to/arc-to-cra
```

Then:

1. Quit Arc and Cra with Cmd-Q.
2. `python3 -I arc2cra doctor` checks that everything is in place.
3. Run Cra's own Arc import first, once, if you have not yet (see
   [Before Arc goes away](#before-arc-goes-away)).
4. `python3 -I arc2cra copy` makes a dated, read-only copy of Arc's data.
5. `python3 -I arc2cra check` counts what each step would bring.
6. For each step you want: run it as a dry run, read the counts, then run the `--go` command it
   prints.

Why `python3 -I arc2cra` and not `python3 -I -m arc2cra`? The `-I` flag keeps the current folder off
Python's module path, so `-m` cannot find the package in a download. Running the package folder
works from anywhere: `python3 -I /path/to/arc-to-cra/arc2cra doctor`.

Every command takes `--help`. Every command also takes `--json`, and then prints one JSON object
instead of lines.

### 1. doctor

```
python3 -I arc2cra doctor
```

It only reads. It reports:

- the Python and Cra versions, and whether Cra or Arc runs;
- Cra's data folder and the files the steps use, and whether Cra's own Arc import ran;
- the newest Arc copy and its manifest (a list of every file with its checksum);
- leftover files, database states and free disk space;
- the coming auto-archive wave (see `check`) and this tool's earlier runs.

`--verify-copy` also checks every file of the copy against its manifest.

### 2. copy

```
python3 -I arc2cra copy
```

With Arc quit, it makes a dated copy of Arc's data folder, its Boosts cache and its settings, in
`~/Downloads/arc-export/<date>/raw/`. It leaves out caches Arc rebuilds. Files unchanged since the
previous copy are hard links to it, so a second copy costs little disk. It writes a SHA-256 manifest
and makes the copy read-only.

`--readable` also writes a `readable/` folder: CSV and HTML files you can open without any browser.
They cover your history, searches, archive, sidebar, Boosts and captures, plus an offline search
page. Some hold form entries and addresses Arc saved. That folder holds your data in plain form, so
keep it private. While it works, it keeps temporary copies of Arc's databases in a hidden scratch
folder inside the same dated folder, never in the system's temporary folder. It deletes that folder
when it ends, and the next run deletes one left by a run that stopped half way.

### 3. check

```
python3 -I arc2cra check
```

It reads the Arc copy and Cra's data (with Cra quit) and counts what each writing step would bring.
It also reports:

- on Cra 1.0.1 and later, that Cra's own import already brings what `archive`, `cmdt` and `habits`
  add, so those usually find little or nothing;
- on Cra 1.0.2 and later, that Cra's own import brings everything, so there is no suggested order;
- whether two ad blockers or two password managers are on at once;
- site permissions, zoom levels and app approvals in Arc (counted, never moved);
- whether Arc's hidden Chromium bookmarks are a one-day import you never used;
- cookies Cra's import leaves out by design;
- the auto-archive wave. Cra's import restarts the clock on every Today tab, so they all archive
  together one auto-archive period later. It prints the date and the count.

It ends with a suggested order: one dry-run command per step. Each one carries the `--cra-dir`,
`--cra-app`, `--arc-copy` and `--export-root` you gave `check`, so it aims at the same folders.

### 4. The writing steps

Each step is a dry run unless you add `--go`. The dry run prints the exact `--go` command. Copy it
from there: it names every folder and option, so it applies exactly the plan you read. Quit Cra
before each step, and keep it quit until the step is done.

Every step also takes `--cra-dir`, `--cra-app`, `--arc-copy`, `--export-root`, `--runs-root` and
`--allow-untested-versions`. See `--help`.

#### history

```
python3 -I arc2cra history
```

It adds Arc's pages and visits to Cra's `Chromium/Default/History`. Cra's own rows stay as they are,
apart from the visit counts and titles of pages both browsers have. Every added visit carries a
marker in Chromium's `visit_source` table, so the merge can be taken out again later. The result is
checked twice before the swap. After the swap it deletes two caches that Chromium rebuilds by itself
(`Visited Links` and `History Provider Cache`). Both are in the backup.

Options:

- `--prune YYYY-MM-DD` leaves out pages you never typed, visited once at most, and last visited
  before that date.
- `--marker 4|5` sets the `visit_source` marker: 4 (imported, the default) or 5.

After it, open Cra, press Cmd-T and type a word from a page you visited long ago. Cmd-Y shows old
dates.

Undo: `undo --last history` puts the backed-up History back whole, so visits made since are lost.
`undo --last history --keep-later-visits` removes only what the merge added and keeps later visits.

#### archive

```
python3 -I arc2cra archive
```

It adds the archived tabs older than the newest 1,500 to Cra's `archive.json`, with their icons. It
writes the file byte for byte the way Cra's own writer does. It checks the file against the rules
Cra's reader applies, before and after the swap. Cra keeps 10,000 archived tabs at most, and the step
refuses to go past that.

It refuses (exit 3) when:

- Cra's own Arc import never ran;
- `archive.json` is not in Cra's own byte layout;
- Cra's import of the newest entries differs from this tool's rules. That can happen after you rename
  a space in Cra. `--allow-calibration-drift` lets you go on.

Archived tabs among Arc's newest 1,500 that are not in Cra (archived in Arc after the import, or
removed in Cra) are not added. The dry run counts them.

From Cra 1.0.1, Cra's own import brings the newest 10,000 itself, so this step usually finds nothing
to add; the dry run and `check` say so. If Arc had more than 10,000, Cra's archive is full and the
step refuses over the cap: the older ones do not fit. `check` then leaves it out of its suggested
order.

Undo: `undo --last archive`.

**Prefer Cra to write the archive itself?** Cra's importer reads Arc's folder from the environment
variable `CRA_ARC_DIR` when it is set:
`open -n --env CRA_ARC_DIR="<folder>" -a /Applications/Cra.app`. Make that folder a copy of Arc's
files whose `StorableArchiveItems.json` lists only the older entries, 1,500 at most. Cra's importer
then adds them. In the import window, untick every space and Settings, and leave only Archived Tabs
ticked. Otherwise the import adds your spaces a second time. This tool does not build that folder for
you; the `archive` step is the tested route.

#### cmdt

```
python3 -I arc2cra cmdt
```

It adds Arc's Cmd-T picks to Cra's `commandbar.json`. A pick means "for this typed text, I chose that
page". Cra's own picks always win. Cra keeps 500 picks at most, so the step fills only the free room:
page picks first, newest first.

From Cra 1.0.1, Cra's own import brings Arc's picks with the same rules (page and tab picks, Cra's
own picks win, 500 at most), so this step usually adds nothing. `--include-search` can still add
search picks, which Cra's import leaves out on purpose.

Options:

- `--include-search` also brings picks of search results (off by default).
- `--no-tab-picks` leaves out picks of open tabs. By default those that carry a web address come
  over.

Undo: `undo --last cmdt`.

#### icons (optional, cosmetic: shows on the History page only)

```
python3 -I arc2cra icons
```

It adds Arc's site icons to Cra's `Chromium/Default/Favicons`, for pages that are in Cra's History.
Run it after `history`. Cra's own icons win where both have one. It refuses unless both Favicons
files have exactly the same table layout. It is the biggest database the tool touches, and you only
see the result on the History page.

Undo: `undo --last icons`.

#### habits

```
python3 -I arc2cra habits
```

Cra has a dozen of Arc's switches. Before 1.0.1 its import read none of them. From 1.0.1, with
Settings ticked in the import window, it reads all but `folder_previews` and
`chatgpt_in_command_bar`, so this step usually asks about those two at most. It reads your Arc
settings from the copy. It proposes only the switches where Arc held a value that differs from Cra's
now. The first run lists them and stops (exit 5). Then you answer each one:

```
python3 -I arc2cra habits --yes peek_links_to_other_sites --no little_window_hotkey_everywhere
```

`--yes NAME` takes Arc's value. `--no NAME` keeps Cra's. Names can be comma-separated. The switches
it knows: `peek_links_to_other_sites`, `peek_on_shift_click`, `little_window_hotkey_everywhere`,
`little_window_on_option_command_click`, `folder_previews`, `tidy_tabs`, `tidy_tab_titles`,
`tidy_downloads`, `five_second_previews`, `ask_on_page`, `instant_links`, `chatgpt_in_command_bar`.

Two choices need you, because Arc's data cannot answer them:

- `--blocker cra|ublock|both` is asked only when Cra's own ad blocking and uBlock Origin are both on.
  `ublock` turns Cra's lists off, and only if uBlock Origin is on in every Cra profile, tab containers
  included. `cra` changes nothing here: turn uBlock Origin off in Cra's Extensions settings yourself,
  because this tool never touches extensions. `both` keeps both.
- `--channel new|stable` sets Cra's update channel. It is never asked. `new` (Cra's default) gets
  builds the day they are made. `stable` gets them only once they held up. The channel lives in
  macOS preferences, not in Cra's data folder. So the step reads and changes it only for Cra's usual
  folder. With `--cra-dir` naming another folder, it leaves the channel alone and refuses `--channel`.

It edits `settings.json` one line per setting and leaves every other byte as Cra wrote it. The update
channel goes through macOS's own `defaults export` and `defaults import`.

Cra 1.0.1 turns `little_window_on_option_command_click` on unless `settings.json` carries a one-time
mark (`littleWindowOnOptionCommandClickDefaultMigrated`), which it writes at its first save. On Cra
1.0.1, taking Arc's value for that switch sets the mark too, so Cra keeps your answer.

Arc's custom keyboard shortcuts are counted, not moved. Set them again in Cra under Settings,
Shortcuts.

Undo: `undo --last habits` puts back only the settings the run changed, and keeps other changes you
made since. `undo --last habits --whole` puts back the whole file and the preferences as they were.
If the run was before you updated to Cra 1.0, the file `--whole` puts back is from before 1.0, so
Cra 1.0 turns "Open background tabs below the current tab" on again, once, as it did at the update.

### 5. undo

```
python3 -I arc2cra undo --last history
python3 -I arc2cra undo --run ~/Downloads/arc2cra/<date>/<step>/<time>
```

Undo is a dry run too: it says what it would put back. Add `--go` to do it. `UNDO.txt` in each run
folder holds the exact command.

What it does:

- checks the backup against its checksums, and refuses while Cra or Arc runs;
- copies what is there now into `rolled-back-<time>/` inside the run folder, so nothing is lost;
- puts each replaced file back from the backup, with its old permissions, and reads it back;
- moves files the run made into that folder, if they are still as the run made them;
- puts back the caches and empty journal files the run set aside.

Done right after a step, undo leaves Cra's folder byte for byte as it was. The tests check exactly
that. Anything Cra saved after the step, into a file that goes back, stays in the rolled-back folder.
If you undo several steps, undo the newest first.

### 6. recheck, after a Cra update

```
python3 -I arc2cra recheck
```

Cra updates often. Its engine keeps visits older than 90 days only because of a patch in Cra.
`recheck` (with Cra quit) counts the visits older than a fixed moment and compares the count with the
number the `history` step recorded. If the count fell, it exits 1. It also checks for `.corrupt`
files and counts archived tabs and Cmd-T picks. `--record` writes a new reference number, for
example after you checked in Cra that your old history is there.

## Run it with Claude Code, or without

Both ways run the same commands.

**Without:** follow the [Quick start](#quick-start) in Terminal. Read each dry run, then paste the
`--go` command it prints.

**With Claude Code:** this repository ships a skill in `skill/arc2cra/SKILL.md`. Copy that folder
into your skills folder:

```
mkdir -p ~/.claude/skills
cp -R skill/arc2cra ~/.claude/skills/
```

Then ask Claude Code to help you move the rest of your Arc data into Cra. The skill runs the tool
with `--json`, shows you the counts, and asks before every `--go`, one step at a time. It never reads
your browser files itself. It only sees the tool's output, which holds counts and versions, never
your addresses or titles. It never touches the Keychain and never gets around a refusal.

## Before Arc goes away

Arc is shutting down on 22 December 2026. Before then:

1. **Run Cra's own Arc import first, once.** In Cra, open Settings, Import from another browser, Arc.
   It brings passwords and cookies, which this tool never touches. Those need the "Arc Safe Storage"
   item in your Keychain (Arc's encryption key). Nobody knows yet whether that item survives once Arc
   is removed, so do the import while Arc is still installed. Run the full import only once: a second
   run adds your spaces a second time.
2. **Make a copy:** `python3 -I arc2cra copy`. Every step reads the copy, so the steps keep working
   after Arc is gone. A newer copy just before you remove Arc costs little disk.
3. **Easels and Notes** live on Arc's servers. They cannot be exported from files. Look at them in Arc
   while it still works.

## Tested versions

| What | Tested | On anything else |
|---|---|---|
| Cra app | 0.1.71, 1.0.0 and 1.0.1 | refuses (exit 3); `--allow-untested-versions` goes on. On 1.0.2 and later the refusal says Cra's own import brings everything |
| Arc app | its last releases (Arc no longer changes) | recorded only; Arc's files are checked by their shape |
| Chromium History schema (`meta` version) | 70 | refuses (exit 3); `--allow-untested-versions` goes on |
| Chromium Favicons schema (`meta` version) | 9 | refuses (exit 3); `--allow-untested-versions` goes on |
| `archive.json`, `commandbar.json`, `settings.json` | Cra 0.1.71, 1.0.0 and 1.0.1 layout and reader rules | refuses, with no override |
| Python | 3.9 (Apple's) to 3.15 | refuses below 3.8 |

`--allow-untested-versions` only skips the version numbers above. The structural checks always
apply, and no flag skips them:

- the tables and columns the merge writes, and no new required column;
- SQLite's integrity check, and identical Favicons layouts;
- the shape and byte layout of Cra's JSON files;
- `.corrupt` files.

So a Cra update that changes a format makes the tool refuse. It does not make it write a file Cra
cannot read.

What no check can catch: Cra changing what a field means without changing its shape. That is why
`recheck` exists, and why it is worth a run after each Cra update.

## What stays behind, and why

- **Passwords, cookies, extensions, spaces and tabs.** Cra's own import does these well. This tool
  never touches them.
- **Site permissions and zoom levels.** `check` counts them. They are not moved, because a hand-edited
  Chromium `Preferences` file can reset a whole profile. Cra asks again as you browse.
- **Cookies from embedded frames** (partitioned cookies) and expired ones. Cra's import leaves them
  out by design. At worst an embedded widget asks you to sign in once.
- **The downloads list.** Cra keeps its own. Your files stay where they are in Finder.
- **Easels and Notes.** They live on Arc's servers.
- **Search history as a list.** Cra has no list of past searches. After `history`, your searches come
  back as visited result pages.
- **Custom keyboard shortcuts.** `habits` counts them. Their file format is not known well enough to
  move them.
- **Other profiles.** Only the Default profile is covered, in both browsers.
- **Search engines.** Cra already has Arc's list of site searches built in.
- **Arc's old sidebar backups.** Their pages are in your history, which `history` brings.
- **Hidden Chromium bookmarks.** `check` tells you if they are a one-day import you never used.
  `copy --readable` writes them as a bookmarks file. Cra's bookmarks-file import would put them all in
  one new space, every one pinned.

## Reporting a problem

Open an issue on this repository's Issues page. A useful report holds:

- the output of `python3 -I arc2cra doctor` (counts and versions only);
- the command you ran, its exit code, and the error lines.

Never attach run folders, backups, the Arc copy or `readable/` files. They hold your browsing data.

Exit codes:

| Code | Meaning |
|---|---|
| 0 | done, or a dry run that passed |
| 1 | a check failed |
| 2 | refused, or bad usage |
| 3 | input not in a state this tool covers (often an untested Cra version or file format) |
| 4 | Cra or Arc is running |
| 5 | a choice is needed from you |

## Credits

- [Cra](https://github.com/VictorKildahl/cra) and its maintainer, Victor Kildahl (MIT licence). This
  tool reproduces Cra's file formats so that Cra reads what it writes. No Cra code is copied.
- Chromium (BSD-3-Clause licence). The tests use Chromium's database schema text, and the tool relies
  on facts about Chromium's file formats.
- [Cra issue #730](https://github.com/VictorKildahl/cra/issues/730), where a Cra user merged their
  history by hand and showed that it can work.

This is an unofficial tool. It is not affiliated with The Browser Company or Cra.

## Licence and third-party notices

MIT. See [LICENSE](../LICENSE). The outside work this tool draws on is listed in
[THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md).

To run the tests (synthetic data only; nothing touches a real browser folder):

```
python3 -I -B -m unittest discover -s tests -t .
```
