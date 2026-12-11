"""The engine's one exception: facts it cannot compute at all."""


class EngineError(Exception):
    """Raised when the facts are outside what the engine computes (e.g. a non-USD currency)."""
