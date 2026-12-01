from celery import shared_task


@shared_task(ignore_result=True)
def sweep_auto_repayments():
    """Hourly: mark overdue, then auto-debit merchant balances against open debts."""
    from accounts.models import MerchantProfile
    from invoices.services import auto_repay_user_invoices, mark_overdue_invoices

    mark_overdue_invoices()
    # Prefer merchants with available balance and outstanding settled invoices.
    merchant_ids = (
        MerchantProfile.objects.filter(
            invoices__payout_status="settled",
            invoices__outstanding_cents__gt=0,
        )
        .values_list("user_id", flat=True)
        .distinct()
    )
    from accounts.models import User

    count = 0
    for user in User.objects.filter(id__in=merchant_ids).iterator():
        repaid = auto_repay_user_invoices(user)
        count += len(repaid)
    return {"repaid_invoices": count}


@shared_task(ignore_result=True)
def accrue_lateness_fees_task():
    """Daily: add lateness fee months onto overdue outstanding principal."""
    from invoices.services import accrue_lateness_fees, mark_overdue_invoices

    mark_overdue_invoices()
    return {"accruals": accrue_lateness_fees()}


@shared_task(ignore_result=True)
def send_repayment_reminders_task():
    """Daily: remind owner + signed cosigners from 14 days before due through overdue."""
    from invoices.services import send_repayment_reminders

    return {"sent": send_repayment_reminders()}
