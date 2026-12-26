from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_not_required
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters

from tusk.audit.services import Action, record

from .forms import TuskAuthenticationForm, TuskPasswordChangeForm, TuskSetPasswordForm


@method_decorator([login_not_required, sensitive_post_parameters(), never_cache], name="dispatch")
class LoginView(auth_views.LoginView):
    template_name = "accounts/login.html"
    authentication_form = TuskAuthenticationForm
    redirect_authenticated_user = True


class LogoutView(auth_views.LogoutView):
    pass


class PasswordChangeView(auth_views.PasswordChangeView):
    template_name = "accounts/password_change.html"
    form_class = TuskPasswordChangeForm

    def form_valid(self, form):
        response = super().form_valid(form)
        record(self.request, Action.PASSWORD_CHANGED)
        return response


class PasswordChangeDoneView(auth_views.PasswordChangeDoneView):
    template_name = "accounts/password_change_done.html"


# Public, because whoever opens a sign-in link has no password yet. The token in
# it is signed, works once and expires (see services.sign_in_link).
@method_decorator([login_not_required, sensitive_post_parameters(), never_cache], name="dispatch")
class SignInLinkView(auth_views.PasswordResetConfirmView):
    template_name = "accounts/sign_in_link.html"
    form_class = TuskSetPasswordForm
    success_url = reverse_lazy("accounts:login")

    def form_valid(self, form):
        response = super().form_valid(form)
        record(self.request, Action.PASSWORD_CHANGED, user=self.user, detail="With a sign-in link")
        messages.success(self.request, "Your password is set. Sign in with it now.")
        return response
