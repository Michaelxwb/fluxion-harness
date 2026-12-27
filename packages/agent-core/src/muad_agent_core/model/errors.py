from __future__ import annotations


class ModelProviderError(RuntimeError):
    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class ModelUnavailableError(ModelProviderError):
    pass


class ModelRateLimitedError(ModelProviderError):
    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        super().__init__(message)


class ModelRequestError(ModelProviderError):
    pass


class ModelOutcomeUnknown(ModelProviderError):
    """The request may have run. A new invocation is unsafe."""

    def __init__(self) -> None:
        super().__init__("MODEL_CALL_OUTCOME_UNKNOWN")


class ModelNotSentError(ModelUnavailableError):
    """A trusted pre-dispatch check rejected the attempt."""


class ModelCapacityDeferred(ModelNotSentError):
    """No grant was issued. The original attempt may wait without another start event."""


class ProviderRateLimited(ModelRateLimitedError):
    """An actual HTTP 429 was received before any response body."""


class ProviderRejected(ModelRequestError):
    """An explicit provider rejection, distinct from a local parse failure."""
