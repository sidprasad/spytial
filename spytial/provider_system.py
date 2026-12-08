"""
Spytial-Core Data Instance Relationalizer Architecture

This module provides a pluggable system for converting Python objects
into CnD-compatible atom/relation representations using relationalizers.
"""

import ast
import enum
import importlib
import inspect
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple, Type

# Import base classes from domain-relationalizers
from .domain_relationalizers.base import RelationalizerBase, Atom, Relation
from .domain_relationalizers.primitive_relationalizer import SCALAR_VALUE_RELATION_ID


def _invoke_custom_reifier(fn, atom, relations, reify_atom, register):
    """Call a user-registered reifier, passing ``register`` only if it accepts it.

    Keeps backwards compatibility with the original 3-arg signature
    ``(atom, relations, reify_atom)`` while enabling cycle-safe reifiers that
    register a placeholder with ``(atom, relations, reify_atom, register)``.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(atom, relations, reify_atom)

    params = sig.parameters
    if "register" in params:
        return fn(atom, relations, reify_atom, register=register)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(atom, relations, reify_atom, register=register)
    positional = [
        p
        for p in params.values()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    if len(positional) >= 4:
        return fn(atom, relations, reify_atom, register)
    return fn(atom, relations, reify_atom)


# One level of walk nesting costs 3-4 Python stack frames (measured: 3 for
# dicts, 4 for lists and dataclasses). Dividing the interpreter's frame budget
# by 8 leaves roughly a 2x margin for the caller's own stack, so the walker's
# own guard always trips before CPython's — the former raises one clean error,
# the latter unwinds thousands of frames. Floored so this never allows less
# than the historical fixed limit of 100, and capped because a deliberately
# huge recursionlimit can outrun the actual C stack.
_FRAMES_PER_LEVEL = 8
_MIN_WALK_DEPTH = 100
_MAX_WALK_DEPTH = 1000


def default_max_depth() -> int:
    """Deepest nesting :meth:`CnDDataInstanceBuilder._walk` will follow.

    Derived from ``sys.getrecursionlimit()`` at call time, so raising the
    interpreter's limit raises this too: 100 on a stock CPython (limit 1000),
    375 at a limit of 3000. Tracked for removal in sidprasad/spytial#131,
    which makes the walk iterative and drops the ceiling entirely.
    """
    return max(
        _MIN_WALK_DEPTH,
        min(_MAX_WALK_DEPTH, sys.getrecursionlimit() // _FRAMES_PER_LEVEL),
    )


# Classes defined inside spytial that are nevertheless user *data* — the reify
# proxy is the one case today — opt out of the infrastructure refusal below by
# setting this attribute. A dunder so `_is_hidden` keeps it out of the walk.
_WALK_AS_DATA_ATTR = "__spytial_walk_as_data__"


def _is_spytial_infrastructure(obj: Any) -> bool:
    """True when *obj* is a piece of spytial itself rather than user data.

    Since sidprasad/spytial#137 exposed single-underscore attributes, a
    back-reference like ``node._seq`` leads the walk into the recorder — and
    from there into the builder currently performing the walk, whose
    collections grow on every walked value, so the walk never terminates
    (sidprasad/spytial#140). Even when such a chain does terminate, atoms for
    spytial's own machinery are meaningless in a diagram of the user's data.
    The type's defining module is the test: infrastructure is anything
    spytial defines, not just the two classes known to bite today.
    """
    if getattr(type(obj), _WALK_AS_DATA_ATTR, False):
        return False
    module = getattr(type(obj), "__module__", None) or ""
    return module == "spytial" or module.startswith("spytial.")


def _resolve_named(module_name: Optional[str], qualname: Optional[str]) -> Optional[Any]:
    """Resolve any module attribute from its module + qualified name.

    Returns ``None`` when the object can't be located — defined in a closure or
    comprehension (``<locals>`` in the qualname), module not importable, or the
    dotted path doesn't resolve. In the same-process / round-trip-to-host
    setting the module is always importable (including ``__main__`` for
    REPL/script code).
    """
    if not module_name or not qualname or "<locals>" in qualname:
        return None
    try:
        module = importlib.import_module(module_name)
    except Exception:
        return None
    obj: Any = module
    for part in qualname.split("."):
        try:
            obj = getattr(obj, part)
        except AttributeError:
            return None
    return obj


def _resolve_class(module_name: Optional[str], qualname: Optional[str]) -> Optional[type]:
    """Resolve a class object from its module + qualified name.

    Type-filtering wrapper over :func:`_resolve_named`; callers on the
    instance-rebuild path fall back to a structural proxy on ``None``.
    """
    obj = _resolve_named(module_name, qualname)
    return obj if isinstance(obj, type) else None


def relationalizer(cls: Type = None, *, priority: int = 0):
    """
    Decorator to register a class as a relationalizer.

    Args:
        priority: Higher priority relationalizers are tried first.
                 Priorities 0-99 are reserved for built-in relationalizers.
    """

    def decorator(relationalizer_cls):
        if not issubclass(relationalizer_cls, RelationalizerBase):
            raise TypeError("Relationalizer must inherit from RelationalizerBase")

        # Register the relationalizer
        RelationalizerRegistry.register(relationalizer_cls, priority)
        return relationalizer_cls

    if cls is None:
        return decorator
    else:
        return decorator(cls)


class RelationalizerRegistry:
    """Registry for relationalizers."""

    _relationalizers: List[Tuple[int, Type[RelationalizerBase]]] = []
    _instances: List[RelationalizerBase] = []

    @classmethod
    def register(cls, relationalizer_cls: Type[RelationalizerBase], priority: int = 0):
        """Register a relationalizer class with given priority."""
        cls._relationalizers.append((priority, relationalizer_cls))
        cls._relationalizers.sort(
            key=lambda x: x[0], reverse=True
        )  # Higher priority first
        cls._instances = [
            relationalizer_cls() for _, relationalizer_cls in cls._relationalizers
        ]

    @classmethod
    def find_relationalizer(cls, obj: Any) -> Optional[RelationalizerBase]:
        """Find the first relationalizer that can handle the given object."""
        # First check for object-specific relationalizers
        # Check registered class-level relationalizers
        for relationalizer in cls._instances:
            if relationalizer.can_handle(obj):
                return relationalizer
        return None

    @classmethod
    def list_relationalizers(cls) -> List[Tuple[int, str]]:
        """List all registered relationalizers with their priorities.

        Returns:
            List of (priority, relationalizer_class_name) tuples, sorted by priority (highest first)
        """
        return [
            (priority, relationalizer_cls.__name__)
            for priority, relationalizer_cls in cls._relationalizers
        ]

    @classmethod
    def clear(cls):
        """Clear all registered relationalizers (for testing)."""
        cls._relationalizers.clear()
        cls._instances.clear()


class CnDDataInstanceBuilder:
    """Main builder that composes providers to build data instances.

    Disable infer_variable_names for generated examples: their labels should
    depend on the data, not the search function's local variable names.
    Disable collect_annotations when checking an explicit program independently
    of class bindings, such as suggest's generated-data validation.
    """

    def __init__(
        self,
        preserve_object_ids: bool = False,
        identity_resolver: Optional[Callable[[Any], Optional[str]]] = None,
        infer_variable_names: bool = True,
        collect_annotations: bool = True,
    ):
        self._seen = {}
        self._atoms = []
        self._rels = {}
        # Relation names declared by the types walked, in first-encounter
        # order. Any that no instance populated is emitted as an empty
        # relation, so the instance carries each type's declared shape.
        self._declared_rels: List[str] = []
        self._id_counter = 0
        self._preserve_object_ids = preserve_object_ids
        self._identity_resolver = identity_resolver
        self._infer_variable_names = infer_variable_names
        self._collect_annotations = collect_annotations
        self._live_spec_cache = {}
        self._identity_prefix = "identity:"
        self._build_identity_objects = {}
        self._persistent_object_ids = {}
        self._persistent_id_counter = 0
        # atom_id -> label, locked at first observation across build_instance
        # calls.  Sequence recorders apply this via apply_label_persistence to
        # keep an atom's displayed label stable from the frame it first appears.
        self._persistent_atom_labels: Dict[str, str] = {}
        self._collected_decorators = {"constraints": [], "directives": []}
        self._current_depth = 0  # Track current recursion depth
        # Refreshed per build_instance so a caller who raises the interpreter's
        # recursion limit gets a deeper walk without rebuilding the builder.
        self._max_depth = default_max_depth()
        # Extensibility mechanism: custom reifiers for specific types
        self._custom_reifiers = {}
        self._type_label_counters = {}  # Per-type counters for fallback labels
        self._caller_namespace = (
            None  # Store caller's namespace for variable name lookup
        )
        self._as_type = None  # Store type for root object
        self._last_root_id: Optional[str] = None  # Root atom from most recent build

    def build_instance(self, obj: Any, as_type: Optional[Any] = None) -> Dict:
        """Build a complete data instance from an object.

        Args:
            obj: The Python object to build an instance from.
            as_type: Optional annotated type to treat the object as. Annotations
                     from this type will be applied in addition to introspected ones.
        """
        self._seen.clear()
        self._atoms.clear()
        self._rels.clear()
        self._declared_rels.clear()
        self._id_counter = 0
        self._build_identity_objects = {}
        self._collected_decorators = {"constraints": [], "directives": []}
        self._current_depth = 0  # Reset depth
        self._live_spec_cache = {}
        self._max_depth = default_max_depth()
        # Persist placeholder counters across builds when atom IDs are also
        # being persisted — otherwise every frame's "first new atom of type X"
        # gets index 0, collapsing distinct atoms onto the same TypeN label.
        if not self._preserve_object_ids:
            self._type_label_counters = {}
        self._as_type = as_type  # Store for use during walk

        # Extract annotations from as_type if provided
        if as_type is not None and self._collect_annotations:
            try:
                from .annotations import extract_spytial_annotations

                type_annotations = extract_spytial_annotations(as_type)
                if type_annotations:
                    self._collected_decorators["constraints"].extend(
                        type_annotations["constraints"]
                    )
                    self._collected_decorators["directives"].extend(
                        type_annotations["directives"]
                    )
            except Exception:
                pass

        # Capture the caller's namespace for variable name lookup
        # Call stack: user_code -> diagram/evaluate -> build_instance
        # We need to go back to user_code (2 frames back from build_instance)
        try:
            frame = inspect.currentframe()
            # Walk back through the frames to find the user's code
            # Frame 0: build_instance, Frame 1: diagram/evaluate, Frame 2: user code
            user_frame = frame
            for _ in range(2):  # Go back 2 frames
                if user_frame and user_frame.f_back:
                    user_frame = user_frame.f_back
                else:
                    break

            if user_frame and self._infer_variable_names:
                # Merge locals and globals from the user's frame
                self._caller_namespace = {**user_frame.f_globals, **user_frame.f_locals}
            else:
                self._caller_namespace = None
        except Exception:
            self._caller_namespace = None

        try:
            root_atom_id = self._walk(obj)
        except Exception as e:
            # Report the object by type, never by repr: the failures that reach
            # here are usually deep or cyclic structures, whose repr is a
            # screenful at best and can itself raise while formatting.
            raise type(e)(
                f"{e} (while building a data instance for a "
                f"{type(obj).__name__})"
            ).with_traceback(e.__traceback__) from None

        if root_atom_id is None:
            # Only the identity refusals apply at the root, so this is someone
            # handing the builder itself (or one of its collections) back to
            # build_instance. Walking that state while it accumulates cannot
            # terminate, so it is an error rather than an empty instance.
            raise ValueError(
                "Refusing to build a data instance of the active "
                "CnDDataInstanceBuilder or its internal state: the walk "
                "would ingest its own accumulating collections and never "
                "terminate."
            )

        # Cache the root so a later reify() call can reconstruct the same
        # object even when the graph is cyclic (topology alone can't pick the
        # root when every source also appears as a target).
        self._last_root_id = root_atom_id

        # Convert relations to include types (matching IRelation interface)
        relations = []
        for rel_id, (rel_name, tuples) in self._rels.items():
            # Deduplicate tuples — the walker may reach the same
            # (source, target) pair via multiple traversal paths
            # (e.g. forward pointers and back-pointers through a
            # shared sentinel whose parent was mutated).
            seen_tuple_keys: set = set()
            typed_tuples = []
            for atom_tuple in tuples:
                tuple_key = tuple(atom_tuple)
                if tuple_key in seen_tuple_keys:
                    continue
                seen_tuple_keys.add(tuple_key)
                # Handle all relations the same way (n-ary approach)
                atom_ids = atom_tuple
                atom_types = [self._get_atom_type(atom_id) for atom_id in atom_ids]
                typed_tuples.append(
                    {
                        "atoms": atom_ids,
                        "types": atom_types,
                    }
                )

            # Ragged relations have no single column signature in core.
            arities = {len(t["atoms"]) for t in typed_tuples}
            if len(arities) > 1:
                relation_types = []
            elif typed_tuples:
                relation_types = ["object"] * len(typed_tuples[0]["types"])
            else:
                relation_types = ["object", "object"]  # Default binary

            relations.append(
                {
                    "id": rel_id,
                    "name": rel_name,
                    "types": relation_types,
                    "tuples": typed_tuples,
                }
            )

        # Declared by a walked type but populated by no instance. Emitting the
        # relation empty keeps the instance faithful to the type's shape: a
        # field is schema, so `b` should be a relation that happens to hold
        # nothing rather than a name the datum has never heard of. Arity can't
        # be measured without a tuple, so these default to binary like the
        # empty case above.
        populated_names = {name for name, _ in self._rels.values()}
        for rel_name in self._declared_rels:
            if rel_name in populated_names:
                continue
            if rel_name in self._rels:
                raise ValueError(
                    f"Relation ID {rel_name!r} conflicts with declared relation "
                    f"{rel_name!r}"
                )
            relations.append(
                {
                    "id": rel_name,
                    "name": rel_name,
                    "types": ["object", "object"],
                    "tuples": [],
                }
            )

        # Deduplicate atoms by ID FIRST - if multiple atoms have the same ID, keep only the first
        # This is important for primitives where the same value may be referenced multiple times
        atoms_by_id = {}
        for atom in self._atoms:
            if atom["id"] not in atoms_by_id:
                atoms_by_id[atom["id"]] = atom

        deduplicated_atoms = list(atoms_by_id.values())

        # Build types from deduplicated atoms to avoid duplicate entries in type.atoms
        typs = self.build_types(deduplicated_atoms)

        # Strip internal type_hierarchy field before sending to core
        for atom in deduplicated_atoms:
            atom.pop("type_hierarchy", None)

        return {
            "atoms": deduplicated_atoms,
            "relations": relations,
            "types": typs,
            "rootId": root_atom_id,
        }

    def apply_label_persistence(self, instance: Dict) -> None:
        """Lock atom labels at first observation across builds.

        Mutates *instance* in place so that any atom whose ID was already
        labelled in a prior build keeps that earlier label, and any new atom's
        label is recorded for future builds.  Both the top-level ``atoms`` list
        and each ``types[*].atoms`` sub-list are rewritten so the data instance
        stays internally consistent.

        Used by :class:`SequenceRecorder` when its label strategy is ``"persist"``
        — the same atom ID across frames always renders with one label.
        """
        cache = self._persistent_atom_labels
        for atom in instance.get("atoms", []):
            aid = atom.get("id")
            if aid is None:
                continue
            cached = cache.get(aid)
            if cached is None:
                cache[aid] = atom["label"]
            else:
                atom["label"] = cached
        for type_def in instance.get("types", []):
            for atom in type_def.get("atoms", []):
                aid = atom.get("id")
                if aid is None:
                    continue
                cached = cache.get(aid)
                if cached is not None:
                    atom["label"] = cached

    def get_collected_decorators(self) -> Dict:
        """Get all decorators collected during the build process, deduplicated.

        During _walk(), the same class-level decorators are collected once per
        object instance of that class.  This deduplicates them so the final
        YAML spec contains each unique rule only once.
        """
        from .annotations import _deduplicate_entries

        return {
            "constraints": _deduplicate_entries(
                self._collected_decorators["constraints"]
            ),
            "directives": _deduplicate_entries(
                self._collected_decorators["directives"]
            ),
        }

    def _get_id(self, obj: Any) -> str:
        """Intern built-in scalar values and use object identity for instances."""
        # Exact types keep a scalar subclass or enum member from sharing an
        # atom with a built-in value that has the same text.
        cls = type(obj)
        if cls is str:
            # For strings, use quoted representation to distinguish from other IDs
            return f'"{obj}"'
        if cls is bytes:
            # bytes repr starts with b' so it cannot collide with quoted str IDs
            return repr(obj)
        # NaNs can be distinct dictionary keys despite having the same text.
        # Use object identity for them, including complex values with NaN parts.
        if (cls is float or cls is complex) and obj == obj:
            return str(obj)
        if (
            cls is int
            or cls is bool
            or obj is None
            or obj is NotImplemented
            or obj is Ellipsis
        ):
            return str(obj)

        oid = id(obj)

        if oid not in self._seen:
            # Check if object has a spytial ID for self-reference
            try:
                from .annotations import OBJECT_ID_ATTR, _OBJECT_ID_REGISTRY

                # First try to get ID from object directly
                if hasattr(obj, OBJECT_ID_ATTR):
                    spytial_id = getattr(obj, OBJECT_ID_ATTR)
                    self._seen[oid] = spytial_id
                    return spytial_id
                # Then check the identity-keyed global registry
                else:
                    spytial_id = _OBJECT_ID_REGISTRY.get(obj)
                    if spytial_id is not None:
                        self._seen[oid] = spytial_id
                        return spytial_id
            except ImportError:
                pass

            if self._identity_resolver is not None:
                identity_key = self._identity_resolver(obj)
                if identity_key is not None:
                    if not isinstance(identity_key, str):
                        raise TypeError(
                            "diagramSequence identity hook must return a string or None"
                        )

                    existing_oid = self._build_identity_objects.get(identity_key)
                    if existing_oid is not None and existing_oid != oid:
                        # A second distinct Python object claims the same conceptual
                        # identity (e.g. a live node and a snapshot copy of the same
                        # tree node, reached via back-pointers).  The identity resolver
                        # is the authoritative source of conceptual identity, so we
                        # alias this object to the already-registered canonical atom —
                        # both Python objects collapse to the same atom in this frame.
                        canonical_id = f"{self._identity_prefix}{identity_key}"
                        self._seen[oid] = canonical_id
                        return canonical_id

                    self._build_identity_objects[identity_key] = oid
                    self._seen[oid] = f"{self._identity_prefix}{identity_key}"
                    return self._seen[oid]

            if self._preserve_object_ids:
                if oid not in self._persistent_object_ids:
                    self._persistent_object_ids[oid] = (
                        f"n{self._persistent_id_counter}"
                    )
                    self._persistent_id_counter += 1
                self._seen[oid] = self._persistent_object_ids[oid]
                return self._seen[oid]

            # Fall back to simple ID generation for objects
            # (This will be handled in the remainder of the method below)
            self._seen[oid] = f"n{self._id_counter}"
            self._id_counter += 1
        return self._seen[oid]

    def _refuses_to_walk(self, obj: Any) -> bool:
        """True when the walk must not ingest *obj* (sidprasad/spytial#140).

        Two layers. Identity first: this builder and its accumulating
        collections mutate on every walked value, and iterating a list that
        grows under the loop never terminates — ``_seen`` can't help (each
        step mints new atoms, nothing repeats) and the depth guard never
        trips (it's a flat loop, not deep recursion). Then provenance: any
        other spytial-defined object (a recorder, another builder, …) is
        machinery, not data — its atoms would be meaningless even where the
        walk terminates. The root is exempt from the provenance test only:
        passing a spytial object to ``build_instance`` is an explicit request,
        but walking the active builder cannot work at any depth.
        """
        if obj is self:
            return True
        for live_state in (
            self._seen,
            self._atoms,
            self._rels,
            self._declared_rels,
            self._collected_decorators,
            self._type_label_counters,
            self._build_identity_objects,
            self._persistent_object_ids,
            self._persistent_atom_labels,
        ):
            if obj is live_state:
                return True
        return self._current_depth > 1 and _is_spytial_infrastructure(obj)

    def _walk(self, obj: Any, max_depth: Optional[int] = None) -> Optional[str]:
        """Walk an object using the appropriate provider.

        Returns the atom ID for *obj*, or ``None`` when the walk refuses it
        (spytial's own machinery — see :meth:`_refuses_to_walk`). On ``None``
        a relationalizer emits no relation for the value; any tuple that
        carries a ``None`` anyway is dropped centrally in this method.

        ``max_depth`` defaults to :func:`default_max_depth`, derived from the
        interpreter's recursion limit so this guard trips before CPython's.
        """
        if max_depth is None:
            max_depth = self._max_depth
        self._current_depth += 1
        if self._current_depth > max_depth:
            raise RecursionError(
                f"Object nests deeper than {max_depth} levels, the limit for "
                f"this interpreter (sys.getrecursionlimit() = "
                f"{sys.getrecursionlimit()}). Raise the recursion limit to "
                f"walk deeper."
            )

        if self._refuses_to_walk(obj):
            self._current_depth -= 1
            return None

        oid = id(obj)
        if oid in self._seen:
            self._current_depth -= 1
            return self._seen[oid]

        if self._collect_annotations:
            from .annotations import collect_decorators, SpecUnavailableError

            try:
                obj_decorators = collect_decorators(
                    obj, _spec_cache=self._live_spec_cache
                )
                self._collected_decorators["constraints"].extend(
                    obj_decorators["constraints"]
                )
                self._collected_decorators["directives"].extend(
                    obj_decorators["directives"]
                )
            except SpecUnavailableError:
                # Never silently draw with no rules after the user's applied
                # specification loses its support or all its candidates.
                raise
            except Exception:
                # Preserve the existing tolerance for ordinary annotation issues.
                pass

        # Find appropriate relationalizer
        relationalizer = RelationalizerRegistry.find_relationalizer(obj)
        if relationalizer is None:
            raise ValueError(f"No relationalizer found for object of type {type(obj)}")

        # Record the relation names this object's type declares before asking
        # for its contents, so a field no instance ever populates still reaches
        # the data instance (as an empty relation) instead of vanishing.
        try:
            for declared_name in relationalizer.declared_relations(obj):
                if declared_name not in self._declared_rels:
                    self._declared_rels.append(declared_name)
        except Exception:
            # A third-party relationalizer's schema hook must not be able to
            # fail a build that would otherwise succeed — same posture as
            # decorator collection above.
            pass

        # Get atoms and relations from relationalizer
        atoms_list, relations_list = relationalizer.relationalize(obj, self)

        # Convert to old format for compatibility with existing code
        atoms = [atom_obj.to_dict() for atom_obj in atoms_list]

        # Add full type hierarchy to each atom
        type_hierarchy = [cls.__name__ for cls in inspect.getmro(type(obj))]

        ## TODO: There's a bug here.
        primary_atom_id = None
        for i, atom in enumerate(atoms):
            # Only override type and hierarchy for the PRIMARY atom (the one representing this object)
            # Other atoms (like list elements) should keep their own types from the relationalizer
            if i == 0:  # Primary atom - represents the root object being walked
                if atom.get("type") == type(obj).__name__ or not atom.get("type"):
                    atom["type"] = type_hierarchy[0]  # Most specific type
                    atom["type_hierarchy"] = type_hierarchy
                else:
                    # Even if relationalizer provided a different type, add the hierarchy
                    atom["type_hierarchy"] = [atom["type"]] + type_hierarchy
                # Record the class's importable identity so reify() can rebuild
                # the REAL object (object.__new__ + setattr) rather than a
                # structural proxy. Only for non-builtins — primitives and
                # containers have dedicated reify paths. Survives build_instance
                # (only type_hierarchy is stripped); spytial-core ignores the
                # extra keys for visualization.
                obj_cls = type(obj)
                if obj_cls.__module__ != "builtins":
                    atom["__module__"] = obj_cls.__module__
                    atom["__qualname__"] = obj_cls.__qualname__
                primary_atom_id = atom["id"]
            else:
                # Secondary atoms (e.g., list elements) - keep their relationalizer-provided type
                # Don't override with the container's type hierarchy
                if not atom.get("type_hierarchy"):
                    atom["type_hierarchy"] = [atom.get("type", "object")]

            # Add atom to our collection
            self._atoms.append(atom)

        # Process relations - handle tuples of arbitrary length
        for rel in relations_list:
            rel_name = rel.name
            rel_id = rel.id if rel.id is not None else rel_name
            atom_ids = list(rel.atoms)
            # A None means the walk refused that value (spytial machinery).
            # Built-in relationalizers skip these tuples themselves; dropping
            # the stragglers here keeps third-party relationalizers that
            # don't check the walker's return safe too.
            if any(atom_id is None for atom_id in atom_ids):
                continue
            if rel_id in self._rels and self._rels[rel_id][0] != rel_name:
                raise ValueError(
                    f"Relation ID {rel_id!r} has conflicting names: "
                    f"{self._rels[rel_id][0]!r} and {rel_name!r}"
                )
            self._rels.setdefault(rel_id, (rel_name, []))[1].append(atom_ids)

        # Decrement depth after processing
        self._current_depth -= 1

        # Return the ID of the primary atom
        return primary_atom_id

    def __call__(self, obj: Any) -> Optional[str]:
        """Allow the builder to be called as a function for recursive walking.

        ``None`` means the walk refused the object — emit no relation for it.
        """
        return self._walk(obj)

    def _get_atom_type(self, atom_id: str) -> str:
        """Get the type of an atom by its ID."""
        for atom in self._atoms:
            if atom["id"] == atom_id:
                return atom["type"]
        return "object"  # Default fallback

    def build_types(self, atoms: List[Dict]) -> List[Dict]:
        """
        Build the `types` field for the data instance.

        Args:
            atoms: List of atoms, each containing a "type" field with the most specific type.

        Returns:
            List of type definitions, each matching the desired format.
        """
        type_map = {}

        BUILTINTYPES = {
            "int",
            "float",
            "complex",
            "str",
            "bytes",
            "bytearray",
            "bool",
            "NoneType",
            "NotImplementedType",
            "ellipsis",
            "range",
            "function",
            "module",
            "type",
            "object",
        }

        # Iterate over all atoms to populate the type map
        for atom in atoms:
            most_specific_type = atom["type"]  # The most specific type as a string
            if most_specific_type not in type_map:
                type_hierarchy = atom.get("type_hierarchy", [most_specific_type])

                # Initialize the type entry
                type_map[most_specific_type] = {
                    "id": most_specific_type,
                    "types": type_hierarchy,  # Full type hierarchy
                    "atoms": [],  # List of atoms of this type
                    "isBuiltin": most_specific_type in BUILTINTYPES,
                }
            # Add the full atom details to the "atoms" list
            type_map[most_specific_type]["atoms"].append(
                {"id": atom["id"], "type": atom["type"], "label": atom["label"]}
            )

        # Convert the type_map dictionary to a list of its values
        return list(type_map.values())

    def reify(self, data_instance: Dict, root_id: Optional[str] = None) -> Any:
        """
        Reconstruct Python objects from a Spytial-Core data instance.

        This method reverses the build_instance operation, converting atoms and relations
        back into Python objects.

        Args:
            data_instance: Dictionary containing 'atoms', 'relations', and optionally
                'rootId' as returned by build_instance().
            root_id: Optional atom id to use as the reconstruction root. Overrides any
                'rootId' present in data_instance. When neither is provided the root is
                inferred from the relation topology.

        Returns:
            The reconstructed Python object corresponding to the root atom

        Raises:
            ValueError: If the data instance is malformed or cannot be reconstructed
        """
        if not isinstance(data_instance, dict):
            raise ValueError("data_instance must be a dictionary")

        required_keys = {"atoms", "relations"}
        if not all(key in data_instance for key in required_keys):
            raise ValueError(f"data_instance must contain keys: {required_keys}")

        atoms = data_instance["atoms"]
        relations = data_instance["relations"]

        if not atoms:
            raise ValueError("data_instance must contain at least one atom")

        # Build maps for efficient lookup
        atom_map = {atom["id"]: atom for atom in atoms}

        # Two views of the relations keyed by source atom:
        #   relation_map   — flat concatenation of every target across tuples.
        #                    Kept for backwards compatibility with user-supplied
        #                    custom reifiers registered via register_reifier().
        #   relation_tuples — preserves the target tuple structure, which is
        #                    required to reconstruct n-ary relations (notably
        #                    the ternary ``kv`` used for dicts).
        relation_map: Dict[str, Dict[str, List[str]]] = {}
        relation_tuples: Dict[str, Dict[str, List[List[str]]]] = {}
        scalar_value_tuples: Dict[str, List[List[str]]] = {}
        for relation in relations:
            rel_name = relation["name"]
            is_scalar_value = relation.get("id") == SCALAR_VALUE_RELATION_ID
            for tuple_info in relation["tuples"]:
                source_id = tuple_info["atoms"][0]
                target_ids = tuple_info["atoms"][1:]
                if is_scalar_value:
                    scalar_value_tuples.setdefault(source_id, []).append(target_ids)

                if source_id not in relation_map:
                    relation_map[source_id] = {}
                    relation_tuples[source_id] = {}
                if rel_name not in relation_map[source_id]:
                    relation_map[source_id][rel_name] = []
                    relation_tuples[source_id][rel_name] = []
                relation_map[source_id][rel_name].extend(target_ids)
                relation_tuples[source_id][rel_name].append(list(target_ids))

        # Memoize reconstructed objects. For mutable containers we register an
        # empty placeholder *before* recursing into their children so that any
        # self- or back-reference resolves to the same object — this is what
        # makes cyclic structures (self-loops, A↔B, A→B→C→A) reifiable.
        reconstructed: Dict[str, Any] = {}

        def reify_atom(atom_id: str) -> Any:
            if atom_id in reconstructed:
                return reconstructed[atom_id]

            if atom_id not in atom_map:
                raise ValueError(f"Atom {atom_id} not found in atom_map")

            atom = atom_map[atom_id]
            atom_type = atom["type"]
            atom_label = atom["label"]
            scalar_tuples = scalar_value_tuples.get(atom_id)

            if scalar_tuples is None and atom_type in {
                "str",
                "int",
                "float",
                "complex",
                "bool",
                "NoneType",
                "bytes",
                "bytearray",
                "NotImplementedType",
                "ellipsis",
            }:
                obj = self._reify_primitive(atom_type, atom_label)
                reconstructed[atom_id] = obj
                return obj

            # Reference atoms: named singletons recorded by importable
            # identity (functions, classes, modules). Return the very object
            # the name resolves to — reference semantics, not reconstruction.
            ref_import = atom.get("__ref_import__")
            if isinstance(ref_import, str):
                try:
                    obj = importlib.import_module(ref_import)
                    reconstructed[atom_id] = obj
                    return obj
                except Exception:
                    pass  # unimportable — fall through to generic handling
            ref_qualname = atom.get("__ref_qualname__")
            if isinstance(ref_qualname, str):
                obj = _resolve_named(atom.get("__ref_module__"), ref_qualname)
                if obj is not None:
                    reconstructed[atom_id] = obj
                    return obj

            relations_for_atom = relation_map.get(atom_id, {})

            def register(placeholder: Any) -> Any:
                reconstructed[atom_id] = placeholder
                return placeholder

            if atom_type in self._custom_reifiers:
                obj = _invoke_custom_reifier(
                    self._custom_reifiers[atom_type],
                    atom,
                    relations_for_atom,
                    reify_atom,
                    register,
                )
            elif scalar_tuples is not None:
                value = self._reify_scalar_value(scalar_tuples, atom_map)
                obj = self._reify_generic_object(
                    atom, relations_for_atom, reify_atom, register, scalar_value=value
                )
            elif atom_type == "dict":
                obj = self._reify_dict(
                    atom_id,
                    relation_tuples.get(atom_id, {}),
                    reify_atom,
                    register,
                )
            elif atom_type == "list":
                obj = self._reify_list(
                    atom_id,
                    relation_tuples.get(atom_id, {}),
                    reify_atom,
                    register,
                )
            elif atom_type == "tuple":
                obj = self._reify_tuple(
                    atom_id, relations_for_atom, reify_atom, reconstructed
                )
            elif atom_type in ("set", "frozenset"):
                obj = self._reify_set(
                    atom_id,
                    relations_for_atom,
                    reify_atom,
                    register,
                    frozen=(atom_type == "frozenset"),
                )
            elif atom_type == "range":
                obj = self._reify_range(relations_for_atom, reify_atom)
            elif atom_type == "slice" and atom.get("__module__") in (None, "builtins"):
                obj = self._reify_slice(relations_for_atom, reify_atom)
                # A mutable parameter may have closed a cycle through this slice.
                obj = reconstructed.get(atom_id, obj)
            else:
                obj = self._reify_generic_object(
                    atom, relations_for_atom, reify_atom, register
                )

            # Register the final value. For reifiers that already registered a
            # mutable placeholder this is effectively a no-op (same object);
            # for immutable values it installs the result.
            reconstructed[atom_id] = obj
            return obj

        root_atom_id = self._resolve_root_id(data_instance, atoms, relations, root_id)
        return reify_atom(root_atom_id)

    def replit(self, data_instance: Dict, root_id: Optional[str] = None) -> str:
        """Reproduce the host REPL's output for a data instance.

        Equivalent to ``repr(self.reify(data_instance, root_id))``. Agreement
        with the original value's repr depends on reconstruction support and
        that repr's dependence on identity or iteration order. Proxies render
        as ``TypeName(field=value)``; a cyclic proxy can raise RecursionError.
        """
        return repr(self.reify(data_instance, root_id))

    def _resolve_root_id(
        self,
        data_instance: Dict,
        atoms: List[Dict],
        relations: List[Dict],
        explicit_root_id: Optional[str],
    ) -> str:
        """Pick the atom id to start reification from.

        Precedence:
          1. Explicit ``root_id`` argument to reify().
          2. ``rootId`` field in the data instance (written by build_instance).
          3. Topology — prefer sources that are never targets; then sources that
             are only ever their own target (self-loops); else fall back to the
             last atom.
        """
        known_ids = {atom["id"] for atom in atoms}

        if explicit_root_id is not None and explicit_root_id in known_ids:
            return explicit_root_id

        stored_root = data_instance.get("rootId")
        if isinstance(stored_root, str) and stored_root in known_ids:
            return stored_root

        if not relations:
            return atoms[-1]["id"]

        source_atoms: set = set()
        # Targets from another atom (i.e. non-self-loop targets). Self-loops
        # should not disqualify an atom from being a root.
        non_self_targets: set = set()
        all_targets: set = set()

        for relation in relations:
            for tuple_info in relation["tuples"]:
                atom_ids = tuple_info["atoms"]
                src = atom_ids[0]
                source_atoms.add(src)
                for tgt in atom_ids[1:]:
                    all_targets.add(tgt)
                    if tgt != src:
                        non_self_targets.add(tgt)

        root_candidates = source_atoms - all_targets
        if root_candidates:
            return next(iter(root_candidates))

        root_candidates = source_atoms - non_self_targets
        if root_candidates:
            return next(iter(root_candidates))

        return atoms[-1]["id"]

    def _reify_primitive(self, atom_type: str, atom_label: str) -> Any:
        """Reconstruct a primitive value from its type and label."""
        if atom_type == "str":
            return atom_label
        elif atom_type == "int":
            return int(atom_label)
        elif atom_type == "float":
            return float(atom_label)
        elif atom_type == "bool":
            return atom_label.lower() == "true"
        elif atom_type == "NoneType":
            return None
        elif atom_type == "complex":
            # complex() parses its own str form, including inf/nan components
            return complex(atom_label)
        elif atom_type == "bytes":
            # The label is the b'...' literal emitted by PrimitiveRelationalizer
            return ast.literal_eval(atom_label)
        elif atom_type == "bytearray":
            return bytearray(ast.literal_eval(atom_label))
        elif atom_type == "NotImplementedType":
            return NotImplemented
        elif atom_type == "ellipsis":
            return Ellipsis
        else:
            raise ValueError(f"Unknown primitive type: {atom_type}")

    def _reify_dict(
        self, atom_id: str, relation_tuples: Dict, reify_atom, register
    ) -> dict:
        """Reconstruct a dictionary from its relations.

        Expects ``relation_tuples`` (source-grouped, tuple-preserving) because
        DictRelationalizer emits a ternary ``kv(dict, key, value)`` relation.
        Registers the empty dict before recursing so self- or back-references
        to this dict see the same object.
        """
        result: dict = {}
        register(result)

        kv_tuples = relation_tuples.get("kv", [])
        for targets in kv_tuples:
            if len(targets) < 2:
                continue
            key = reify_atom(targets[0])
            value = reify_atom(targets[1])
            try:
                result[key] = value
            except TypeError:
                # Unhashable key (e.g. a mutable object that the build side
                # allowed through a synthetic key atom). Fall back to string.
                result[str(key)] = value

        # Back-compat path: earlier versions emitted per-key binary relations
        # where the relation name itself was the dict key. Handle any leftover
        # relations of that shape so older data instances still reify.
        for rel_name, tuples in relation_tuples.items():
            if rel_name == "kv":
                continue
            for targets in tuples:
                if not targets:
                    continue
                result[rel_name] = reify_atom(targets[0])
        return result

    def _reify_list(
        self, atom_id: str, relation_tuples: Dict, reify_atom, register
    ) -> list:
        """Reconstruct a list from its relations.

        Expects ``relation_tuples`` (tuple-preserving) because ListRelationalizer
        emits a ternary ``idx(list, index_atom, value_atom)``. Registers the
        empty list before recursing so self-references resolve to the same
        object, then populates in place.
        """
        result: list = []
        register(result)

        indexed_items = []
        for targets in relation_tuples.get("idx", []):
            if len(targets) < 2:
                continue
            index_value = reify_atom(targets[0])
            try:
                index = int(index_value)
            except (TypeError, ValueError):
                continue
            indexed_items.append((index, reify_atom(targets[1])))

        indexed_items.sort(key=lambda x: x[0])
        # Populate in place so the already-registered list instance is the one
        # filled — preserves identity for back-references that resolved mid-flight.
        result.extend(item[1] for item in indexed_items)
        return result

    def _reify_tuple(
        self, atom_id: str, relations: Dict, reify_atom, reconstructed: Dict[str, Any]
    ) -> tuple:
        """Reconstruct a tuple from its relations.

        TupleRelationalizer emits one binary relation per index named
        ``t0``, ``t1``, … A recursive visit can complete the tuple while the
        first visit is still resolving its items.
        """
        indexed_items = []
        for rel_name, target_ids in relations.items():
            if not rel_name.startswith("t"):
                continue
            try:
                index = int(rel_name[1:])
            except ValueError:
                continue
            for target_id in target_ids:
                indexed_items.append((index, reify_atom(target_id)))
        if atom_id in reconstructed:
            return reconstructed[atom_id]
        indexed_items.sort(key=lambda x: x[0])
        return tuple(item[1] for item in indexed_items)

    def _reify_set(
        self, atom_id: str, relations: Dict, reify_atom, register, frozen: bool = False
    ):
        """Reconstruct a ``set`` (or ``frozenset`` when ``frozen``) from relations.

        A mutable ``set`` is registered empty *before* recursing, so a member
        that refers back to the set resolves to the same object. A ``frozenset``
        is immutable: it can't be created empty and filled, so its members must
        exist before it does and there is no placeholder to register — build the
        members first, then freeze. Sharing of one frozenset across the graph is
        still handled by ``reify_atom``'s post-build memoization.

        Limitation: a cycle routed *back through a member* (a hashable object in
        the frozenset that references the frozenset) can't preserve object
        identity when the frozenset is reconstructed before that member — the
        member is built first, so its back-reference rebuilds a second, equal
        frozenset. This mirrors ``copy.deepcopy`` (only ``pickle``'s deferred
        protocol keeps identity here); the rebuilt frozensets are still ``==``.
        Entering instead via the referencing member registers it first, so that
        path does close the cycle on one object.
        """
        contains = relations.get("contains", [])
        if frozen:
            return frozenset(reify_atom(target_id) for target_id in contains)
        result: set = set()
        register(result)
        for target_id in contains:
            result.add(reify_atom(target_id))
        return result

    def _reify_range(self, relations: Dict, reify_atom) -> range:
        """Reconstruct a range from its ``start``/``stop``/``step`` relations.

        Matches both RangeRelationalizer's output and the relation names the
        generic-object capture produced before it existed, so older data
        instances reify identically.
        """

        def part(name: str, default: int) -> int:
            targets = relations.get(name, [])
            if not targets:
                return default
            value = reify_atom(targets[0])
            return value if isinstance(value, int) else default

        step = part("step", 1)
        return range(part("start", 0), part("stop", 0), step if step != 0 else 1)

    def _reify_slice(self, relations: Dict, reify_atom) -> slice:
        """Build a slice from its three captured parameters."""
        parts = []
        for name in ("start", "stop", "step"):
            targets = relations.get(name)
            parts.append(reify_atom(targets[0]) if targets else None)
        return slice(*parts)

    def _reify_scalar_value(self, tuples: List[List[str]], atom_map: Dict) -> Any:
        """Decode the built-in scalar at the other end of a value relation."""
        if len(tuples) != 1 or len(tuples[0]) != 1:
            raise ValueError("A scalar subclass must have exactly one value target")
        atom = atom_map.get(tuples[0][0])
        if (
            atom is None
            or atom["type"] not in ("int", "str")
            or "__module__" in atom
            or not isinstance(atom.get("label"), str)
        ):
            raise ValueError("A scalar subclass value must refer to a built-in int or str atom")
        return self._reify_primitive(atom["type"], atom["label"])

    def _reify_generic_object(
        self, atom: Dict, relations: Dict, reify_atom, register, scalar_value=None
    ) -> Any:
        """Reconstruct an object from its atom and relations.

        Prefers rebuilding the **real** instance: when the atom carries the
        class's importable identity (``__module__`` + ``__qualname__``, recorded
        by _walk for non-builtins) and that class resolves, allocate it with
        ``object.__new__`` or its scalar base allocator and populate fields directly.
        This yields a genuine ``cls`` instance, so ``repr`` runs the real
        ``__repr__`` and ``isinstance`` holds; registering the empty instance
        *before* recursing keeps self-loops and back-pointers intact.

        Falls back to a structural attribute-bag proxy when the class can't be
        resolved (closure/dynamic class, module not importable) or can't be
        allocated from the recorded data. The proxy preserves attributes and cycles
        but reprs as ``TypeName(field=value)``.
        """
        atom_type = atom["type"]

        def _populate(obj: Any) -> Any:
            for rel_name, target_ids in relations.items():
                if len(target_ids) == 1:
                    value = reify_atom(target_ids[0])
                else:
                    value = [reify_atom(tid) for tid in target_ids]
                try:
                    object.__setattr__(obj, rel_name, value)
                except Exception:
                    # Skip on any setattr failure and keep the real instance.
                    # The relationalizer records public @property values, so
                    # writing them back here routes through the descriptor's
                    # setter; besides __slots__ gaps and read-only attributes
                    # (AttributeError/TypeError), a validated setter may reject
                    # the restored value with ValueError or similar. Best-effort,
                    # like the rest of generic reconstruction: a single rejected
                    # field must not abort rebuilding the object.
                    pass
            return obj

        # Preferred path: rebuild the genuine class instance.
        cls = _resolve_class(atom.get("__module__"), atom.get("__qualname__"))
        if cls is not None and issubclass(cls, enum.Enum):
            # An enum member reaching here means its verified __ref_qualname__
            # was absent, so the name did not lead back to the member at
            # capture time (a rebound enum class is the usual cause). Looking
            # the label up on whatever this name resolves to now would hand
            # back a same-named member of a different enum, which is precisely
            # the substitution the verification exists to prevent. Proxy instead.
            cls = None
        if cls is not None:
            try:
                if scalar_value is None:
                    obj = object.__new__(cls)
                else:
                    base = type(scalar_value)
                    obj = base.__new__(cls, scalar_value) if cls is not base else None
            except TypeError:
                obj = None  # custom/unsafe __new__ — fall back to the proxy
            if obj is not None:
                register(obj)
                if scalar_value is not None:
                    return obj
                return _populate(obj)

        # Fallback: structural attribute-bag proxy.
        class ReconstructedObject:
            # Defined in a spytial module but standing in for the user's own
            # object — re-walking a reified graph must treat it as data, not
            # trip the infrastructure refusal. (_WALK_AS_DATA_ATTR; a dunder,
            # so the walk's attribute filter never surfaces it as an edge.)
            __spytial_walk_as_data__ = True

            def __init__(self):
                pass

            def __repr__(self):
                attrs = [f"{k}={v!r}" for k, v in self.__dict__.items()]
                return f"{atom_type}({', '.join(attrs)})"

        obj = ReconstructedObject()
        obj.__class__.__name__ = atom_type
        register(obj)
        return _populate(obj)

    def can_reify(self, data_instance: Dict) -> bool:
        """
        Check if a data instance can be reified.

        Args:
            data_instance: Dictionary to check

        Returns:
            True if the data instance appears to be valid for reification
        """
        try:
            if not isinstance(data_instance, dict):
                return False

            required_keys = {"atoms", "relations"}
            if not all(key in data_instance for key in required_keys):
                return False

            atoms = data_instance["atoms"]
            if not atoms or not isinstance(atoms, list):
                return False

            # Check if all atoms have required fields
            for atom in atoms:
                if not isinstance(atom, dict):
                    return False
                if not all(key in atom for key in ["id", "type", "label"]):
                    return False

            return True

        except Exception:
            return False

    def register_reifier(
        self, type_name: str, reifier_func: Callable[..., Any]
    ) -> None:
        """
        Register a custom reifier function for a specific type.

        This provides an extensibility mechanism for complex reconstruction scenarios.

        Args:
            type_name: The atom type name to handle (e.g., "MyCustomClass")
            reifier_func: Function with signature (atom, relations, reify_atom) -> object
                         where:
                         - atom: Dict containing atom information (id, type, label, etc.)
                         - relations: Dict mapping relation names to lists of target atom IDs
                         - reify_atom: Function to recursively reify other atoms by ID

        Example:
            def custom_reifier(atom, relations, reify_atom):
                # Custom reconstruction logic
                obj = MyCustomClass()
                for rel_name, target_ids in relations.items():
                    setattr(obj, rel_name, [reify_atom(tid) for tid in target_ids])
                return obj

            builder.register_reifier("MyCustomClass", custom_reifier)
        """
        self._custom_reifiers[type_name] = reifier_func

    def unregister_reifier(self, type_name: str):
        """
        Remove a custom reifier for a specific type.

        Args:
            type_name: The atom type name to remove the reifier for
        """
        self._custom_reifiers.pop(type_name, None)

    def list_reifiers(self) -> List[str]:
        """
        List all registered custom reifier type names.

        Returns:
            List of type names that have custom reifiers registered
        """
        return list(self._custom_reifiers.keys())


# ---------------------------------------------------------------------------
# Top-level convenience functions — the inverse of build_instance / diagram
# ---------------------------------------------------------------------------


def reify(data_instance: Dict, root_id: Optional[str] = None) -> Any:
    """Reconstruct a Python object from a Spytial data instance.

    Rebuild the object named by the instance's root (or ``root_id``).
    Supports built-in values, resolvable references, and class instances with
    reconstructible state. Unsupported types can return attribute proxies or
    incomplete instances. Shared references and many mutable cycles survive;
    cycles through immutable containers can lose identity. This is not a
    lossless inverse for every Python value. For dataclass instances whose
    fields an editor may have stripped, :func:`spytial.edit` registers reifiers
    that apply declared field defaults before restoring recorded values.
    """
    return CnDDataInstanceBuilder().reify(data_instance, root_id=root_id)


def replit(data_instance: Dict, root_id: Optional[str] = None) -> str:
    """Return ``repr()`` of the object :func:`reify` would reconstruct.

    Reproduces the host REPL's echo for a data instance.
    """
    return CnDDataInstanceBuilder().replit(data_instance, root_id=root_id)


# Import built-in relationalizers to ensure they get registered
# This import needs to happen after the registry is defined
from . import domain_relationalizers  # noqa: E402

# Register the built-in relationalizers
domain_relationalizers.register_builtin_relationalizers(RelationalizerRegistry)
