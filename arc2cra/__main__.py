"""Entry point.

Two ways to start the tool:

    python3 -I arc2cra <command>        from the folder you downloaded (works with -I)
    python3 -m arc2cra <command>        when the package is importable

`python3 -I` keeps the current folder off Python's module path, so `-I -m arc2cra` only works
when the package is installed somewhere Python already looks. Running the folder works in all
cases.
"""

import os
import sys

if not __package__:
    # Started as `python3 -I arc2cra`: Python put this package folder itself first on the module
    # path. Our module names could then shadow the standard library, so put the folder that holds
    # the package there instead, and nothing else.
    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != _here]
    sys.path.insert(0, os.path.dirname(_here))
    from arc2cra.cli import main
else:
    from .cli import main

if __name__ == "__main__":
    sys.exit(main())
