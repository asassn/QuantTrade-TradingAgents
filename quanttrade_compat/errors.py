"""Fail-closed validation outcomes, not advisory or transport execution."""


class ContractError(ValueError):
    """No invalid document can obtain an advisory authorization.

    Messages contain only fixed diagnostics, never rejected content/secrets.
    A later runner/parent maps these outcomes to its own terminal audit records.
    """

    rating = "REVIEW"

    def __init__(self, message, status="PROTOCOL_VIOLATION"):
        super().__init__(message)
        self.status = status


class TransportError(ContractError):
    """Uncorrelatable input: future transport must exit nonzero with empty stdout."""


def require(condition, message, status="PROTOCOL_VIOLATION"):
    if not condition:
        raise ContractError(message, status)
