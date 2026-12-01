"""Pinned DeepGHS CCIP identity for the character-consistency gate.

The absolute difference threshold is the published same-character F1 operating
point for ``ccip-caformer-24-randaug-pruned`` only
(``metrics.json`` ``threshold``, also ``imgutils.metrics.ccip_default_threshold``).
Other CCIP variants use different thresholds and must not be mixed in.

``CCIP_OUTLIER_SIGMA`` reuses the SigLIP2 character-gate sigma so the relative
check has the same shape (mean ± sigma on the core). It is not an independently
calibrated CCIP operating point.
"""

from __future__ import annotations

CCIP_MODEL_ID = "ccip_caformer_24_randaug_pruned"
CCIP_MODEL_VARIANT = "ccip-caformer-24-randaug-pruned"
CCIP_INPUT_SIZE = 384
CCIP_FEATURE_FILE = "ccip-caformer-24-randaug-pruned/model_feat.onnx"
CCIP_METRIC_FILE = "ccip-caformer-24-randaug-pruned/model_metrics.onnx"
CCIP_METRICS_JSON = "ccip-caformer-24-randaug-pruned/metrics.json"
# Official same-character decision: difference <= this value.
CCIP_SAME_CHARACTER_DIFFERENCE_THRESHOLD = 0.17847511429108218
CCIP_OUTLIER_SIGMA = 2.2
CCIP_MAX_ITERATIONS = 2
CCIP_FUSION = "and"
CCIP_MISSING_POLICY = "withhold_outliers"
# Matches imgutils CCIP preprocess: bilinear 384, CLIP mean/std, no EXIF transpose.
CCIP_PREPROCESS_VERSION = "imgutils-ccip-bilinear-384-clip-norm-v1"
HIERARCHY_COMPONENT_ID = "cluster.hierarchy"
CHARACTER_PROFILE = "character_concept"


def character_runtime_model_ids(
    profile: object,
    component_id: str,
    model_ids: tuple[str, ...],
) -> tuple[str, ...]:
    """Request CCIP for character hierarchy without changing other profiles.

    The persisted component plan keeps the manifest model list so an existing
    task config hash still matches. Callers that are about to download or load
    weights append the CCIP model here.
    """

    if profile != CHARACTER_PROFILE or component_id != HIERARCHY_COMPONENT_ID:
        return model_ids
    if CCIP_MODEL_ID in model_ids:
        return model_ids
    return (*model_ids, CCIP_MODEL_ID)
