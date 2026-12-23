from dataclasses import dataclass
import re
from typing import Optional


MAX_ROUNDS = 5
WAIT_SECONDS = 1800
PREFIX = "VK-TRANSFER/1"
IDENTIFIER = r"[0-9a-f]{32}"
CONTROL = re.compile(
    rf"{re.escape(PREFIX)} ({IDENTIFIER}) ({IDENTIFIER}) ([1-9][0-9]?) ("
    r"BEGIN|END|OK|ERROR|RESEND (?:0|[1-9][0-9]{0,9}))"
)


@dataclass(frozen=True)
class TransferRound:
    transfer_id: str
    session_id: str
    number: int

    def message(self, action):
        return f"{PREFIX} {self.transfer_id} {self.session_id} {self.number} {action}"

    def next(self):
        return TransferRound(self.transfer_id, self.session_id, self.number + 1)


@dataclass(frozen=True)
class ControlMessage:
    round: TransferRound
    action: str
    part: Optional[int]


def parse_control(text):
    match = CONTROL.fullmatch(text.strip())
    if not match:
        return None
    transfer_id, session_id, number, instruction = match.groups()
    action, _, part = instruction.partition(" ")
    return ControlMessage(
        TransferRound(transfer_id, session_id, int(number)), action,
        int(part) if part else None,
    )
