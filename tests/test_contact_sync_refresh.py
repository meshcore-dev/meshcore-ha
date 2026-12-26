"""Regression tests for refreshing contact entities after a contact-table sync.

An advert marks the SDK contact cache dirty, and the coordinator's next sync
asks for contacts changed since the last ``lastmod``.  ``_sync_contacts``
replaced the coordinator's own table and invalidated the merged contact cache,
but never marked the changed contacts dirty, so their binary sensors ignored
the coordinator update and kept stale ``last_advert``/``lastmod`` attributes
until the hourly force sync.

``coordinator.py`` cannot be imported whole under the conftest stubs, so these
tests extract the real sync and dirty-tracking methods and drive them with a
minimal coordinator stand-in.
"""

import ast
import logging
from pathlib import Path
from unittest.mock import MagicMock

_BASE = Path(__file__).resolve().parents[1] / "custom_components" / "meshcore"
_COORDINATOR_PY = _BASE / "coordinator.py"

_WANTED_METHODS = {
    "_sync_contacts",
    "_defer_contact_sync",
    "mark_contact_dirty",
    "invalidate_contacts",
    "is_contact_dirty",
}
_WANTED_CONSTANTS = {
    "CONTACT_SYNC_BACKOFF_MIN",
    "CONTACT_SYNC_BACKOFF_MAX",
}

PK_A = "aa" * 32
PK_B = "bb" * 32


def _coordinator_class():
    """Load the production coordinator class with only the methods under test."""
    tree = ast.parse(_COORDINATOR_PY.read_text(encoding="utf-8"))
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "MeshCoreDataUpdateCoordinator"
    )
    cls.bases = []
    cls.body = [
        node
        for node in cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in _WANTED_METHODS
    ]
    constants = [
        node
        for node in tree.body
        if (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id in _WANTED_CONSTANTS
                for target in node.targets
            )
        )
        or (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in _WANTED_CONSTANTS
        )
    ]
    module = ast.Module(body=constants + [cls], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {"logger": logging.getLogger(__name__)}
    exec(compile(module, str(_COORDINATOR_PY), "exec"), namespace)  # noqa: S102
    return namespace[cls.name]


class _FakeApi:
    """Answer a contact-table fetch with the preloaded next table."""

    def __init__(self, contacts, next_contacts=None, answers=True):
        self.contacts = contacts
        self.next_contacts = contacts if next_contacts is None else next_contacts
        self.contacts_reported_at = 0.0
        self.answers = answers

    async def ensure_contacts(self, follow=True):
        assert follow is True
        if self.answers:
            self.contacts = self.next_contacts
            self.contacts_reported_at += 1
        return True


def _contact(public_key, *, last_advert=100, lastmod=10, adv_name="Node"):
    return {
        "public_key": public_key,
        "adv_name": adv_name,
        "type": 1,
        "last_advert": last_advert,
        "lastmod": lastmod,
    }


def _by_prefix(*contacts):
    return {contact["public_key"][:12]: dict(contact) for contact in contacts}


def _coordinator(previous, next_contacts, *, answers=True):
    coordinator = _coordinator_class()()
    coordinator.logger = logging.getLogger(__name__)
    coordinator._next_contact_sync = 0.0
    coordinator._contact_sync_backoff = 5
    coordinator._contacts = dict(previous)
    coordinator._dirty_contacts = set()
    coordinator._merged_contacts = object()
    coordinator.rearm_heard_node = MagicMock()
    coordinator.api = _FakeApi(
        contacts=_by_prefix(*previous.values()),
        next_contacts=_by_prefix(*next_contacts),
        answers=answers,
    )
    return coordinator


async def test_changed_contact_is_marked_dirty_after_sync():
    """A contact whose advert changed its lastmod refreshes its entity."""
    old_a = _contact(PK_A, last_advert=100, lastmod=10)
    old_b = _contact(PK_B, last_advert=100, lastmod=10)
    new_a = _contact(PK_A, last_advert=200, lastmod=11)
    coordinator = _coordinator(
        {PK_A[:12]: old_a, PK_B[:12]: old_b},
        [new_a, old_b],
    )

    await coordinator._sync_contacts(100)

    assert coordinator._contacts[PK_A[:12]]["last_advert"] == 200
    assert coordinator.is_contact_dirty(PK_A)
    assert not coordinator.is_contact_dirty(PK_B)
    assert coordinator._merged_contacts is None
    coordinator.rearm_heard_node.assert_called_once_with(PK_A)


async def test_new_contact_is_marked_dirty_after_sync():
    """A contact the node reported for the first time also refreshes."""
    new_a = _contact(PK_A, last_advert=200, lastmod=5)
    coordinator = _coordinator({}, [new_a])

    await coordinator._sync_contacts(100)

    assert coordinator.is_contact_dirty(PK_A)


async def test_unchanged_contact_stays_clean_after_sync():
    """A table answer with no changed contact does not dirty every sensor."""
    old_a = _contact(PK_A, last_advert=100, lastmod=10)
    coordinator = _coordinator({PK_A[:12]: old_a}, [old_a])

    await coordinator._sync_contacts(100)

    assert not coordinator.is_contact_dirty(PK_A)
    coordinator.rearm_heard_node.assert_not_called()


async def test_non_lastmod_change_is_marked_dirty_after_sync():
    """Any contact field change refreshes the entity, even at the same lastmod."""
    old_a = _contact(PK_A, lastmod=10, adv_name="Old")
    new_a = _contact(PK_A, lastmod=10, adv_name="New")
    coordinator = _coordinator({PK_A[:12]: old_a}, [new_a])

    await coordinator._sync_contacts(100)

    assert coordinator.is_contact_dirty(PK_A)
    coordinator.rearm_heard_node.assert_not_called()


async def test_unanswered_sync_keeps_contacts_clean():
    """A fetch with no contact-table answer neither replaces nor dirties data."""
    old_a = _contact(PK_A, last_advert=100, lastmod=10)
    new_a = _contact(PK_A, last_advert=200, lastmod=11)
    coordinator = _coordinator({PK_A[:12]: old_a}, [new_a], answers=False)

    await coordinator._sync_contacts(100)

    assert coordinator._contacts[PK_A[:12]]["last_advert"] == 100
    assert not coordinator.is_contact_dirty(PK_A)
    assert coordinator._next_contact_sync == 105
