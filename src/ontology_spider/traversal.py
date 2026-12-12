"""Conversational traversal manager with DARPA Communicator-style frame stack and re-planning."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ontology_spider.dialog import DialogQuery, parse_dialog
from ontology_spider.dialog_runner import DialogSession, DialogTurnResult
from ontology_spider.model import OntologyModel, attr_values_equal
from ontology_spider.prolog.reasoner import PrologReasoner
from ontology_spider.reasoning.base import ReasonerAnswer, ReasonerResult


@dataclass
class TraversalFrame:
    """An active conversational frame tracking focus entity, constraints, and query goal."""
    frame_id: str
    focus_entity: str | None = None
    active_constraints: dict[str, str] = field(default_factory=dict)
    query_goal: str | None = None
    last_answers: list[ReasonerAnswer] = field(default_factory=list)
    status: str = "active"  # "active", "completed", "aborted"

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "focus_entity": self.focus_entity,
            "active_constraints": dict(self.active_constraints),
            "query_goal": self.query_goal,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TraversalFrame:
        return cls(
            frame_id=str(data["frame_id"]),
            focus_entity=data.get("focus_entity"),
            active_constraints=dict(data.get("active_constraints", {})),
            query_goal=data.get("query_goal"),
            status=str(data.get("status", "active")),
        )


class TraversalDialogueManager:
    """Manages conversational traversal with frame stack, auditable paths, and constraint re-planning."""

    def __init__(
        self,
        model: OntologyModel,
        reasoner: Any | None = None,
        timeout_seconds: float = 10.0,
        max_inferences: int = 1_000_000,
    ) -> None:
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.max_inferences = max_inferences
        self.reasoner = reasoner or PrologReasoner()
        self.session = DialogSession(
            model=self.model,
            reasoner=self.reasoner,
            timeout_seconds=self.timeout_seconds,
            max_inferences=self.max_inferences,
        )
        self.frame_stack: list[TraversalFrame] = []
        self._frame_counter = 0

        # Create root frame
        self._push_frame(focus_entity=None, constraints={})

    def _push_frame(
        self, focus_entity: str | None, constraints: dict[str, str]
    ) -> TraversalFrame:
        self._frame_counter += 1
        frame = TraversalFrame(
            frame_id=f"frame_{self._frame_counter}",
            focus_entity=focus_entity,
            active_constraints=dict(constraints),
        )
        self.frame_stack.append(frame)
        return frame

    @property
    def current_frame(self) -> TraversalFrame:
        return self.frame_stack[-1]

    def where_am_i(self) -> str:
        """Inspect current conversational position across frame stack."""
        lines = [f"Traversal Stack ({len(self.frame_stack)} frames active):"]
        for idx, frame in enumerate(self.frame_stack, start=1):
            focus = frame.focus_entity or "none"
            constraints_str = ", ".join(f"{k}={v}" for k, v in frame.active_constraints.items()) or "none"
            goal = frame.query_goal or "none"
            lines.append(
                f"  [{idx}] {frame.frame_id}: focus='{focus}', constraints='{constraints_str}', goal='{goal}' ({frame.status})"
            )
        return "\n".join(lines)

    def set_focus(self, entity_id: str, constraints: dict[str, str] | None = None) -> str:
        """Push a new subdialogue frame focusing on a specific entity."""
        active_constraints = dict(self.current_frame.active_constraints)
        if constraints:
            active_constraints.update(constraints)
        frame = self._push_frame(focus_entity=entity_id, constraints=active_constraints)
        return f"Focused on entity '{entity_id}' in {frame.frame_id}."

    def change_constraint(self, key: str, value: str) -> str:
        """DARPA Communicator re-planning: change constraint, aborting invalidated subframes."""
        current = self.current_frame
        old_val = current.active_constraints.get(key)
        if old_val == value:
            return f"Constraint '{key}' already set to '{value}'."

        aborted_frames: list[str] = []
        # If current subframe was focused on an entity that violates the new constraint, pop/abort it
        while len(self.frame_stack) > 1:
            top = self.frame_stack[-1]
            focus = top.focus_entity
            if focus:
                ent = self.model.get_entity(focus)
                if ent and not attr_values_equal(ent.attributes.get(key), value):
                    top.status = "aborted"
                    aborted_frames.append(top.frame_id)
                    self.frame_stack.pop()
                    continue
            break

        # Apply constraint to top frame
        self.current_frame.active_constraints[key] = value

        msg = f"Updated constraint {key}='{value}' in {self.current_frame.frame_id}."
        if aborted_frames:
            msg += f" Aborted conflicting subdialogue frames: {', '.join(aborted_frames)}."
        return msg

    def query(
        self,
        query_text: str,
        *,
        max_results: int | None = None,
        truncate_results: bool = False,
    ) -> DialogTurnResult:
        """Execute a query turn within the active conversational frame."""
        clean = query_text.strip()
        doc = parse_dialog(f"dialog {self.model.uri}\n{clean}")
        if not doc.statements:
            raise ValueError(f"No valid query parsed from: {query_text}")

        stmt = doc.statements[0]
        if isinstance(stmt, DialogQuery):
            # If query lacks subject but frame has focus entity, inherit it
            subj = stmt.subject or self.current_frame.focus_entity
            f_key = stmt.filter_key
            f_val = stmt.filter_val
            if stmt.kind == "recommend" and not f_key and self.current_frame.active_constraints:
                f_key, f_val = next(iter(self.current_frame.active_constraints.items()))

            stmt = DialogQuery(
                kind=stmt.kind,
                subject=subj,
                predicate=stmt.predicate,
                object=stmt.object,
                filter_key=f_key,
                filter_val=f_val,
                filter_attributes=dict(stmt.filter_attributes),
                subquery=stmt.subquery,
                raw_text=stmt.raw_text,
                line_num=stmt.line_num,
            )

        result = self.session.execute_statement(
            stmt,
            max_results=max_results,
            truncate_results=truncate_results,
        )

        # Apply active frame constraints to filter returned answers when appropriate
        if self.current_frame.active_constraints and result.answers:
            filtered_answers = []
            for ans in result.answers:
                cand_id: str | None = None
                direct_asrt = (
                    ans.explanation.provenance_assertions[0]
                    if ans.explanation.provenance_assertions
                    else None
                )
                if isinstance(ans.value, str) and not (
                    ans.value.startswith("(") and ans.value.endswith(")")
                ):
                    cand_id = ans.value
                elif direct_asrt is not None:
                    cand_id = direct_asrt.relation.subject
                elif isinstance(ans.value, dict) and "subject" in ans.value:
                    cand_id = str(ans.value["subject"])

                if cand_id is None:
                    filtered_answers.append(ans)
                    continue

                cand_ent = self.model.get_entity(cand_id)
                satisfies = True
                for ck, cv in self.current_frame.active_constraints.items():
                    val = None
                    if direct_asrt is not None and ck in direct_asrt.attributes:
                        val = direct_asrt.attributes[ck]
                    elif cand_ent and ck in cand_ent.attributes:
                        val = cand_ent.attributes[ck]
                    else:
                        for asrt in self.model.query(subject=cand_id, predicate="instance_of"):
                            if ck in asrt.attributes:
                                val = asrt.attributes[ck]
                                break
                    if not attr_values_equal(val, cv):
                        satisfies = False
                        break
                if satisfies:
                    if "filtered_by_frame_constraints" not in ans.explanation.rules_fired:
                        ans.explanation.rules_fired.append("filtered_by_frame_constraints")
                    filtered_answers.append(ans)

            result = DialogTurnResult(
                statement_type=result.statement_type,
                summary_text=f"{result.summary_text} [frame-filtered: {len(filtered_answers)} remaining]",
                answers=filtered_answers,
                raw_query=result.raw_query,
                truncated=result.truncated,
                total_count=result.total_count,
                provenance_truncated=result.provenance_truncated,
                evidence_state=result.evidence_state,
            )
            if self.session.last_query_result:
                self.session.last_query_result = ReasonerResult(
                    query_goal=self.session.last_query_result.query_goal,
                    answers=filtered_answers,
                    raw_response=self.session.last_query_result.raw_response,
                    truncated=result.truncated,
                    total_count=result.total_count,
                )

        self.current_frame.query_goal = clean
        self.current_frame.last_answers = list(result.answers)
        return result

    def explain(self) -> str:
        """Explain the most recent answer in the active frame."""
        res = self.session.execute_statement(DialogQuery(kind="explain"))
        return res.summary_text

    def to_dict(self) -> dict[str, Any]:
        """Serialize traversal frame stack state."""
        return {
            "frame_counter": self._frame_counter,
            "frame_stack": [f.to_dict() for f in self.frame_stack],
        }

    def restore_state(self, data: dict[str, Any]) -> None:
        """Restore traversal frame stack state from serialized dictionary."""
        self._frame_counter = int(data.get("frame_counter", 0))
        frames = [TraversalFrame.from_dict(f) for f in data.get("frame_stack", [])]
        if frames:
            self.frame_stack = frames
