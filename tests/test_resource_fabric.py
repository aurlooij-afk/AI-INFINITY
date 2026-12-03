from ai_infinity.resource_fabric import (
    GPUResource,
    ResourceSnapshot,
    TaskRequirements,
    select_resources,
)


def snapshot(*, memory=4096, gpus=(), cpus=4):
    return ResourceSnapshot(
        cpu_count=cpus,
        memory_total_mb=8192,
        memory_available_mb=memory,
        gpus=tuple(gpus),
        discovery_sources=("test-fixture",),
    )


def test_cpu_fallback_is_selected_when_no_gpu_is_visible():
    result = select_resources(TaskRequirements(min_memory_mb=512), snapshot())
    assert result["status"] == "placement_selected"
    assert result["device"] == "cpu"
    assert result["reason"] == "cpu_only_resource_set"
    assert result["execution_started"] is False


def test_gpu_is_preferred_when_visible_and_feasible():
    gpu = GPUResource("cuda:0", "Test GPU", 8192, 6144, 12)
    result = select_resources(TaskRequirements(min_memory_mb=2048), snapshot(gpus=(gpu,)))
    assert result["device"] == "cuda:0"
    assert result["reason"] == "visible_gpu_meets_requirements"


def test_gpu_required_task_fails_closed_without_gpu():
    result = select_resources(
        TaskRequirements(requires_gpu=True),
        snapshot(),
    )
    assert result["status"] == "blocked"
    assert result["reason"] == "gpu_required_but_no_feasible_visible_gpu"


def test_gpu_memory_requirement_filters_inadequate_gpu():
    gpu = GPUResource("cuda:0", "Small GPU", 4096, 256, 80)
    result = select_resources(
        TaskRequirements(min_gpu_memory_mb=1024, requires_gpu=True),
        snapshot(gpus=(gpu,)),
    )
    assert result["status"] == "blocked"


def test_memory_guard_blocks_before_placement():
    result = select_resources(
        TaskRequirements(min_memory_mb=4096),
        snapshot(memory=1024),
    )
    assert result["status"] == "blocked"
    assert result["reason"] == "insufficient_visible_memory"


def test_cpu_fallback_can_be_disabled():
    result = select_resources(
        TaskRequirements(prefer_gpu=False, allow_cpu_fallback=False),
        snapshot(),
    )
    assert result["status"] == "blocked"
    assert result["reason"] == "no_acceptable_accelerator"
