"""Provider-neutral session controller abstractions for direct agent ownership."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Iterator, Literal, Optional

ControllerState = Literal[
    "starting",
    "idle",
    "running",
    "waiting_for_approval",
    "interrupting",
    "interrupted",
    "disconnected",
    "recovering",
    "failed",
    "closed",
]

VALID_CONTROLLER_STATES: frozenset[str] = frozenset(
    {
        "starting",
        "idle",
        "running",
        "waiting_for_approval",
        "interrupting",
        "interrupted",
        "disconnected",
        "recovering",
        "failed",
        "closed",
    }
)


class ControllerError(RuntimeError):
    """Base error raised by a session controller."""


class UnsupportedCapabilityError(ControllerError):
    """Raised when a controller does not support a requested operation."""


class UncertainDeliveryError(ControllerError):
    """Raised when a turn may have been delivered before a timeout or disconnect."""


@dataclass(frozen=True)
class ControllerCapabilities:
    """Feature flags advertised by a SessionController implementation."""

    streaming: bool = False
    interrupt: bool = False
    steer: bool = False
    approvals: bool = False
    multi_session: bool = False
    restart_recovery: bool = False


@dataclass
class ControllerEvent:
    """Normalized event emitted by a session controller."""

    event_type: str
    external_session_id: str
    turn_id: str = ""
    item_id: str = ""
    text: str = ""
    phase: str = ""
    state: Optional[ControllerState] = None
    request_id: Optional[str | int] = None
    approval_method: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class ControllerSessionInfo:
    """Runtime status snapshot for a controller-managed session."""

    external_session_id: str
    cwd: str = ""
    model: str = ""
    state: ControllerState = "idle"
    current_turn_id: str = ""
    controller_instance_id: str = ""
    pending_approvals: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ControllerTurnResult:
    """Result of submitting a turn to a controller-managed session."""

    external_session_id: str
    turn_id: str
    status: str  # completed | interrupted | failed | unknown
    final_text: str = ""
    commentary_text: str = ""
    error_text: str = ""
    delivery_uncertain: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


class SessionController(ABC):
    """Provider-neutral interface for direct Walk-owned agent sessions."""

    control_method: str
    capabilities: ControllerCapabilities

    @abstractmethod
    def create_session(
        self,
        cwd: str,
        model: Optional[str] = None,
        **kwargs: Any,
    ) -> ControllerSessionInfo:
        """Create and initialize a new native session."""

    @abstractmethod
    def resume_session(
        self,
        external_session_id: str,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
    ) -> ControllerSessionInfo:
        """Attach to or resume an existing native session by explicit ID."""

    @abstractmethod
    def submit_turn(
        self,
        external_session_id: str,
        prompt: str,
        *,
        client_user_message_id: Optional[str] = None,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
    ) -> ControllerTurnResult:
        """Submit a verbatim user prompt and wait for turn completion."""

    @abstractmethod
    def get_status(self, external_session_id: str) -> ControllerSessionInfo:
        """Return current runtime status for a session."""

    @abstractmethod
    def get_history(self, external_session_id: str) -> list[dict[str, Any]]:
        """Read native turn/message history for a session."""

    @abstractmethod
    def stream_events(
        self,
        external_session_id: Optional[str] = None,
    ) -> Iterator[ControllerEvent]:
        """Yield buffered/live ControllerEvent items without blocking other sessions."""

    @abstractmethod
    def interrupt_turn(self, external_session_id: str, turn_id: str) -> None:
        """Interrupt an active turn."""

    @abstractmethod
    def steer_turn(
        self,
        external_session_id: str,
        expected_turn_id: str,
        prompt: str,
        *,
        client_user_message_id: Optional[str] = None,
    ) -> str:
        """Steer an in-progress turn with additional verbatim user input; returns turnId."""

    @abstractmethod
    def close_session(self, external_session_id: str) -> None:
        """Close/detach a session in this controller."""

    @abstractmethod
    def shutdown(self) -> None:
        """Terminate owned child processes and release resources cleanly."""
