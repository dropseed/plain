SECRET_KEY = "test"
URLS_ROUTER = "app.urls.AppRouter"
INSTALLED_PACKAGES = [
    "plain.templates",
    "plain.assets",
    "plain.auth",
    "plain.sessions",
    "plain.postgres",
    "plain.email",
    "plain.passkeys",
    "app.users",
]
MIDDLEWARE = [
    "plain.sessions.middleware.SessionMiddleware",
    "plain.auth.middleware.AuthMiddleware",
]
AUTH_LOGIN_URL = "login"
PASSKEYS_RP_ID = "testserver"
EMAIL_BACKEND = "plain.email.backends.locmem.EmailBackend"
EMAIL_DEFAULT_FROM = "from@example.com"
