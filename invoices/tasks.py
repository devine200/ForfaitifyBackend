from celery import shared_task

from common.beat import run_with_beat_lock


@shared_task(ignore_result=False, soft_time_limit=3200, time_limit=3300)
def sweep_auto_repayments():
    """Hourly: mark overdue, then auto-debit merchant balances against open debts."""

    def _run():
        from accounts.models import MerchantProfile, User
        from invoices.services import auto_repay_user_invoices, mark_overdue_invoices

        mark_overdue_invoices()
        merchant_ids = (
            MerchantProfile.objects.filter(
                invoices__payout_status="settled",
                invoices__outstanding_cents__gt=0,
            )
            .values_list("user_id", flat=True)
            .distinct()
        )
        count = 0
        for user in User.objects.filter(id__in=merchant_ids).iterator():
            repaid = auto_repay_user_invoices(user)
            count += len(repaid)
        return {"repaid_invoices": count}

    return run_with_beat_lock("sweep_auto_repayments", _run, timeout=3500)


@shared_task(ignore_result=False, soft_time_limit=3200, time_limit=3300)
def accrue_lateness_fees_task():
    """Daily: add lateness fee months onto overdue outstanding principal."""

    def _run():
        from invoices.services import accrue_lateness_fees, mark_overdue_invoices

        mark_overdue_invoices()
        return {"accruals": accrue_lateness_fees()}

    return run_with_beat_lock("accrue_lateness_fees_task", _run, timeout=3500)


@shared_task(ignore_result=False, soft_time_limit=900, time_limit=960)
def send_repayment_reminders_task():
    """Daily: remind owner + signed cosigners from 14 days before due through overdue."""

    def _run():
        from invoices.services import send_repayment_reminders

        return {"sent": send_repayment_reminders()}

    return run_with_beat_lock("send_repayment_reminders_task", _run, timeout=1000)
