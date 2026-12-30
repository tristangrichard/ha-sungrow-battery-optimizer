"""The inverter adapters, by the name they had before each maker got a file in ``inverters``."""

from .inverters import make_adapter
from .inverters.base import Adapter, Write
from .inverters.foxess import FoxessAdapter
from .inverters.generic import GenericAdapter
from .inverters.huawei import HuaweiAdapter
from .inverters.sungrow import SungrowAdapter

__all__ = ["Adapter", "FoxessAdapter", "GenericAdapter", "HuaweiAdapter", "SungrowAdapter", "Write", "make_adapter"]
