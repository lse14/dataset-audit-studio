from __future__ import annotations

from collections import Counter, defaultdict, deque
from pathlib import Path

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from dataset_audit_studio.database.enums import ArtifactState
from dataset_audit_studio.database.models import (
    Artifact,
    ClusterMembership,
    Evidence,
    ModelResult,
    ResolutionAssessment,
    ReviewDecision,
    Sample,
)
from dataset_audit_studio.runtime import PROJECT_ROOT
from dataset_audit_studio.scanner.types import ManifestInfo, ScannedMedia

UNREADABLE_SHA256 = "0" * 64


def prepare_scan(session: Session, task_id: str) -> None:
    session.execute(update(Sample).where(Sample.task_id == task_id).values(scan_state="missing"))


def _moved_candidates(
    session: Session,
    *,
    task_id: str,
    missing: tuple[ScannedMedia, ...],
    active_paths: set[str],
) -> dict[str, deque[Sample]]:
    # A previous sample can be consumed by at most one new path. Keep
    # relative-path order for identical files and reserve all active paths.
    needed = Counter(
        item.source_sha256 for item in missing if item.source_sha256 != UNREADABLE_SHA256
    )
    moved: dict[str, deque[Sample]] = defaultdict(deque)
    if not needed:
        return moved
    rows = session.scalars(
        select(Sample)
        .where(
            Sample.task_id == task_id,
            Sample.source_sha256.in_(tuple(needed)),
            Sample.scan_state == "missing",
        )
        .order_by(Sample.relative_path)
        .execution_options(yield_per=256)
    )
    for candidate in rows:
        digest = candidate.source_sha256
        if digest in needed and candidate.relative_path not in active_paths:
            moved[digest].append(candidate)
            needed[digest] -= 1
            if not needed[digest]:
                del needed[digest]
            if not needed:
                break
    return moved


def _clear_old_outputs(
    session: Session, *, existing: list[str], changed: list[str], config_hash: str
) -> None:
    if changed:
        for model in (ModelResult, Evidence, ClusterMembership, Artifact):
            session.execute(delete(model).where(model.sample_id.in_(changed)))
        session.execute(
            update(ReviewDecision)
            .where(ReviewDecision.sample_id.in_(changed), ReviewDecision.is_active.is_(True))
            .values(is_active=False)
        )
    if existing:
        session.execute(
            delete(Evidence).where(
                Evidence.sample_id.in_(existing),
                or_(
                    Evidence.source == "scanner",
                    Evidence.source.like("technical_metrics_v%"),
                ),
            )
        )
        session.execute(
            delete(ResolutionAssessment).where(
                ResolutionAssessment.sample_id.in_(existing),
                ResolutionAssessment.config_hash == config_hash,
            )
        )


def _insert_scanner_outputs(
    session: Session, pairs: list[tuple[Sample, ScannedMedia]], *, config_hash: str
) -> None:
    # Neither scanner output needs generated IDs. Use two executemany calls
    # per chunk instead of returning each resolution's row ID individually.
    evidence_rows = []
    assessments = []
    for sample, item in pairs:
        for metric in item.evidence:
            numeric = (
                float(metric.value)
                if isinstance(metric.value, (int, float)) and not isinstance(metric.value, bool)
                else None
            )
            threshold_numeric = (
                float(metric.threshold)
                if isinstance(metric.threshold, (int, float))
                and not isinstance(metric.threshold, bool)
                else None
            )
            algorithm_version = str(metric.metadata.get("algorithm_version", metric.source))
            evidence_rows.append(
                {
                    "task_id": sample.task_id,
                    "sample_id": sample.id,
                    "code": metric.code,
                    "source": metric.source,
                    "value_json": metric.value,
                    "threshold_json": metric.threshold,
                    "value_number": numeric,
                    "threshold_number": threshold_numeric,
                    "metadata_json": dict(metric.metadata),
                    "severity": metric.severity,
                    "review_only": metric.review_only,
                    "bbox_json": None,
                    "algorithm_version": algorithm_version,
                }
            )

        for assessment in item.resolutions:
            assessments.append(
                {
                    "task_id": sample.task_id,
                    "sample_id": sample.id,
                    "resolution": assessment.resolution,
                    "config_hash": config_hash,
                    "area_pixels": assessment.area_pixels,
                    "minimum_area": assessment.minimum_area,
                    "area_pass": assessment.area_pass,
                    "bucket_width": assessment.bucket_width,
                    "bucket_height": assessment.bucket_height,
                    "upscale_factor": assessment.upscale_factor,
                    "crop_loss": assessment.crop_loss,
                    "aspect_ratio": assessment.aspect_ratio,
                    "eligible": assessment.eligible,
                    "risk_codes": list(assessment.risk_codes),
                }
            )
    if evidence_rows:
        session.execute(Evidence.__table__.insert(), evidence_rows)
    if assessments:
        session.execute(ResolutionAssessment.__table__.insert(), assessments)


def upsert_scanned_batch(
    session: Session,
    *,
    task_id: str,
    config_hash: str,
    active_paths: set[str],
    items: tuple[ScannedMedia, ...],
    algorithm_version: str,
) -> None:
    # Bound bind counts independently of the configured inference batch.
    # All chunks remain in the caller's checkpoint transaction.
    for start in range(0, len(items), 500):
        _upsert_chunk(
            session,
            task_id=task_id,
            config_hash=config_hash,
            active_paths=active_paths,
            items=items[start : start + 500],
            algorithm_version=algorithm_version,
        )


def _upsert_chunk(
    session: Session,
    *,
    task_id: str,
    config_hash: str,
    active_paths: set[str],
    items: tuple[ScannedMedia, ...],
    algorithm_version: str,
) -> None:
    current = {
        sample.relative_path: sample
        for sample in session.scalars(
            select(Sample).where(
                Sample.task_id == task_id,
                Sample.relative_path.in_(tuple(item.relative_path for item in items)),
            )
        )
    }
    moved = _moved_candidates(
        session,
        task_id=task_id,
        active_paths=active_paths,
        missing=tuple(item for item in items if item.relative_path not in current),
    )
    existing: list[str] = []
    changed: list[str] = []
    pairs: list[tuple[Sample, ScannedMedia]] = []
    for item in items:
        sample = current.get(item.relative_path)
        if sample is None and (candidates := moved.get(item.source_sha256)):
            sample = candidates.popleft()
        is_new = sample is None
        if sample is None:
            sample = Sample(
                task_id=task_id,
                relative_path=item.relative_path,
                source_size=item.source_size,
                source_mtime_ns=item.source_mtime_ns,
                source_sha256=item.source_sha256,
                media_kind=item.media_kind,
                artist_scope=item.artist_scope,
                scan_state=item.scan_state,
            )
            session.add(sample)
        else:
            existing.append(sample.id)

        verified_source = item.source_sha256 != UNREADABLE_SHA256
        pixel_changed = not is_new and verified_source and sample.pixel_sha256 != item.pixel_sha256
        if pixel_changed:
            changed.append(sample.id)
        sample.relative_path = item.relative_path
        sample.source_size = item.source_size
        sample.source_mtime_ns = item.source_mtime_ns
        if verified_source or is_new:
            sample.source_sha256 = item.source_sha256
            sample.pixel_sha256 = item.pixel_sha256
            sample.encoded_width = item.encoded_width
            sample.encoded_height = item.encoded_height
            sample.display_width = item.display_width
            sample.display_height = item.display_height
            sample.frame_count = item.frame_count
            sample.is_animated = item.is_animated
            sample.exif_orientation = item.exif_orientation
            sample.extracted_frame_path = item.extracted_frame_path
            sample.export_requires_render = item.export_requires_render
            sample.phash = item.phash
            sample.colorhash = item.colorhash
        sample.media_kind = item.media_kind
        sample.artist_scope = item.artist_scope
        sample.scan_state = item.scan_state
        sample.scan_algorithm_version = algorithm_version

        pairs.append((sample, item))

    # Allocate new IDs and satisfy foreign keys once, before writing evidence.
    session.flush()
    _clear_old_outputs(session, existing=existing, changed=changed, config_hash=config_hash)
    _insert_scanner_outputs(session, pairs, config_hash=config_hash)


def upsert_manifest_artifact(
    session: Session,
    *,
    task_id: str,
    config_hash: str,
    manifest: ManifestInfo,
    project_root: Path | None = None,
) -> Artifact:
    cache_key = f"{config_hash}:{manifest.sha256}"
    artifact = session.scalar(
        select(Artifact).where(
            Artifact.task_id == task_id,
            Artifact.kind == "scan_manifest",
            Artifact.cache_key == cache_key,
        )
    )
    project_root = (project_root or PROJECT_ROOT).resolve(strict=False)
    relative_path = manifest.path.relative_to(project_root).as_posix()
    metadata = {
        "item_count": manifest.item_count,
        "ignored_reparse_count": manifest.ignored_reparse_count,
        "ignored_directory_count": manifest.ignored_directory_count,
    }
    if artifact is None:
        artifact = Artifact(
            task_id=task_id,
            sample_id=None,
            kind="scan_manifest",
            phase="scanning",
            cache_key=cache_key,
            path=relative_path,
            sha256=manifest.sha256,
            size_bytes=manifest.path.stat().st_size,
            state=ArtifactState.READY.value,
            metadata_json=metadata,
        )
        session.add(artifact)
    else:
        artifact.path = relative_path
        artifact.sha256 = manifest.sha256
        artifact.size_bytes = manifest.path.stat().st_size
        artifact.state = ArtifactState.READY.value
        artifact.metadata_json = metadata
    session.flush()
    return artifact


def project_cache_path(
    relative_path: str | None,
    *,
    project_root: Path | None = None,
) -> Path | None:
    if relative_path is None:
        return None
    project_root = (project_root or PROJECT_ROOT).resolve(strict=False)
    path = project_root.joinpath(*Path(relative_path).parts).resolve(strict=False)
    path.relative_to(project_root)
    return path
