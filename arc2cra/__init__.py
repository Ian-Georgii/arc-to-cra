"""arc2cra: move the rest of your Arc data into Cra, safely.

Cra's own Arc import brings spaces, tabs, passwords, cookies and more. This tool brings what that
import leaves out: full history, the older archive, the Cmd-T memory, site icons and a few habits.

Run it from the folder you downloaded:

    python3 -I arc2cra doctor

Python standard library only. No network. Every write step is a dry run unless you add --go.
"""

__version__ = "0.1.0"

#: The name the tool uses in its own run folders and messages.
TOOL_NAME = "arc2cra"
