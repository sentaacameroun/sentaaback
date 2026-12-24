from django.conf import settings
from django.conf.urls.static import static
from django.urls import include
from django.urls import path
from rest_framework.routers import SimpleRouter
from rest_framework_simplejwt.views import TokenRefreshView

from .views import AccountDeletionView
from .views import ApplyCourierView
from .views import EmailChangeConfirmView
from .views import EmailChangeView
from .views import LoginOTPRequestView
from .views import LoginOTPVerifyView
from .views import LogoutView
from .views import MeView
from .views import PayoutAccountViewSet
from .views import PhoneChangeConfirmView
from .views import PhoneChangeView
from .views import RegisterView

router = SimpleRouter()
router.register("payout-accounts", PayoutAccountViewSet, basename="payout-account")

urlpatterns = [
    path("register/", RegisterView.as_view(), name="register"),
    path("otp-request/", LoginOTPRequestView.as_view(), name="otp-request"),
    path("otp-verify/", LoginOTPVerifyView.as_view(), name="otp-verify"),
    path("token/refresh/", TokenRefreshView.as_view(), name="token-refresh"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("me/", MeView.as_view(), name="me"),
    path("me/email/change/", EmailChangeView.as_view(), name="email-change"),
    path(
        "me/email/confirm/",
        EmailChangeConfirmView.as_view(),
        name="email-change-confirm",
    ),
    path("me/phone/change/", PhoneChangeView.as_view(), name="phone-change"),
    path(
        "me/phone/confirm/",
        PhoneChangeConfirmView.as_view(),
        name="phone-change-confirm",
    ),
    path("me/delete/", AccountDeletionView.as_view(), name="account-deletion"),
    path("me/apply-courier/", ApplyCourierView.as_view(), name="apply-courier"),
    path("me/", include(router.urls)),
    *static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT),
    *static(settings.STATIC_URL, document_root=settings.STATIC_ROOT),
]
