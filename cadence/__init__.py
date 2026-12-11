"""
Cadence Python Client

A Python framework for authoring workflows and activities for Cadence.
"""

# Import main client functionality
from .client import Client, FeatureFlags
from .context import ContextPropagator, ContextVarPropagator
from .worker import Registry
from . import workflow

__version__ = "0.1.0"

__all__ = [
    "Client",
    "ContextPropagator",
    "ContextVarPropagator",
    "FeatureFlags",
    "Registry",
    "workflow",
]
