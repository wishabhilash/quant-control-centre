"""quant_client — the strategy-side client for the platform's tick gateway.

Installed into every strategy venv by the deploy (option 1: the wheel ships
inside the deploy artifact; never on PyPI). See README.md for the shape.
"""
from .feed import TickFeed, TickFeedError, TickStaleError, load_runtime_config
from .notify import notify, configure_notify
from .instruments import InstrumentsError, lookup, security_id
from .dfa import AllocationExceeded, FundAllocator
from .state import StateStore
from .data import Data, DataClient, DataError
from .brokers import Broker, BrokerSession

__all__ = ["TickFeed", "TickFeedError", "TickStaleError", "load_runtime_config",
           "InstrumentsError", "lookup", "security_id", "Broker", "BrokerSession",
           "AllocationExceeded", "FundAllocator", "StateStore",
           "Data", "DataClient", "DataError"]
__version__ = "0.18.1"
