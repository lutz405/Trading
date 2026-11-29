"""Training integration for validated FC1 feature candidates.

Resolver-only layer: it checks a candidate against FC1, FS1, FB1, PV1 and the
effective dataset/configuration, then produces the exact ordered feature set
and provenance payload consumed by ML Training.  It never trains or predicts.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tradingai.research import ml_feature_candidate_validation as fcv
from tradingai.research import ml_feature_engineering as fe
from tradingai.research import ml_feature_selection as fs
from tradingai.research import ml_feature_selection_evidence as fbe
from tradingai.research import ml_partition_evidence_verification as pve
from tradingai.research.ml_feature_engineering import content_sha256

INTEGRATION_VERSION = "1.0.0"


class CandidateTrainingError(Exception):
    """Base error for candidate training integration."""


class CandidateNotEligibleError(CandidateTrainingError):
    """Raised when a candidate is not VALIDATED or its evidence is insufficient."""


def _check_integrity(payload: Mapping[str, Any], id_field: str, hash_field: str) -> None:
    rest = {key: value for key, value in payload.items() if key != hash_field}
    if payload.get(hash_field) != content_sha256(rest):
        raise CandidateTrainingError(f"{id_field} hash mismatch")
    if not payload.get(id_field):
        raise CandidateTrainingError(f"{id_field} missing")


@dataclass(frozen=True)
class CandidateProvenance:
    feature_candidate_id: str
    fc1_sha256: str
    fs1_id: str
    fs1_sha256: str
    fb1_id: str
    fb1_sha256: str
    pv1_id: str
    pv1_sha256: str
    feature_manifest_hash: str
    feature_set_hash: str
    features: tuple[str, ...]
    dataset_hash: str
    profile_id: str | None
    temporal_config: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["features"] = list(self.features)
        return payload


def resolve_validated_candidate(
    validation_id: str,
    *,
    fc1_store: fcv.FeatureCandidateValidationStore,
    fs1_store: fs.FeatureSelectionStore,
    fb1_store: fbe.FeatureSelectionEvidenceStore,
    pv1_store: pve.PartitionVerificationStore,
    manifest: fe.FeatureManifest,
    dataset_hash: str,
    expected_features: tuple[str, ...] | None = None,
    expected_temporal: Mapping[str, Any] | None = None,
) -> CandidateProvenance:
    """Resolve a candidate only if every linked artifact verifies exactly."""

    if not validation_id:
        raise CandidateTrainingError("validation_id is required")
    fc1_content = fc1_store.load(validation_id)["content"]
    _check_integrity(fc1_content, "validation_id", "result_sha256")
    if fc1_content.get("status") != fcv.VALIDATED:
        raise CandidateNotEligibleError(
            f"candidate status {fc1_content.get('status')} is not VALIDATED"
        )
    if fc1_content.get("dataset_hash") != dataset_hash:
        raise CandidateTrainingError("FC1 dataset_hash mismatch")

    selection_id = fc1_content.get("selection_id")
    fs1_content = fs1_store.load(selection_id)["content"]
    _check_integrity(fs1_content, "selection_id", "result_sha256")

    binding_id = fc1_content.get("binding_id")
    if not binding_id:
        raise CandidateNotEligibleError("FC1 has no FB1 binding")
    fb1_content = fb1_store.load(binding_id)["content"]
    _check_integrity(fb1_content, "binding_id", "result_sha256")
    if fb1_content.get("status") != "VERIFIED":
        raise CandidateNotEligibleError("FB1 is not VERIFIED")
    if fb1_content.get("selection_id") != selection_id:
        raise CandidateTrainingError("FB1 references a different FS1")
    reconstruction = (fb1_content.get("checks") or {}).get("partition_reconstruction")
    if reconstruction is not None and reconstruction.get("status") != pve.VERIFIED:
        raise CandidateNotEligibleError("FB1 partition reconstruction is not VERIFIED")

    pv1_id = fc1_content.get("partition_verification_id")
    if not pv1_id:
        raise CandidateNotEligibleError("FC1 has no PV1 verification")
    pv1_content = pv1_store.load(pv1_id)["content"]
    if pv1_content.get("status") != pve.VERIFIED:
        raise CandidateNotEligibleError("PV1 is not VERIFIED")
    if pv1_content.get("dataset_hash") != dataset_hash:
        raise CandidateTrainingError("PV1 dataset_hash mismatch")

    manifest_hash = manifest.manifest_hash
    for name, payload in (
        ("FC1", fc1_content), ("FS1", fs1_content),
        ("FB1", fb1_content),
    ):
        if payload.get("feature_manifest_hash") not in (None, manifest_hash):
            raise CandidateTrainingError(f"{name} feature_manifest_hash mismatch")

    names = list(fc1_content.get("features") or [])
    if not names or len(names) != len(set(names)):
        raise CandidateTrainingError("candidate features missing or duplicated")
    known = set(manifest.names)
    unknown = [name for name in names if name not in known]
    if unknown:
        raise CandidateTrainingError(f"unknown candidate features: {unknown}")
    candidate_set = content_sha256(sorted(set(names)))
    matching = [
        item for item in fs1_content.get("candidates") or []
        if item.get("set_hash") == candidate_set
    ]
    if not matching:
        raise CandidateTrainingError("candidate set not registered in FS1")
    if expected_features is not None and tuple(names) != tuple(expected_features):
        raise CandidateTrainingError("external feature configuration differs from candidate")

    eligibility = (fs1_content.get("eligibility") or {}).get("features") or {}
    excluded = [
        name for name in names
        if name in eligibility and eligibility[name]["status"] in (
            "NOT_VERIFIABLE", "EXCLUDED_BY_CONFIGURATION"
        )
    ]
    if excluded:
        raise CandidateTrainingError(f"candidate contains excluded features: {excluded}")

    temporal = dict(fc1_content.get("period") or {})
    if expected_temporal is not None:
        for key, value in expected_temporal.items():
            if temporal.get(key) not in (None, value):
                raise CandidateTrainingError(f"temporal mismatch on {key}")

    return CandidateProvenance(
        feature_candidate_id=validation_id,
        fc1_sha256=fc1_content["result_sha256"],
        fs1_id=selection_id, fs1_sha256=fs1_content["result_sha256"],
        fb1_id=binding_id, fb1_sha256=fb1_content["result_sha256"],
        pv1_id=pv1_id, pv1_sha256=content_sha256(pv1_content.get("content", pv1_content)),
        feature_manifest_hash=manifest_hash,
        feature_set_hash=candidate_set,
        features=tuple(sorted(set(names))),
        dataset_hash=dataset_hash,
        profile_id=fs1_content.get("profile_id"),
        temporal_config=temporal,
    )


def candidate_training_config(
    config: Any,
    provenance: CandidateProvenance,
) -> Any:
    """Return a copy of config bound to the candidate; fail on silent override."""

    from dataclasses import replace

    if config.feature_cols and tuple(config.feature_cols) != provenance.features:
        raise CandidateTrainingError("config.feature_cols cannot override the candidate")
    profile = provenance.profile_id if provenance.profile_id in fe.PROFILES else None
    return replace(
        config, feature_cols=provenance.features,
        feature_profile=profile, feature_candidate_id=provenance.feature_candidate_id,
    )


def candidate_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "integration_version": INTEGRATION_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "accepted_statuses": [fcv.VALIDATED],
        "required_evidence": ("FC1", "FS1", "FB1_VERIFIED", "PV1_VERIFIED"),
        "fail_closed": True,
    }
    identity["identity_hash"] = hashlib.sha256(
        content_sha256(identity).encode()
    ).hexdigest()
    return identity
