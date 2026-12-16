from __future__ import annotations

import pytest

from ai_infinity.adaptive_capability import (
    AdaptiveCapabilityRegistry,
    CapabilityLifecycleError,
    CapabilityManifest,
    CapabilityState,
    EvaluationEvidence,
)


def manifest(**overrides):
    values = {
        "capability_id": "provider.text.generate",
        "version": "1.2.0",
        "provider": "example-provider",
        "interface": "openapi",
        "capabilities": ("text.generate",),
        "modalities": ("text",),
        "pricing": "free",
        "license_id": "Apache-2.0",
        "provenance_uri": "https://example.invalid/manifest",
    }
    values.update(overrides)
    return CapabilityManifest(**values)


def evidence(**overrides):
    values = {
        "schema_valid": True,
        "interface_compatible": True,
        "sandbox_tests_passed": True,
        "security_tests_passed": True,
        "provenance_verified": True,
        "license_approved": True,
        "cost_policy_approved": True,
        "quality_score": 0.95,
        "reliability": 0.999,
        "evaluated_version": "1.2.0",
    }
    values.update(overrides)
    return EvaluationEvidence(**values)


def test_discovery_is_metadata_only_and_starts_quarantined():
    registry = AdaptiveCapabilityRegistry()
    record = registry.discover(manifest())
    assert record.state == CapabilityState.QUARANTINED
    assert record.history == ["discovered", "quarantined"]
    assert registry.catalog()[0]["pricing"] == "free"


def test_capability_requires_evidence_then_canary_and_rollback_ready_promotion():
    registry = AdaptiveCapabilityRegistry()
    registry.discover(manifest())
    evaluated = registry.evaluate("provider.text.generate", evidence())
    assert evaluated.state == CapabilityState.EVALUATED

    registry.start_canary("provider.text.generate")
    with pytest.raises(CapabilityLifecycleError, match="rollback"):
        registry.promote(
            "provider.text.generate", canary_requests=200,
            canary_failures=0, rollback_ready=False,
        )

    active = registry.promote(
        "provider.text.generate", canary_requests=200,
        canary_failures=1, rollback_ready=True,
    )
    assert active.state == CapabilityState.ACTIVE
    assert len(registry.catalog(active_only=True)) == 1


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"security_tests_passed": False}, "security_tests_failed"),
        ({"provenance_verified": False}, "provenance_unverified"),
        ({"license_approved": False}, "license_not_approved"),
        ({"cost_policy_approved": False}, "cost_policy_not_approved"),
        ({"quality_score": 0.2}, "quality_below_threshold"),
        ({"reliability": 0.5}, "reliability_below_threshold"),
    ],
)
def test_failed_evidence_rejects_capability(override, reason):
    registry = AdaptiveCapabilityRegistry()
    registry.discover(manifest())
    record = registry.evaluate("provider.text.generate", evidence(**override))
    assert record.state == CapabilityState.REJECTED
    assert reason in record.rejection_reasons


def test_evidence_must_match_exact_manifest_version():
    registry = AdaptiveCapabilityRegistry()
    registry.discover(manifest())
    with pytest.raises(CapabilityLifecycleError, match="version"):
        registry.evaluate(
            "provider.text.generate", evidence(evaluated_version="different"),
        )


def test_canary_failure_threshold_blocks_promotion():
    registry = AdaptiveCapabilityRegistry()
    registry.discover(manifest())
    registry.evaluate("provider.text.generate", evidence())
    registry.start_canary("provider.text.generate")
    with pytest.raises(CapabilityLifecycleError, match="1%"):
        registry.promote(
            "provider.text.generate", canary_requests=100,
            canary_failures=2, rollback_ready=True,
        )


def test_new_version_reenters_quarantine_and_replaces_old_record():
    registry = AdaptiveCapabilityRegistry()
    registry.discover(manifest())
    registry.evaluate("provider.text.generate", evidence())
    updated = registry.discover(manifest(version="2.0.0"))
    assert updated.state == CapabilityState.QUARANTINED
    assert updated.evidence is None


def test_unsupported_interface_is_rejected_before_registration():
    registry = AdaptiveCapabilityRegistry()
    with pytest.raises(CapabilityLifecycleError, match="unsupported"):
        registry.discover(manifest(interface="unknown-protocol"))



@pytest.mark.parametrize(
    "override",
    [
        {"license_id": "unknown"},
        {"provenance_uri": ""},
    ],
)
def test_manifest_requires_reviewable_license_and_provenance(override):
    registry = AdaptiveCapabilityRegistry()
    with pytest.raises(CapabilityLifecycleError):
        registry.discover(manifest(**override))
