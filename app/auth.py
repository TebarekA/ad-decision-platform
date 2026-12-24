"""Who is looking, and what they are allowed to see.

**Prototype-grade, and deliberately so.** Passwords are in a table in this file, in
plain text, and everybody's is derived from their own name. That is a demo login: it
keeps one ads manager from wandering into another's book by accident, and it stops a
public URL from handing every client's spend to anyone who finds it. It is NOT
security, and it must be replaced before this reaches anyone outside the engagement -
hashed credentials, a real session store, and accounts issued per person rather than
minted from a roster.

Scope is the whole point of the feature. An ads manager sees their own clients
everywhere - the board, the ad list, the roll-ups, the change history - and never a
control that would let them look at somebody else's. Two rules follow from that and
are enforced in one place each rather than sprinkled through the templates:
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Optional

MANAGERS: tuple[str, ...] = (
    "Amelia Rose Hart",
    "Aaron Blake",
    "Bella Stone",
    "Carla Winters",
    "Cody Marsh",
    "Celeste",
    "Evelyn",
    "Jonah Pierce",
    "Jorge Rivera",
    "Kevin Archer",
    "Leila Dorsey",
    "Maya Grant",
    "Mabel Frost",
    "Ana Núñez",
    "Ray Vance Núñez",
    "Vera Quinn",
)


def _slug(name: str) -> str:
    """"Ana Núñez" -> "ana.nunez". A username somebody can type on any keyboard.

    Accents are folded rather than stripped byte-wise: two of these names carry an
    n-tilde, and a username nobody can enter is a login nobody can use.
    """
    flat = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return ".".join(part.lower() for part in flat.split() if part)


@dataclass(frozen=True)
class User:
    username: str
    password: str
    role: str                          # "admin" | "manager"
    manager: Optional[str] = None

    @property
    def label(self) -> str:
        return "Administrator" if self.role == "admin" else (self.manager or self.username)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def _build() -> dict[str, User]:
    users = {"admin": User("admin", "admin.demo", "admin")}
    for name in MANAGERS:
        u = _slug(name)
        users[u] = User(u, f"{u}.demo", "manager", manager=name)
    return users


USERS: dict[str, User] = _build()


def authenticate(username: str, password: str) -> Optional[User]:
    """The user, or None. Never says which half was wrong.

    Not because this is secure - it is not - but because "no such user" on one form
    and "wrong password" on another is the habit that leaks a user list from a real
    login, and the habit is the thing worth keeping.
    """
    u = USERS.get((username or "").strip().lower())
    if u is None or (password or "") != u.password:
        return None
    return u
