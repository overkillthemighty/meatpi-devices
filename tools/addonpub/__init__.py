"""addonpub: the add-on release publisher behind the add-on repository's
`tools/release.py` (overkillthemighty/wican-addons), and the validator of
every `<device_type>/addons/manifest.json`. Builds on fwpub (github, gitops,
versions, notes). Stdlib only, Python 3.10 or newer.

    manifest   the list's schema: load, insert, pointers, prune, promote, yank, validate
    notes      the release notes: source file, published file, release body
    publish    the commands: check, publish, adopt, promote, yank, notes

    python -m addonpub [manifest.json ...]   validate the add-on lists (see __main__)
    python -m unittest                        the tests, from this folder
"""

__version__ = "1.0.0"
__all__ = ["manifest", "notes", "publish"]

import os as _os
import sys as _sys

# fwpub is the sibling package in tools/
_tools = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _tools not in _sys.path:
    _sys.path.insert(0, _tools)

from . import manifest, notes, publish  # noqa: E402,F401
