"""The actions on offer: every area's, in one explicit tuple.

An area adds its module's ``ACTIONS`` here with its first write. Kept out
of ``registry`` because an area imports ``Action`` from it.
"""

from __future__ import annotations

from agent.actions import blog
from agent.actions.registry import Registry

REGISTRY = Registry((*blog.ACTIONS,))
