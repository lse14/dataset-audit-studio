"""Local ONNX loader for DeepGHS CCIP character features.

This follows the official ``imgutils.metrics.ccip`` call pattern: ``model_feat.onnx``
embeds one character image, and ``model_metrics.onnx`` turns a stack of those
features into a pairwise difference matrix. Lower difference means more similar.
The comparison is the metric network, not cosine similarity.

Weights are read only from the project model directory. A missing install or a
failed session is reported as "no runtime" so the character gate can withhold
outliers instead of scoring with SigLIP2 alone.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from dataset_audit_studio.components.cluster_hierarchy.ccip import (
    CCIP_FEATURE_FILE,
    CCIP_INPUT_SIZE,
    CCIP_METRIC_FILE,
    CCIP_METRICS_JSON,
    CCIP_MODEL_ID,
    CCIP_SAME_CHARACTER_DIFFERENCE_THRESHOLD,
)
from dataset_audit_studio.core.model_assets import ModelAsset, RuntimeAssets

logger = logging.getLogger(__name__)

_CLIP_MEAN = np.asarray((0.48145466, 0.4578275, 0.40821073), dtype=np.float32)
_CLIP_STD = np.asarray((0.26862954, 0.26130258, 0.27577711), dtype=np.float32)
_FEATURE_BATCH = 8

CcipDifferenceProvider = Callable[[Sequence[Any]], np.ndarray | None]


def ccip_model_digest(assets: RuntimeAssets) -> str | None:
    try:
        model = assets.get(CCIP_MODEL_ID)
    except KeyError:
        return None
    digest = hashlib.sha256()
    for file in sorted(model.files, key=lambda item: item.path):
        digest.update(f"{CCIP_MODEL_ID}\0{file.path}\0{file.sha256}\n".encode())
    return digest.hexdigest()


def preprocess_ccip_image(image: Image.Image, size: int = CCIP_INPUT_SIZE) -> np.ndarray:
    """Match imgutils CCIP preprocessing for one RGB frame."""

    prepared = _flatten_alpha(image)
    resized = prepared.resize((size, size), resample=Image.BILINEAR)
    array = np.asarray(resized, dtype=np.float32) / 255.0
    array = (array - _CLIP_MEAN) / _CLIP_STD
    return np.transpose(array, (2, 0, 1))


def scope_character_ccip_differences(
    samples: Sequence[Any],
    *,
    runtime: CcipOnnxRuntime | None,
    provider: CcipDifferenceProvider | None,
) -> np.ndarray | None:
    """Return a pairwise difference matrix, or None when the gate cannot run."""

    if provider is not None:
        try:
            return provider(samples)
        except Exception:
            logger.warning(
                "CCIP difference provider failed; withholding character outliers",
                exc_info=True,
            )
            return None
    if runtime is None:
        return None
    try:
        paths = tuple(Path(sample.image_path) for sample in samples)
        return runtime.differences(paths)
    except Exception:
        logger.warning(
            "CCIP extraction failed; withholding character outliers",
            exc_info=True,
        )
        return None


class CcipOnnxRuntime:
    def __init__(self, feature_session: Any, metric_session: Any) -> None:
        self._feature = feature_session
        self._metric = metric_session

    @classmethod
    def open(cls, assets: RuntimeAssets) -> CcipOnnxRuntime | None:
        try:
            model = assets.get(CCIP_MODEL_ID)
        except KeyError:
            return None
        try:
            return cls.from_asset(model)
        except Exception:
            logger.warning(
                "CCIP weights could not be loaded; character outliers will be withheld",
                exc_info=True,
            )
            return None

    @classmethod
    def from_asset(cls, model: ModelAsset) -> CcipOnnxRuntime:
        _require_pinned_threshold(model.file_path(CCIP_METRICS_JSON))
        return cls(
            _open_session(model.file_path(CCIP_FEATURE_FILE)),
            _open_session(model.file_path(CCIP_METRIC_FILE)),
        )

    def differences(self, paths: tuple[Path, ...]) -> np.ndarray:
        if not paths:
            return np.zeros((0, 0), dtype=np.float32)
        features = self._embed_paths(paths)
        matrix = _run_session(self._metric, features)
        if matrix.shape != (len(paths), len(paths)):
            raise RuntimeError(
                "CCIP metric model returned an unexpected difference matrix"
            )
        return np.asarray(matrix, dtype=np.float32)

    def close(self) -> None:
        self._feature = None
        self._metric = None

    def _embed_paths(self, paths: tuple[Path, ...]) -> np.ndarray:
        rows: list[np.ndarray] = []
        batch: list[np.ndarray] = []
        for path in paths:
            batch.append(_load_preprocessed(path))
            if len(batch) >= _FEATURE_BATCH:
                rows.append(self._embed_batch(batch))
                batch = []
        if batch:
            rows.append(self._embed_batch(batch))
        stacked = np.concatenate(rows, axis=0)
        if stacked.ndim != 2 or stacked.shape[0] != len(paths):
            raise RuntimeError("CCIP feature model returned an unexpected shape")
        return np.ascontiguousarray(stacked, dtype=np.float32)

    def _embed_batch(self, batch: list[np.ndarray]) -> np.ndarray:
        data = np.stack(batch).astype(np.float32, copy=False)
        output = _run_session(self._feature, data)
        if output.ndim != 2 or output.shape[0] != len(batch):
            raise RuntimeError("CCIP feature model returned an unexpected batch")
        return output


def _flatten_alpha(image: Image.Image) -> Image.Image:
    has_alpha = image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info
    if has_alpha:
        rgba = image.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        composited = Image.alpha_composite(background, rgba)
        return composited.convert("RGB")
    if image.mode != "RGB":
        return image.convert("RGB")
    return image


def _load_preprocessed(path: Path) -> np.ndarray:
    with Image.open(path) as source:
        image = source.copy()
    try:
        return preprocess_ccip_image(image)
    finally:
        image.close()


def _require_pinned_threshold(path: Path) -> None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        threshold = float(payload["threshold"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError(f"CCIP metrics.json is unreadable: {path.name}") from error
    if abs(threshold - CCIP_SAME_CHARACTER_DIFFERENCE_THRESHOLD) > 1e-12:
        raise RuntimeError(
            "Installed CCIP metrics.json threshold does not match "
            f"{CCIP_MODEL_ID} ({threshold})"
        )


def _open_session(path: Path) -> Any:
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return ort.InferenceSession(
        str(path),
        sess_options=options,
        providers=["CPUExecutionProvider"],
    )


def _run_session(session: Any, data: np.ndarray) -> np.ndarray:
    if session is None:
        raise RuntimeError("CCIP ONNX session is closed")
    inputs = session.get_inputs()
    outputs = session.get_outputs()
    if len(inputs) != 1 or len(outputs) < 1:
        raise RuntimeError("CCIP ONNX session must have one input and one output")
    result = session.run([outputs[0].name], {inputs[0].name: data})
    if not result:
        raise RuntimeError("CCIP ONNX session returned no tensors")
    return np.asarray(result[0])
