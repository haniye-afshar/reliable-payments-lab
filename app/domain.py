from dataclasses import dataclass
from enum import StrEnum


class State(StrEnum):
    PENDING = "pending"
    UNKNOWN = "unknown"
    SUCCEEDED = "succeeded"
    DECLINED = "declined"


TERMINAL = frozenset({State.SUCCEEDED, State.DECLINED})


@dataclass(frozen=True, slots=True)
class Payment:
    id: str
    key: str
    amount_minor: int
    currency: str
    state: State
    provider_reference: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderResult:
    state: State
    reference: str

    def __post_init__(self) -> None:
        if self.state not in TERMINAL:
            raise ValueError("provider result must be terminal")


class IdempotencyConflict(Exception):
    """The key was previously reserved for different input."""


class AmbiguousTimeout(Exception):
    """The external operation may or may not have committed."""
