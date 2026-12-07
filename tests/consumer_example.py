"""Type-check target: how a user of ``pony`` sees the types provided by the stubs.

Checked by ``tools/check.py`` with pyright and mypy against the *upstream*
``pony`` package plus these stubs. It is never executed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, assert_type

from pony.orm import (
    Database,
    Optional,
    PrimaryKey,
    Required,
    Set,
    commit,
    db_session,
    select,
)
from pony.orm.core import Query

db = Database()

if TYPE_CHECKING:
    from pony.orm.core import Entity
else:
    Entity = db.Entity


class Person(Entity):
    id = PrimaryKey(int, auto=True)
    name = Required(str)
    age = Optional(int)
    cars = Set("Car")


class Car(Entity):
    model = Required(str)
    owner = Required(Person)


@db_session
def main() -> None:
    db.bind(provider="sqlite", filename=":memory:")
    db.generate_mapping(create_tables=True)

    person = Person(name="Ann", age=33)
    commit()

    assert_type(person.name, str)
    assert_type(person.age, int)
    assert_type(select(p for p in Person), Query)
    assert_type(Person[1], Person)
    assert_type(Person.get(name="Ann"), "Person | None")

    commit(1)  # type: ignore[call-arg]
