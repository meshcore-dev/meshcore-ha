"""Session stand-ins for tiers that cannot run the real RadioSession."""

import asyncio
from contextlib import asynccontextmanager
from inspect import isawaitable, signature
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock


async def passthrough_exchange(fn, /, *args: Any, deadline: float | None = None, **kwargs: Any):
    """Run one command with no gate, the way RadioSession.exchange would."""
    return await fn(*args, **kwargs)


@asynccontextmanager
async def open_transaction():
    """Stand in for RadioSession.transaction, which owns no state here."""
    yield


class StubSession:
    """Resolve the session's by-name command surface against scripted mocks.

    Tests drive the same call shape production uses -- a command name, not an
    SDK handle -- without a dispatcher, a link, or the gate's locks.
    """

    def __init__(self, commands: Any = None, **attributes: Any) -> None:
        """Build a session over a scripted command namespace."""
        self.commands = MagicMock() if commands is None else commands
        self.contacts: dict[str, dict] = {}
        self.self_info: dict[str, Any] = {}
        self.contacts_dirty = False
        self.contacts_reported_at = 0.0
        self._subscriptions: list[tuple[Any, Any, dict[str, Any] | None]] = []
        self.__dict__.update(attributes)

    @property
    def node_name(self) -> str:
        """Return the node name from SELF_INFO, as the real session does."""
        return str(self.self_info.get("name", "") or "").strip()

    def command_parameters(self, name: str) -> list[str] | None:
        """Return a scripted command's parameter names, None when it has none."""
        command = None if name.startswith("_") else getattr(self.commands, name, None)
        if not callable(command):
            return None
        try:
            return list(signature(command).parameters)
        except (TypeError, ValueError):
            return []

    async def exchange(
        self, command: Any, /, *args: Any, deadline: float | None = None, **kwargs: Any
    ) -> Any:
        """Run one command, named or callable, with no gate."""
        fn = getattr(self.commands, command) if isinstance(command, str) else command
        return await fn(*args, **kwargs)

    async def invoke(
        self, name: str, /, *args: Any, deadline: float | None = None, **kwargs: Any
    ) -> Any:
        """Run one named command the way the unlocked path would."""
        return await self.exchange(name, *args, **kwargs)

    @asynccontextmanager
    async def mesh_lease(self):
        """Stand in for the mesh lease, which owns no state here."""
        yield

    @asynccontextmanager
    async def transaction(self):
        """Stand in for RadioSession.transaction, which owns no state here."""
        yield

    def contact_by_prefix(self, prefix: str) -> dict | None:
        """Resolve a contact by public-key prefix from the scripted table."""
        return next((c for key, c in self.contacts.items() if key.startswith(prefix)), None)

    def contact_by_name(self, name: str) -> dict | None:
        """Resolve a contact by advertised name from the scripted table."""
        return next((c for c in self.contacts.values() if c.get("adv_name") == name), None)

    def subscribe(
        self,
        event_type: Any,
        handler: Any,
        *,
        attribute_filters: dict[str, Any] | None = None,
    ) -> Any:
        """Register a handler and return its remover, like RadioSession."""
        registration = (event_type, handler, attribute_filters)
        self._subscriptions.append(registration)

        def unsubscribe() -> None:
            """Drop the registration if it is still present."""
            if registration in self._subscriptions:
                self._subscriptions.remove(registration)

        return unsubscribe

    async def emit(
        self,
        event_type: Any,
        payload: Any = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """Deliver an event to matching subscribers, awaiting handlers."""
        event = SimpleNamespace(
            type=event_type, payload=payload, attributes=attributes or {}
        )
        for registered_type, handler, filters in list(self._subscriptions):
            if registered_type != event_type:
                continue
            if filters and any(
                event.attributes.get(key) != value for key, value in filters.items()
            ):
                continue
            result = handler(event)
            if isawaitable(result):
                await result

    async def wait_for(
        self,
        event_type: Any,
        attribute_filters: dict[str, Any],
        timeout: float,
    ) -> Any:
        """Wait for one matching event, or None when the timeout expires."""
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

        def resolve(event: Any) -> None:
            """Resolve the waiter with the first matching event."""
            if not future.done():
                future.set_result(event)

        unsubscribe = self.subscribe(
            event_type, resolve, attribute_filters=attribute_filters
        )
        try:
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            return None
        finally:
            unsubscribe()

    async def ensure_contacts(self, follow: bool = True) -> bool:
        """Report the contact table unchanged; nothing syncs here."""
        return False

    def mark_contacts_dirty(self) -> None:
        """Record that the next contact sync must refetch."""
        self.contacts_dirty = True

    def forget_contact(self, public_key: str) -> bool:
        """Drop one contact from the scripted table."""
        return self.contacts.pop(public_key, None) is not None

    def add_connect_hook(self, hook: Any) -> Any:
        """Register a connect hook the way the session does; returns a remover."""
        return lambda: None

    def cache_self_info_event(self, event: Any) -> None:
        """Refresh cached identity the way the session does."""
        payload = getattr(event, "payload", None)
        if isinstance(payload, dict):
            self.self_info = dict(payload)


def stub_session(commands: Any = None, **attributes: Any) -> StubSession:
    """Build a session whose exchange just calls the command it is given."""
    return StubSession(commands, **attributes)
