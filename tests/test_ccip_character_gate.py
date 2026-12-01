from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from dataset_audit_studio.app.component_task_config import ComponentTaskConfigMaterializer
from dataset_audit_studio.app.modular_clustering_coordinator import (
    build_clustering_component_plan,
)
from dataset_audit_studio.app.profile_materialization import materialize_profile
from dataset_audit_studio.components.cluster_hierarchy import algorithm
from dataset_audit_studio.components.cluster_hierarchy.ccip import (
    CCIP_FEATURE_FILE,
    CCIP_METRIC_FILE,
    CCIP_METRICS_JSON,
    CCIP_MODEL_ID,
    CCIP_SAME_CHARACTER_DIFFERENCE_THRESHOLD,
)
from dataset_audit_studio.components.cluster_hierarchy.ccip_runtime import (
    CcipOnnxRuntime,
    preprocess_ccip_image,
)
from dataset_audit_studio.core.model_assets import AssetFile, ModelAsset, RuntimeAssets
from dataset_audit_studio.model_adapters.registry import DEFAULT_REGISTRY
from dataset_audit_studio.model_adapters.validation import _validate_onnx_container
from PIL import Image


class _Port:
    def __init__(self, name: str) -> None:
        self.name = name


class _Session:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.seen: np.ndarray | None = None

    def get_inputs(self):
        return [_Port("input")]

    def get_outputs(self):
        return [_Port("output")]

    def run(self, _names, feeds):
        data = feeds["input"]
        self.seen = data
        if self.kind == "feature":
            return [np.ones((data.shape[0], 768), dtype=np.float32)]
        return [np.full((data.shape[0], data.shape[0]), 0.2, dtype=np.float32)]


def test_ccip_registry_pins_the_default_variant() -> None:
    model = DEFAULT_REGISTRY.get(CCIP_MODEL_ID)
    assert model.loader == "ccip_character_identity_onnx_v1"
    assert model.source.repository == "deepghs/ccip_onnx"
    assert model.source.revision == "eb2acdd29af1703388d3d0c04221add322bc9110"
    assert model.purpose == "character_identity"
    assert [file.path for file in model.files] == [
        CCIP_METRICS_JSON,
        CCIP_FEATURE_FILE,
        CCIP_METRIC_FILE,
    ]
    assert model.files[1].size == 150_248_245
    assert model.files[1].sha256 == (
        "4ea118d16496274f4f6e08d3afc768cc592389e8f7f32f8732ce2215c228ac5f"
    )


def test_character_plan_requests_ccip_only_for_character_hierarchy() -> None:
    def model_ids(profile: str) -> dict[str, tuple[str, ...]]:
        components = materialize_profile(profile)["components"]
        config = ComponentTaskConfigMaterializer().materialize(
            components,
            profile=profile,
            require_profile=True,
        )
        return {
            item.component_id: item.model_ids
            for item in build_clustering_component_plan(config)
        }

    character = model_ids("character_concept")
    assert character["cluster.hierarchy"] == (CCIP_MODEL_ID,)
    assert CCIP_MODEL_ID not in character["embedding.semantic"]
    assert model_ids("artist_concept")["cluster.hierarchy"] == ()
    assert model_ids("general")["cluster.hierarchy"] == ()


def test_ccip_preprocess_matches_imgutils_layout(tmp_path: Path) -> None:
    image = Image.new("RGB", (8, 4), (255, 0, 0))
    array = preprocess_ccip_image(image)
    assert array.shape == (3, 384, 384)
    expected = (1.0 - 0.48145466) / 0.26862954
    assert array[0, 0, 0] == pytest.approx(expected, rel=1e-5)
    assert array[1, 0, 0] == pytest.approx((0.0 - 0.4578275) / 0.26130258, rel=1e-5)

    feature = _Session("feature")
    metric = _Session("metric")
    path = tmp_path / "red.png"
    image.save(path)
    matrix = CcipOnnxRuntime(feature, metric).differences((path,))
    assert feature.seen is not None
    assert feature.seen.shape == (1, 3, 384, 384)
    assert matrix.shape == (1, 1)
    assert matrix[0, 0] == pytest.approx(0.2)


def test_missing_ccip_install_does_not_open_a_session(tmp_path: Path) -> None:
    assets = RuntimeAssets(models_root=str(tmp_path), models=())
    assert CcipOnnxRuntime.open(assets) is None


def test_mismatched_ccip_threshold_withholds_the_runtime(tmp_path: Path) -> None:
    root = tmp_path / "ccip"
    metrics = root / CCIP_METRICS_JSON
    metrics.parent.mkdir(parents=True)
    metrics.write_text(json.dumps({"threshold": 0.5}), encoding="utf-8")
    asset = ModelAsset(
        model_id=CCIP_MODEL_ID,
        loader="ccip_character_identity_onnx_v1",
        root=str(root),
        files=(
            AssetFile(
                path=CCIP_METRICS_JSON,
                size=metrics.stat().st_size,
                sha256="a" * 64,
                mtime_ns=metrics.stat().st_mtime_ns,
            ),
        ),
        dependencies=(),
        is_custom=False,
        base_model_id=None,
    )
    with pytest.raises(RuntimeError, match="threshold"):
        CcipOnnxRuntime.from_asset(asset)
    opened = CcipOnnxRuntime.open(
        RuntimeAssets(models_root=str(tmp_path), models=(asset,))
    )
    assert opened is None


def test_onnx_container_rejects_text_payloads(tmp_path: Path) -> None:
    path = tmp_path / "model.onnx"
    path.write_text("{not onnx}", encoding="utf-8")
    with pytest.raises(Exception, match="binary protobuf"):
        _validate_onnx_container(path)
    path.write_bytes(b"\x08\x03onnx-bytes")
    _validate_onnx_container(path)


def test_ccip_absolute_threshold_keeps_the_official_same_character_boundary() -> None:
    count = 6
    matrix = np.full((count, count), 0.02, dtype=np.float64)
    np.fill_diagonal(matrix, 0.0)
    matrix[-1, :] = CCIP_SAME_CHARACTER_DIFFERENCE_THRESHOLD
    matrix[:, -1] = CCIP_SAME_CHARACTER_DIFFERENCE_THRESHOLD
    matrix[-1, -1] = 0.0
    assessments = algorithm.analyze_ccip_scope(
        tuple(f"s-{index}" for index in range(count)),
        matrix,
    )
    assert assessments[-1].review_required is False

    matrix[-1, :] = CCIP_SAME_CHARACTER_DIFFERENCE_THRESHOLD + 0.05
    matrix[:, -1] = CCIP_SAME_CHARACTER_DIFFERENCE_THRESHOLD + 0.05
    matrix[-1, -1] = 0.0
    flagged = algorithm.analyze_ccip_scope(
        tuple(f"s-{index}" for index in range(count)),
        matrix,
    )
    assert flagged[-1].review_required is True
    assert flagged[-1].reason == "ccip_difference_above_scope_threshold"
