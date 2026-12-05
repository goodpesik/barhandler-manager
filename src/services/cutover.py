"""One switch for the checks that old app builds cannot pass.

Some checks refuse what an app build released before them still sends (a
browser that never paired for fiscal signing, an install that never proved
itself with its own secret). Turned on before the new builds are everywhere,
they would stop shops in the middle of a working day. Until the release that
turns them on, each such check only logs what it WOULD refuse and lets the
call through; that release flips ENFORCED_BY_DEFAULT, in this one place, and
every check that asks `strict_checks_enforced` goes strict together.

`server.enforce_strict_checks` in config.yaml overrides the default for one
install (true: strict before the release, e.g. a shop that already runs the
new app builds; false: log-only after it, for support).
"""

from __future__ import annotations

from typing import Any, Mapping

#: Flipped to True by release 3.0.0 of Device Handler.
ENFORCED_BY_DEFAULT = False

#: The config.yaml key (in the `server` section) that overrides the default.
CONFIG_KEY = "enforce_strict_checks"


def strict_checks_enforced(config: Mapping[str, Any]) -> bool:
    """Whether the checks old app builds cannot pass refuse, or only log."""
    value = (config.get("server") or {}).get(CONFIG_KEY)
    if isinstance(value, bool):
        return value
    return ENFORCED_BY_DEFAULT
