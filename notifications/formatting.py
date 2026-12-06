def format_usd(cents: int | None) -> str:
    """Format minor units (kobo) as NGN. Name kept for call-site compatibility."""
    if cents is None:
        return "—"
    if cents % 100 == 0:
        return f"₦{cents // 100:,}"
    return f"₦{cents / 100:,.2f}"


def format_ngn(cents: int | None) -> str:
    return format_usd(cents)
