from plain.http import Response
from plain.sessions.models import Session
from plain.sessions.views import SessionView
from plain.urls import Router, path


class IndexView(SessionView):
    def get(self):
        # Store something so the session is saved
        self.session["foo"] = "bar"
        return Response("test")


class SetView(SessionView):
    def get(self):
        self.session["value"] = self.request.query_params.get("value", "bar")
        return Response("set")


class GetView(SessionView):
    def get(self):
        return Response(self.session.get("value", "<none>"))


class FlushView(SessionView):
    def post(self):
        self.session.flush()
        return Response("flushed")


class EndedDuringRequestView(SessionView):
    """The session's row is deleted while the view runs, like a logout in another
    request does."""

    def post(self):
        assert self.session["value"]
        Session.query.filter(session_key=self.session.session_key).delete()
        if self.request.form_data["change"]:
            self.session["value"] = "changed"
        return Response("done")


class AppRouter(Router):
    namespace = ""
    urls = (
        path("", IndexView),
        path("set", SetView),
        path("get", GetView),
        path("flush", FlushView),
        path("ended-during-request", EndedDuringRequestView),
    )
