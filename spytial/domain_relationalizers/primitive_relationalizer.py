"""Relationalizer for primitive Python types."""

from typing import Any, List, Tuple
from .base import RelationalizerBase, Atom, Relation


SCALAR_VALUE_RELATION_ID = "spytial:scalar-value"


class PrimitiveRelationalizer(RelationalizerBase):
    """Handles primitive types: int, float, complex, str, bytes,
    bytearray, bool, None, NotImplemented, and Ellipsis."""

    def can_handle(self, obj: Any) -> bool:
        return (
            isinstance(
                obj, (int, float, complex, str, bytes, bytearray, bool, type(None))
            )
            or obj is NotImplemented
            or obj is Ellipsis
        )

    def relationalize(self, obj: Any, walker_func) -> Tuple[List[Atom], List[Relation]]:
        # bytes-family labels carry the full b'...' literal so reify can
        # recover the payload with ast.literal_eval; a bytearray borrows the
        # bytes-style label and the atom's type field keeps the two apart.
        if isinstance(obj, bytearray):
            label = repr(bytes(obj))
        elif isinstance(obj, bytes):
            label = repr(obj)
        else:
            label = str(obj)
        cls = type(obj)
        atom = Atom(id=walker_func._get_id(obj), type=cls.__name__, label=label)
        # Use the base operations so subclass formatters and conversion
        # methods cannot replace the scalar stored by the built-in type.
        if cls is not int and cls is not bool and issubclass(cls, int):
            value_id = walker_func(int.__int__(obj))
        elif cls is not str and issubclass(cls, str):
            value_id = walker_func(str.__str__(obj))
        else:
            return [atom], []
        if value_id is None:
            return [atom], []
        return [atom], [Relation("value", [atom.id, value_id], id=SCALAR_VALUE_RELATION_ID)]
