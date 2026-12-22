"""Site adapter registry."""

from .base import Episode, SeriesInfo, SiteAdapter
from .dramafren import DramafrenAdapter
from .dramatip import DramatipAdapter
from .generic import GenericAdapter

ADAPTERS: dict[str, type[SiteAdapter]] = {
    "dramafren": DramafrenAdapter,
    "dramatip": DramatipAdapter,
    "generic": GenericAdapter,
}


def get_adapter(template_name: str) -> SiteAdapter:
    cls = ADAPTERS.get(template_name, GenericAdapter)
    return cls()


__all__ = ["ADAPTERS", "Episode", "SeriesInfo", "SiteAdapter", "get_adapter"]
