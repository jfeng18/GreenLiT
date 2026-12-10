#!/usr/bin/env python3
"""Minimal iommufd/vfio probe: plain IOAS attach, no nesting at all.

Used to separate "this endpoint cannot do basic DMA enablement" from "the
nested STE / vIOMMU path is broken" on the Vera A1Z DUT, where enabling the
hot-added classless endpoint through vfio-pci is followed by continuous
arm-smmu-v3 CMD_SYNC timeouts.

Every step is logged before and after, so a stall names the exact ioctl instead
of surfacing as a generic timeout. Deliberately creates NO vIOMMU, vDEVICE or
nested HWPT.

Requires the endpoint to be bound to vfio-pci already, and /dev/iommu to exist.
Read-only with respect to GreenLiT itself: the trigger helpers are imported
from the on-target GreenLiT checkout rather than re-implementing the UAPI.
"""

import argparse
import ctypes
import importlib.util
import mmap
import os
import sys
import time


def load_trigger(path):
    spec = importlib.util.spec_from_file_location("nested_ste_trigger", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bdf")
    parser.add_argument("--trigger", required=True,
                        help="path to GreenLiT src/modules/iommu/nested_ste/trigger.py")
    args = parser.parse_args()

    trigger = load_trigger(args.trigger)

    def step(msg):
        print(f"[{time.monotonic():.3f}] {msg}", flush=True)

    fds = []
    mem = None
    try:
        cdev = trigger._find_vfio_cdev(args.bdf)
        if not cdev:
            raise SystemExit(f"no vfio cdev for {args.bdf}; bind it to vfio-pci first")
        step(f"vfio cdev = {cdev}")

        step("open /dev/iommu")
        iommufd = os.open("/dev/iommu", os.O_RDWR | os.O_CLOEXEC)
        fds.append(iommufd)
        step(f"iommufd = {iommufd}")

        step("open vfio cdev")
        vfio_fd = os.open(cdev, os.O_RDWR | os.O_CLOEXEC)
        fds.append(vfio_fd)
        step(f"vfio fd = {vfio_fd}")

        step("IOMMU_IOAS_ALLOC (0x3b81)")
        ioas_id = trigger._ioas_alloc(iommufd)
        step(f"  -> ioas_id = {ioas_id}")

        mem = mmap.mmap(-1, mmap.PAGESIZE,
                        flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS,
                        prot=mmap.PROT_READ | mmap.PROT_WRITE)
        view = (ctypes.c_char * mmap.PAGESIZE).from_buffer(mem)
        addr = ctypes.addressof(view)
        step(f"IOMMU_IOAS_MAP (0x3b85) user={addr:#x} len={mmap.PAGESIZE}")
        trigger._ioas_map(iommufd, ioas_id, addr, mmap.PAGESIZE, 0x10000)
        step("  -> mapped")

        step("VFIO_DEVICE_BIND_IOMMUFD (0x3b76)")
        dev_id = trigger._vfio_bind_iommufd(vfio_fd, iommufd)
        step(f"  -> dev_id = {dev_id}")

        step(f"VFIO_DEVICE_ATTACH_IOMMUFD_PT (0x3b77) pt_id = {ioas_id} (plain IOAS)")
        trigger._vfio_attach_pt(vfio_fd, ioas_id)
        step("  -> attached")

        step("BASIC_PROBE_OK: plain IOAS attach completed without nesting")
        return 0
    except Exception as exc:  # report and exit non-zero; never mask a failure
        step(f"BASIC_PROBE_FAILED: {exc!r}")
        return 1
    finally:
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass
        if mem is not None:
            del view
            mem.close()


if __name__ == "__main__":
    sys.exit(main())
