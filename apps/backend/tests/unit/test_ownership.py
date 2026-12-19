import uuid

import pytest
from pydantic import ValidationError

from app.models import Conversation
from app.services.ownership import (
    LOCAL_GUEST_ID,
    OwnerContext,
    can_access_conversation,
    resolve_owner,
)

ID = uuid.uuid4()


def test_the_local_guest_id_never_changes() -> None:
    # Stored in every conversation: changing it would orphan them.
    assert str(LOCAL_GUEST_ID) == "00000000-0000-4000-8000-000000000001"
    assert resolve_owner() == OwnerContext(kind="guest", guest_id=LOCAL_GUEST_ID)
    assert resolve_owner().id == LOCAL_GUEST_ID


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "guest"},
        {"kind": "guest", "user_id": ID},
        {"kind": "user", "guest_id": ID},
        {"kind": "guest", "guest_id": ID, "user_id": ID},
        {"kind": "guest", "guest_id": uuid.UUID(int=0)},
        {"kind": "admin", "user_id": ID},
    ],
)
def test_an_owner_is_exactly_one_guest_or_user(bad: dict) -> None:
    with pytest.raises(ValidationError):
        OwnerContext(**bad)


def test_only_the_same_owner_can_access_a_conversation() -> None:
    guest = OwnerContext(kind="guest", guest_id=ID)
    mine = Conversation(owner_guest_id=ID)
    assert can_access_conversation(guest, mine)
    assert not can_access_conversation(guest, Conversation(owner_guest_id=uuid.uuid4()))
    # The same UUID as a user id is somebody else.
    assert not can_access_conversation(OwnerContext(kind="user", user_id=ID), mine)
