class SSIError(Exception):
    """Base error for market-data adapter failures."""


class SSIConfigurationError(SSIError):
    """Raised when a required SSI connection setting is missing."""


class SSIRequestError(SSIError):
    """Raised when an SSI REST or WebSocket operation fails."""


class SSIAuthenticationError(SSIError):
    """Raised when the configured authentication provider rejects a request."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
