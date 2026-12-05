"""What the three services must agree on once the system has settled, whatever was injected: the
saga's invariants, checked across the three databases and the mail catcher. No double booking, the
one invariant left out, is enforced by the bookings table's exclusion constraint."""

from datetime import UTC, datetime

from system import BookingState, Charge, ProviderCharge, Service, System

EMAILS_BY_ENDING: dict[tuple[str, str | None], tuple[tuple[str, ...], ...]] = {
    # Held and unpaid while its hold lasts: nothing to tell yet.
    ("held", None): ((),),
    # Confirmed once paid: every room the suite books costs something.
    ("confirmed", "paid"): (("confirmed",),),
    # Cancelled by the booker before paying.
    ("cancelled", None): (("cancelled",),),
    # Declined while held, which cancels it, or cancelled by the booker while the charge was in
    # flight, who was told so then.
    ("cancelled", "declined"): (("payment_failed",), ("cancelled",)),
    # Cancelled while the charge was in flight, or once paid, and refunded.
    ("cancelled", "refunded"): (
        ("cancelled", "refund_issued"),
        ("cancelled", "confirmed", "refund_issued"),
    ),
    # A hold that runs out publishes nothing.
    ("expired", None): ((),),
    # The charge landed after the hold ran out.
    ("expired", "declined"): (("payment_failed",),),
    ("expired", "refunded"): (("refund_issued",),),
}
"""Every way a booking can stand once the system has settled, with each sorted set of emails its
booker may have had about it: one of each kind, as one email per outcome. Still charging or still
refunding is no way to end."""

MONEY_BY_PAYMENT: dict[str | None, tuple[str, bool, bool] | None] = {
    None: None,
    "paid": ("charged", True, False),
    "declined": ("declined", False, False),
    "refunded": ("refunded", True, True),
}
"""For each payment status, the payments ledger's entry and whether the provider charged and
refunded: nothing at all for a booking never paid for."""


async def assert_consistent(system: System) -> None:
    """Fail unless the system has nothing left to do, no job is failing or dead, and every service
    agrees on every booking: where it stands, what money moved, and what its booker was told."""
    problems = [f"Work in hand: {work}" for work in await system.work_in_hand()]
    for service in Service:
        problems.extend(
            f"A {service} job that failed: {kind}, now {status}"
            for kind, status in await system.failed_jobs(service)
        )
    bookings = await system.bookings()
    ledger = await system.ledger()
    provider_books = await system.provider_books()
    emails = await system.sent_emails()
    # A notifications worker killed after the mail server accepted an email, but before its job
    # committed, sends the email again under the same Message-ID (ADR-0012): the one exception to
    # one email per outcome.
    sent_again = Service.NOTIFICATIONS in system.crashed
    now = datetime.now(UTC)
    for booking_id, booking in bookings.items():
        kinds = [kind for kind, about in emails if about == booking_id]
        told = tuple(sorted(set(kinds) if sent_again else kinds))
        charge, provider_charge = ledger.get(booking_id), provider_books.get(booking_id)
        problems.extend(
            f"Booking {booking_id}: {problem}"
            for problem in _disagreements(booking, charge, provider_charge, told, now)
        )
    problems.extend(
        f"A charge in the ledger for no booking: {orphan}" for orphan in ledger.keys() - bookings
    )
    problems.extend(
        f"A charge at the provider for no booking: {orphan}"
        for orphan in provider_books.keys() - bookings
    )
    problems.extend(
        f"A {kind} email about no booking: {about}"
        for kind, about in emails
        if about not in bookings
    )
    assert not problems, "\n".join(problems)


def _disagreements(
    booking: BookingState,
    charge: Charge | None,
    provider_charge: ProviderCharge | None,
    told: tuple[str, ...],
    now: datetime,
) -> list[str]:
    ending = (booking.status, booking.payment_status)
    if ending not in EMAILS_BY_ENDING:
        return [f"stands {booking.status}/{booking.payment_status}, which is no way to end"]
    problems = []
    hold_ran_out = booking.hold_expires_at is not None and booking.hold_expires_at <= now
    if booking.status == "held" and hold_ran_out:
        problems.append("is still held after its hold ran out")
    if told not in EMAILS_BY_ENDING[ending]:
        problems.append(f"its booker was told {list(told)}")
    money = MONEY_BY_PAYMENT[booking.payment_status]
    expected_charge = None if money is None else Charge(money[0], booking.price)
    if charge != expected_charge:
        problems.append(f"the payments ledger has {charge}, not {expected_charge}")
    expected_at_provider = (
        None if money is None else ProviderCharge(money[1], money[2], booking.price)
    )
    if provider_charge != expected_at_provider:
        problems.append(f"the provider has {provider_charge}, not {expected_at_provider}")
    return problems
