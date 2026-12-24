"""Optional features live in extras/. Everything else reaches them only
through `hooks`, so the app also runs without that folder: no_extras.py then
stands in, with the same names doing nothing (tests/checks/check_hooks.py
keeps the two in step).
"""

from importlib.util import find_spec

HAS_EXTRAS = find_spec(f"{__package__}.extras") is not None

if HAS_EXTRAS:
    from .extras import hooks
else:
    from . import no_extras as hooks

__all__ = ["HAS_EXTRAS", "hooks"]
