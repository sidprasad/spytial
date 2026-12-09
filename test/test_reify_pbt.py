"""Property-based tests for ``reify`` — the inverse of ``build_instance``.

The falsifiable property is whether, for a chosen set of values, the datum
Spytial receives can reproduce the language's textual inspection string. We
compare two paths and assert they end at the same string::

    value ── repr ─────────────────────────────────────────► string
    value ── build_instance ─► datum ─► reify ─► repr ──────► string

i.e. ``repr(reify(build_instance(v))) == repr(v)``.

We also compare types and contents recursively, including values such as
NaNs for which Python equality alone cannot check the round trip.

Scope of the generated values (what the round-trip is *designed* to recover):

* Leaves: the built-in singletons, ``bool``, ``int``, ``float`` (incl.
  ``nan``/``inf``), ``complex``, ``str``, ``bytes``, and ``bytearray``.
* Order-stable containers: ``list``, ``tuple``, and ``dict`` (insertion-ordered).
* ``dict`` keys: primitives, ``None``, and **tuples of those** all round-trip —
  ``DictRelationalizer`` walks every key structurally, so a complex key keeps
  its contents (``{('a', 'b'): 1}`` reifies back to ``{('a', 'b'): 1}``).
* ``set`` (and ``frozenset``) round-trip to the real type, but a set's ``repr``
  order is not a function of its elements (the hash-table layout depends on
  insertion/resize history), so they are kept out of the ``repr``-stable
  generator. Element recovery and the NaN identity property cover unordered
  containers separately.
* Ranges and slices retain their three parameters. The tested ``int`` and
  ``str`` subclasses retain their class and underlying scalar.
* Enum members, functions, classes, and modules reify by *reference*.
"""

import enum
import json
import math
from collections import Counter

import pytest

from hypothesis import given, settings, strategies as st

from spytial.provider_system import CnDDataInstanceBuilder, reify
from test_reify import Fruit, Priority, top_level_helper
from test_reify_boundaries import FormattedInt, FormattedStr


def _roundtrip(value):
    """value ─► build_instance ─► datum ─► reify ─► reconstructed object."""
    datum = CnDDataInstanceBuilder().build_instance(value)
    return reify(json.loads(json.dumps(datum)))


def typed_contents(value):
    """Compare built-in data recursively, preserving types and dictionary order."""
    kind = type(value)
    if kind is float:
        # hex preserves signed zero and gives NaNs a common comparison value.
        contents = value.hex()
    elif kind is complex:
        contents = (value.real.hex(), value.imag.hex())
    elif kind in (list, tuple):
        contents = tuple(map(typed_contents, value))
    elif kind is dict:
        contents = tuple(
            (typed_contents(key), typed_contents(item)) for key, item in value.items()
        )
    elif kind is bytearray:
        contents = bytes(value)
    elif kind.__module__ != "builtins":
        # Generated fields can refer to another instance in the rebuilt family.
        contents = id(value)
    else:
        contents = value
    return kind, contents


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

# Leaves whose repr is a pure function of the value. nan/inf are kept: their
# repr ('nan'/'inf') round-trips even though `==` would not. complex parses
# its own str form back (including inf/nan components), and bytes travel as
# their b'...' literal in the atom label.
atoms = st.one_of(
    st.none(),
    st.just(NotImplemented),
    st.just(Ellipsis),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=True, allow_infinity=True),
    st.complex_numbers(allow_nan=True, allow_infinity=True),
    st.text(),
    st.binary(),
)
value_atoms = atoms | st.binary().map(bytearray)

# Hashable values usable as dict keys and set elements: primitives, None, and
# tuples nested arbitrarily over those — DictRelationalizer walks every key, so
# tuple keys keep their contents. Include the same float and complex NaNs
# available as values.
hashable_atoms = st.recursive(
    atoms,
    lambda children: st.lists(children).map(tuple),
    max_leaves=8,
)

# Recursive structures whose repr is order-stable: lists, tuples (as values),
# and insertion-ordered dicts. Sets are deliberately excluded here.
repr_stable = st.recursive(
    value_atoms,
    lambda children: st.one_of(
        st.lists(children),
        st.lists(children).map(tuple),
        st.dictionaries(keys=hashable_atoms, values=children),
    ),
    max_leaves=25,
)


# ---------------------------------------------------------------------------
# The core property: the two paths land on the same inspection string
# ---------------------------------------------------------------------------


@settings(max_examples=300, deadline=None)
@given(repr_stable)
def test_repr_roundtrip(value):
    assert repr(_roundtrip(value)) == repr(value)


@pytest.mark.parametrize("strategy", [
    pytest.param(value_atoms, id="scalar"),
    pytest.param(st.lists(repr_stable), id="list"),
    pytest.param(st.lists(repr_stable).map(tuple), id="tuple"),
    pytest.param(st.dictionaries(hashable_atoms, repr_stable), id="dict"),
])
@settings(deadline=None)
@given(data=st.data())
def test_type_and_contents_roundtrip(strategy, data):
    original = data.draw(strategy)
    assert typed_contents(_roundtrip(original)) == typed_contents(original)


@settings(max_examples=200, deadline=None)
@given(repr_stable)
def test_replit_equals_repr(value):
    # replit(datum) is defined as repr(reify(datum)) — the REPL-equivalent
    # string — so it must reproduce repr(value) over the same domain.
    builder = CnDDataInstanceBuilder()
    datum = builder.build_instance(value)
    assert builder.replit(datum) == repr(value)


# ---------------------------------------------------------------------------
# Sets: element recovery, since repr order isn't element-determined
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("set_type", [set, frozenset])
@settings(max_examples=200, deadline=None)
@given(st.sets(hashable_atoms))
def test_set_elements_roundtrip(set_type, value):
    value = set_type(value)
    out = _roundtrip(value)
    assert type(out) is set_type
    assert Counter(map(typed_contents, out)) == Counter(map(typed_contents, value))
    # A set reprs in hash-table order, which depends on insertion history, so
    # two sets with identical elements can repr differently. Compare the
    # multiset of element reprs instead — order-independent, nan-safe.
    assert Counter(map(repr, out)) == Counter(map(repr, value))


@pytest.mark.parametrize("scalar_type", [float, complex])
@settings(max_examples=100, deadline=None)
@given(values=st.lists(st.integers(-2, 2), min_size=2, max_size=8))
def test_nan_keys_and_members_preserve_identity(scalar_type, values):
    keys = [scalar_type(float("nan")) for _ in values]
    original = (keys, keys[::-1], dict(zip(keys, values)), set(keys), frozenset(keys))
    builder = CnDDataInstanceBuilder(infer_variable_names=False)
    saved = json.loads(json.dumps(builder.build_instance(original)))

    restored, aliases, mapping, members, frozen = reify(saved)
    assert len(restored) == len(aliases) == len(values)
    assert len({id(key) for key in restored}) == len(values)
    assert all(type(key) is scalar_type and key != key for key in restored)
    assert all(left is right for left, right in zip(restored, reversed(aliases)))
    assert type(mapping) is dict
    assert type(members) is set
    assert type(frozen) is frozenset
    assert len(mapping) == len(members) == len(frozen) == len(values)
    assert [mapping[key] for key in restored] == values
    assert all(key in members and key in frozen for key in restored)


@settings(deadline=None)
@given(
    start=st.integers(), stop=st.integers(), step=st.integers().filter(lambda n: n != 0)
)
def test_range_parameters_roundtrip(start, stop, step):
    out = _roundtrip(range(start, stop, step))
    assert type(out) is range
    # Different parameter triples can describe equal ranges, especially empty ones.
    assert (out.start, out.stop, out.step) == (start, stop, step)


@settings(deadline=None)
@given(start=repr_stable, stop=repr_stable, step=repr_stable)
def test_slice_parameters_roundtrip(start, stop, step):
    out = _roundtrip(slice(start, stop, step))
    assert type(out) is slice
    assert typed_contents((out.start, out.stop, out.step)) == typed_contents(
        (start, stop, step)
    )


@settings(deadline=None)
@given(st.one_of(
    st.builds(FormattedInt, st.integers(), st.integers()),
    st.builds(FormattedStr, st.text()),
))
def test_scalar_subclass_roundtrip(value):
    out = _roundtrip(value)
    assert type(out) is type(value)
    assert out == value


@settings(deadline=None)
@given(
    function=st.sampled_from([top_level_helper, len, json.JSONDecoder.decode]),
    cls=st.sampled_from([dict, Fruit, json.JSONDecoder]),
    module=st.sampled_from([enum, json, math]),
    member=st.sampled_from([*Fruit, *Priority]),
)
def test_named_references_roundtrip(function, cls, module, member):
    original = (function, cls, module, member)
    out = _roundtrip(original)
    assert type(out) is tuple and len(out) == len(original)
    assert all(restored is reference for restored, reference in zip(out, original))


# ---------------------------------------------------------------------------
# Real objects: reify rebuilds the genuine class, so the custom __repr__ runs
# ---------------------------------------------------------------------------


class Vec2:
    """Plain class with a non-structural custom __repr__."""

    def __init__(self, x, y):
        self.x = x
        self.y = y

    def __repr__(self):
        return f"Vec2(x={self.x!r}, y={self.y!r})"


class Pair:
    """Holds arbitrary objects — including other reified instances."""

    def __init__(self, first, second):
        self.first = first
        self.second = second

    def __repr__(self):
        return f"Pair({self.first!r}, {self.second!r})"


@settings(max_examples=200, deadline=None)
@given(repr_stable, repr_stable)
def test_custom_object_repr_roundtrip(a, b):
    obj = Vec2(a, b)
    # The atom carries Vec2's module + qualname, so reify rebuilds the real
    # class and its custom __repr__ runs — an attribute-bag proxy could not.
    out = _roundtrip(obj)
    assert type(out) is Vec2
    assert repr(out) == repr(obj)


@settings(max_examples=150, deadline=None)
@given(repr_stable, repr_stable, repr_stable)
def test_nested_custom_object_repr_roundtrip(a, b, c):
    # Object-in-object: exercises register-before-recurse so the inner instance
    # is rebuilt and reprs correctly inside the outer one's __repr__.
    obj = Pair(Vec2(a, b), c)
    out = _roundtrip(obj)
    assert type(out) is Pair
    assert repr(out) == repr(obj)


# ---------------------------------------------------------------------------
# Complex dict keys: now walked structurally, so they keep their contents
# ---------------------------------------------------------------------------


def test_complex_dict_key_roundtrip():
    # Regression for the build-side bug where a non-primitive dict key got a
    # synthetic, un-walked key atom and reified to an empty shell ({('a','b'): 1}
    # came back as {(): 1}). DictRelationalizer now walks every key.
    value = {("a", "b"): 1, ("c",): 2}
    assert repr(_roundtrip(value)) == repr(value)
