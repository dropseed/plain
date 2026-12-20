from app.mcp import ConformanceMCP  # ty: ignore[missing-module-member]
from plain.urls import Router, path


class AppRouter(Router):
    namespace = ""
    urls = (path("mcp", ConformanceMCP, name="mcp"),)
