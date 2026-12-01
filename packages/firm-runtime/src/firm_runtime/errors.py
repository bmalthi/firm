class FirmError(ValueError):
    """An expected, caller-visible contract error."""


class ConfigurationError(FirmError):
    """The owner's configuration is wrong, which no role can correct."""


class AuthError(FirmError):
    """The caller's credential or activation no longer authorizes the operation."""


class InvalidLlmTokenError(AuthError):
    """A guest LLM CLI presented a token that names no live run."""
