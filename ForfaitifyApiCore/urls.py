from django.contrib import admin
from django.urls import include, path

from common.health import BackgroundHealthView, LivenessView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("health/", LivenessView.as_view()),
    path("health/background", BackgroundHealthView.as_view()),
    path("api/v1/", include("accounts.urls")),
    path("api/v1/", include("kyc.urls")),
    path("api/v1/", include("balances.urls")),
    path("api/v1/", include("payments.urls")),
    path("api/v1/", include("pools.urls")),
    path("api/v1/", include("epochs.urls")),
    path("api/v1/", include("invoices.urls")),
    path("api/v1/", include("cosign.urls")),
    path("api/v1/", include("notifications.urls")),
    path("api/v1/", include("support.urls")),
    path("api/v1/", include("admin_ops.urls")),
]

# AUDIT-005: never mount unauthenticated /media/ — documents go through auth download views.
