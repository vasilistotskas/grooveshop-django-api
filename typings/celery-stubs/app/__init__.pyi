from .base import Celery as Celery
from .task import Task
from .utils import AppPickler as AppPickler
from typing import Any, Callable, Concatenate, Literal, Optional, ParamSpec, TypeVar, overload

P = ParamSpec('P')
R = TypeVar('R')

default_app: Celery

def bugreport(app: Optional[Celery] = ...): ...
@overload
def shared_task(__func: Callable[P, R]) -> Task[P, R]: ...
@overload
def shared_task(*, bind: Literal[True], **opts: Any) -> Callable[[Callable[Concatenate[Task, P], R]], Task[P, R]]: ...
@overload
def shared_task(*, bind: Literal[False]=..., **opts: Any) -> Callable[[Callable[P, R]], Task[P, R]]: ...
