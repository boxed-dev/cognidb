"""
CogniDB - Secure Natural Language Database Interface

Production-oriented natural language to SQL with security-first validation.
Supported databases today: MySQL, PostgreSQL, SQLite.
"""

__version__ = "4.1.0"
__author__ = "Rishabh Kumar"

import logging

from .client import CogniDB, create_cognidb
from .core.exceptions import (
    CogniDBError,
    ConfigurationError,
    ExecutionError,
    SecurityError,
    TranslationError,
    ValidationError,
)
from .security import AccessController

# A library must not configure logging; without a handler the app decides.
logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__ = [
    "CogniDB",
    "create_cognidb",
    "CogniDBError",
    "SecurityError",
    "TranslationError",
    "ExecutionError",
    "ValidationError",
    "ConfigurationError",
    "AccessController",
    "__version__",
]
