from logging import Logger
from typing import Any

from django.contrib.sessions.backends.db import SessionStore as DBStore
from django.core.cache.backends.base import BaseCache

KEY_PREFIX: str

logger: Logger

class SessionStore(DBStore):
    cache_key_prefix: Any
    _cache: BaseCache
    def __init__(self, session_key: str | None = None) -> None: ...
    @property
    def cache_key(self) -> str: ...
    async def acache_key(self) -> str: ...
