from __future__ import annotations

"""Truthful local resource discovery and deterministic task placement.

Discovery reports only resources visible to the current process. It does not
reserve hardware, launch workers, or imply that a remote GPU is reachable.
"""

import importlib.util
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class GPUResource:
    id: str
    name: str
    memory_total_mb: int | None = None
    memory_free_mb: int | None = None
    utilization_percent: int | None = None
    source: str = "nvidia-smi"


@dataclass(frozen=True)
class ResourceSnapshot:
    cpu_count: int
    memory_total_mb: int | None
    memory_available_mb: int | None
    gpus: tuple[GPUResource, ...]
    discovery_sources: tuple[str, ...]
    truthful: bool = True

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["gpus"] = [asdict(gpu) for gpu in self.gpus]
        value["discovery_sources"] = list(self.discovery_sources)
        return value


@dataclass(frozen=True)
class TaskRequirements:
    min_memory_mb: int = 0
    min_gpu_memory_mb: int = 0
    requires_gpu: bool = False
    prefer_gpu: bool = True
    allow_cpu_fallback: bool = True


def _memory_from_proc() -> tuple[int | None, int | None]:
    total = available = None
    try:
        for line in open("/proc/meminfo", encoding="utf-8"):
            key, _, raw = line.partition(":")
            if key in {"MemTotal", "MemAvailable"}:
                amount = int(raw.strip().split()[0]) // 1024
                if key == "MemTotal":
                    total = amount
                else:
                    available = amount
    except (OSError, ValueError, IndexError):
        pass

    # Respect container limits; host RAM is not necessarily available to us.
    for limit_path, usage_path in (
        ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
    ):
        try:
            raw_limit = open(limit_path, encoding="utf-8").read().strip()
            if raw_limit == "max":
                continue
            limit = int(raw_limit)
            usage = int(open(usage_path, encoding="utf-8").read().strip())
            # Ignore v1's effectively-unlimited sentinel.
            if limit <= 0 or limit >= (1 << 60):
                continue
            container_total = limit // (1024 * 1024)
            container_available = max(0, (limit - usage) // (1024 * 1024))
            total = min(total, container_total) if total is not None else container_total
            available = min(available, container_available) if available is not None else container_available
            break
        except (OSError, ValueError):
            continue
    return total, available


def _discover_nvidia_smi() -> tuple[GPUResource, ...]:
    executable = shutil.which("nvidia-smi")
    if not executable:
        return ()
    try:
        result = subprocess.run(
            [executable, "--query-gpu=index,name,memory.total,memory.free,utilization.gpu",
             "--format=csv,noheader,nounits"],
            check=True, capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    devices = []
    for row in result.stdout.splitlines():
        fields = [field.strip() for field in row.split(",", 4)]
        if len(fields) != 5:
            continue
        try:
            devices.append(GPUResource(
                id=f"cuda:{fields[0]}",
                name=fields[1],
                memory_total_mb=int(fields[2]),
                memory_free_mb=int(fields[3]),
                utilization_percent=int(fields[4]),
            ))
        except ValueError:
            continue
    return tuple(devices)


def _discover_torch_gpu() -> tuple[GPUResource, ...]:
    # Optional fallback for CUDA/ROCm/MPS environments without nvidia-smi.
    if importlib.util.find_spec("torch") is None:
        return ()
    try:
        import torch  # type: ignore[import-not-found]
        if torch.cuda.is_available():
            devices = []
            for index in range(torch.cuda.device_count()):
                props = torch.cuda.get_device_properties(index)
                free = None
                try:
                    free, _ = torch.cuda.mem_get_info(index)
                    free = int(free // (1024 * 1024))
                except Exception:
                    pass
                backend = "rocm" if getattr(torch.version, "hip", None) else "cuda"
                devices.append(GPUResource(
                    id=f"{backend}:{index}",
                    name=str(props.name),
                    memory_total_mb=int(props.total_memory // (1024 * 1024)),
                    memory_free_mb=free,
                    source="pytorch",
                ))
            return tuple(devices)
        mps = getattr(getattr(torch, "backends", None), "mps", None)
        if mps is not None and mps.is_available():
            return (GPUResource(id="mps:0", name="Apple Metal GPU", source="pytorch"),)
    except Exception:
        return ()
    return ()


def discover_resources() -> ResourceSnapshot:
    """Inspect CPU, container-aware RAM, and locally visible accelerators."""
    total, available = _memory_from_proc()
    sources = ["os.cpu_count"]
    if total is not None or available is not None:
        sources.append("proc_meminfo_cgroup")
    gpus = _discover_nvidia_smi()
    if gpus:
        sources.append("nvidia-smi")
    else:
        gpus = _discover_torch_gpu()
        if gpus:
            sources.append("pytorch")
    return ResourceSnapshot(
        cpu_count=max(1, os.cpu_count() or 1),
        memory_total_mb=total,
        memory_available_mb=available,
        gpus=gpus,
        discovery_sources=tuple(sources),
    )


def select_resources(
    requirements: TaskRequirements,
    snapshot: ResourceSnapshot | None = None,
) -> dict[str, Any]:
    """Choose a feasible local device; this is placement advice, not execution."""
    resources = snapshot or discover_resources()
    available = resources.memory_available_mb
    if available is not None and available < requirements.min_memory_mb:
        return {
            "status": "blocked",
            "reason": "insufficient_visible_memory",
            "required_memory_mb": requirements.min_memory_mb,
            "available_memory_mb": available,
            "truthful": True,
        }

    candidates = [
        gpu for gpu in resources.gpus
        if gpu.memory_free_mb is None or gpu.memory_free_mb >= requirements.min_gpu_memory_mb
    ]
    if requirements.prefer_gpu and candidates:
        chosen = max(candidates, key=lambda gpu: gpu.memory_free_mb or 0)
        return {
            "status": "placement_selected",
            "device": chosen.id,
            "device_name": chosen.name,
            "reason": "visible_gpu_meets_requirements",
            "execution_started": False,
            "truthful": True,
        }

    if requirements.requires_gpu:
        return {
            "status": "blocked",
            "reason": "gpu_required_but_no_feasible_visible_gpu",
            "visible_gpu_count": len(resources.gpus),
            "truthful": True,
        }

    if requirements.allow_cpu_fallback:
        return {
            "status": "placement_selected",
            "device": "cpu",
            "device_name": f"{resources.cpu_count} visible CPU cores",
            "reason": "cpu_fallback" if resources.gpus else "cpu_only_resource_set",
            "execution_started": False,
            "truthful": True,
        }

    return {
        "status": "blocked",
        "reason": "no_acceptable_accelerator",
        "truthful": True,
    }
