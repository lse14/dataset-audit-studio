from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from dataset_audit_studio.adapters.dataset_workspace import DatasetWorkspaceRepository
from dataset_audit_studio.components.dataset_export.contracts import AestheticEvidence
from dataset_audit_studio.database.models import (
    Evidence,
    Sample,
)
from dataset_audit_studio.runtime import PROJECT_ROOT


class ExportRepository(DatasetWorkspaceRepository):
    def __init__(self, *, project_root: Path = PROJECT_ROOT) -> None:
        self.project_root = project_root.resolve(strict=False)

    def load_input(self, session, task, *, progress: Callable[[], None] | None = None):
        return self.load_curated(session, task, progress=progress)

    @staticmethod
    def load_aesthetic_evidence(
        session: Session,
        task,
        sample_ids: tuple[str, ...],
    ) -> tuple[AestheticEvidence, ...]:
        if not sample_ids:
            return ()
        selected = set(sample_ids)
        rows = session.scalars(
            select(Evidence)
            .where(
                Evidence.task_id == task.id,
                Evidence.code == "aesthetic_score",
            )
            .execution_options(yield_per=500)
            .order_by(Evidence.sample_id, Evidence.id)
        )
        evidence: list[AestheticEvidence] = []
        for row in rows:
            if row.sample_id not in selected:
                continue
            metadata = row.metadata_json if isinstance(row.metadata_json, dict) else {}
            value = row.value_json
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                value = row.value_number
            evidence.append(
                AestheticEvidence(
                    sample_id=row.sample_id,
                    value=value,
                    source=row.source,
                    model_id=metadata.get("model_id"),
                    config_hash=metadata.get("config_hash"),
                    algorithm_version=row.algorithm_version,
                )
            )
        return tuple(evidence)

    @staticmethod
    def rewrite_paths(
        session: Session,
        task,
        retained_sample_ids: set[str],
        *,
        keep_annotation: bool,
        progress: Callable[[], None] | None = None,
    ) -> tuple[Path, ...]:
        source_root = Path(task.source_root).resolve(strict=True)
        retained_stems: set[str] = set()
        paths: dict[Path, None] = {}
        for sample_id, relative in session.execute(
            select(Sample.id, Sample.relative_path).where(Sample.task_id == task.id)
            .order_by(Sample.relative_path)
            .execution_options(yield_per=500)
        ):
            if progress:
                progress()
            image = source_root / relative
            if sample_id in retained_sample_ids:
                retained_stems.add(str(image.with_suffix("")).casefold())
                continue
            image.resolve(strict=True).relative_to(source_root)
            paths[image] = None
        if not keep_annotation:
            for image in tuple(paths):
                if progress:
                    progress()
                if str(image.with_suffix("")).casefold() in retained_stems:
                    continue
                for path in (image.with_suffix(".txt"), image.with_suffix(".json")):
                    if path.is_file():
                        paths[path] = None
        return tuple(paths)
