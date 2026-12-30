"""The inverters: everything that is particular to a maker is in here, one file each.

The planner works out what the battery should do without knowing the inverter. The adapter of the
chosen maker turns that into what its integration takes. To add a maker, write a file with an
``Adapter``, add it to ``INVERTERS``, and name it in strings.json.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant

from ..const import ADAPTER_SUNGROW, CONF_ADAPTER
from .base import Adapter
from .foxess import FoxessAdapter
from .generic import GenericAdapter
from .huawei import HuaweiAdapter
from .sungrow import SungrowAdapter

# As setup lists them.
INVERTERS: dict[str, type[Adapter]] = {a.key: a for a in (SungrowAdapter, FoxessAdapter, HuaweiAdapter, GenericAdapter)}


def adapter_class(key: str | None) -> type[Adapter]:
    """The maker's adapter. Setups from before there was a choice are Sungrow."""
    return INVERTERS.get(key or ADAPTER_SUNGROW, GenericAdapter)


def make_adapter(hass: HomeAssistant, conf: Mapping[str, Any]) -> Adapter:
    """The adapter the options ask for."""
    return adapter_class(conf.get(CONF_ADAPTER))(hass, conf)
