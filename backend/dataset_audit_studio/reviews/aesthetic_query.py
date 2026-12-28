"""Page the audit and compute its facets in the same SQLite read snapshot."""

from __future__ import annotations

import json

from sqlalchemy import Integer, and_, case, cast, func, literal, null, or_, select, true
from sqlalchemy.orm import Session

from dataset_audit_studio.database.enums import ReviewState
from dataset_audit_studio.database.models import Evidence, ReviewDecision, Sample
from dataset_audit_studio.database.review_overlay import latest_human_decision_id
from dataset_audit_studio.reviews.types import AestheticAuditCandidateView, AestheticAuditListView
from dataset_audit_studio.workspace.curated import AestheticScoreRecord, resolve_aesthetic_score

AESTHETIC_AUDIT_BUCKETS = tuple(index / 2 for index in range(2, 11))
AESTHETIC_AUDIT_REASONS = (
    "missing",
    "non_finite",
    "out_of_range",
    "provenance_mismatch",
    "ambiguous",
)


def _register_resolver(session: Session, identity: dict[str, str]) -> None:
    # SQLite runs this per group, keeping just one sample's records in Python.
    # Use the same resolver as decisions, including NaN, mixed model versions,
    # and duplicate scores. JSON1 alone coerces JSON NaN to NULL.
    class ResolveScore:
        def __init__(self) -> None:
            self.records: list[AestheticScoreRecord] = []

        def step(self, raw, numeric, source, algorithm, metadata) -> None:
            # JSON columns have numeric affinity in SQLite. Numbers may
            # already be floats or integers while other values are JSON text.
            value = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                value = numeric
            details = json.loads(metadata) if isinstance(metadata, (str, bytes)) else {}
            if not isinstance(details, dict):
                details = {}
            self.records.append(
                AestheticScoreRecord(
                    value=value,
                    source=source,
                    model_id=details.get("model_id"),
                    config_hash=details.get("config_hash"),
                    algorithm_version=algorithm,
                )
            )

        def finalize(self) -> float | str:
            score, reason = resolve_aesthetic_score(self.records, identity=identity)
            return score if score is not None else reason or "missing"

    connection = session.connection().connection.driver_connection
    connection.create_aggregate("audit_resolve_score", 5, ResolveScore)


def aesthetic_rows(
    session: Session,
    task_id: str,
    identity: dict[str, str],
    folder: str | None,
    minimum: float | None,
    *,
    selected_ids=None,
    minimum_resolution: int | None = None,
):
    """Resolve each selected score once for the audit, legacy list and save path."""
    _register_resolver(session, identity)
    filters = [Sample.task_id == task_id, Sample.scan_state == "valid"]
    if folder is not None:
        filters.append(Sample.artist_scope == folder)
    if selected_ids is not None:
        filters.append(Sample.id.in_(selected_ids))
    if minimum_resolution is not None:
        width = func.coalesce(func.nullif(Sample.display_width, 0), Sample.encoded_width)
        height = func.coalesce(func.nullif(Sample.display_height, 0), Sample.encoded_height)
        filters.append(width * height >= minimum_resolution**2)
    scores = select(
        Evidence.sample_id,
        func.audit_resolve_score(
            Evidence.value_json,
            Evidence.value_number,
            Evidence.source,
            Evidence.algorithm_version,
            Evidence.metadata_json,
        ).label("result"),
    ).where(Evidence.task_id == task_id, Evidence.code == "aesthetic_score")
    if folder is not None or selected_ids is not None:
        scores = scores.where(Evidence.sample_id.in_(select(Sample.id).where(*filters)))
    resolved = scores.group_by(Evidence.sample_id).subquery()
    result = func.coalesce(resolved.c.result, "missing")
    invalid = func.typeof(result) == "text"
    score = case((~invalid, result))
    # Scores are strictly positive after validation, so integer truncation is floor.
    bucket = cast(score * 2, Integer) * 0.5
    eligible = ReviewDecision.id.is_not(None)
    if minimum is not None:
        eligible = or_(eligible, invalid, score < minimum)
    return (
        select(
            Sample.id.label("sample_id"),
            Sample.relative_path,
            Sample.artist_scope,
            score.label("score"),
            bucket.label("bucket"),
            case((invalid, result)).label("reason"),
            eligible.label("eligible"),
            ReviewDecision.decision,
            ReviewDecision.id.label("decision_id"),
            ReviewDecision.created_at.label("decision_created_at"),
        )
        .outerjoin(resolved, resolved.c.sample_id == Sample.id)
        .outerjoin(ReviewDecision, ReviewDecision.id == latest_human_decision_id())
        .where(*filters)
        .cte("audit_rows")
        .prefix_with("MATERIALIZED")
    )


def load_aesthetic_audit(
    session: Session,
    *,
    task_id: str,
    identity: dict[str, str],
    minimum: float | None,
    folder: str | None,
    bucket: float | None,
    reason_code: str | None,
    decision: str,
    offset: int,
    limit: int,
) -> AestheticAuditListView:
    rows = aesthetic_rows(session, task_id, identity, folder, minimum)
    c = rows.c
    filters = [true()]
    if bucket is not None:
        filters.append(c.bucket == bucket)
    if reason_code is not None:
        filters.append(c.reason == reason_code)
    if decision == ReviewState.PENDING_REVIEW.value:
        filters.extend((c.eligible, c.decision.is_(None)))
    elif decision != "all":
        filters.append(c.decision == decision)
    matches = and_(*filters)
    reason_order = case({name: i for i, name in enumerate(AESTHETIC_AUDIT_REASONS)}, value=c.reason)
    page = (
        select(rows)
        .where(matches)
        .order_by(
            c.reason.is_not(None), c.bucket, reason_order, c.score, c.relative_path, c.sample_id
        )
        .offset(offset)
        .limit(limit)
        .subquery()
    )
    # Summary groups are bounded by the number of bins and approval states.
    # The outer union also returns counts for an empty or out-of-range page.
    counts = select(
        null().label("sample_id"),
        null().label("relative_path"),
        null().label("artist_scope"),
        null().label("score"),
        c.bucket,
        c.reason,
        c.eligible,
        c.decision,
        func.count().label("n"),
        func.count().filter(matches).label("matched"),
    ).group_by(c.bucket, c.reason, c.eligible, c.decision)
    query = counts.union_all(
        select(
            page.c.sample_id,
            page.c.relative_path,
            page.c.artist_scope,
            page.c.score,
            page.c.bucket,
            page.c.reason,
            page.c.eligible,
            page.c.decision,
            literal(0),
            literal(0),
        )
    )
    bucket_counts = {f"{value:.1f}": 0 for value in AESTHETIC_AUDIT_BUCKETS}
    invalid_counts = dict.fromkeys(AESTHETIC_AUDIT_REASONS, 0)
    decisions = {state.value: 0 for state in ReviewState}
    items = []
    total = 0
    for row in session.execute(query):
        if row.sample_id is None:
            total += row.matched
            if row.reason:
                invalid_counts[row.reason] += row.n
            else:
                bucket_counts[f"{row.bucket:.1f}"] += row.n
            if row.eligible:
                decisions[row.decision or ReviewState.PENDING_REVIEW.value] += row.n
            continue
        items.append(
            AestheticAuditCandidateView(
                sample_id=row.sample_id,
                relative_path=row.relative_path,
                artist_scope=row.artist_scope,
                score=row.score,
                bucket=row.bucket,
                reason_code=row.reason,
                review_eligible=bool(row.eligible),
                decision=row.decision,
                decision_source="human" if row.decision else "none",
            )
        )
    return AestheticAuditListView(
        items=tuple(items),
        total=total,
        bucket_counts=bucket_counts,
        invalid_counts=invalid_counts,
        pending=decisions[ReviewState.PENDING_REVIEW.value],
        approved_keep=decisions[ReviewState.APPROVED_KEEP.value],
        approved_exclude=decisions[ReviewState.APPROVED_EXCLUDE.value],
        offset=offset,
        limit=limit,
    )
