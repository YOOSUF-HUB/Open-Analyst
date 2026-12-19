"""Conversation service errors.  ``str(exc)`` is always user-safe."""

from __future__ import annotations

import uuid


class ConversationServiceError(Exception):
    """Base class."""


class ConversationNotFoundError(ConversationServiceError):
    """Missing, deleted, or owned by someone else: deliberately not told apart."""

    def __init__(self, conversation_id: uuid.UUID) -> None:
        super().__init__(f"Conversation {conversation_id} not found.")


class TurnNotFoundError(ConversationServiceError):
    def __init__(self, turn_id: uuid.UUID) -> None:
        super().__init__(f"Turn {turn_id} not found.")


class PlanNotFoundError(ConversationServiceError):
    def __init__(self, plan_id: uuid.UUID) -> None:
        super().__init__(f"Plan {plan_id} not found.")


class TurnInProgressError(ConversationServiceError):
    """The conversation already has an active turn."""

    def __init__(self, turn_id: uuid.UUID) -> None:
        self.turn_id = turn_id
        super().__init__("Another request is still being processed in this conversation.")


class IdempotencyConflictError(ConversationServiceError):
    """The same ``client_message_id`` was sent before with different content."""

    def __init__(self) -> None:
        super().__init__("This client_message_id was already used for a different message.")


class TurnNotActiveError(ConversationServiceError):
    """The turn has ended (finished, cancelled or recovered): its runner must stop."""

    def __init__(self, turn_id: uuid.UUID) -> None:
        self.turn_id = turn_id
        super().__init__("This request is no longer active.")


class TurnCancelRequestedError(ConversationServiceError):
    """Cancellation was requested: no further step may start."""

    def __init__(self, turn_id: uuid.UUID) -> None:
        self.turn_id = turn_id
        super().__init__("Cancellation was requested.")


class InvalidContentError(ConversationServiceError):
    """Content that cannot be stored."""


class ContentTooLargeError(InvalidContentError):
    """Content over a configured limit.  It is never shortened here."""


class InvalidTransitionError(RuntimeError):
    """Programming error: a disallowed status change."""


class ProvenanceError(RuntimeError):
    """Programming error: a step does not belong to the given turn, or differs
    from its plan."""
