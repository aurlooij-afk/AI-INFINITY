from __future__ import annotations

"""Evidence-gated lifecycle for discovering and adopting external AI capabilities.

Discovery is metadata-only. This module never imports, installs, or executes a
new provider. Untrusted integrations remain quarantined until independently
validated by a sandbox/evaluation runner.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping


class CapabilityState(str, Enum):
    DISCOVERED = "discovered"
    QUARANTINED = "quarantined"
    EVALUATED = "evaluated"
    CANARY = "canary"
    ACTIVE = "active"
    REJECTED = "rejected"
    RETIRED = "retired"


@dataclass(frozen=True)
class CapabilityManifest:
    capability_id: str
    version: str
    provider: str
    interface: str
    capabilities: tuple[str, ...] = ()
    modalities: tuple[str, ...] = ()
    auth_scopes: tuple[str, ...] = ()
    side_effects: tuple[str, ...] = ()
    pricing: str = "unknown"
    license_id: str = "unknown"
    provenance_uri: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EvaluationEvidence:
    schema_valid: bool
    interface_compatible: bool
    sandbox_tests_passed: bool
    security_tests_passed: bool
    provenance_verified: bool
    license_approved: bool
    cost_policy_approved: bool
    quality_score: float
    reliability: float
    evaluated_version: str


@dataclass
class CapabilityRecord:
    manifest: CapabilityManifest
    state: CapabilityState = CapabilityState.DISCOVERED
    evidence: EvaluationEvidence | None = None
    rejection_reasons: tuple[str, ...] = ()
    history: list[str] = field(default_factory=list)


class CapabilityLifecycleError(ValueError):
    pass


class AdaptiveCapabilityRegistry:
    """In-memory policy core; persistence and sandbox execution are adapters."""

    def __init__(self, *, minimum_quality: float = 0.80,
                 minimum_reliability: float = 0.99) -> None:
        if not 0 <= minimum_quality <= 1 or not 0 <= minimum_reliability <= 1:
            raise ValueError("evaluation thresholds must be between 0 and 1")
        self.minimum_quality = minimum_quality
        self.minimum_reliability = minimum_reliability
        self._records: dict[str, CapabilityRecord] = {}

    @staticmethod
    def _validate_manifest(manifest: CapabilityManifest) -> None:
        required = {
            "capability_id": manifest.capability_id,
            "version": manifest.version,
            "provider": manifest.provider,
            "interface": manifest.interface,
        }
        missing = [name for name, value in required.items()
                   if not isinstance(value, str) or not value.strip()]
        if missing:
            raise CapabilityLifecycleError(
                "manifest missing required fields: " + ", ".join(missing)
            )
        if len(manifest.capability_id) > 160 or len(manifest.version) > 80:
            raise CapabilityLifecycleError("manifest identifier or version is too long")
        if manifest.license_id.strip().lower() in {"", "unknown", "unverified"}:
            raise CapabilityLifecycleError("a declared, reviewable license is required")
        if not manifest.provenance_uri.strip():
            raise CapabilityLifecycleError("a provenance URI is required")
        if manifest.interface not in {"mcp", "a2a", "openapi", "python", "http", "local"}:
            raise CapabilityLifecycleError("unsupported capability interface")

    def discover(self, manifest: CapabilityManifest) -> CapabilityRecord:
        """Register metadata only; every new integration starts quarantined."""
        self._validate_manifest(manifest)
        existing = self._records.get(manifest.capability_id)
        if existing and existing.manifest.version == manifest.version:
            return existing
        record = CapabilityRecord(
            manifest=manifest,
            state=CapabilityState.QUARANTINED,
            history=["discovered", "quarantined"],
        )
        self._records[manifest.capability_id] = record
        return record

    def evaluate(self, capability_id: str,
                 evidence: EvaluationEvidence) -> CapabilityRecord:
        record = self._require(capability_id)
        if record.state not in {CapabilityState.QUARANTINED, CapabilityState.EVALUATED}:
            raise CapabilityLifecycleError("only quarantined capabilities can be evaluated")
        if evidence.evaluated_version != record.manifest.version:
            raise CapabilityLifecycleError("evaluation evidence does not match manifest version")
        scores = (evidence.quality_score, evidence.reliability)
        if any(not 0 <= score <= 1 for score in scores):
            raise CapabilityLifecycleError("evaluation scores must be between 0 and 1")

        failures = []
        for passed, reason in (
            (evidence.schema_valid, "schema_invalid"),
            (evidence.interface_compatible, "interface_incompatible"),
            (evidence.sandbox_tests_passed, "sandbox_tests_failed"),
            (evidence.security_tests_passed, "security_tests_failed"),
            (evidence.provenance_verified, "provenance_unverified"),
            (evidence.license_approved, "license_not_approved"),
            (evidence.cost_policy_approved, "cost_policy_not_approved"),
            (evidence.quality_score >= self.minimum_quality, "quality_below_threshold"),
            (evidence.reliability >= self.minimum_reliability, "reliability_below_threshold"),
        ):
            if not passed:
                failures.append(reason)

        record.evidence = evidence
        if failures:
            record.state = CapabilityState.REJECTED
            record.rejection_reasons = tuple(failures)
            record.history.append("rejected")
        else:
            record.state = CapabilityState.EVALUATED
            record.rejection_reasons = ()
            record.history.append("evaluated")
        return record

    def start_canary(self, capability_id: str) -> CapabilityRecord:
        record = self._require(capability_id)
        if record.state != CapabilityState.EVALUATED or record.evidence is None:
            raise CapabilityLifecycleError("only fully evaluated capabilities can enter canary")
        record.state = CapabilityState.CANARY
        record.history.append("canary")
        return record

    def promote(self, capability_id: str, *, canary_requests: int,
                canary_failures: int, rollback_ready: bool) -> CapabilityRecord:
        record = self._require(capability_id)
        if record.state != CapabilityState.CANARY:
            raise CapabilityLifecycleError("capability must be in canary before promotion")
        if canary_requests < 100 or canary_failures < 0 or canary_failures > canary_requests:
            raise CapabilityLifecycleError("canary evidence is insufficient or invalid")
        if not rollback_ready:
            raise CapabilityLifecycleError("rollback readiness is required")
        if canary_failures / canary_requests > 0.01:
            raise CapabilityLifecycleError("canary failure rate exceeds 1%")
        record.state = CapabilityState.ACTIVE
        record.history.append("active")
        return record

    def retire(self, capability_id: str) -> CapabilityRecord:
        record = self._require(capability_id)
        if record.state != CapabilityState.ACTIVE:
            raise CapabilityLifecycleError("only active capabilities can be retired")
        record.state = CapabilityState.RETIRED
        record.history.append("retired")
        return record

    def get(self, capability_id: str) -> CapabilityRecord | None:
        return self._records.get(capability_id)

    def catalog(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        records = self._records.values()
        return [
            {
                "capability_id": item.manifest.capability_id,
                "version": item.manifest.version,
                "provider": item.manifest.provider,
                "interface": item.manifest.interface,
                "capabilities": list(item.manifest.capabilities),
                "modalities": list(item.manifest.modalities),
                "pricing": item.manifest.pricing,
                "state": item.state.value,
                "rejection_reasons": list(item.rejection_reasons),
            }
            for item in records
            if not active_only or item.state == CapabilityState.ACTIVE
        ]

    def _require(self, capability_id: str) -> CapabilityRecord:
        try:
            return self._records[capability_id]
        except KeyError:
            raise CapabilityLifecycleError("unknown capability") from None
