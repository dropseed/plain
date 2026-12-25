from plain.admin.views import (
    AdminModelDetailView,
    AdminModelListView,
    AdminViewset,
    register_viewset,
)
from plain.postgres import QuerySet

from .models import Passkey


@register_viewset
class PasskeyViewset(AdminViewset):
    class ListView(AdminModelListView):
        nav_section = "Passkeys"
        nav_icon = "key"
        model = Passkey
        title = "Passkeys"
        description = "Passkeys that people sign in with."
        fields = ("id", "user", "name", "is_backed_up", "created_at", "last_used_at")

        def get_initial_queryset(self) -> QuerySet[Passkey]:
            return Passkey.query.all().join("user")

    class DetailView(AdminModelDetailView):
        model = Passkey
        title = "Passkey"
        fields = (
            "id",
            "user",
            "name",
            "credential_id",
            "transports",
            "sign_count",
            "is_backup_eligible",
            "is_backed_up",
            "created_at",
            "last_used_at",
        )
