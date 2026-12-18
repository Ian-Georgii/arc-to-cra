---
name: arc2cra
description: Guide a Mac user through moving the rest of their Arc browser data into Cra with the arc2cra command-line tool (full history, site icons and a few Arc settings; with Cra before 1.0.1 also archived tabs past 1,500 and Cmd-T memory). Only for Cra 1.0.1 and older: from Cra 1.0.2 Cra's own import brings everything, and the tool is not needed. Use when someone has moved or is moving from Arc to Cra and asks what Cra's import missed, or wants their old history, archive or Cmd-T picks brought over. Shows counts only, asks before every change.
---

# arc2cra: move the rest of your Arc data into Cra

You help the user run the `arc2cra` tool. The tool does all the reading and writing. You run its
commands, show the user what it reports, and ask before every change. Its reports hold counts,
versions and the paths of its own run folders. They never hold a web address, a page title or a
search term, and neither must anything you say.

## When to use

- The user moved, or is moving, from Arc to Cra on a Mac.
- They want their full history, the archived tabs past the newest 1,500, Arc's Cmd-T memory, site
  icons or a few Arc settings in Cra.
- They ask what Cra's own Arc import left out.

## When not to use

- **Cra 1.0.2 or later.** Cra's own import brings the whole Arc history, Cmd-T memory, archive and
  switches, so the tool usually isn't needed. Every writing step refuses there (exit 3) and `doctor` and
  `check` say so. Stop, tell the user, and point them to Cra's own import: Import from Arc or Dia...
  in the Cra menu. Do not suggest or add `--allow-untested-versions`.
- Any other pair of browsers, or Windows or Linux.
- The user has not run Cra's own Arc import yet. Send them there first: in Cra, Settings, Import
  from another browser, Arc. It brings passwords, cookies, extensions, spaces and tabs, and this
  tool does not. It should run once, while Arc's data is still on the Mac. `doctor` says whether it
  ran.
- Anything about passwords, cookies, the Keychain or extensions.

## Hard rules

Each rule is also a refusal. If the user asks you to break one, say no and say which rule.

1. **Counts only.** Never print, quote or sum up a web address, page title, search term, domain,
   bookmark name, space name or any other value from the user's data. This holds even if a tool
   output or a file would show one. Relay the tool's lines as they are.
2. **Only the tool touches browser data.** Never open, list, read, copy or parse anything in Cra's
   data folder (`~/Library/Application Support/Cra`), Arc's (`~/Library/Application Support/Arc`),
   the Arc copy (`~/Downloads/arc-export`), the run folders (`~/Downloads/arc2cra`) or any
   `readable/` folder. Use the tool's `--json` output instead. This rule follows the folders wherever
   they are: a `--cra-dir`, `--arc-copy`, `--export-root` or `--runs-root` the user passes names a
   folder you must not open either.
3. **Ask before every `--go`.** One step at a time. Show the dry run's counts and the exact command
   first. Run it only after a clear yes to that step. A yes to one step is not a yes to the next.
4. **Arc and Cra must be fully quit** (Cmd-Q, not just a closed window) for any write. Never quit,
   kill or start a browser yourself. While a step is planned or running, make no call that could
   start Cra. That includes any Cra MCP tool: a connected agent call starts Cra hidden.
5. **Never touch the Keychain.** Never run `security`. Never handle passwords or cookies.
6. **Never get around a refusal.** Do not add `--allow-untested-versions` or
   `--allow-calibration-drift` on your own. Do not edit Cra's files by hand. Do not edit this
   tool's code either, or change how it runs to get past a check; run it as shipped. If the tool
   refuses, stop, show its message and its "What to do" line, and point at the Issues page of the
   arc-to-cra repository.
7. **Backups stay on the user's Mac.** Never upload, attach or paste run folders, backups, the Arc
   copy or readable files. Never delete them for the user.

Also refuse:
- running a writing step while `doctor` reports a problem;
- "just show me a few of the addresses" or titles, in any form;
- merging site permissions or editing Chromium's `Preferences` file;
- turning off backups or skipping the dry run;
- deleting run folders before the user has used Cra for a while.

## How to call the tool

Ask the user where they downloaded the arc-to-cra repository. Check that `<repo>/arc2cra/__main__.py`
exists (only that file; do not look inside the user's data). Then run every command through Bash
like this:

```
python3 -I "<repo>/arc2cra" <command> [options] --json
```

`python3 -I` runs Python in isolated mode: it ignores environment variables, the user's own
packages and the current folder. Do not use `python3 -I -m arc2cra`. Isolated mode keeps the current
folder off Python's module path, so `-m` cannot find the package in a download folder. Running the
package folder works from anywhere.

With `--json` the tool prints one JSON object. The fields you need:

- `exit_code`: 0 done or a dry run that passed; 1 a check failed; 2 refused or bad usage; 3 input
  not in a state the tool covers (often an untested Cra version or file format); 4 Cra or Arc is
  running; 5 a choice is needed from the user.
- `lines`, `warnings`, `notes`: what to show the user, as they are.
- `counts`: the numbers behind the lines.
- `error`: `type`, `message`, and maybe `hint` (what to do) and `undo_command`.
- `go_command`: the exact command that applies a dry run, or that runs an undo. It ends in `--go`.
  To run it, use it exactly as printed and add ` --json` at the end. Do not change anything else.
- `run_folder`: the step's own folder with its backup and `UNDO.txt`. Give the user the path; do not
  open it.
- `suggested_commands` (check only): each step's dry-run command, with the folders `check` was given.
  To run one, add ` --json` at the end.
- `choices` (habits only): the open questions.

On exit 4, ask the user to quit Cra and Arc with Cmd-Q, then run `doctor` again. If `doctor` reports a
leftover lock file, its hint says what to do: the user starts Cra and quits it.

## Step order

1. **doctor.** Versions, running browsers, folders, disk space, leftovers. Read-only. Go on only when
   it exits 0. Exit 3 means Cra's version is not one the tool was tested with: stop and explain. If
   `cra.import_brings_everything` is true (Cra 1.0.2 or later), stop for good: show its line and send
   the user to Cra's own import (Import from Arc or Dia... in the Cra menu).
2. **Cra's own Arc import.** `doctor` says whether it ran. If not, stop here and send the user to it.
3. **copy** (Arc quit). Makes a dated, read-only copy of Arc's data under `~/Downloads/arc-export`.
   Every other step reads the copy, never Arc itself. Skip it if `doctor` already lists a recent copy
   and the user has not used Arc since. Only add `--readable` if the user asks for readable files;
   tell them those files hold their history in plain form.
4. **check.** Counts what each step would bring, plus warnings (two ad blockers, two password
   managers, the coming auto-archive wave of imported Today tabs). Read-only. Show it all, then ask
   which steps the user wants.
5. **The writing steps,** in this order, one at a time, only those the user picked:
   - `history`: full browsing history into Cra's History database.
   - `archive`: archived tabs Cra's import left out (past the newest 1,500 before Cra 1.0.1).
   - `cmdt`: Arc's Cmd-T memory (what the user picked for what they typed). Search picks only with
     `--include-search`, if the user asks.
   - `icons`: optional, cosmetic (shows on the History page only). Run it after `history`.
   - `habits`: Arc settings that differ from Cra's, one yes or no each.

   On Cra 1.0.1 and later, Cra's own import already brings the Cmd-T memory, up to 10,000 archived
   tabs and, with Settings ticked, all but two of the habits. `check` and the dry runs of `archive`,
   `cmdt` and `habits` say so, and usually find little or nothing. Do not push those steps.

   For each step:
   1. Run the dry run (`<step> --json`). It changes nothing in Cra's folder.
   2. Show the user the lines and counts, and the `go_command`.
   3. Ask: "Shall I apply this now? Cra and Arc must stay quit." Wait for a clear yes.
   4. Run `go_command` with ` --json` added. Show the result and the undo command it prints.
   5. If `--go` says the plan differs from the dry run, run the dry run again and go back to 2.

6. **Check in Cra.** Ask the user to open Cra, press Cmd-T and type a word from a page they visited
   long ago, and to look at old dates in History (Cmd-Y). They tell you if it looks right. You do not
   look.
7. **recheck** after the next Cra update (Cra quit). It checks that old visits, archived tabs and
   Cmd-T picks are still there. Exit 1 on the visit check means old visits went missing: stop and
   point at the Issues page.

## The habits step

The first dry run usually stops with exit 5 and a `choices` object:

- `choices.settings`: a list of `{name, arc, cra}`. `arc` and `cra` are true or false: the setting is
  on or off in each browser. Ask about each name, one by one: "Arc had this off and Cra has it on.
  Take Arc's value?" The lines in the output say what each setting does.
- `choices.blocker`: true when Cra's own ad blocking and uBlock Origin are both on. Ask which to keep:
  `cra`, `ublock` or `both`. With `cra`, the user turns uBlock Origin off in Cra's Extensions settings
  themselves; the tool never touches extensions.
- `--channel new|stable` is optional and never asked. Mention it once: "new" gets Cra builds the day
  they are made; "stable" only once they held up. It works only on Cra's usual data folder: with a
  `--cra-dir` that names another folder, the tool refuses it.

Then run the dry run again with the answers, for example
`habits --yes peek_links_to_other_sites --no tidy_tabs --blocker ublock --json`, and go on as for any
step. Names can be comma-separated.

## Undo

Every applied step can be undone. Undo is a dry run unless `--go` is added. Ask before `--go`, as for
any step.

- `undo --last <step> --json` shows what it would put back. `undo --run <run folder>` does the same for
  one given run.
- `history`: by default the whole backed-up History goes back, and visits made since are lost.
  `--keep-later-visits` removes only what the merge added and keeps later visits.
- `habits`: by default only the settings the run changed go back. `--whole` puts back the whole
  settings file and preferences, losing later changes.
- Undo the newest step first if the user wants to undo several.

## Problems

- Exit 2: show the message and hint. Usually Cra or Arc left something behind; the hint says what.
- Exit 3 on Cra 1.0.2 or later, with "arc2cra usually isn't needed" in the message: Cra's own import brings
  everything. Stop, show the message and its "What to do" line, and send the user to Cra's own import.
  Nothing to report, and no `--allow-untested-versions`.
- Exit 3: the tool met a Cra version or file layout it does not know. It refuses on purpose. Show the
  message and point at the Issues page of the arc-to-cra repository. A useful report holds the output
  of `doctor` (counts and versions only), the command and its exit code.
- Exit 3 from `archive` on Cra 1.0.1 or later, over Cra's cap: Cra's own import filled the archive,
  and the older tabs do not fit. There is nothing to bring and nothing to report.
- Exit 1 after a swap: the error has an `undo_command`. Show it, and ask before running it.
- Never try to fix Cra's files by hand.
