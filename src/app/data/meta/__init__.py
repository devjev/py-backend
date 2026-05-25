"""Re-exports from :mod:`app.data.meta.versioned`.

This package exists so call sites can ``from app.data.meta import versioned,
set_change_context`` rather than reaching into a submodule. If the audit
strategy grows to include orthogonal mixins (e.g., tenant scoping), they
go in sibling modules under ``data/meta/`` and re-export here.
"""

from .versioned import (
    ChangeContext,
    clear_change_context,
    get_change_context,
    set_change_context,
    versioned,
)

__all__ = [
    "ChangeContext",
    "clear_change_context",
    "get_change_context",
    "set_change_context",
    "versioned",
]
