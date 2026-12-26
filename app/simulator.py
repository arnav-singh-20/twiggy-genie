"""Order-status simulator.

There is no background worker. An order's status is a function of how long ago it was
placed, worked out (and saved) whenever somebody reads the order. That keeps working after
the free host has slept, and it never polls the database when nobody is looking.
"""

from datetime import datetime, timedelta

from app.config import ORDER_SIM_SECONDS

LIFECYCLE = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
FINAL = {"DELIVERED", "CANCELLED"}
CANCELLABLE = {"PLACED", "ACCEPTED"}  # once the kitchen starts cooking it is too late


def advance(order, now: datetime) -> bool:
    """Move the order through every stage that is due, in order. Returns True if it changed."""
    if order.status in FINAL:
        return False
    history = list(order.history)
    for stage in range(LIFECYCLE.index(order.status) + 1, len(LIFECYCLE)):
        due = order.placed_at + timedelta(seconds=ORDER_SIM_SECONDS[stage - 1])
        if now < due:
            break
        order.status = LIFECYCLE[stage]
        history.append({"status": order.status, "at": due.isoformat()})
    changed = len(history) != len(order.history)
    if changed:
        order.history = history  # a new list, so SQLAlchemy notices the JSON changed
    return changed
