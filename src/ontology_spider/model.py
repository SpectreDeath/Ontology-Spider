"""Core ontology model types, canonical schema vocabulary, and in-memory store."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

# Canonical built-in schema relation vocabulary
INSTANCE_OF = "instance_of"
SUBCLASS_OF = "subclass_of"
DOMAIN = "domain"
RANGE = "range"
DISJOINT_WITH = "disjoint_with"
ACYCLIC = "acyclic"

BUILTIN_SCHEMA_PREDICATES = frozenset({
    INSTANCE_OF,
    SUBCLASS_OF,
    DOMAIN,
    RANGE,
    DISJOINT_WITH,
    ACYCLIC,
})

DEFAULT_CURATED_ATTRS: tuple[str, ...] = (
    "description",
    "owner",
    "certified",
    "intent",
    "business_term",
)


def _is_non_empty_curated(value: Any) -> bool:
    """Return True when a curated attribute value carries meaningful content."""
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set, frozenset)):
        return len(value) > 0
    return True


def normalize_attr_scalar(value: Any) -> str:
    """Normalize attribute scalars consistently across Python, .dialog, and Prolog."""
    if isinstance(value, bool):
        return "true" if value else "false"
    s = str(value)
    low = s.lower()
    if low in ("true", "false"):
        return low
    return s


def attr_values_equal(stored_val: Any, query_val: Any) -> bool:
    """Compare stored and queried attribute values with bool/'true'/'True' parity."""
    if stored_val is None or query_val is None:
        return False
    return normalize_attr_scalar(stored_val) == normalize_attr_scalar(query_val)


@dataclass(frozen=True)
class Entity:
    """An entity (class, instance, or property) in the ontology."""
    id: str
    name: str = ""
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        attrs = dict(self.attributes)
        object.__setattr__(self, "attributes", MappingProxyType(attrs))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "attributes": dict(self.attributes),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Entity:
        return cls(
            id=data["id"],
            name=data.get("name", ""),
            attributes=dict(data.get("attributes", {})),
        )


@dataclass(frozen=True)
class Relation:
    """A semantic triple (subject, predicate, object)."""
    subject: str
    predicate: str
    object: str

    def to_dict(self) -> dict[str, str]:
        return {
            "subject": self.subject,
            "predicate": self.predicate,
            "object": self.object,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Relation:
        return cls(
            subject=str(data["subject"]),
            predicate=str(data["predicate"]),
            object=str(data["object"]),
        )


@dataclass(frozen=True)
class Provenance:
    """Audit and origin metadata for an assertion."""
    source: str
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    turn_id: str | None = None
    parent_turn_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "timestamp": self.timestamp,
            "turn_id": self.turn_id,
            "parent_turn_ids": list(self.parent_turn_ids),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Provenance:
        return cls(
            source=data.get("source", "unknown"),
            timestamp=data.get(
                "timestamp", datetime.now(timezone.utc).isoformat()
            ),
            turn_id=data.get("turn_id"),
            parent_turn_ids=tuple(data.get("parent_turn_ids", [])),
        )


@dataclass(frozen=True)
class Assertion:
    """A verified triple with deterministic identity, provenance, and attributes."""
    assertion_id: str
    relation: Relation
    provenance: Provenance
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        attrs = dict(self.attributes)
        object.__setattr__(self, "attributes", MappingProxyType(attrs))

    def to_dict(self) -> dict[str, Any]:
        return {
            "assertion_id": self.assertion_id,
            "relation": self.relation.to_dict(),
            "provenance": self.provenance.to_dict(),
            "attributes": dict(self.attributes),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Assertion:
        return cls(
            assertion_id=data["assertion_id"],
            relation=Relation.from_dict(data["relation"]),
            provenance=Provenance.from_dict(data.get("provenance", {})),
            attributes=dict(data.get("attributes", {})),
        )


def generate_assertion_id(relation: Relation, source: str, turn_id: str | None = None) -> str:
    """Generate a deterministic assertion identifier."""
    raw = f"{relation.subject}|{relation.predicate}|{relation.object}|{source}|{turn_id or ''}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"asrt_{digest}"


class OntologyModel:
    """In-memory store for entities and assertions with index-accelerated querying."""

    def __init__(self, uri: str = "urn:ontology:root") -> None:
        self.uri = uri
        self._uuid: str = uuid.uuid4().hex
        self._entities: dict[str, Entity] = {}
        self._assertions: dict[str, Assertion] = {}
        self._version: int = 0

        # Indices (dict[str, None] preserves exact insertion order)
        self._by_subject: dict[str, dict[str, None]] = {}
        self._by_predicate: dict[str, dict[str, None]] = {}
        self._by_object: dict[str, dict[str, None]] = {}
        self._by_pred_subj: dict[tuple[str, str], dict[str, None]] = {}
        self._by_pred_obj: dict[tuple[str, str], dict[str, None]] = {}
        self._by_turn: dict[str, dict[str, None]] = {}

    @property
    def uuid(self) -> str:
        return self._uuid

    @property
    def version(self) -> int:
        return self._version

    @property
    def entities(self) -> Mapping[str, Entity]:
        return MappingProxyType(self._entities)

    @property
    def assertions(self) -> Mapping[str, Assertion]:
        return MappingProxyType(self._assertions)

    def iter_entities(self) -> Any:
        return self._entities.values()

    def iter_assertions(self) -> Any:
        return self._assertions.values()

    def get_outgoing(self, subject: str, predicate: str | None = None) -> list[Assertion]:
        """Fast lookup of outgoing assertions from subject."""
        aids = self._by_subject.get(subject)
        if not aids:
            return []
        if predicate is None:
            return [self._assertions[aid] for aid in aids if aid in self._assertions]
        return [
            self._assertions[aid]
            for aid in aids
            if aid in self._assertions and self._assertions[aid].relation.predicate == predicate
        ]

    def get_incoming(self, object: str, predicate: str | None = None) -> list[Assertion]:
        """Fast lookup of incoming assertions to object."""
        aids = self._by_object.get(object)
        if not aids:
            return []
        if predicate is None:
            return [self._assertions[aid] for aid in aids if aid in self._assertions]
        return [
            self._assertions[aid]
            for aid in aids
            if aid in self._assertions and self._assertions[aid].relation.predicate == predicate
        ]

    def add_entity(self, entity: Entity) -> None:
        """Register or update an entity."""
        self._entities[entity.id] = entity
        self._version += 1

    def upsert_entity(
        self,
        id: str,
        name: str | None = None,
        attributes: Mapping[str, Any] | None = None,
        **attrs: Any,
    ) -> Entity:
        """Add or update an entity immutably, merging attributes and bumping version."""
        existing = self._entities.get(id)
        merged_attrs: dict[str, Any] = {}
        resolved_name = ""

        if existing:
            merged_attrs.update(existing.attributes)
            resolved_name = existing.name

        if attributes:
            merged_attrs.update(attributes)
        if attrs:
            merged_attrs.update(attrs)

        if name is not None:
            resolved_name = name

        new_entity = Entity(id=id, name=resolved_name, attributes=merged_attrs)
        self._entities[id] = new_entity
        self._version += 1
        return new_entity

    def get_entity(self, entity_id: str) -> Entity | None:
        return self._entities.get(entity_id)

    def add_assertion(
        self,
        relation: Relation,
        provenance: Provenance,
        assertion_id: str | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> Assertion:
        """Add a triple assertion and update query indices."""
        # Ensure subject and object entities exist in the entity table
        if relation.subject not in self._entities:
            self.add_entity(Entity(id=relation.subject))
        if relation.object not in self._entities:
            self.add_entity(Entity(id=relation.object))

        aid = assertion_id or generate_assertion_id(
            relation, provenance.source, provenance.turn_id
        )
        asrt = Assertion(
            assertion_id=aid,
            relation=relation,
            provenance=provenance,
            attributes=dict(attributes or {}),
        )
        self._assertions[aid] = asrt

        # Indexing (dict[str, None] preserves exact insertion order)
        self._by_subject.setdefault(relation.subject, {})[aid] = None
        self._by_predicate.setdefault(relation.predicate, {})[aid] = None
        self._by_object.setdefault(relation.object, {})[aid] = None
        self._by_pred_subj.setdefault((relation.predicate, relation.subject), {})[aid] = None
        self._by_pred_obj.setdefault((relation.predicate, relation.object), {})[aid] = None
        if provenance.turn_id:
            self._by_turn.setdefault(provenance.turn_id, {})[aid] = None

        self._version += 1
        return asrt

    def retract_assertion(self, assertion_id: str) -> Assertion | None:
        """Retract an assertion by ID and clean indices."""
        asrt = self._assertions.pop(assertion_id, None)
        if not asrt:
            return None

        self._version += 1
        rel = asrt.relation
        if rel.subject in self._by_subject:
            self._by_subject[rel.subject].pop(assertion_id, None)
        if rel.predicate in self._by_predicate:
            self._by_predicate[rel.predicate].pop(assertion_id, None)
        if rel.object in self._by_object:
            self._by_object[rel.object].pop(assertion_id, None)
        if (rel.predicate, rel.subject) in self._by_pred_subj:
            self._by_pred_subj[(rel.predicate, rel.subject)].pop(assertion_id, None)
        if (rel.predicate, rel.object) in self._by_pred_obj:
            self._by_pred_obj[(rel.predicate, rel.object)].pop(assertion_id, None)
        if asrt.provenance.turn_id and asrt.provenance.turn_id in self._by_turn:
            self._by_turn[asrt.provenance.turn_id].pop(assertion_id, None)

        return asrt

    def retract_by_turn_id(self, turn_id: str) -> list[Assertion]:
        """Retract all assertions produced during a given dialog turn."""
        aids = list(self._by_turn.get(turn_id, {}).keys())
        retracted = []
        for aid in aids:
            res = self.retract_assertion(aid)
            if res:
                retracted.append(res)
        return retracted

    def query(
        self,
        subject: str | None = None,
        predicate: str | None = None,
        object: str | None = None,
    ) -> list[Assertion]:
        """Query assertions matching the triple pattern in deterministic insertion order."""
        if subject is not None and predicate is not None and object is None:
            aids = self._by_pred_subj.get((predicate, subject), {})
            return [self._assertions[aid] for aid in aids if aid in self._assertions]
        if object is not None and predicate is not None and subject is None:
            aids = self._by_pred_obj.get((predicate, object), {})
            return [self._assertions[aid] for aid in aids if aid in self._assertions]
        if subject is not None and predicate is None and object is None:
            aids = self._by_subject.get(subject, {})
            return [self._assertions[aid] for aid in aids if aid in self._assertions]
        if predicate is not None and subject is None and object is None:
            aids = self._by_predicate.get(predicate, {})
            return [self._assertions[aid] for aid in aids if aid in self._assertions]
        if object is not None and subject is None and predicate is None:
            aids = self._by_object.get(object, {})
            return [self._assertions[aid] for aid in aids if aid in self._assertions]

        candidates: dict[str, None] | None = None

        if subject is not None:
            candidates = dict(self._by_subject.get(subject, {}))
        if predicate is not None:
            pred_dict = self._by_predicate.get(predicate, {})
            if candidates is None:
                candidates = dict(pred_dict)
            else:
                candidates = {aid: None for aid in candidates if aid in pred_dict}
        if object is not None:
            obj_dict = self._by_object.get(object, {})
            if candidates is None:
                candidates = dict(obj_dict)
            else:
                candidates = {aid: None for aid in candidates if aid in obj_dict}

        if candidates is None:
            return list(self._assertions.values())

        return [self._assertions[aid] for aid in candidates if aid in self._assertions]

    def to_dict(self) -> dict[str, Any]:
        """Serialize model to a standard dictionary."""
        return {
            "uri": self.uri,
            "entities": [e.to_dict() for e in self._entities.values()],
            "assertions": [a.to_dict() for a in self._assertions.values()],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OntologyModel:
        """Deserialize model from a standard dictionary."""
        model = cls(uri=data.get("uri", "urn:ontology:root"))
        for edata in data.get("entities", []):
            model.add_entity(Entity.from_dict(edata))
        for adata in data.get("assertions", []):
            asrt = Assertion.from_dict(adata)
            model.add_assertion(
                relation=asrt.relation,
                provenance=asrt.provenance,
                assertion_id=asrt.assertion_id,
                attributes=asrt.attributes,
            )
        return model

    def merge_curated(
        self,
        refreshed: OntologyModel,
        *,
        curated_attrs: tuple[str, ...] = DEFAULT_CURATED_ATTRS,
        preserve_existing_assertions: bool = False,
    ) -> tuple[OntologyModel, dict[str, Any]]:
        """Refresh structural state from *refreshed* while preserving curated metadata."""
        return merge_curated_model(
            self,
            refreshed,
            curated_attrs=curated_attrs,
            preserve_existing_assertions=preserve_existing_assertions,
        )


def merge_curated_model(
    existing: OntologyModel,
    refreshed: OntologyModel,
    *,
    curated_attrs: tuple[str, ...] = DEFAULT_CURATED_ATTRS,
    preserve_existing_assertions: bool = False,
) -> tuple[OntologyModel, dict[str, Any]]:
    """Refresh structural topology/assertions while preserving human-curated metadata."""
    merged = OntologyModel(uri=refreshed.uri or existing.uri)
    curated_set = set(curated_attrs)

    existing_by_triple: dict[tuple[str, str, str], list[Assertion]] = {}
    for ex_asrt in existing.assertions.values():
        key = (ex_asrt.relation.subject, ex_asrt.relation.predicate, ex_asrt.relation.object)
        existing_by_triple.setdefault(key, []).append(ex_asrt)

    entities_added = 0
    entities_updated = 0
    entities_removed = 0
    curated_fields_preserved = 0
    assertions_refreshed = 0
    assertions_preserved = 0

    for eid, ref_ent in refreshed.entities.items():
        attrs = dict(ref_ent.attributes)
        name = ref_ent.name
        ex_ent = existing.entities.get(eid)
        if ex_ent is not None:
            entities_updated += 1
            if not name and ex_ent.name:
                name = ex_ent.name
                curated_fields_preserved += 1
            for k in curated_set:
                if k in ex_ent.attributes and _is_non_empty_curated(ex_ent.attributes[k]):
                    attrs[k] = ex_ent.attributes[k]
                    curated_fields_preserved += 1
        else:
            entities_added += 1
        merged.add_entity(Entity(id=eid, name=name, attributes=attrs))

    for eid, ex_ent in existing.entities.items():
        if eid not in refreshed.entities:
            if preserve_existing_assertions:
                merged.add_entity(
                    Entity(id=ex_ent.id, name=ex_ent.name, attributes=dict(ex_ent.attributes))
                )
            else:
                entities_removed += 1

    if preserve_existing_assertions:
        refreshed_triples = {
            (a.relation.subject, a.relation.predicate, a.relation.object)
            for a in refreshed.assertions.values()
        }
        for ex_asrt in existing.assertions.values():
            triple = (
                ex_asrt.relation.subject,
                ex_asrt.relation.predicate,
                ex_asrt.relation.object,
            )
            if triple not in refreshed_triples:
                merged.add_assertion(
                    relation=ex_asrt.relation,
                    provenance=ex_asrt.provenance,
                    assertion_id=ex_asrt.assertion_id,
                    attributes=ex_asrt.attributes,
                )
                assertions_preserved += 1

    for asrt in refreshed.assertions.values():
        attrs = dict(asrt.attributes)
        triple = (asrt.relation.subject, asrt.relation.predicate, asrt.relation.object)
        for ex_asrt in existing_by_triple.get(triple, ()):
            for k in curated_set:
                if k in ex_asrt.attributes and _is_non_empty_curated(ex_asrt.attributes[k]):
                    attrs[k] = ex_asrt.attributes[k]
                    curated_fields_preserved += 1
        merged.add_assertion(
            relation=asrt.relation,
            provenance=asrt.provenance,
            assertion_id=asrt.assertion_id,
            attributes=attrs,
        )
        assertions_refreshed += 1

    report: dict[str, Any] = {
        "entities_added": entities_added,
        "entities_updated": entities_updated,
        "entities_removed": entities_removed,
        "curated_fields_preserved": curated_fields_preserved,
        "assertions_refreshed": assertions_refreshed,
        "assertions_preserved": assertions_preserved,
    }
    return merged, report
