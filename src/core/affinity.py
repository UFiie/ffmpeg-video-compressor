# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""逻辑 CPU 亲和性探测与 FFmpeg 子进程绑定（Windows / Linux，无第三方依赖）。"""

from __future__ import annotations

import ctypes
import os
import subprocess
from ctypes import wintypes
from typing import Any

# Windows 单个 SetProcessAffinityMask 仅能覆盖一个处理器组（最多 64 个逻辑 CPU）
WINDOWS_MAX_GROUP_CPUS = 64

# Windows SDK: GetLogicalProcessorInformationEx / RelationProcessorCore
RELATION_PROCESSOR_CORE = 0


class _GROUP_AFFINITY(ctypes.Structure):
    _fields_ = [
        ("Mask", ctypes.c_size_t),
        ("Group", wintypes.WORD),
        ("Reserved", wintypes.WORD * 3),
    ]


class _PROCESSOR_RELATIONSHIP(ctypes.Structure):
    _fields_ = [
        ("Flags", ctypes.c_ubyte),
        ("EfficiencyClass", ctypes.c_ubyte),
        ("Reserved", ctypes.c_ubyte * 20),
        ("GroupCount", wintypes.WORD),
        ("GroupMask", _GROUP_AFFINITY * 1),
    ]


class _SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX(ctypes.Structure):
    _fields_ = [
        ("Relationship", ctypes.c_int),
        ("Size", wintypes.DWORD),
        ("Processor", _PROCESSOR_RELATIONSHIP),
    ]


def _windows_kernel32() -> Any:
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _mask_to_cpus(mask: int) -> list[int]:
    return [i for i in range(WINDOWS_MAX_GROUP_CPUS) if mask & (1 << i)]


def get_logical_cpus() -> tuple[list[int], str]:
    """返回当前进程可用的逻辑 CPU 编号列表与平台说明。"""
    if os.name == "nt":
        try:
            k32 = _windows_kernel32()
            k32.GetProcessAffinityMask.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_size_t),
            ]
            k32.GetProcessAffinityMask.restype = ctypes.c_int
            k32.GetActiveProcessorGroupCount.argtypes = []
            k32.GetActiveProcessorGroupCount.restype = ctypes.c_ushort

            proc_mask = ctypes.c_size_t(0)
            sys_mask = ctypes.c_size_t(0)
            current = k32.GetCurrentProcess()
            ok = k32.GetProcessAffinityMask(
                current, ctypes.byref(proc_mask), ctypes.byref(sys_mask)
            )
            if ok:
                cpus = _mask_to_cpus(int(proc_mask.value))
                groups = int(k32.GetActiveProcessorGroupCount())
                note = (
                    "Windows 单进程亲和性掩码最多覆盖 64 个逻辑 CPU（当前处理器组）"
                    if groups > 1 or (os.cpu_count() or 0) > WINDOWS_MAX_GROUP_CPUS
                    else ""
                )
                return cpus, note
        except (AttributeError, OSError, ValueError):
            pass
        count = min(os.cpu_count() or 1, WINDOWS_MAX_GROUP_CPUS)
        return list(range(count)), "Windows 亲和性掩码以当前处理器组为准（最多 64 核）"

    if hasattr(os, "sched_getaffinity"):
        try:
            cpus = sorted(int(x) for x in os.sched_getaffinity(0))
            if cpus:
                return cpus, ""
        except OSError:
            pass

    count = os.cpu_count() or 1
    return list(range(count)), "当前平台不支持设置 CPU 亲和性"


def _windows_efficiency_classes() -> dict[int, int] | None:
    """通过 GetLogicalProcessorInformationEx 读取每个逻辑 CPU 的 EfficiencyClass。"""
    if os.name != "nt":
        return None
    try:
        k32 = _windows_kernel32()
        fn = k32.GetLogicalProcessorInformationEx
        fn.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
        fn.restype = wintypes.BOOL

        length = wintypes.DWORD(0)
        fn(RELATION_PROCESSOR_CORE, None, ctypes.byref(length))
        if length.value <= 0:
            return None
        buf = ctypes.create_string_buffer(length.value)
        if not fn(RELATION_PROCESSOR_CORE, buf, ctypes.byref(length)):
            return None

        mask_offset = 8 + (
            ctypes.sizeof(_PROCESSOR_RELATIONSHIP) - ctypes.sizeof(_GROUP_AFFINITY)
        )
        group_size = ctypes.sizeof(_GROUP_AFFINITY)
        result: dict[int, int] = {}
        offset = 0
        while offset + 8 <= length.value:
            header = _SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX.from_buffer(buf, offset)
            size = int(header.Size)
            if size <= 0 or offset + size > length.value:
                break
            if header.Relationship == RELATION_PROCESSOR_CORE:
                group_count = int(header.Processor.GroupCount)
                end = offset + mask_offset + group_count * group_size
                if group_count > 0 and end <= length.value:
                    groups = (_GROUP_AFFINITY * group_count).from_buffer(
                        buf, offset + mask_offset
                    )
                    for ga in groups:
                        base = int(ga.Group) * WINDOWS_MAX_GROUP_CPUS
                        mask = int(ga.Mask)
                        for bit in range(WINDOWS_MAX_GROUP_CPUS):
                            if mask & (1 << bit):
                                result[base + bit] = int(header.Processor.EfficiencyClass)
            offset += size
        return result or None
    except (AttributeError, OSError, ValueError, TypeError):
        return None


def get_cpu_core_types(available_cpus: list[int] | None = None) -> dict[str, Any]:
    """自动判定逻辑 CPU 的 P 核 / E 核归属（Windows 混合架构 EfficiencyClass）。"""
    if available_cpus is None:
        available_cpus, _ = get_logical_cpus()
    allowed = set(available_cpus)
    unknown_types = {str(cpu): "unknown" for cpu in sorted(allowed)}

    raw = _windows_efficiency_classes()
    if not raw:
        return {
            "supported": False,
            "hybrid": False,
            "p_cpus": [],
            "e_cpus": [],
            "cpu_types": unknown_types,
            "note": "当前系统不支持自动判定 P 核 / E 核",
        }

    classes = {raw[cpu] for cpu in allowed if cpu in raw}
    if len(classes) < 2:
        return {
            "supported": True,
            "hybrid": False,
            "p_cpus": [],
            "e_cpus": [],
            "cpu_types": unknown_types,
            "note": "当前为同构 CPU，未检测到 P 核 / E 核分级",
        }

    # Windows EfficiencyClass 数值越大性能等级越高；最高等级为 P 核，其余为 E 核
    top_class = max(classes)
    p_cpus = sorted(cpu for cpu in allowed if raw.get(cpu) == top_class)
    p_set = set(p_cpus)
    e_cpus = sorted(cpu for cpu in allowed if cpu in raw and cpu not in p_set)
    e_set = set(e_cpus)
    cpu_types = {
        str(cpu): ("P" if cpu in p_set else "E" if cpu in e_set else "unknown")
        for cpu in sorted(allowed)
    }
    return {
        "supported": True,
        "hybrid": True,
        "p_cpus": p_cpus,
        "e_cpus": e_cpus,
        "cpu_types": cpu_types,
        "note": f"检测到混合架构：{len(p_cpus)} 个 P 核线程、{len(e_cpus)} 个 E 核线程",
    }


def affinity_supported() -> bool:
    """判断当前平台是否可对一个已创建的子进程应用 CPU 亲和性。"""
    return os.name == "nt" or hasattr(os, "sched_setaffinity")


def normalize_cpu_affinity(
    raw: Any,
    available_cpus: list[int] | None = None,
) -> list[int]:
    """把用户勾选的原始列表规范化为合法、去重、升序的逻辑 CPU 编号。"""
    if not isinstance(raw, (list, tuple, set)):
        return []
    valid = set(available_cpus) if available_cpus is not None else None
    normalized: set[int] = set()
    for item in raw:
        try:
            cpu = int(item)
        except (TypeError, ValueError):
            continue
        if cpu < 0:
            continue
        if valid is not None and cpu not in valid:
            continue
        normalized.add(cpu)
    return sorted(normalized)


def apply_affinity(
    proc: subprocess.Popen[Any],
    cpus: list[int],
    available_cpus: list[int] | None = None,
) -> tuple[bool, str]:
    """对已启动的 FFmpeg 子进程设置 CPU 亲和性；返回 (是否成功, 错误说明)。

    空列表表示不限制，直接跳过。
    """
    selected = normalize_cpu_affinity(cpus, available_cpus)
    if not selected:
        return True, ""

    if available_cpus is not None and set(selected) >= set(available_cpus):
        # 全选等价于系统默认调度，无需额外系统调用
        return True, ""

    if os.name == "nt":
        try:
            k32 = _windows_kernel32()
            k32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            k32.SetProcessAffinityMask.restype = ctypes.c_int
            mask = 0
            for cpu in selected:
                if cpu >= WINDOWS_MAX_GROUP_CPUS:
                    return False, (
                        f"逻辑 CPU {cpu} 超出 Windows 单组 64 核亲和性掩码范围"
                    )
                mask |= 1 << cpu
            handle = int(proc._handle)  # type: ignore[attr-defined]
            if not k32.SetProcessAffinityMask(handle, ctypes.c_size_t(mask)):
                return False, f"SetProcessAffinityMask 调用失败（错误码 {ctypes.get_last_error()}）"
            return True, ""
        except (AttributeError, OSError, ValueError, TypeError) as exc:
            return False, f"Windows 设置 CPU 亲和性失败：{exc}"

    if hasattr(os, "sched_setaffinity"):
        try:
            os.sched_setaffinity(proc.pid, set(selected))
            return True, ""
        except OSError as exc:
            return False, f"sched_setaffinity 调用失败：{exc}"

    return False, "当前平台不支持设置 CPU 亲和性"


def get_process_affinity_cpus(proc: subprocess.Popen[Any]) -> list[int] | None:
    """读取指定子进程的亲和性 CPU 列表（用于自检；不支持时返回 None）。"""
    if os.name == "nt":
        try:
            k32 = _windows_kernel32()
            k32.GetProcessAffinityMask.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_size_t),
            ]
            k32.GetProcessAffinityMask.restype = ctypes.c_int
            proc_mask = ctypes.c_size_t(0)
            sys_mask = ctypes.c_size_t(0)
            if k32.GetProcessAffinityMask(
                int(proc._handle), ctypes.byref(proc_mask), ctypes.byref(sys_mask)  # type: ignore[attr-defined]
            ):
                return _mask_to_cpus(int(proc_mask.value))
        except (AttributeError, OSError, ValueError, TypeError):
            return None
        return None

    if hasattr(os, "sched_getaffinity"):
        try:
            return sorted(int(x) for x in os.sched_getaffinity(proc.pid))
        except OSError:
            return None
    return None
