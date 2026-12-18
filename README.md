# arc-to-cra

**Update, 18 Dec 2026:** you probably don't need this any more. The gaps arc2cra was built for, which I reported in [Cra issue #1726](https://github.com/VictorKildahl/cra/issues/1726), are now in Cra itself: Cra 1.0.1 brings Cmd-T memory, the full archive and most of Arc's switches (my pull requests), and Cra 1.0.2 brings every page in your history. Use Cra's own import. arc2cra is only for Cra 1.0.1 and older.

Cra's own Arc import brings your spaces, tabs, passwords, cookies, extensions and the addresses you
typed. Before Cra 1.0.2 it left out your full browsing history, and before Cra 1.0.1 also Arc's
Cmd-T memory, the archived tabs past the newest 1,500 and a few Arc settings. It still leaves out the
site icons for your history and two Arc switches (folder previews, ChatGPT in the Command Bar).

`arc2cra` brings those into [Cra](https://github.com/VictorKildahl/cra), on your own Mac. It works
on copies, never in place: every step is a dry run first, makes a full backup, and can be undone.

This is an unofficial tool. It is not affiliated with The Browser Company or Cra.

## Get it

```
git clone https://github.com/Ian-Georgii/arc-to-cra
cd arc-to-cra
```

## Use it with Claude Code

```
mkdir -p ~/.claude/skills
cp -R skill/arc2cra ~/.claude/skills/
```

Then ask Claude Code to help you move the rest of your Arc data into Cra. It runs the tool, shows
you the counts and asks before every `--go`, one step at a time. It never reads your browser files
itself.

## Use it by hand, with Python

1. Quit Arc and Cra with Cmd-Q.
2. `python3 -I arc2cra doctor` checks that everything is in place.
3. Run Cra's own Arc import first, once, while Arc is still installed.
4. `python3 -I arc2cra copy` makes a dated, read-only copy of Arc's data.
5. `python3 -I arc2cra check` counts what each step would bring.
6. Run the steps you want, in this order. Each one is a dry run: read the counts, then run the
   `--go` command it prints.
   - `python3 -I arc2cra history`: your full browsing history.
   - `python3 -I arc2cra archive`: the archived tabs Cra's import left out.
   - `python3 -I arc2cra cmdt`: Arc's Cmd-T memory.
   - `python3 -I arc2cra icons`: site icons; optional, cosmetic (shows on the History page only).
   - `python3 -I arc2cra habits`: Arc settings Cra's import leaves at Cra's defaults, one yes or no each.

To put a step back: `python3 -I arc2cra undo --last history` (a dry run too, until `--go`). After a
Cra update, `python3 -I arc2cra recheck` checks that your old visits, archive and Cmd-T picks are
still there.

## Needs

- macOS with Cra installed, and Arc's data (Arc itself, or a copy made with `copy`).
- python3, 3.9 or newer. Apple's `/usr/bin/python3` is enough. Nothing else to install.
- Arc and Cra quit (Cmd-Q) while the tool runs.

Tested with Cra 0.1.71, 1.0.0 and 1.0.1. Refuses safely on anything else. Updates are best effort; pull requests welcome.

Every option, the safety design, exit codes and what stays behind: [docs/GUIDE.md](docs/GUIDE.md).

## Credits

- [Cra](https://github.com/VictorKildahl/cra) and its maintainer, Victor Kildahl (MIT licence). No
  Cra code is copied.
- Chromium (BSD-3-Clause licence), for its database schema text in the tests.
- [Cra issue #730](https://github.com/VictorKildahl/cra/issues/730), where a Cra user merged their
  history by hand and showed that it can work.
- Written by Ian Zhelezniak.

## Licence

MIT. See [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
