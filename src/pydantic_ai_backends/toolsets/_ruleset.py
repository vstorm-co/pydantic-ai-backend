"""Reading a permission ruleset at toolset construction time.

The toolset is built once, before any path is known, so it can only act on an
operation's *default* action: "deny" means the tool is not registered at all,
"ask" means it is registered as requiring approval, unless a callback answers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic_ai_backends.permissions.types import OperationPermissions, PermissionRuleset


def requires_approval(
    ruleset: PermissionRuleset | None,
    operation: str,
    fallback: bool,
    *,
    has_callback: bool = False,
) -> bool:
    """Whether a tool for `operation` should be marked as needing approval.

    Args:
        ruleset: Ruleset to read, or `None` to use `fallback`.
        operation: Operation name, matching a `PermissionRuleset` field.
        fallback: Used when there is no ruleset.
        has_callback: Whether an `ask_callback` answers the ruleset's "ask". The
            call is then not suspended for Pydantic AI's approval as well, which
            would ask twice, and fail a run that never expected to be suspended.
    """
    if ruleset is None:
        return fallback
    return not has_callback and _default_action(ruleset, operation) == "ask"


def is_denied(ruleset: PermissionRuleset | None, operation: str) -> bool:
    """Whether `operation` is denied outright, so its tools must not exist."""
    if ruleset is None:
        return False
    return _default_action(ruleset, operation) == "deny"


def _default_action(ruleset: PermissionRuleset, operation: str) -> str:
    permissions: OperationPermissions | None = getattr(ruleset, operation, None)
    if permissions is None:
        return ruleset.default
    return permissions.default
