"""The kernel's mail to the owner when a work item waits on the owner (off unless the host
configures `owner_notice`; the email component itself is optional).

`build(database, content_gate)` returns the sender `cardea.service.owner_notice` drives,
or None when email or `owner_notice` is not configured. The mail is written by the kernel
from the item's id and title (never from an agent's free text beyond the title, which
passes the content gate first); it is sent to the configured alias only.
"""

import asyncio
import base64
from collections.abc import Callable, Mapping
from datetime import timedelta
from pathlib import Path

from cardea.service.database import Fault
from cardea.service.operations import OperationRejected
from cardea.service.owner_notice import Notice
from cardea_email_ops import attachments
from cardea_email_ops.config import EmailConfig, OwnerNoticeConfig, load
from cardea_email_ops.ops import Email
from cardea_email_ops.transport import Attachment, Outgoing

Gate = Callable[[Mapping[str, str]], bool]


class OwnerSender:
    def __init__(self, email: Email, config: OwnerNoticeConfig, gate: Gate) -> None:
        self.email = email
        self.config = config
        self.gate = gate
        self.reminder_after = timedelta(hours=config.reminder_hours)
        self.window = timedelta(days=config.rate_limit.window_days)
        self.limit = config.rate_limit.count

    def subject(self, notice: Notice) -> str:
        lead = "Reminder: waiting on you" if notice.kind == "reminder" else "Waiting on you"
        return f"{lead}: {notice.title} ({notice.record_id})"[:200]

    def body(self, notice: Notice) -> str:
        lines = [
            f"The work item {notice.record_id} is waiting on you since {notice.waiting_since}.",
            f"Title: {notice.title}",
            "What is needed: your decision or answer on this item.",
            f"Open the dashboard: {self.config.dashboard_url}",
        ]
        if notice.kind == "reminder":
            lines.insert(1, "This is the one reminder; no more will follow for this wait.")
        return "\n".join(lines)

    def mocks(self, record_id: str) -> tuple[Attachment, ...]:
        folder = self.config.mock_dir
        if folder is None or not folder.is_dir():
            return ()
        found = sorted(
            p
            for p in folder.glob(f"{record_id}*")
            if p.suffix in (".png", ".html") and p.is_file() and not p.is_symlink()
        )
        raw = [
            {
                "filename": p.name,
                "content_type": "image/png" if p.suffix == ".png" else "text/html",
                "data": base64.b64encode(p.read_bytes()).decode(),
            }
            for p in found[: self.email.config.attachments.max_count]
        ]
        try:
            return attachments.check(raw, self.email.config.attachments)  # type: ignore[arg-type]
        except OperationRejected:
            return ()  # Mocks that do not fit never block the notice.

    def send(self, notice: Notice) -> None:
        subject, body = self.subject(notice), self.body(notice)
        files = self.mocks(notice.record_id)
        if not self.gate({"subject": subject, "body": body, **attachments.texts(files)}):
            raise PermissionError("content gate")
        address = self.email.config.address(self.config.to)
        if address is None:
            raise PermissionError("recipient")
        asyncio.run(
            self.email.transport.send(
                Outgoing(
                    to=address,
                    subject=subject,
                    body=body,
                    effect_key=notice.effect_key,
                    attachments=files,
                )
            )
        )


def build(gate: Gate, path: Path | None = None) -> OwnerSender | None:
    """The sender, or None when no email configuration or no `owner_notice` is present."""
    try:
        config: EmailConfig = load(path)
    except (Fault, OSError):
        return None
    if config.owner_notice is None:
        return None
    return OwnerSender(Email(config), config.owner_notice, gate)
