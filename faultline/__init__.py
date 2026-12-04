"""Fault injection for LLM agent tool calls."""

from faultline.core import ErrorKind, ToolRequest, ToolTransport, Trace, TransportError
from faultline.faults import FaultKind
from faultline.injector import FaultInjector
from faultline.policy import Policy, Rule

__all__ = [
    "ErrorKind",
    "FaultInjector",
    "FaultKind",
    "Policy",
    "Rule",
    "ToolRequest",
    "ToolTransport",
    "Trace",
    "TransportError",
]

__version__ = "0.1.0"
