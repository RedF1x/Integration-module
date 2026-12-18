from django.contrib.auth.forms import AuthenticationForm


class JiraAuthenticationForm(AuthenticationForm):
    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": "Пожалуйста, введите правильные имя пользователя и пароль.",
    }
