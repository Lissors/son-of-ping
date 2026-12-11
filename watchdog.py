"""Decisions for a dead Son-of-Ping. Home Assistant applies the same timeouts."""

EXPIRE_AFTER_S = 180
REBOOT_AFTER_S = 60
PRESENT_AFTER_S = 240
REBOOT_COOLDOWN_S = 1800


def watchdog_actions(
    *,
    sop_available: bool,
    unavailable_for_s: float,
    ping_ok: bool,
    broker_ok: bool,
    reise: bool,
    seconds_since_reboot: float | None,
) -> list[str]:
    """What to do while SoP presence data is missing.

    reboot: host answers ping and the broker is alive, so the script is hung.
    present: assume everyone is home, unless travel mode is on.
    A reboot is requested as soon as the outage is real. Presence waits longer
    so the reboot can finish before the heating leaves absence mode.
    """
    if sop_available:
        return []
    actions: list[str] = []
    cooldown_ok = (
        seconds_since_reboot is None or seconds_since_reboot >= REBOOT_COOLDOWN_S
    )
    if (
        unavailable_for_s >= REBOOT_AFTER_S
        and ping_ok
        and broker_ok
        and cooldown_ok
    ):
        actions.append("reboot")
    if unavailable_for_s >= PRESENT_AFTER_S and not reise:
        actions.append("present")
    return actions
