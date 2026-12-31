"""Custom exceptions for CogniDB."""

from __future__ import annotations


class CogniDBError(Exception):
    """Base exception for all CogniDB errors."""
    
    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class SecurityError(CogniDBError):
    """Raised when a security violation is detected."""
    pass


class ValidationError(CogniDBError):
    """Raised when validation fails."""
    pass


class TranslationError(CogniDBError):
    """Raised when query translation fails."""
    pass


class ModelError(CogniDBError):
    """The model provider refused or failed a request.

    The message can quote the provider, including parts of keys and account names, so
    it belongs in the log and not in an answer to an end user.
    """
    pass


class IntentError(TranslationError):
    """The model answered, but its query intent cannot be used as given.

    The message is safe to send back to the model for a repair attempt.
    """
    pass


class ExecutionError(CogniDBError):
    """Raised when query execution fails."""
    pass


class ConnectionError(CogniDBError):
    """Raised when database connection fails."""
    pass


class SchemaError(CogniDBError):
    """Raised when schema-related operations fail."""
    pass


class ConfigurationError(CogniDBError):
    """Raised when configuration is invalid."""
    pass


class CacheError(CogniDBError):
    """Raised when cache operations fail."""
    pass


class RateLimitError(CogniDBError):
    """Raised when rate limits are exceeded."""
    
    def __init__(self, message: str, retry_after: int | None = None, details: dict | None = None):
        super().__init__(message, details)
        self.retry_after = retry_after