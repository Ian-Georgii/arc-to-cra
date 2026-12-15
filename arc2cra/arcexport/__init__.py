"""Readers for a copy of Arc's data, and the readable export (`arc2cra copy --readable`).

arc_sidebar   Arc's own JSON stores (sidebar, archive, Cmd-T memory) and the Boosts cache
arc_chromium  the Chromium profile databases (history, bookmarks, extensions, counts of the rest)
arc_readable  puts both together into <copy>/readable/

All three read a copy only, write only into the folder they are given, and print counts only.
"""
