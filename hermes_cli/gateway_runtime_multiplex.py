"""Which daemon a named-profile client must start when nothing serves its home.

A ``<root>/profiles/<name>`` home that the default multiplexer serves has no daemon of its own.
When the multiplexer is down (restart, update, crash) the profile looks ``absent`` and the ensure
loop would spawn a per-profile gateway for it — a second owner that answers this client and then
blocks the multiplexer's next all-or-nothing reserve (``Cannot reserve gateway profiles``). The
client must start the multiplexer instead, so the start target is decided here from the same facts
the multiplexer boots on (``gateway_multiplex_mode.host_serves_named_profile``): a profile's own
``gateway.standalone: true``, the default profile's explicit ``true``, or — when the flag is unset or
the retired ``false`` that boot settles like unset — the served set the last multiplexer recorded in
the root's ``gateway_state.json`` (a standalone default gateway clears it).
"""
from __future__ import annotations

from pathlib import Path


def multiplexer_root_for(home: Path) -> Path | None:
    """Find a named profile's host, including existing aliases to external homes.

    Canonicalization removes the lexical profiles/<name> ancestry of symlinked homes.
    Recover it only from a live alias in a trusted root; the caller must still verify
    the host's live descriptor against the exact requested physical home.
    """
    from hermes_constants import (
        PROFILE_ID_RE, account_default_hermes_home, get_default_hermes_root,
        named_profile_home, named_profile_is_live,
    )
    if named_profile_home(home) is not None:
        root = home.parent.parent
        return root if root != home else None
    from hermes_cli.gateway_runtime_discovery import DiscoveryError, _private_node
    try:
        wanted = home.resolve(strict=True)
        roots = {get_default_hermes_root(), account_default_hermes_home()}
        matches = set()
        for root in roots:
            if root == wanted:
                continue
            try:
                _private_node(root, kind="directory", home=True)
                profiles = root / "profiles"
                _private_node(profiles, kind="directory", home=True)
                for alias in profiles.iterdir():
                    if (PROFILE_ID_RE.fullmatch(alias.name) and named_profile_is_live(alias)
                            and alias.resolve(strict=True) == wanted):
                        matches.add(root)
                        break
            except (OSError, RuntimeError, ValueError, DiscoveryError):
                continue
        return next(iter(matches)) if len(matches) == 1 else None
    except (OSError, RuntimeError, ValueError):
        return None


def implied_host_root(home: Path) -> Path | None:
    """The root whose gateway must serve named profile *home* when nothing records a verdict.

    ``hermes gateway run`` refuses a ``profiles/<name>`` home a gateway of its own unless it authored
    ``gateway.standalone: true`` (or passes ``--force``); the retired ``multiplex_profiles: false``
    no longer opts out, so only a standalone profile keeps its own daemon.
    """
    root = multiplexer_root_for(home)
    if root is None:
        return None
    from hermes_cli.gateway_multiplex_mode import host_serves_named_profile
    return None if host_serves_named_profile(root, home) is False else root


def multiplexer_serves_home(home: Path) -> Path | None:
    """The root whose (possibly stopped) multiplexer serves *home*, else None.

    ``hermes_cli.gateway.named_profile_served_by_running_multiplexer`` answers the live question;
    this is its offline twin for the moment no gateway runs, deciding from the boot policy
    (:func:`hermes_cli.gateway_multiplex_mode.host_serves_named_profile`): a standalone secondary is
    never served, an explicit ``true`` serves the rest, and an unset or retired ``false`` flag falls
    back to the ``served_profiles`` the last multiplexer recorded. No evidence keeps it unanswered.
    """
    root = multiplexer_root_for(home)
    if root is None:
        return None
    from hermes_cli.gateway_multiplex_mode import host_serves_named_profile
    verdict = host_serves_named_profile(root, home)
    if verdict is not None:
        return root if verdict else None
    from gateway.status import read_runtime_status
    from hermes_cli.profiles import normalize_profile_name
    served = (read_runtime_status(root / "gateway_state.json") or {}).get("served_profiles")
    if not isinstance(served, list):
        return None
    names = {normalize_profile_name(str(p)) for p in served if p}
    return root if normalize_profile_name(home.name) in names else None
