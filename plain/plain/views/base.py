import inspect
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar

from plain.csrf.origin import check_cross_origin
from plain.http import (
    ForbiddenError403,
    NotAllowedResponse,
    Request,
    Response,
    WebSocket,
    WebSocketResponse,
    status_for_exception,
    status_omits_body,
)
from plain.http.websocket import is_websocket_upgrade, select_subprotocol
from plain.logs import get_framework_logger, log_exception

from .exceptions import ResponseException

logger = get_framework_logger("plain.request")


# TRACE is an XST-adjacent debugging verb, CONNECT is a proxy concept —
# neither belongs in an application view. OPTIONS is provided by the base
# directly; HEAD falls back to GET at dispatch time.
_HANDLER_NAMES = ("get", "post", "put", "patch", "delete", "head")


class View[HandlerResult = Response]:
    request: Request
    url_kwargs: dict[str, Any]

    implemented_methods: ClassVar[frozenset[str]] = frozenset()

    # WebSockets: a view that overrides `websocket()` answers an RFC 6455
    # upgrade on the same URL it serves with `get()`. Not an HTTP method,
    # so it is tracked apart from `implemented_methods` (and never in
    # `Allow`). The subprotocols are matched case-sensitively against
    # what the client offers; the size cap is on inbound messages only.
    implements_websocket: ClassVar[bool] = False
    websocket_subprotocols: ClassVar[tuple[str, ...]] = ()
    websocket_max_message_size: ClassVar[int] = 1024 * 1024

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.implemented_methods = frozenset(
            name
            for name in _HANDLER_NAMES
            if getattr(cls, name, None) is not getattr(View, name, None)
        )
        cls.implements_websocket = cls.websocket is not View.websocket
        if cls.implements_websocket and not inspect.iscoroutinefunction(cls.websocket):
            raise TypeError(
                f"{cls.__qualname__}.websocket() must be `async def`: it runs on "
                "the server's event loop for the life of the socket. (A wrapped "
                "coroutine function can declare itself with "
                "inspect.markcoroutinefunction.)"
            )

    def get(self) -> HandlerResult:
        raise NotImplementedError

    def post(self) -> HandlerResult:
        raise NotImplementedError

    def put(self) -> HandlerResult:
        raise NotImplementedError

    def patch(self) -> HandlerResult:
        raise NotImplementedError

    def delete(self) -> HandlerResult:
        raise NotImplementedError

    def head(self) -> HandlerResult:
        raise NotImplementedError

    async def websocket(self, ws: WebSocket) -> None:
        """Handle an accepted WebSocket for as long as it is open.

        Runs on the server's event loop after the 101 has been sent.
        Iterate `ws` for messages, `await ws.send(...)` to reply; return
        (or `await ws.close()`) to end the socket. A peer that goes away
        ends the iteration quietly and makes `send` raise
        `WebSocketClosed` — neither is an error.
        """
        raise NotImplementedError

    def __init__(
        self,
        *,
        request: Request,
        url_kwargs: dict[str, Any] | None = None,
    ) -> None:
        self.request = request
        self.url_kwargs = url_kwargs or {}

    def get_request_handler(self) -> Callable[[], Any] | None:
        """Return the handler for the current request method.

        HEAD falls back to `get` when no explicit `head` handler is defined,
        per HTTP semantics (HEAD == GET without a response body). The body
        is stripped at the transport layer, not here.
        """

        if not self.request.method:
            raise AttributeError("HTTP method is not set")

        if self.request.method == "OPTIONS":
            return self.options

        name = self.request.method.lower()
        if name in self.implemented_methods:
            return getattr(self, name)

        if self.request.method == "HEAD" and "get" in self.implemented_methods:
            return self.get

        return None

    def before_request(self) -> None:
        """Pre-dispatch hook. Raise to reject the request."""

    def after_response(self, response: Response) -> Response:
        """Post-dispatch hook. Runs for every response — successes, errors, 405s.

        Return the response (possibly mutated or replaced). Exceptions
        raised here escape to the framework error renderer — they are
        not routed through `handle_exception`.
        """
        return response

    def handle_exception(self, exc: Exception) -> Response:
        """Translate a raised exception into a response. Re-raise to defer to the framework default.

        Returning a 4xx response treats the exception as a handled outcome
        (e.g. ValidationError → 400) — no logging, no exception attachment.
        Returning a 5xx response is treated as a real failure: the framework
        attaches `response.exception` and calls `log_exception` for you, so
        observability tooling can record it from the response. Re-raising
        escapes to the framework error renderer, which logs and renders
        `{status}.html`.
        """
        raise exc

    def get_response(self) -> Response:
        try:
            self.before_request()

            if self.implements_websocket and is_websocket_upgrade(self.request):
                response: Response = self._accept_websocket()
            else:
                handler = self.get_request_handler()
                if not handler:
                    logger.warning(
                        "Method not allowed",
                        extra={
                            "method": self.request.method,
                            "path": self.request.path,
                            "status_code": 405,
                        },
                    )
                    response = NotAllowedResponse(self._allowed_methods())
                elif inspect.iscoroutinefunction(handler):
                    return self._dispatch_handler_async(handler)  # ty: ignore[invalid-explicit-return]
                else:
                    response = self.convert_result_to_response(handler())
        except Exception as e:
            response = self._respond_to_exception(e)
        return self.after_response(response)

    def _accept_websocket(self) -> WebSocketResponse:
        """Turn a well-formed upgrade into the 101 the server will frame.

        Session cookies ride along on a websocket handshake exactly as on
        a POST, so a cross-origin one is refused by the same decision the
        CSRF middleware makes — `CSRF_TRUSTED_ORIGINS`, `Sec-Fetch-Site`,
        then Origin against Host. Nothing about the socket has started
        yet, so a 403 here is an ordinary response.
        """
        allowed, reason = check_cross_origin(self.request)
        if not allowed:
            logger.warning(
                "Cross-origin WebSocket handshake refused",
                extra={"path": self.request.path, "reason": reason},
            )
            raise ForbiddenError403("Cross-origin WebSocket handshake refused")
        return WebSocketResponse(
            request=self.request,
            handler=self.websocket,
            subprotocol=select_subprotocol(
                self.request.headers.get("Sec-WebSocket-Protocol"),
                self.websocket_subprotocols,
            ),
            max_message_size=self.websocket_max_message_size,
        )

    async def _dispatch_handler_async(
        self, handler: Callable[[], Awaitable[HandlerResult]]
    ) -> Response:
        try:
            result = await handler()
            response = self.convert_result_to_response(result)
        except Exception as e:
            response = self._respond_to_exception(e)
        return self.after_response(response)

    def _respond_to_exception(self, exc: Exception) -> Response:
        if isinstance(exc, ResponseException):
            return exc.response
        status = status_for_exception(exc)
        if status_omits_body(status):
            # A bodiless status (204/304 HTTPException) can't carry any
            # error representation — answer here, once, so no renderer
            # (this class's or any subclass's) has to special-case it.
            return Response(status_code=status)
        response = self.handle_exception(exc)
        # 5xx responses from handle_exception represent a real failure that
        # the view chose to render itself. Stamp the response with the
        # exception and log centrally so subclasses don't each have to
        # remember (and so the canonical OTel SERVER span can record it when
        # the response's `ResponseLifecycle` ends the span).
        if response.status_code >= 500:
            log_exception(self.request, exc)
            response.exception = exc
        return response

    def convert_result_to_response(self, result: HandlerResult) -> Response:
        """Hook for subclasses (e.g. `APIView`) to accept shorthand return types."""
        if isinstance(result, Response):
            return result

        raise TypeError(
            f"{type(self).__name__} handlers must return a Response "
            f"(got {type(result).__name__}). "
            "Wrap raw data in a Response/JsonResponse, or use APIView for "
            "dict/list/tuple shorthand returns."
        )

    def options(self) -> Response:
        """Handle responding to requests for the OPTIONS HTTP verb."""
        response = Response()
        response.headers["Allow"] = ", ".join(self._allowed_methods())
        response.headers["Content-Length"] = "0"
        return response

    def _allowed_methods(self) -> list[str]:
        methods = {m.upper() for m in self.implemented_methods}
        if "GET" in methods:
            methods.add("HEAD")
        methods.add("OPTIONS")
        return sorted(methods)
