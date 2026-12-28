from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import asdict

from sqlalchemy import case, func, null, or_, select, true, tuple_
from sqlalchemy.orm import Session, aliased

from dataset_audit_studio.adapters.dataset_workspace import DatasetWorkspaceRepository
from dataset_audit_studio.database.enums import ReviewState, TaskStatus
from dataset_audit_studio.database.models import (
    Artifact,
    Evidence,
    PhaseCheckpoint,
    ReviewDecision,
    Sample,
)
from dataset_audit_studio.database.review_overlay import (
    active_human_overlay_by_sample,
    latest_human_decision_id,
)
from dataset_audit_studio.database.session import Database
from dataset_audit_studio.jobs.errors import TaskDomainError
from dataset_audit_studio.jobs.service import TaskService
from dataset_audit_studio.reviews.aesthetic_query import (
    AESTHETIC_AUDIT_BUCKETS,
    AESTHETIC_AUDIT_REASONS,
    aesthetic_rows,
    load_aesthetic_audit,
)
from dataset_audit_studio.reviews.types import (
    AestheticAuditListView,
    AIReviewCandidateView,
    AIReviewListView,
    CuratedReviewCandidateView,
    CuratedReviewListView,
    CuratedReviewSelection,
    DuplicateGroupAuditListView,
    DuplicateGroupAuditView,
    DuplicateGroupMemberAuditView,
    ReviewDecisionResult,
    ReviewSelection,
    SAEFeatureListView,
    SAEFeatureView,
    SAERepresentativeSampleView,
    StyleAuditCandidateView,
    StyleAuditListView,
    StyleReviewCandidateView,
    StyleReviewListView,
)
from dataset_audit_studio.scoring.assets import (
    AI_EVIDENCE_SOURCES,
    EVIDENCE_SOURCES,
    PREPROCESSING_VERSIONS,
)
from dataset_audit_studio.scoring.config import ScoringConfig
from dataset_audit_studio.scoring.repository import AI_REVIEW_CATEGORY

AI_EVIDENCE_CODE = "ai_generated_probability"
STYLE_EVIDENCE_CODE = "artist_style_score"
STYLE_EVIDENCE_SOURCE = "artist_style_v1"
STYLE_REVIEW_CATEGORY = "style_outlier"
DUPLICATE_AUDIT_CODES = {
    "exact_duplicate": "duplicate_exact",
    "visual_duplicate": "duplicate_visual",
    "semantic_duplicate": "duplicate_semantic",
}
DUPLICATE_AUDIT_RESOLUTIONS = (512, 768, 1024, 1216, 1536)


def _id_values(sample_ids: tuple[str, ...]):
    """Bind even a large explicit selection as one value in SQLite."""
    ids = func.json_each(json.dumps(sample_ids)).table_valued("value")
    return select(ids.c.value)


class InvalidReviewSelection(TaskDomainError):
    pass


class ReviewService:
    def __init__(self, database: Database) -> None:
        self.database = database

    def list_ai_candidates(
        self,
        task_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        decision: ReviewState | None = None,
        folder: str | None = None,
    ) -> AIReviewListView:
        TaskService(self.database).get_task(task_id)
        active = aliased(ReviewDecision)
        joins = self._candidate_joins(active)
        filters = list(self._candidate_filters(task_id))
        if decision is not None:
            filters.append(self._decision_filter(active, decision))
        if folder is not None:
            filters.append(Sample.artist_scope == folder)
        with self.database.read_session() as session:
            total = int(
                session.scalar(
                    select(func.count())
                    .select_from(Sample)
                    .join(Evidence, joins[0])
                    .outerjoin(active, joins[1])
                    .where(*filters)
                )
                or 0
            )
            rows = session.execute(
                select(Sample, Evidence, active)
                .join(Evidence, joins[0])
                .outerjoin(active, joins[1])
                .where(*filters)
                .order_by(Evidence.value_number.desc(), Sample.relative_path, Sample.id)
                .offset(offset)
                .limit(limit)
            ).all()
            counts = self._decision_counts(session, task_id, active, joins, folder=folder)

        items = tuple(self._candidate_view(*row) for row in rows)
        return AIReviewListView(
            items=items,
            total=total,
            pending=counts[ReviewState.PENDING_REVIEW.value],
            approved_keep=counts[ReviewState.APPROVED_KEEP.value],
            approved_exclude=counts[ReviewState.APPROVED_EXCLUDE.value],
            offset=offset,
            limit=limit,
        )

    def decide_ai_candidates(
        self,
        task_id: str,
        *,
        selection: ReviewSelection,
        decision: ReviewState,
    ) -> ReviewDecisionResult:
        self._require_human_overlay_decision(decision)
        self._validate_selection(selection)
        with self.database.write_session() as session:
            task = TaskService(self.database).get_task_in_session(session, task_id)
            self._require_curated_confirmation_window(task, action="Candidate decisions")
            rows = session.execute(
                select(Sample.id, Sample.artist_scope, Evidence.value_number)
                .join(Evidence, Evidence.sample_id == Sample.id)
                .where(*self._selection_filters(task_id, selection))
                .order_by(Sample.id)
            ).all()
            return self._apply_decisions(
                session,
                task_id,
                selection,
                decision,
                category=AI_REVIEW_CATEGORY,
                context_by_id={
                    row.id: {"probability": float(row.value_number or 0.0)} for row in rows
                },
            )

    def list_style_candidates(
        self,
        task_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        decision: ReviewState | None = None,
        folder: str | None = None,
    ) -> StyleReviewListView:
        TaskService(self.database).get_task(task_id)
        active = aliased(ReviewDecision)
        joins = self._candidate_joins(active)
        filters = list(self._style_candidate_filters(task_id, active))
        if decision is not None:
            filters.append(self._decision_filter(active, decision))
        if folder is not None:
            filters.append(Sample.artist_scope == folder)
        with self.database.read_session() as session:
            total = int(
                session.scalar(
                    select(func.count())
                    .select_from(Sample)
                    .join(Evidence, joins[0])
                    .outerjoin(active, joins[1])
                    .where(*filters)
                )
                or 0
            )
            rows = session.execute(
                select(Sample, Evidence, active)
                .join(Evidence, joins[0])
                .outerjoin(active, joins[1])
                .where(*filters)
                .order_by(Evidence.value_number, Sample.relative_path, Sample.id)
                .offset(offset)
                .limit(limit)
            ).all()
            counts = self._style_decision_counts(session, task_id, active, joins, folder=folder)
        return StyleReviewListView(
            items=tuple(self._style_candidate_view(*row) for row in rows),
            total=total,
            pending=counts[ReviewState.PENDING_REVIEW.value],
            approved_keep=counts[ReviewState.APPROVED_KEEP.value],
            approved_exclude=counts[ReviewState.APPROVED_EXCLUDE.value],
            offset=offset,
            limit=limit,
        )

    def list_style_audit(
        self,
        task_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        folder: str | None = None,
        decision: str = "all",
    ) -> StyleAuditListView:
        TaskService(self.database).get_task(task_id)
        self._validate_audit_decision(decision)
        active = aliased(ReviewDecision)
        joins = self._candidate_joins(active)
        filters = list(self._style_audit_filters(task_id))
        if folder is not None:
            filters.append(Sample.artist_scope == folder)
        item_filters = list(filters)
        if decision != "all":
            item_filters.extend(
                (
                    or_(Evidence.severity.in_(("medium", "high")), active.source == "human"),
                    self._decision_filter(active, ReviewState(decision)),
                )
            )
        classification_order = case(
            (Evidence.severity == "high", 0),
            (Evidence.severity == "medium", 1),
            else_=2,
        )
        with self.database.read_session() as session:
            total = int(
                session.scalar(
                    select(func.count())
                    .select_from(Sample)
                    .join(Evidence, joins[0])
                    .outerjoin(active, joins[1])
                    .where(*item_filters)
                )
                or 0
            )
            classification_rows = session.execute(
                select(Evidence.severity, func.count())
                .select_from(Sample)
                .join(Evidence, joins[0])
                .where(*filters)
                .group_by(Evidence.severity)
            ).all()
            decision_filters = [
                *filters,
                or_(Evidence.severity.in_(("medium", "high")), active.source == "human"),
            ]
            decision_rows = session.execute(
                select(active.decision, func.count())
                .select_from(Sample)
                .join(Evidence, joins[0])
                .outerjoin(active, joins[1])
                .where(*decision_filters)
                .group_by(active.decision)
            ).all()
            rows = session.execute(
                select(Sample, Evidence, active)
                .join(Evidence, joins[0])
                .outerjoin(active, joins[1])
                .where(*item_filters)
                .order_by(
                    classification_order,
                    Evidence.value_number,
                    Sample.relative_path,
                    Sample.id,
                )
                .offset(offset)
                .limit(limit)
            ).all()

        class_counts = {"normal": 0, "outlier": 0, "strong_outlier": 0}
        for severity, count in classification_rows:
            class_counts[self._style_audit_classification(severity)] += int(count)
        decision_counts = {state.value: 0 for state in ReviewState}
        for decision, count in decision_rows:
            decision_counts[str(decision or ReviewState.PENDING_REVIEW.value)] += int(count)
        return StyleAuditListView(
            items=tuple(self._style_audit_view(*row) for row in rows),
            total=total,
            normal=class_counts["normal"],
            outlier=class_counts["outlier"],
            strong_outlier=class_counts["strong_outlier"],
            pending=decision_counts[ReviewState.PENDING_REVIEW.value],
            approved_keep=decision_counts[ReviewState.APPROVED_KEEP.value],
            approved_exclude=decision_counts[ReviewState.APPROVED_EXCLUDE.value],
            offset=offset,
            limit=limit,
        )

    def list_aesthetic_audit(
        self,
        task_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        folder: str | None = None,
        bucket: float | None = None,
        reason_code: str | None = None,
        decision: str = "all",
    ) -> AestheticAuditListView:
        task = TaskService(self.database).get_task(task_id)
        self._validate_audit_decision(decision)
        if bucket is not None and bucket not in AESTHETIC_AUDIT_BUCKETS:
            raise InvalidReviewSelection("Aesthetic audit buckets use 0.5 steps from 1.0 to 5.0")
        if reason_code is not None and reason_code not in AESTHETIC_AUDIT_REASONS:
            raise InvalidReviewSelection(f"Unsupported aesthetic audit reason: {reason_code}")

        with self.database.read_session() as session:
            return load_aesthetic_audit(
                session,
                task_id=task.id,
                identity=self._aesthetic_identity(task),
                minimum=self._aesthetic_minimum(task),
                folder=folder,
                bucket=bucket,
                reason_code=reason_code,
                decision=decision,
                offset=offset,
                limit=limit,
            )

    def decide_style_candidates(
        self,
        task_id: str,
        *,
        selection: ReviewSelection,
        decision: ReviewState,
    ) -> ReviewDecisionResult:
        self._require_human_overlay_decision(decision)
        self._validate_selection(selection)
        with self.database.write_session() as session:
            task = TaskService(self.database).get_task_in_session(session, task_id)
            self._require_curated_confirmation_window(task, action="Candidate decisions")
            active_alias = aliased(ReviewDecision)
            filters = list(self._style_candidate_filters(task_id, active_alias))
            if selection.sample_ids:
                filters.append(Sample.id.in_(_id_values(selection.sample_ids)))
            if selection.artist_scope is not None:
                filters.append(Sample.artist_scope == selection.artist_scope)
            if selection.score_min is not None:
                filters.append(Evidence.value_number >= selection.score_min)
            if selection.score_max is not None:
                filters.append(Evidence.value_number <= selection.score_max)
            rows = session.execute(
                select(Sample.id, Evidence.value_number)
                .join(Evidence, Evidence.sample_id == Sample.id)
                .outerjoin(active_alias, active_alias.id == latest_human_decision_id())
                .where(*filters)
                .order_by(Sample.id)
            ).all()
            return self._apply_decisions(
                session,
                task_id,
                selection,
                decision,
                category=STYLE_REVIEW_CATEGORY,
                context_by_id={
                    row.id: {"style_score": float(row.value_number or 0.0)} for row in rows
                },
            )

    def list_duplicate_group_audit(
        self,
        task_id: str,
        *,
        evidence_type: str,
        offset: int = 0,
        limit: int = 100,
        folder: str | None = None,
        decision: str = "all",
    ) -> DuplicateGroupAuditListView:
        task = TaskService(self.database).get_task(task_id)
        self._validate_audit_decision(decision)
        code = DUPLICATE_AUDIT_CODES.get(evidence_type)
        if code is None:
            raise InvalidReviewSelection(f"Unsupported duplicate evidence type: {evidence_type}")

        with self.database.read_session() as session:
            rows = session.execute(
                select(Sample, Evidence)
                .join(Evidence, Evidence.sample_id == Sample.id)
                .where(
                    Sample.task_id == task.id,
                    Evidence.task_id == task.id,
                    Evidence.code == code,
                )
                .order_by(Sample.relative_path, Sample.id, Evidence.id)
            ).all()
            unresolved = 0
            grouped: dict[str, dict[str, tuple[Sample, Evidence]]] = {}
            for sample, evidence in rows:
                metadata = (
                    evidence.metadata_json if isinstance(evidence.metadata_json, dict) else {}
                )
                group_key = metadata.get("group_key")
                if not isinstance(group_key, str) or not group_key.strip():
                    unresolved += 1
                    continue
                members = grouped.setdefault(group_key, {})
                existing = members.get(sample.id)
                if existing is None or (
                    self._duplicate_evidence_sort_key(evidence)
                    < self._duplicate_evidence_sort_key(existing[1])
                ):
                    members[sample.id] = (sample, evidence)

            resolved_groups = [
                (
                    group_key,
                    tuple(
                        sorted(
                            members.values(),
                            key=lambda row: (row[0].relative_path, row[0].id),
                        )
                    ),
                )
                for group_key, members in sorted(grouped.items())
                if folder is None
                or any(sample.artist_scope == folder for sample, _evidence in members.values())
            ]
            sample_ids = tuple(
                dict.fromkeys(
                    sample.id
                    for _group_key, members in resolved_groups
                    for sample, _evidence in members
                )
            )
            active_by_sample = active_human_overlay_by_sample(
                session,
                task_id=task.id,
                sample_ids=sample_ids,
            )
            pixel_areas_by_sample: dict[str, int] = {}
            resolution_rows = []
            samples_by_id = {
                item.id: item for _group, values in resolved_groups for item, _evidence in values
            }
            for sample_id in sample_ids:
                sample = samples_by_id.get(sample_id)
                if sample is None:
                    continue
                width = sample.display_width or sample.encoded_width
                height = sample.display_height or sample.encoded_height
                if not isinstance(width, int) or not isinstance(height, int):
                    continue
                pixel_area = width * height
                pixel_areas_by_sample[sample_id] = pixel_area
                resolution_rows.extend(
                    (sample_id, resolution)
                    for resolution in DUPLICATE_AUDIT_RESOLUTIONS
                    if pixel_area >= resolution * resolution
                )

        resolutions_by_sample: dict[str, list[int]] = {}
        for sample_id, resolution in resolution_rows:
            values = resolutions_by_sample.setdefault(sample_id, [])
            if resolution not in values:
                values.append(resolution)

        groups: list[DuplicateGroupAuditView] = []
        for group_key, members in resolved_groups:
            member_views: list[DuplicateGroupMemberAuditView] = []
            counts = {state.value: 0 for state in ReviewState}
            effective_retained_count = 0
            for sample, evidence in members:
                active = active_by_sample.get(sample.id, ())
                active_decision = active[0] if active else None
                decision_value = active_decision.decision if active_decision is not None else None
                effective_decision = decision_value or ReviewState.PENDING_REVIEW.value
                counts[effective_decision] += 1
                if effective_decision != ReviewState.APPROVED_EXCLUDE.value:
                    effective_retained_count += 1
                member_views.append(
                    DuplicateGroupMemberAuditView(
                        sample_id=sample.id,
                        relative_path=sample.relative_path,
                        artist_scope=sample.artist_scope,
                        score=evidence.value_number,
                        decision=decision_value,
                        decision_source=(
                            active_decision.source if active_decision is not None else "automatic"
                        ),
                        review_eligible=True,
                        pixel_area=pixel_areas_by_sample.get(sample.id),
                        resolutions=tuple(resolutions_by_sample.get(sample.id, ())),
                    )
                )
            groups.append(
                DuplicateGroupAuditView(
                    group_key=group_key,
                    evidence_type=evidence_type,
                    member_count=len(member_views),
                    pending=counts[ReviewState.PENDING_REVIEW.value],
                    approved_keep=counts[ReviewState.APPROVED_KEEP.value],
                    approved_exclude=counts[ReviewState.APPROVED_EXCLUDE.value],
                    effective_retained_count=effective_retained_count,
                    members=tuple(member_views),
                )
            )

        if decision != "all":
            groups = [
                group for group in groups if self._matches_duplicate_group_decision(group, decision)
            ]

        totals = {state.value: 0 for state in ReviewState}
        for group in groups:
            totals[ReviewState.PENDING_REVIEW.value] += group.pending
            totals[ReviewState.APPROVED_KEEP.value] += group.approved_keep
            totals[ReviewState.APPROVED_EXCLUDE.value] += group.approved_exclude
        return DuplicateGroupAuditListView(
            items=tuple(groups[offset : offset + limit]),
            total=len(groups),
            pending=totals[ReviewState.PENDING_REVIEW.value],
            approved_keep=totals[ReviewState.APPROVED_KEEP.value],
            approved_exclude=totals[ReviewState.APPROVED_EXCLUDE.value],
            unresolved=unresolved,
            offset=offset,
            limit=limit,
        )

    def list_curated_candidates(
        self,
        task_id: str,
        *,
        evidence_type: str,
        offset: int = 0,
        limit: int = 100,
        decision: ReviewState | None = None,
        folder: str | None = None,
        reason_code: str | None = None,
        sample_ids: tuple[str, ...] = (),
        severity: str | None = None,
        candidate_group: str | None = None,
    ) -> CuratedReviewListView:
        task = TaskService(self.database).get_task(task_id)
        self._require_curated_confirmation_window(task, action="Curated candidates")
        with self.database.read_session() as session:
            selection = CuratedReviewSelection(
                evidence_type=evidence_type,
                sample_ids=sample_ids,
                artist_scope=folder,
                severity=severity,
                candidate_group=candidate_group,
            )
            if evidence_type == "aesthetic":
                rows = self._aesthetic_candidates(session, task, selection, broad_only=True)
                if reason_code is not None:
                    rows = rows.where(rows.selected_columns.reason_code == reason_code)
            else:
                selected = self._selected_evidence(task_id, selection, reason_code)
                group = func.json_extract(Evidence.metadata_json, "$.group_key")
                rows = (
                    select(
                        Sample.id.label("sample_id"),
                        Sample.relative_path,
                        Sample.artist_scope,
                        Evidence.code.label("reason_code"),
                        Evidence.value_number.label("score"),
                        Evidence.severity,
                        group.label("candidate_group"),
                        ReviewDecision.decision,
                        ReviewDecision.id.label("decision_id"),
                        ReviewDecision.created_at.label("decision_created_at"),
                    )
                    .select_from(selected)
                    .join(Evidence, Evidence.id == selected.c.evidence_id)
                    .join(Sample, Sample.id == selected.c.sample_id)
                    .outerjoin(ReviewDecision, ReviewDecision.id == latest_human_decision_id())
                )
            return self._curated_page(
                session,
                rows,
                evidence_type=evidence_type,
                decision=decision,
                offset=offset,
                limit=limit,
            )

    @staticmethod
    def _curated_page(session, query, *, evidence_type, decision, offset, limit):
        # Count all decision states, but hydrate only the requested page. A
        # single statement keeps even an empty last page in the same snapshot.
        rows = query.cte("candidates").prefix_with("MATERIALIZED")
        state = func.coalesce(rows.c.decision, ReviewState.PENDING_REVIEW.value)
        counts = select(
            *(func.count().filter(state == item.value).label(item.value) for item in ReviewState)
        ).subquery()
        page = select(rows)
        if decision is not None:
            page = page.where(state == decision.value)
        page = page.order_by(rows.c.relative_path, rows.c.sample_id).offset(offset).limit(limit)
        page = page.subquery()
        result = session.execute(
            select(counts, page)
            .select_from(counts)
            .outerjoin(page, true())
            .order_by(page.c.relative_path, page.c.sample_id)
        ).all()
        totals = result[0]._mapping
        items = tuple(
            CuratedReviewCandidateView(
                sample_id=row.sample_id,
                relative_path=row.relative_path,
                artist_scope=row.artist_scope,
                evidence_type=evidence_type,
                reason_code=row.reason_code,
                score=row.score,
                severity=row.severity,
                candidate_group=row.candidate_group
                if isinstance(row.candidate_group, str)
                else None,
                decision=row.decision or ReviewState.PENDING_REVIEW.value,
                decision_source="human" if row.decision_id else "automatic",
                decision_id=row.decision_id,
                decision_created_at=row.decision_created_at,
            )
            for row in result
            if row.sample_id is not None
        )
        return CuratedReviewListView(
            items=items,
            total=(
                totals[decision.value] if decision else sum(totals[s.value] for s in ReviewState)
            ),
            pending=totals[ReviewState.PENDING_REVIEW.value],
            approved_keep=totals[ReviewState.APPROVED_KEEP.value],
            approved_exclude=totals[ReviewState.APPROVED_EXCLUDE.value],
            offset=offset,
            limit=limit,
        )

    def _aesthetic_candidates(
        self, session: Session, task, selection: CuratedReviewSelection, *, broad_only: bool
    ):
        minimum = self._aesthetic_minimum(task)
        rows = aesthetic_rows(
            session,
            task.id,
            self._aesthetic_identity(task),
            selection.artist_scope,
            minimum,
            selected_ids=_id_values(selection.sample_ids) if selection.sample_ids else None,
            minimum_resolution=(
                min(DatasetWorkspaceRepository.configured_resolutions(task)) if broad_only else None
            ),
        )
        c = rows.c
        reason = (
            func.coalesce(c.reason, case((c.score < minimum, "aesthetic_below_minimum")))
            if minimum is not None
            else null()
        )
        # The original curated list contains automatic exclusions from broad
        # membership. The full audit can also edit an existing manual overlay.
        return select(
            c.sample_id,
            c.relative_path,
            c.artist_scope,
            reason.label("reason_code"),
            c.score,
            null().label("severity"),
            null().label("candidate_group"),
            c.decision,
            c.decision_id,
            c.decision_created_at,
        ).where(
            reason.is_not(None) if broad_only else c.eligible,
            selection.severity is None and selection.candidate_group is None,
        )

    @staticmethod
    def _selected_evidence(
        task_id: str, selection: CuratedReviewSelection, reason_code: str | None = None
    ):
        filters = [Evidence.task_id == task_id, Sample.task_id == task_id]
        kind = selection.evidence_type
        if kind == "risk":
            filters.append(Evidence.severity.in_(("fatal", "high", "medium", "low")))
        elif kind == "style_outlier":
            filters.extend(
                (
                    Evidence.code == STYLE_EVIDENCE_CODE,
                    Evidence.source == STYLE_EVIDENCE_SOURCE,
                )
            )
        elif kind in {*DUPLICATE_AUDIT_CODES, "duplicate"}:
            codes = (
                list(DUPLICATE_AUDIT_CODES.values())
                if kind == "duplicate"
                else [DUPLICATE_AUDIT_CODES[kind]]
            )
            if kind != "semantic_duplicate":
                codes.append("cross_artist_duplicate")
            filters.append(Evidence.code.in_(codes))
        else:
            raise InvalidReviewSelection(f"Unsupported curated evidence type: {kind}")
        if selection.sample_ids:
            filters.append(Evidence.sample_id.in_(_id_values(selection.sample_ids)))
        if selection.artist_scope is not None:
            filters.append(Sample.artist_scope == selection.artist_scope)
        if selection.severity is not None:
            filters.append(Evidence.severity == selection.severity)
        if selection.candidate_group is not None:
            filters.append(
                func.json_extract(Evidence.metadata_json, "$.group_key")
                == selection.candidate_group
            )
        if reason_code is not None:
            filters.append(Evidence.code == reason_code)
        # The first matching evidence by ID previously won in Python. Select
        # the same winner per sample without materializing all model outputs.
        return (
            select(Evidence.sample_id, func.min(Evidence.id).label("evidence_id"))
            .join(Sample, Sample.id == Evidence.sample_id)
            .where(*filters)
            .group_by(Evidence.sample_id)
            .subquery()
        )

    def decide_curated_candidates(
        self,
        task_id: str,
        *,
        selection: CuratedReviewSelection,
        decision: ReviewState,
    ) -> ReviewDecisionResult:
        self._require_human_overlay_decision(decision)
        if not selection.evidence_type.strip():
            raise InvalidReviewSelection("Curated evidence type is required")
        if not (
            selection.sample_ids
            or selection.artist_scope is not None
            or selection.severity is not None
            or selection.candidate_group is not None
        ):
            raise InvalidReviewSelection("An explicit curated review selector is required")
        if len(selection.sample_ids) > 5000:
            raise InvalidReviewSelection("Curated decisions allow at most 5000 samples")
        category = f"curated:{selection.evidence_type}"
        with self.database.write_session() as session:
            task = TaskService(self.database).get_task_in_session(session, task_id)
            self._require_curated_confirmation_window(task, action="Curated decisions")
            if selection.evidence_type == "aesthetic":
                rows = self._aesthetic_candidates(session, task, selection, broad_only=False)
                unique = {
                    row.sample_id: {
                        "reason_code": row.reason_code,
                        "score": row.score if row.reason_code else None,
                        "active_overlay": row.decision_id is not None,
                    }
                    for row in session.execute(rows.limit(5001))
                }
            else:
                selected = self._selected_evidence(task_id, selection)
                rows = (
                    select(selected.c.sample_id, Evidence.metadata_json)
                    .join(Evidence, Evidence.id == selected.c.evidence_id)
                    .limit(5001)
                )
                unique = {
                    sample_id: metadata if isinstance(metadata, dict) else {}
                    for sample_id, metadata in session.execute(rows)
                }
            if len(unique) > 5000:
                raise InvalidReviewSelection("Curated decisions allow at most 5000 samples")
            if not unique:
                return ReviewDecisionResult(0, 0, decision.value)
            sample_ids = tuple(unique)
            if decision == ReviewState.APPROVED_EXCLUDE and selection.evidence_type in {
                *DUPLICATE_AUDIT_CODES,
                "duplicate",
            }:
                self._require_duplicate_survivors(
                    session, task_id, selection.evidence_type, sample_ids
                )
            return self._apply_decisions(
                session,
                task_id,
                selection,
                decision,
                category=category,
                context_by_id={key: {"evidence": metadata} for key, metadata in unique.items()},
            )

    @staticmethod
    def _apply_decisions(
        session: Session,
        task_id: str,
        selection: CuratedReviewSelection | ReviewSelection,
        decision: ReviewState,
        *,
        category: str,
        context_by_id: dict[str, dict[str, object]],
    ) -> ReviewDecisionResult:
        # Persist each row's own ID, not a copy of the entire selection for
        # every image. Keep all batches within the same write transaction.
        selector = asdict(selection)
        ids = tuple(context_by_id)
        changed = 0
        for offset in range(0, len(ids), 500):
            batch = ids[offset : offset + 500]
            active_by_sample = active_human_overlay_by_sample(
                session, task_id=task_id, sample_ids=batch
            )
            records = []
            for sample_id in batch:
                active = active_by_sample.get(sample_id, ())
                previous = active[0] if active else None
                if previous is not None and previous.decision == decision.value:
                    continue
                for existing in active:
                    existing.is_active = False
                context = selector
                if selection.sample_ids or category == "curated:risk":
                    context = {**selector, "sample_ids": [sample_id], "batch_size": len(ids)}
                records.append(
                    {
                        "task_id": task_id,
                        "sample_id": sample_id,
                        "scope_type": "sample",
                        "scope_id": sample_id,
                        "category": category,
                        "decision": decision.value,
                        "source": "human",
                        "context_json": {"selection": context, **context_by_id[sample_id]},
                        "supersedes_id": previous.id if previous is not None else None,
                        "is_active": True,
                    }
                )
            if records:
                session.flush()
                # No generated IDs are needed here. Use executemany with a
                # fixed parameter count instead of a multi-row RETURNING.
                session.execute(ReviewDecision.__table__.insert(), records)
                changed += len(records)
        return ReviewDecisionResult(len(ids), changed, decision.value)

    @staticmethod
    def _require_duplicate_survivors(
        session: Session, task_id: str, evidence_type: str, sample_ids: tuple[str, ...]
    ) -> None:
        # All reads are in the same BEGIN IMMEDIATE transaction as the decision.
        # A stale second page cannot exclude the last remaining group member.
        codes = (
            tuple(DUPLICATE_AUDIT_CODES.values())
            if evidence_type == "duplicate"
            else (DUPLICATE_AUDIT_CODES[evidence_type],)
        )
        key = func.json_extract(Evidence.metadata_json, "$.group_key")
        # An IN subquery builds a lookup once. A join on the JSON value
        # would scan all duplicate evidence for each touched group.
        touched = select(Evidence.code, key).where(
            Evidence.task_id == task_id,
            Evidence.code.in_(codes),
            Evidence.sample_id.in_(_id_values(sample_ids)),
        )
        active = aliased(ReviewDecision)
        rows = session.execute(
            select(Evidence.code, key, Sample.id, active.decision)
            .select_from(Evidence)
            .join(Sample, Sample.id == Evidence.sample_id)
            .outerjoin(active, active.id == latest_human_decision_id())
            .where(
                Evidence.task_id == task_id,
                Sample.task_id == task_id,
                Evidence.code.in_(codes),
                tuple_(Evidence.code, key).in_(touched),
            )
        )
        selected = set(sample_ids)
        members: dict[tuple[str, str], set[str]] = defaultdict(set)
        surviving = set()
        for code, group, sample_id, current in rows:
            if not isinstance(group, str) or not group.strip():
                continue
            group_id = (code, group)
            members[group_id].add(sample_id)
            if sample_id not in selected and current != ReviewState.APPROVED_EXCLUDE.value:
                surviving.add(group_id)
        if any(len(ids) >= 2 and group not in surviving for group, ids in members.items()):
            raise InvalidReviewSelection("每个重复组至少保留一张图片，请刷新后重新选择。")

    @staticmethod
    def _duplicate_evidence_sort_key(evidence: Evidence) -> tuple[float, str]:
        score = evidence.value_number
        return (-(float(score) if score is not None else float("-inf")), evidence.id)

    def list_sae_features(
        self,
        task_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        folder: str | None = None,
    ) -> SAEFeatureListView:
        TaskService(self.database).get_task(task_id)
        with self.database.read_session() as session:
            artifact = self._current_sae_artifact(session, task_id)
            metadata = dict(artifact.metadata_json)
            thresholds = list(metadata.get("thresholds", []))
            sample_ids = list(metadata.get("sample_ids", []))
            top_indices = list(metadata.get("top_indices", []))
            if len(thresholds) != len(top_indices):
                raise RuntimeError("Current SAE artifact metadata is inconsistent")
            end = min(offset + limit, len(thresholds))
            top_sample_ids_by_feature = {
                feature_id: tuple(
                    sample_ids[int(index)]
                    for index in top_indices[feature_id]
                    if 0 <= int(index) < len(sample_ids)
                )
                for feature_id in range(offset, end)
            }
            visible_sample_ids = {
                sample_id
                for feature_sample_ids in top_sample_ids_by_feature.values()
                for sample_id in feature_sample_ids
            }
            representative_by_id: dict[str, SAERepresentativeSampleView] = {}
            if visible_sample_ids:
                sample_filters = [
                    Sample.task_id == task_id,
                    Sample.id.in_(visible_sample_ids),
                ]
                if folder is not None:
                    sample_filters.append(Sample.artist_scope == folder)
                representative_by_id = {
                    sample_id: SAERepresentativeSampleView(
                        sample_id=sample_id,
                        relative_path=relative_path,
                    )
                    for sample_id, relative_path in session.execute(
                        select(Sample.id, Sample.relative_path).where(*sample_filters)
                    )
                }
            items = tuple(
                SAEFeatureView(
                    feature_id=feature_id,
                    threshold=float(thresholds[feature_id]),
                    top_sample_ids=top_sample_ids_by_feature[feature_id],
                    representative_samples=tuple(
                        representative_by_id[sample_id]
                        for sample_id in top_sample_ids_by_feature[feature_id]
                        if sample_id in representative_by_id
                    )[:3],
                )
                for feature_id in range(offset, end)
            )
        return SAEFeatureListView(
            cache_key=artifact.cache_key,
            items=items,
            total=len(thresholds),
            offset=offset,
            limit=limit,
        )

    @staticmethod
    def _aesthetic_identity(task) -> dict[str, str]:
        scoring = ScoringConfig.from_task_config(task.config)
        return {
            "source": EVIDENCE_SOURCES["aesthetic"],
            "model_id": scoring.aesthetic.model_id,
            "config_hash": scoring.inference_config_hash("aesthetic"),
            "algorithm_version": PREPROCESSING_VERSIONS["aesthetic"],
        }

    @staticmethod
    def _aesthetic_minimum(task) -> float | None:
        components = task.config.get("components")
        if not isinstance(components, dict):
            return None
        export = components.get("export.dataset")
        config = export.get("config") if isinstance(export, dict) else None
        minimum = config.get("aesthetic_minimum") if isinstance(config, dict) else None
        if minimum is None:
            return None
        if isinstance(minimum, bool) or not isinstance(minimum, (int, float)):
            raise InvalidReviewSelection("Aesthetic minimum must be numeric")
        value = float(minimum)
        if not math.isfinite(value) or not 1.0 <= value <= 5.0:
            raise InvalidReviewSelection("Aesthetic minimum must be finite and between 1 and 5")
        if not ScoringConfig.from_task_config(task.config).aesthetic.enabled:
            raise InvalidReviewSelection("Aesthetic curation requires enabled aesthetic scoring")
        return value

    @staticmethod
    def _candidate_joins(active):
        return Evidence.sample_id == Sample.id, active.id == latest_human_decision_id()

    @staticmethod
    def _style_candidate_filters(task_id: str, active):
        return (
            Sample.task_id == task_id,
            Evidence.task_id == task_id,
            Evidence.code == STYLE_EVIDENCE_CODE,
            Evidence.source == STYLE_EVIDENCE_SOURCE,
            Evidence.value_number.is_not(None),
            or_(Evidence.severity.in_(("medium", "high")), active.source == "human"),
        )

    @staticmethod
    def _style_audit_filters(task_id: str):
        return (
            Sample.task_id == task_id,
            Evidence.task_id == task_id,
            Evidence.code == STYLE_EVIDENCE_CODE,
            Evidence.source == STYLE_EVIDENCE_SOURCE,
            Evidence.value_number.is_not(None),
            Evidence.threshold_number.is_not(None),
        )

    @staticmethod
    def _style_audit_classification(severity: str | None) -> str:
        if severity == "high":
            return "strong_outlier"
        if severity == "medium":
            return "outlier"
        return "normal"

    @staticmethod
    def _candidate_filters(task_id: str):
        return (
            Sample.task_id == task_id,
            Evidence.task_id == task_id,
            Evidence.code == AI_EVIDENCE_CODE,
            Evidence.source.in_(tuple(AI_EVIDENCE_SOURCES.values())),
            Evidence.value_number.is_not(None),
            Evidence.threshold_number.is_not(None),
            Evidence.value_number >= Evidence.threshold_number,
        )

    def _selection_filters(self, task_id: str, selection: ReviewSelection):
        filters = list(self._candidate_filters(task_id))
        if selection.sample_ids:
            filters.append(Sample.id.in_(_id_values(selection.sample_ids)))
        if selection.artist_scope is not None:
            filters.append(Sample.artist_scope == selection.artist_scope)
        if selection.score_min is not None:
            filters.append(Evidence.value_number >= selection.score_min)
        if selection.score_max is not None:
            filters.append(Evidence.value_number <= selection.score_max)
        return filters

    @staticmethod
    def _validate_selection(selection: ReviewSelection) -> None:
        if not (
            selection.sample_ids
            or selection.artist_scope is not None
            or selection.score_min is not None
            or selection.score_max is not None
            or selection.all_candidates
        ):
            raise InvalidReviewSelection(
                "AI review decision requires an explicit sample, artist, score range, or all flag"
            )
        if (
            selection.score_min is not None
            and selection.score_max is not None
            and selection.score_min > selection.score_max
        ):
            raise InvalidReviewSelection("score_min cannot exceed score_max")

    @staticmethod
    def _is_curated_confirmation_window(task) -> bool:
        if task.status in {TaskStatus.COMPLETED.value, TaskStatus.EVIDENCE_REVIEW.value}:
            return True
        return (
            task.status == TaskStatus.PAUSED.value
            and task.resume_state == TaskStatus.EVIDENCE_REVIEW.value
        )

    @classmethod
    def _require_curated_confirmation_window(cls, task, *, action: str) -> None:
        if cls._is_curated_confirmation_window(task):
            return
        raise InvalidReviewSelection(f"{action} require the curated confirmation window")

    @staticmethod
    def _require_human_overlay_decision(decision: ReviewState) -> None:
        if decision in {ReviewState.APPROVED_KEEP, ReviewState.APPROVED_EXCLUDE}:
            return
        raise InvalidReviewSelection("Review decisions must approve keep or exclude")

    @staticmethod
    def _decision_filter(active, decision: ReviewState):
        if decision is ReviewState.PENDING_REVIEW:
            return or_(
                active.id.is_(None),
                active.decision == ReviewState.PENDING_REVIEW.value,
            )
        return active.decision == decision.value

    @staticmethod
    def _validate_audit_decision(decision: str) -> None:
        if decision == "all" or decision in {state.value for state in ReviewState}:
            return
        raise InvalidReviewSelection(f"Unsupported audit decision: {decision}")

    @staticmethod
    def _matches_duplicate_group_decision(
        group: DuplicateGroupAuditView,
        requested: str,
    ) -> bool:
        return {
            ReviewState.PENDING_REVIEW.value: group.pending,
            ReviewState.APPROVED_KEEP.value: group.approved_keep,
            ReviewState.APPROVED_EXCLUDE.value: group.approved_exclude,
        }[requested] > 0

    def _decision_counts(
        self,
        session: Session,
        task_id: str,
        active,
        joins,
        *,
        folder: str | None,
    ) -> dict[str, int]:
        filters = list(self._candidate_filters(task_id))
        if folder is not None:
            filters.append(Sample.artist_scope == folder)
        rows = session.execute(
            select(active.decision, func.count())
            .select_from(Sample)
            .join(Evidence, joins[0])
            .outerjoin(active, joins[1])
            .where(*filters)
            .group_by(active.decision)
        ).all()
        counts = {state.value: 0 for state in ReviewState}
        for decision, count in rows:
            counts[str(decision or ReviewState.PENDING_REVIEW.value)] += int(count)
        return counts

    def _style_decision_counts(
        self,
        session,
        task_id: str,
        active,
        joins,
        *,
        folder: str | None,
    ) -> dict[str, int]:
        filters = list(self._style_candidate_filters(task_id, active))
        if folder is not None:
            filters.append(Sample.artist_scope == folder)
        rows = session.execute(
            select(active.decision, func.count())
            .select_from(Sample)
            .join(Evidence, joins[0])
            .outerjoin(active, joins[1])
            .where(*filters)
            .group_by(active.decision)
        ).all()
        counts = {state.value: 0 for state in ReviewState}
        for decision, count in rows:
            counts[str(decision or ReviewState.PENDING_REVIEW.value)] += int(count)
        return counts

    @staticmethod
    def _candidate_view(
        sample: Sample,
        evidence: Evidence,
        decision: ReviewDecision | None,
    ) -> AIReviewCandidateView:
        metadata = dict(evidence.metadata_json or {})
        return AIReviewCandidateView(
            sample_id=sample.id,
            relative_path=sample.relative_path,
            artist_scope=sample.artist_scope,
            probability=float(evidence.value_number or 0.0),
            threshold=float(evidence.threshold_number or 0.0),
            reference_threshold=float(metadata.get("reference_threshold", 0.5)),
            decision=(
                decision.decision if decision is not None else ReviewState.PENDING_REVIEW.value
            ),
            decision_source=decision.source if decision is not None else "model",
            decision_id=decision.id if decision is not None else None,
            decision_created_at=decision.created_at if decision is not None else None,
        )

    @staticmethod
    def _style_candidate_view(
        sample: Sample,
        evidence: Evidence,
        decision: ReviewDecision | None,
    ) -> StyleReviewCandidateView:
        metadata = dict(evidence.metadata_json or {})
        return StyleReviewCandidateView(
            sample_id=sample.id,
            relative_path=sample.relative_path,
            artist_scope=sample.artist_scope,
            style_score=float(evidence.value_number or 0.0),
            threshold=float(evidence.threshold_number or 0.0),
            strong_outlier=bool(metadata.get("strong_outlier", False)),
            reason=metadata.get("outlier_reason"),
            decision=(
                decision.decision if decision is not None else ReviewState.PENDING_REVIEW.value
            ),
            decision_source=decision.source if decision is not None else "model",
            decision_id=decision.id if decision is not None else None,
            decision_created_at=decision.created_at if decision is not None else None,
        )

    @classmethod
    def _style_audit_view(
        cls,
        sample: Sample,
        evidence: Evidence,
        decision: ReviewDecision | None,
    ) -> StyleAuditCandidateView:
        classification = cls._style_audit_classification(evidence.severity)
        candidate = classification != "normal" or (
            decision is not None and decision.source == "human"
        )
        metadata = dict(evidence.metadata_json or {})
        return StyleAuditCandidateView(
            sample_id=sample.id,
            relative_path=sample.relative_path,
            artist_scope=sample.artist_scope,
            style_score=float(evidence.value_number or 0.0),
            threshold=float(evidence.threshold_number or 0.0),
            classification=classification,
            reason=metadata.get("outlier_reason"),
            review_eligible=candidate,
            decision=(
                decision.decision
                if decision is not None
                else ReviewState.PENDING_REVIEW.value
                if candidate
                else None
            ),
            decision_source=(
                decision.source if decision is not None else "model" if candidate else "none"
            ),
        )

    @staticmethod
    def _current_sae_artifact(session: Session, task_id: str) -> Artifact:
        checkpoint = session.scalar(
            select(PhaseCheckpoint)
            .where(
                PhaseCheckpoint.task_id == task_id,
                PhaseCheckpoint.phase == "semantic_clustering",
            )
            .order_by(PhaseCheckpoint.created_at.desc(), PhaseCheckpoint.id.desc())
            .limit(1)
        )
        cache_key = checkpoint.cursor_json.get("sae_cache_key") if checkpoint else None
        if not cache_key:
            raise InvalidReviewSelection("Task has no current SAE artifact")
        artifact = session.scalar(
            select(Artifact).where(
                Artifact.task_id == task_id,
                Artifact.kind == "siglip_sae",
                Artifact.cache_key == cache_key,
                Artifact.state == "ready",
            )
        )
        if artifact is None:
            raise InvalidReviewSelection("Current SAE artifact is not ready")
        return artifact
