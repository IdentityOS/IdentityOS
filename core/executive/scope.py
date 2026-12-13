"""Trusted execution context, never supplied by model tool arguments."""
from contextvars import ContextVar
current_execution = ContextVar('current_execution', default=None)
