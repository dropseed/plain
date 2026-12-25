from typing import NoReturn

from plain.admin.urls import AdminRouter
from plain.assets.urls import AssetsRouter
from plain.auth.views import LogoutView
from plain.mcp import MCPProtectedResourceView
from plain.oauthserver.urls import OAuthServerRouter, OAuthWellKnownRouter
from plain.passwords.views import PasswordLoginView
from plain.templates.views import NotFoundView, TemplateView
from plain.urls import Router, include, path

from app.contacts.urls import ContactsRouter
from app.mcp import NotesMCP, OAuthNotesMCP
from app.notes.urls import NotesRouter
from app.tasks.api import TasksAPIRouter
from app.tasks.urls import TasksRouter
from app.views.api import APIRouter
from app.views.jobs import RunExampleJobView
from app.views.passkeys import PasskeysRouter
from app.views.sse import ClockView, StockTickerView
from app.views.websocket import EchoWebSocketView, WebSocketDemoView


class LoginView(PasswordLoginView):
    template_name = "login.html"


class SSEDemoView(TemplateView):
    template_name = "sse.html"


class IndexView(TemplateView):
    template_name = "index.html"


class ErrorView(TemplateView):
    template_name = "index.html"

    def get(self) -> NoReturn:
        text = "This is a test exception to demonstrate the toolbar"
        raise ValueError(text)


class AppRouter(Router):
    namespace = ""
    urls = (
        include("admin", AdminRouter),
        include("assets", AssetsRouter),
        include("notes", NotesRouter),
        include("contacts", ContactsRouter),
        include("tasks", TasksRouter),
        include("api", APIRouter),
        include("tasks-api", TasksAPIRouter),
        path("mcp", NotesMCP, name="mcp"),
        path("mcp-oauth", OAuthNotesMCP, name="mcp_oauth"),
        include("oauth", OAuthServerRouter),
        include(".well-known", OAuthWellKnownRouter),
        path(
            ".well-known/oauth-protected-resource/mcp-oauth",
            MCPProtectedResourceView,
            name="mcp_oauth_metadata",
        ),
        path("login", LoginView, name="login"),
        path("logout", LogoutView, name="logout"),
        include("passkeys", PasskeysRouter),
        path("error", ErrorView, name="error"),
        path("sse", SSEDemoView, name="sse_demo"),
        path("sse/clock", ClockView, name="sse_clock"),
        path("sse/ticker", StockTickerView, name="sse_ticker"),
        path("websocket", WebSocketDemoView, name="websocket_demo"),
        path("websocket/echo", EchoWebSocketView, name="websocket_echo"),
        path("jobs/run", RunExampleJobView, name="run_example_job"),
        path("", IndexView, name="index"),
        path("<path:_>", NotFoundView),
    )
