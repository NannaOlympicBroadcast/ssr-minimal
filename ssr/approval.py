"""Approval handlers for user confirmation of command execution.

The minimal runtime is headless (the agent runs in a background process driven
by SDK code), so two handlers remain:

* :class:`AutoApprovalHandler` — grant every command (the default, like the
  ``SSR_AUTO_APPROVE`` headless entry points always did).
* :class:`RemoteApprovalHandler` — forward the request through a ``send_fn``
  (e.g. onto the session's event stream) and block on a
  :class:`PendingApproval` until the remote side decides or the timeout
  elapses (timeout ⇒ deny). A denial reason typed by the user is handed back
  to the model as guidance via ``denial_reason``.
"""

from __future__ import annotations

import abc
import enum
import threading


class ApprovalDecision(enum.Enum):
    ALLOW_ONCE = "ALLOW_ONCE"
    ALWAYS_ALLOW = "ALWAYS_ALLOW"
    DENY = "DENY"


class ApprovalHandler(abc.ABC):
    #: Reason the user gave for the most recent denial (empty when none / approved).
    #: ``run_command`` reads this back so the agent can adapt instead of retrying.
    denial_reason: str = ""

    @abc.abstractmethod
    def request_approval(self, command: str, context: dict | None = None) -> ApprovalDecision:
        """Prompt/Request user approval for a command."""
        pass


# Global state for handling out-of-band approvals (a remote decides while the
# turn blocks). One approval is pending at a time per process slot.
class PendingApproval:
    def __init__(self, command: str):
        self.command = command
        self.event = threading.Event()
        self.decision: ApprovalDecision = ApprovalDecision.DENY
        self.reason: str = ""


_pending_approval_lock = threading.Lock()
active_pending_approval: PendingApproval | None = None


def get_active_approval() -> PendingApproval | None:
    with _pending_approval_lock:
        return active_pending_approval


def set_active_approval(approval: PendingApproval | None) -> None:
    global active_pending_approval
    with _pending_approval_lock:
        active_pending_approval = approval


class RemoteApprovalHandler(ApprovalHandler):
    """Request approval from a remote party through ``send_fn`` and block.

    ``send_fn(target, text)`` delivers the request (the SDK host publishes it on
    the session's event stream); the remote replies by resolving the pending
    approval (decision + optional reason). No reply within ``timeout`` seconds
    denies the command.
    """

    def __init__(self, send_fn, timeout: float = 60.0):
        self.send_fn = send_fn
        self.timeout = timeout

    def request_approval(self, command: str, context: dict | None = None) -> ApprovalDecision:
        target = (context or {}).get("target")
        # Register the pending approval BEFORE sending the request: a
        # programmatic approver may answer immediately, and the reply must
        # find the pending record (a human over IM never raced this).
        approval = PendingApproval(command)
        set_active_approval(approval)
        self.denial_reason = ""
        self.send_fn(
            target,
            f"⚠ Command requires approval: `{command}`\n"
            "Reply with approve / always-allow / deny [reason]",
        )

        # Block until the remote decides or the timeout elapses.
        signaled = approval.event.wait(timeout=self.timeout)
        set_active_approval(None)

        if signaled:
            if approval.decision == ApprovalDecision.DENY:
                self.denial_reason = approval.reason
            return approval.decision
        self.send_fn(target, "❌ Command approval request timed out. Denied.")
        self.denial_reason = "Approval request timed out."
        return ApprovalDecision.DENY


class AutoApprovalHandler(ApprovalHandler):
    def request_approval(self, command: str, context: dict | None = None) -> ApprovalDecision:
        return ApprovalDecision.ALLOW_ONCE
