"""arc2cra: move the rest of your Arc data into Cra, safely.

Cra's own Arc import brings spaces, tabs, passwords, cookies and more; from Cra 1.0.1 also the Cmd-T
memory, up to 10,000 archived tabs and most habits. This tool brings what that import leaves out: full
history and site icons, two habits, and for older Cra the older archive, the Cmd-T memory and the rest.

Run it from the folder you downloaded:

    python3 -I arc2cra doctor

Python standard library only. No network. Every write step is a dry run unless you add --go.
"""

__version__ = "0.1.3"

#: The name the tool uses in its own run folders and messages.
TOOL_NAME = "arc2cra"
