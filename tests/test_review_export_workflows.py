"""Integration tests from scanner through review decisions, preview and export."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import av
import pytest
from dataset_audit_studio.adapters.style_repository import StyleRepository
from dataset_audit_studio.app.component_task_config import ComponentTaskConfigMaterializer
from dataset_audit_studio.app.duplicate_evidence import DuplicateEvidenceProducer
from dataset_audit_studio.app.profile_materialization import materialize_profile
from dataset_audit_studio.components.artist_style.config import StyleConfig
from dataset_audit_studio.components.artist_style.contracts import StyleAssessment
from dataset_audit_studio.database.base import utc_now
from dataset_audit_studio.database.migrate import downgrade_database, upgrade_database
from dataset_audit_studio.database.models import (
    ComponentRun,
    Evidence,
    ExportRun,
    ReviewDecision,
    Sample,
    Task,
    TaskEvent,
)
from dataset_audit_studio.export.rewrite import backup_root
from dataset_audit_studio.export.service import DatasetExporter
from dataset_audit_studio.export.tree_publisher import ExportTreePublisher
from dataset_audit_studio.export_runs import executor
from dataset_audit_studio.export_runs.errors import ExportRunError
from dataset_audit_studio.export_runs.executor import ExportRunExecutor
from dataset_audit_studio.export_runs.planner import ExportRunPlanner
from dataset_audit_studio.export_runs.service import ExportRunService
from dataset_audit_studio.jobs.service import TaskService
from dataset_audit_studio.main import create_app
from dataset_audit_studio.scanner.service import DatasetScanner
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, select


@pytest.fixture
def lab(tmp_path):
    app = create_app(
        database_path=tmp_path / "test.db",
        project_root=tmp_path,
        enforce_runtime=False,
        start_worker=False,
        prewarm_picker=False,
    )
    (tmp_path / "source").mkdir()
    (tmp_path / "dest").mkdir()
    with TestClient(app) as client:
        yield client, app.state.database, tmp_path


def scan(db, root, *, status="completed", workers=1, profile="general", export_options=None):
    tasks = TaskService(db)
    components = materialize_profile(profile)["components"]
    components["media.scan"]["config"].update(cpu_workers=workers, resolutions=[512])
    components["export.dataset"]["config"].update(export_options or {})
    config = ComponentTaskConfigMaterializer().materialize(
        components, profile=profile, require_profile=True
    )
    task = tasks.create_task(
        name="review",
        source_root=str(root / "source"),
        output_root=str(root / "dest") if export_options else None,
        config=config,
    )
    tasks.queue_task(task.id)
    claimed = tasks.claim_next(owner="probe", lease_seconds=300)
    summary = DatasetScanner(tasks, project_root=root).run_scanning(claimed.token)
    assert summary.valid == summary.discovered > 0, summary
    # Jump over GPU scoring, isolating the real scanner and copy-export workflow.
    with db.write_session() as session:
        row = session.get(Task, task.id)
        row.status = status
        row.resume_state = None
    return tasks.get_task(task.id)


def image(path, color="red", size=512):
    path.parent.mkdir(exist_ok=True, parents=True)
    main = Image.new("RGB", (size, size), color)
    alternate = Image.new("RGB", main.size, "blue")
    if path.suffix in {".gif", ".webp"}:
        main.save(
            path, save_all=True, append_images=[alternate], duration=50, loop=0, lossless=True
        )
    elif path.suffix == ".mp4":
        with av.open(str(path), mode="w") as container:
            stream = container.add_stream("mpeg4", rate=2)
            stream.width = stream.height = size
            stream.pix_fmt = "yuv420p"
            for frame in (main, alternate):
                for packet in stream.encode(av.VideoFrame.from_image(frame)):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)
    else:
        main.save(path)


def settings(root, **kwargs):
    return {"output_root": str(root / "dest"), "minimum_resolution": 512, **kwargs}


def preview(client, task, root, **kwargs):
    response = client.post(
        f"/api/tasks/{task.id}/export-runs/preview", json=settings(root, **kwargs)
    )
    return response


@pytest.mark.parametrize(
    "suffix,status",
    [
        (".png", "completed"),
        (".gif", "evidence_review"),
        (".webp", "completed"),
        (".mp4", "completed"),
    ],
)
def test_accepted_media_can_be_exported(lab, suffix, status):
    client, db, root = lab
    image(root / "source" / ("frame" + suffix))
    task = scan(db, root, status=status)
    with db.read_session() as session:
        sample = session.scalar(select(Sample))
        if suffix != ".png":
            assert sample.export_requires_render and (root / sample.extracted_frame_path).is_file()
    response = preview(client, task, root)
    assert response.status_code == 200, response.text
    assert response.json()["included_count"] == 1


def test_missing_file_is_a_controlled_error(lab):
    client, db, root = lab
    path = root / "source" / "sample.png"
    image(path)
    task = scan(db, root)
    path.rename(path.with_name("renamed.png"))
    response = preview(client, task, root)
    assert response.status_code == 409, response.text


def test_filtered_folder_does_not_block_output(lab):
    client, db, root = lab
    for name in ("group/a.png", "1_group/b.png", "1_group/c.png"):
        image(root / "source" / name)
    task = scan(db, root)
    response = preview(client, task, root, minimum_folder_images=2, add_repeat_prefix=True)
    assert response.status_code == 200, response.text
    assert response.json()["included_count"] == 2


def test_transcode_is_current_when_reusing_source_path(lab):
    client, db, root = lab
    src = root / "source" / "same.bmp"
    image(src, "red")
    first = src.stat()
    original = hashlib.sha256(src.read_bytes()).hexdigest()
    task1 = scan(db, root)
    service = ExportRunService(db)
    params = settings(root, image_format="png")
    service.preview(task1.id, **params)
    image(src, "blue")
    os.utime(src, ns=(first.st_atime_ns, first.st_mtime_ns))
    assert src.stat().st_size == first.st_size and src.stat().st_mtime_ns == first.st_mtime_ns
    new_hash = hashlib.sha256(src.read_bytes()).hexdigest()
    assert original != new_hash
    task2 = scan(db, root)
    with db.read_session() as session:
        row = session.scalar(select(Sample).where(Sample.task_id == task2.id))
        assert row.source_sha256 == new_hash
    snap = service.preview(task2.id, **params)
    run = service.create(task2.id, preview_digest=snap.preview_digest, **params)
    claim = TaskService(db).claim_next(owner="export", lease_seconds=120)
    assert claim.token.export_run_id == run.id
    result = ExportRunExecutor(db, project_root=root).run(claim.token)
    assert result.status == "completed", result.error_message
    output = next((root / "dest").rglob("*.png"))
    with Image.open(output) as produced, Image.open(src) as current:
        color = produced.convert("RGB").getpixel((0, 0))
        expected = current.convert("RGB").getpixel((0, 0))
        assert color == expected, "Export used a stale image for a freshly scanned task"


def test_no_source_hash_under_writer_lock(lab, monkeypatch):
    import dataset_audit_studio.core.file_integrity as integrity
    from dataset_audit_studio.export_runs import planner

    client, db, root = lab
    for name in ("a.png", "b.png", "c.png"):
        image(root / "source" / name)
    task = scan(db, root)
    service = ExportRunService(db)
    params = settings(root)
    locked = False
    hits = []
    original_write = db.write_session
    original_hash = integrity.sha256_file

    @contextmanager
    def track_lock():
        nonlocal locked
        with original_write() as session:
            locked = True
            try:
                yield session
            finally:
                locked = False

    def track_hash(path):
        if path.parent == root / "source":
            hits.append((path.name, locked))
        return original_hash(path)

    monkeypatch.setattr(db, "write_session", track_lock)
    monkeypatch.setattr(integrity, "sha256_file", track_hash)
    monkeypatch.setattr(planner, "sha256_file", track_hash)
    snap = service.preview(task.id, **params)
    preview_count = len(hits)
    service.create(task.id, preview_digest=snap.preview_digest, **params)
    assert preview_count == len(hits) - preview_count == 3
    assert not any(inside for _, inside in hits), hits


def test_repeated_animation_in_shared_extraction_cache(lab):
    _, db, root = lab
    path = root / "source" / "sample.gif"
    image(path, size=768)
    for i in range(3):
        shutil.copyfile(path, path.with_name(f"copy-{i}.gif"))
    task = scan(db, root, workers=4)
    frames = list((root / "data" / "tasks" / task.id / "extracted_frames").glob("*.png"))
    assert len(frames) == 1


@pytest.mark.parametrize("which", ["staging", "published"])
def test_lease_survives_tree_verification(lab, monkeypatch, which):
    _, db, root = lab
    for idx in range(3):
        image(root / "source" / f"{idx}.png", color=(idx, 50, 55))
    task = scan(db, root)
    svc = ExportRunService(db)
    params = settings(root)
    snap = svc.preview(task.id, **params)
    run = svc.create(task.id, **params, preview_digest=snap.preview_digest)
    clock = [utc_now()]
    monkeypatch.setattr(executor, "utc_now", lambda: clock[0])
    tasks = TaskService(db, clock=lambda: clock[0])

    class SimulatedSlowStorage(ExportTreePublisher):
        def verify_tree(self, current, plan):
            self.verify_tree_layout(current, plan)
            stage = "published" if current == root / "dest" else "staging"
            for file in plan.files:
                self.verify_file(current, file)
                if stage == which:
                    clock[0] += timedelta(seconds=80)

    runner = executor.ExportRunExecutor(
        db, project_root=root, tree_publisher=SimulatedSlowStorage()
    )
    claim = tasks.claim_next(owner="export", lease_seconds=300)
    assert claim.token.export_run_id == run.id
    result = runner.run(claim.token)
    assert result.status == "completed", result.error_message


def _rewrite_task(lab, stem, *, extra_events=False, shared=False):
    client, db, root = lab
    path = root / "source" / (stem + ".png")
    image(path, size=192)
    image(root / "source" / ((stem if shared else "good") + ".jpg"), size=768)
    text = path.with_suffix(".json")
    text.write_bytes(b'{"marker":"synthetic annotation, must survive"}')
    task = scan(
        db,
        root,
        status="evidence_review",
        export_options={"mode": "rewrite", "backup_enabled": True, "keep_annotation_files": False},
    )
    assert task.config["export"]["mode"] == "rewrite"
    if extra_events:
        with db.write_session() as s:
            top = s.scalar(select(func.max(TaskEvent.sequence)))
            for i in range(top + 1, 202):
                s.add(
                    TaskEvent(
                        task_id=task.id, sequence=i, event_type="batch_committed", payload_json={}
                    )
                )
    return task


def _run_confirmed_rewrite(lab, task):
    client, db, root = lab
    assert Path(task.source_root).resolve() == (root / "source").resolve()
    assert (root / "source").parent.resolve() == db.path.parent.resolve()
    base = f"/api/tasks/{task.id}"
    version = task.row_version
    preview = client.post(base + "/rewrite-preview")
    assert preview.status_code == 200, preview.text
    confirmation = client.post(
        base + "/rewrite-preview/confirm",
        json={"preview_digest": preview.json()["preview_digest"], "expected_version": version},
    )
    assert confirmation.status_code == 200, confirmation.text
    version = confirmation.json()["row_version"]
    released = client.post(
        base + "/review-gate/release",
        json={"expected_gate": "evidence_review", "expected_version": version},
    )
    assert released.status_code == 200, released.text
    service = TaskService(db)
    claim = service.claim_next(owner="local-rewrite-review", lease_seconds=300)
    return DatasetExporter(service, project_root=root).run(claim.token)


@pytest.mark.parametrize("stem", ["ordinary", "manifest", "MANIFEST"])
def test_rewrite_roundtrip_preserves_original_annotation(lab, stem):
    client, db, root = lab
    task = _rewrite_task(lab, stem)
    original = {p.name: p.read_bytes() for p in (root / "source").iterdir()}
    result = _run_confirmed_rewrite(lab, task)
    backup = backup_root(root / "source", task.id)
    original_saved = any(
        p.read_bytes() == original[stem + ".json"] for p in backup.rglob("*") if p.is_file()
    )
    assert result.final_status == "completed"
    assert original_saved
    assert not (root / "source" / (stem + ".json")).exists()
    response = client.post(f"/api/tasks/{task.id}/rewrite-backup/restore", json={})
    assert response.status_code == 200, response.text
    assert {p.name: p.read_bytes() for p in (root / "source").iterdir()} == original


def test_rewrite_can_see_confirmation_after_200_events(lab):
    task = _rewrite_task(lab, "later", extra_events=True)
    result = _run_confirmed_rewrite(lab, task)
    assert result.final_status == "completed"


def test_review_changed_between_rewrite_confirmation_and_release_keeps_gate_open(lab):
    client, db, root = lab
    task = _rewrite_task(lab, "manifest")
    url = f"/api/tasks/{task.id}"
    preview = client.post(url + "/rewrite-preview").json()
    confirmed = client.post(
        url + "/rewrite-preview/confirm",
        json={"preview_digest": preview["preview_digest"], "expected_version": task.row_version},
    ).json()
    # A keep on an already retained image leaves the file digest unchanged.
    with db.write_session() as session:
        sample_id = session.scalar(select(Sample.id).where(Sample.relative_path == "good.jpg"))
        assert sample_id
        session.add(
            ReviewDecision(
                task_id=task.id,
                sample_id=sample_id,
                scope_type="sample",
                scope_id=sample_id,
                category="curated:risk",
                decision="approved_keep",
                source="human",
                context_json={},
                is_active=True,
            )
        )
    response = client.post(
        url + "/review-gate/release",
        json={"expected_gate": "evidence_review", "expected_version": confirmed["row_version"]},
    )
    assert response.status_code == 409
    assert TaskService(db).get_task(task.id).status == "evidence_review"
    assert (root / "source" / "manifest.json").is_file()
    assert not backup_root(root / "source", task.id).exists()


def test_shared_annotation_kept_for_surviving_sibling(lab):
    client, db, root = lab
    task = _rewrite_task(lab, "shared", shared=True)
    response = client.post(f"/api/tasks/{task.id}/rewrite-preview")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["curated_sample_count"] == 1
    assert "shared.json" not in data["relative_paths"]


def test_release_without_preview_does_not_leave_review(lab):
    client, db, root = lab
    task = _rewrite_task(lab, "unconfirmed")
    response = client.post(
        f"/api/tasks/{task.id}/review-gate/release",
        json={"expected_gate": "evidence_review", "expected_version": task.row_version},
    )
    assert response.status_code == 409
    assert TaskService(db).get_task(task.id).status == "evidence_review"


def duplicates(db, root):
    for name in ("a", "b", "c"):
        image(root / "source" / f"{name}.png")
    task = scan(db, root, status="evidence_review")
    groups = DuplicateEvidenceProducer(db).produce(task.id, task.config_hash)
    assert groups.exact_groups == 1
    with db.write_session() as s:
        metrics = s.scalar(
            select(ComponentRun).where(
                ComponentRun.task_id == task.id, ComponentRun.component_id == "metrics.technical"
            )
        )
        if metrics:
            metrics.status = "completed"
        else:
            s.add(
                ComponentRun(
                    task_id=task.id,
                    component_id="metrics.technical",
                    component_version="1.0.0",
                    phase="cpu_metrics",
                    phase_order=20,
                    execution="cpu_process",
                    status="completed",
                    config_hash=task.config_hash,
                    config_digest="d" * 64,
                    normalized_config_json={},
                    dependency_ids_json=[],
                    model_ids_json=[],
                    checkpoint_json={"component_complete": True},
                    completed_items=3,
                    total_items=3,
                    auto_enabled=False,
                )
            )
        ids = list(s.scalars(select(Sample.id).order_by(Sample.relative_path)))
    return task, ids


def decide(client, task, ids, decision, topic="curated", evidence_type="exact_duplicate"):
    payload = {"sample_ids": ids, "decision": decision}
    if topic == "curated":
        payload["evidence_type"] = evidence_type
    response = client.post(f"/api/tasks/{task.id}/reviews/{topic}/decisions", json=payload)
    return response


def test_keep_one_does_not_keep_its_unreviewed_copies(lab):
    client, db, root = lab
    task, ids = duplicates(db, root)
    svc = ExportRunService(db)
    params = settings(root, exclude_exact_visual_duplicates=True)
    normal = svc.preview(task.id, **params)
    assert normal.included_count == 1
    assert decide(client, task, [ids[1]], "approved_keep").json()["changed"] == 1
    result = svc.preview(task.id, **params)
    assert result.included_count == 1, result.duplicate_groups
    assert result.duplicate_groups[0]["representative_sample_id"] == ids[1]
    assert decide(client, task, [ids[2]], "approved_keep").json()["changed"] == 1
    multiple = svc.preview(task.id, **params)
    assert multiple.included_count == 2
    assert "duplicate_multiple_manual_keeps" in multiple.warnings


def test_conflicting_submissions_cannot_empty_one_group(lab):
    client, db, root = lab
    task, ids = duplicates(db, root)
    assert decide(client, task, ids[:2], "approved_exclude").json()["changed"] == 2
    response = decide(client, task, ids[2:], "approved_exclude")
    after = client.get(
        f"/api/tasks/{task.id}/reviews/duplicates/audit?evidence_type=exact_duplicate"
    )
    remaining = after.json()["items"][0]["effective_retained_count"]
    result = client.post(
        f"/api/tasks/{task.id}/export-runs/preview",
        json=settings(root, exclude_exact_visual_duplicates=True),
    )
    assert response.status_code == 409
    assert remaining == 1
    assert result.status_code == 200, result.text


def styles(db, root, *, outlier=False):
    for i in range(8):
        image(root / "source" / "artist" / f"{i}.png", (80 + i, 40, 20))
    task = scan(db, root, status="evidence_review", profile="artist_concept")
    repo = StyleRepository(project_root=root)
    config = StyleConfig.from_task_config(task.config)
    assert config.enabled
    with db.write_session() as s:
        (scope,) = repo.list_scopes(s, task)
        assert len(scope.samples) == 8
        assessments = []
        for i, sample in enumerate(scope.samples):
            flag = i == 0 and outlier
            assessments.append(
                StyleAssessment(
                    sample_id=sample.sample_id,
                    style_score=14.0 if flag else 80.0,
                    lsnet_average_similarity=0.82,
                    lsnet_average_score=82.0,
                    gram_average_similarity=0.8,
                    gram_average_score=80.0,
                    gram_centroid_distance=0.2,
                    gram_centroid_score=80.0,
                    dino_average_similarity=0.75,
                    dino_guardrail_score=75.0,
                    color_histogram_l1=0.06,
                    core_member=not flag,
                    strong_outlier=flag,
                    review_required=flag,
                    outlier_reason="test" if flag else None,
                    iteration_removed=1 if flag else None,
                    lsnet_threshold=0.35,
                    gram_threshold=0.35,
                    dino_threshold=0.35,
                )
            )
        repo.persist_scope(
            s,
            task_id=task.id,
            scope=scope,
            assessments=tuple(assessments),
            model_sha256="a" * 64,
            config_hash=repo.scope_config_hash(scope, config),
            config=config,
            prepare=True,
        )
        first = scope.samples[0].sample_id
        s.add(
            Evidence(
                task_id=task.id,
                sample_id=first,
                code="ai_generated_probability",
                source="community_forensics",
                value_json=0.99,
                value_number=0.99,
                threshold_json=0.46,
                threshold_number=0.46,
                metadata_json={},
                severity="high",
                review_only=True,
                algorithm_version="test",
            )
        )
    return task, first


def test_ai_exclusion_does_not_invalidate_unrelated_style_scores(lab):
    client, db, root = lab
    task, first = styles(db, root)
    svc = ExportRunService(db)
    params = settings(root, style_outlier_mode="strong")
    before = svc.preview(task.id, **params)
    assert before.included_count == 8
    assert decide(client, task, [first], "approved_exclude", "ai").json()["changed"] == 1
    after = svc.preview(task.id, **params)
    assert after.included_count == 7
    assert after.exclusion_counts["style_provenance_mismatch"] == 0


def test_risk_decision_agrees_with_style_audit_and_export(lab):
    client, db, root = lab
    task, first = styles(db, root, outlier=True)
    assert (
        decide(client, task, [first], "approved_exclude", evidence_type="risk").json()["changed"]
        == 1
    )
    result = client.get(f"/api/tasks/{task.id}/reviews/style/audit")
    item = next(i for i in result.json()["items"] if i["sample_id"] == first)
    risk = client.get(f"/api/tasks/{task.id}/reviews/curated?evidence_type=risk")
    risk_item = next(i for i in risk.json()["items"] if i["sample_id"] == first)
    preview = ExportRunService(db).preview(task.id, **settings(root))
    assert preview.exclusion_counts["manual_exclude"] == 1
    assert item["decision"] == risk_item["decision"] == "approved_exclude"


def test_queued_snapshot_survives_migration_round_trip(lab):
    _, db, root = lab
    image(root / "source" / "a.png")
    task = scan(db, root)
    service = ExportRunService(db)
    params = settings(root)
    digest = service.preview(task.id, **params).preview_digest
    run = service.create(task.id, preview_digest=digest, **params)
    with db.read_session() as session:
        snapshot = session.get(ExportRun, run.id).input_snapshot_json
        assert snapshot["preview_digest"] == digest
        assert len(snapshot["files"]) == 1
    with db.engine.connect() as conn:
        raw = conn.exec_driver_sql(
            "SELECT payload FROM export_run_snapshots WHERE run_id = ?", (run.id,)
        ).scalar_one()
        assert json.loads(raw) == snapshot
    downgrade_database(db, "0001_clean_slate_schema")
    with db.engine.connect() as conn:
        raw = conn.exec_driver_sql(
            "SELECT input_snapshot_json FROM export_runs WHERE id = ?", (run.id,)
        ).scalar_one()
        assert json.loads(raw) == snapshot
    upgrade_database(db)
    with db.read_session() as session:
        assert session.get(ExportRun, run.id).input_snapshot_json == snapshot
    claim = TaskService(db).claim_next(owner="export", lease_seconds=300)
    result = ExportRunExecutor(db, project_root=root).run(claim.token)
    assert result.status == "completed", result.error_message
    assert len(list((root / "dest").rglob("*.png"))) == 1


def test_review_committed_during_file_hashing_invalidates_create(lab, monkeypatch):
    _, db, root = lab
    image(root / "source" / "a.png")
    image(root / "source" / "b.png")
    task = scan(db, root)
    service = ExportRunService(db)
    params = settings(root)
    digest = service.preview(task.id, **params).preview_digest
    original = ExportRunPlanner.finalize_plan

    def finalize(self, pending, **kwargs):
        result = original(self, pending, **kwargs)
        with db.write_session() as session:
            sample_id = session.scalar(select(Sample.id).where(Sample.task_id == task.id))
            session.add(
                ReviewDecision(
                    task_id=task.id,
                    sample_id=sample_id,
                    scope_type="sample",
                    scope_id=sample_id,
                    category="curated:risk",
                    decision="approved_exclude",
                    source="human",
                    context_json={},
                    is_active=True,
                )
            )
        return result

    monkeypatch.setattr(ExportRunPlanner, "finalize_plan", finalize)
    with pytest.raises(ExportRunError) as exc:
        service.create(task.id, preview_digest=digest, **params)
    assert exc.value.code == "export_preview_stale"
    assert service.list_for_task(task.id)[1] == 0


@pytest.mark.parametrize("event_count", [199, 200, 201, 230])
def test_event_tail_and_subsequent_cursor_are_contiguous(lab, event_count):
    client, db, root = lab
    image(root / "source" / "a.png")
    task = scan(db, root)
    with db.write_session() as session:
        current = session.scalar(select(func.max(TaskEvent.sequence)))
        session.add_all(
            [
                TaskEvent(
                    task_id=task.id, sequence=i, event_type="batch_committed", payload_json={}
                )
                for i in range(current + 1, event_count + 1)
            ]
        )
    url = f"/api/tasks/{task.id}/events"
    tail = client.get(url, params={"limit": 200, "latest": "true"}).json()
    assert [item["sequence"] for item in tail["items"]] == list(
        range(max(1, event_count - 199), event_count + 1)
    )
    assert tail["next_after"] == event_count
    with db.write_session() as session:
        session.add(
            TaskEvent(
                task_id=task.id,
                sequence=event_count + 1,
                event_type="batch_committed",
                payload_json={},
            )
        )
    missed = client.get(url, params={"after": tail["next_after"]}).json()
    assert [item["sequence"] for item in missed["items"]] == [event_count + 1]
    assert client.get(url, params={"limit": 1}).json()["items"][0]["sequence"] == 1
