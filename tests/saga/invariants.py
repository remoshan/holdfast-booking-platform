"""The invariants that must hold across the three services once the system has settled.

They are checked in the three databases and in Mailpit. The absence of double bookings is not
checked here: the exclusion constraint of the bookings table enforces it.
"""

from datetime import UTC, datetime

from system import BookingState, Charge, ProviderCharge, Service, System

# Every state that a booking may have in a settled system, as (status, payment status), with
# the lists of emails that its booker may have received, each sorted by kind. Charging and
# refunding are absent, because no payment may be left unfinished.
EMAILS_BY_ENDING: dict[tuple[str, str | None], tuple[tuple[str, ...], ...]] = {
    # Held and not paid for: the hold has not expired, and no email has been sent.
    ("held", None): ((),),
    # The charge succeeded, and its outcome was settled before the hold expired. Every booking
    # in this suite has a price, so none is confirmed without a payment.
    ("confirmed", "paid"): (("confirmed",),),
    # Cancelled by the booker before any payment.
    ("cancelled", None): (("cancelled",),),
    # The card was declined. Either the decline cancelled the held booking, or the booker had
    # cancelled it while the charge was in flight and gets no second email.
    ("cancelled", "declined"): (("payment_failed",), ("cancelled",)),
    # The booker cancelled while the charge was in flight, or after the booking was confirmed.
    ("cancelled", "refunded"): (
        ("cancelled", "refund_issued"),
        ("cancelled", "confirmed", "refund_issued"),
    ),
    # The hold expired before any payment. Its expiry sends no email.
    ("expired", None): ((),),
    # The card was declined, and the outcome was settled after the hold had expired.
    ("expired", "declined"): (("payment_failed",),),
    # The charge succeeded, but its outcome was settled after the hold had expired.
    ("expired", "refunded"): (("refund_issued",),),
}

# For each payment status: the status in the payments ledger, and whether the provider charged
# and refunded.
MONEY_BY_PAYMENT: dict[str | None, tuple[str, bool, bool] | None] = {
    # Never paid for, so neither the ledger nor the provider has a record.
    None: None,
    # Charged once, and nothing refunded.
    "paid": ("charged", True, False),
    # The provider recorded the decline, but no money moved.
    "declined": ("declined", False, False),
    # Charged once and refunded in full.
    "refunded": ("refunded", True, True),
}


async def assert_consistent(system: System) -> None:
    """Fail if work is pending, a job has failed or the services disagree about a booking.

    They must agree on the booking's state, the money moved and the emails sent.
    """
    problems = [f"Pending work: {work}" for work in await system.pending_work()]
    for service in Service:
        problems.extend(
            f"A {service} job that failed: {kind}, now {status}"
            for kind, status in await system.failed_jobs(service)
        )
    bookings = await system.bookings()
    ledger = await system.ledger()
    provider_charges = await system.provider_charges()
    emails = await system.sent_emails()
    # If a notifications worker is killed after the mail server has accepted an email, but before
    # its job commits, the email is sent again with the same Message-ID. This is the only
    # accepted duplicate.
    resent = Service.NOTIFICATIONS in system.crashed
    now = datetime.now(UTC)
    for booking_id, booking in bookings.items():
        kinds = [kind for kind, about in emails if about == booking_id]
        notified = tuple(sorted(set(kinds) if resent else kinds))
        charge, provider_charge = ledger.get(booking_id), provider_charges.get(booking_id)
        problems.extend(
            f"Booking {booking_id}: {problem}"
            for problem in _disagreements(booking, charge, provider_charge, notified, now)
        )
    problems.extend(
        f"A charge in the ledger for no booking: {orphan}" for orphan in ledger.keys() - bookings
    )
    problems.extend(
        f"A charge at the provider for no booking: {orphan}"
        for orphan in provider_charges.keys() - bookings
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
    notified: tuple[str, ...],
    now: datetime,
) -> list[str]:
    ending = (booking.status, booking.payment_status)
    if ending not in EMAILS_BY_ENDING:
        return [f"is {booking.status}/{booking.payment_status}, which is not a valid final state"]
    problems = []
    hold_ran_out = booking.hold_expires_at is not None and booking.hold_expires_at <= now
    if booking.status == "held" and hold_ran_out:
        problems.append("is still held after its hold ran out")
    if notified not in EMAILS_BY_ENDING[ending]:
        problems.append(f"its booker was notified of {list(notified)}")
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
