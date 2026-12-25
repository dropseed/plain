import string
from collections.abc import Iterator, MutableMapping
from datetime import timedelta
from typing import Any

from plain.postgres import transaction
from plain.runtime import settings
from plain.utils import timezone
from plain.utils.crypto import get_random_string


class SessionStore(MutableMapping):
    """
    The actual session object that gets attached to a request,
    backed by the underlying Session model for the storage.
    """

    def __init__(self, session_key: str | None = None) -> None:
        self.session_key = session_key
        self.accessed = False
        self.modified = False
        self._session_cache: dict | None = None
        self._session_instance = None

        # Lazy import
        from .models import Session

        self._model = Session

    def __contains__(self, key: object) -> bool:
        return key in self._session

    def __getitem__(self, key: str) -> Any:
        return self._session[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._session[key] = value
        self.modified = True

    def __delitem__(self, key: str) -> None:
        del self._session[key]
        self.modified = True

    def __iter__(self) -> Iterator[str]:
        return iter(self._session)

    def __len__(self) -> int:
        return len(self._session)

    def clear(self) -> None:
        # Loaded first, since flush() and cycle_key() need the row's ID
        self._get_session_data()
        self._session_cache = {}
        self.modified = True

    def is_empty(self) -> bool:
        "Return True when there is no session_key and the session is empty."
        return not self.session_key and not self._session_cache

    def _get_new_session_key(self) -> str:
        "Return session key that isn't being used."
        model = self._model
        while True:
            session_key = get_random_string(32, string.ascii_lowercase + string.digits)
            if not model.query.where(model.session_key.equals(session_key)).exists():
                return session_key

    def _get_session_data(self, no_load: bool = False) -> dict:
        """
        Lazily load session from storage (unless "no_load" is True, when only
        an empty dict is stored) and store it in the current instance.
        """
        self.accessed = True

        # If the cache has already been populated (even with an empty dict),
        # simply return it.
        if self._session_cache is not None:
            return self._session_cache

        # The cache hasn't been populated yet so either initialise it to an
        # empty dictionary (when "no_load" is True or there is no session
        # key) or fetch the data from the database.
        if self.session_key is None or no_load:
            self._session_cache = {}
            return self._session_cache

        try:
            # Condition order mirrors what `filter(**kwargs)` emitted: it sorts
            # its kwargs, typed conditions keep the order written.
            model = self._model
            session = model.query.get(
                model.expires_at.gt(timezone.now()),
                model.session_key.equals(self.session_key),
            )
            self._session_instance = session
            self._session_cache = session.session_data
            return self._session_cache
        except self._model.DoesNotExist:
            self.session_key = None
            self._session_instance = None
            self._session_cache = {}
            return self._session_cache

    @property
    def _session(self) -> dict:
        """
        Property to access the session data, ensuring it is loaded.
        """
        return self._get_session_data()

    @property
    def model_instance(self) -> Any:
        """
        Return the underlying Session model instance, or None if no session exists.
        """
        if self._session_instance is not None:
            return self._session_instance

        # Trigger loading of session data which will populate _session_instance
        self._get_session_data()
        return self._session_instance

    def flush(self) -> None:
        """
        Remove the current session data from the database and regenerate the
        key.
        """
        instance = self.model_instance
        self.clear()
        if instance is not None:
            # Found by ID, since another request may have changed the key
            model = self._model
            model.query.where(model.id.equals(instance.id)).delete()
        self.session_key = None
        self._session_instance = None

    def flush_unless_key_changed(self) -> None:
        """
        Like flush(), but keep the row if another request changed its key after
        this request loaded it.

        For ending a session because its data is out of date: whoever changed
        the key also saved newer data.
        """
        self.clear()
        if self.session_key is not None:
            model = self._model
            model.query.where(model.session_key.equals(self.session_key)).delete()
        self.session_key = None
        self._session_instance = None

    def cycle_key(self) -> bool:
        """
        Save the session under a new key, keeping its data. The old key stops
        working.

        Returns False, without changing anything, if the session was ended after
        this request loaded it.
        """
        instance = self.model_instance
        if instance is None:
            self.create()
            return True

        model = self._model
        new_key = self._get_new_session_key()
        # Found by ID, since another request may have changed the key
        updated = (
            model.query.where(model.id.equals(instance.id))
            .returning()
            .update(
                session_key=new_key,
                session_data=self._session,
                expires_at=timezone.now()
                + timedelta(seconds=settings.SESSION_COOKIE_AGE),
            )
        )
        if not updated:
            return False

        self.session_key = new_key
        self._session_instance = updated[0]
        self.modified = True
        return True

    def create(self) -> None:
        self.session_key = self._get_new_session_key()
        data = self._get_session_data(no_load=True)
        with transaction.atomic():
            self._session_instance = self._model.query.create(
                session_key=self.session_key,
                session_data=data,
                expires_at=timezone.now()
                + timedelta(seconds=settings.SESSION_COOKIE_AGE),
            )
        self.modified = True

    def save(self) -> bool:
        """
        Save the current session data to the database.

        Returns False, without saving, if another request ended the session or
        changed its key after this request loaded it. Creating the row again
        would undo a logout.
        """
        data = self._get_session_data(no_load=False)

        if self.session_key is None:
            self.create()
            return True

        model = self._model
        # Found by key, not by ID. If the key was changed by a login, this older
        # copy of the data would overwrite the login.
        updated = (
            model.query.where(model.session_key.equals(self.session_key))
            .returning()
            .update(
                session_data=data,
                expires_at=timezone.now()
                + timedelta(seconds=settings.SESSION_COOKIE_AGE),
            )
        )
        if not updated:
            return False

        self._session_instance = updated[0]
        return True
