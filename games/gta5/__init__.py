"""Story Mode telemetry adapter for Grand Theft Auto V."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .adapter import Gta5Adapter

__all__ = ["Gta5Adapter"]


def __getattr__(name):
    if name == "Gta5Adapter":
        from .adapter import Gta5Adapter

        return Gta5Adapter
    raise AttributeError(name)
