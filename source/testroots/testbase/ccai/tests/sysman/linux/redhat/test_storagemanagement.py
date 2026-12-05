# Tests for the StorageManager facade.

import json

from dataclasses import dataclass, field
from typing import Callable, Optional

from ccai import testbase

from ccai.sysman.linux.redhat.runners.models import RunResult
from ccai.sysman.linux.redhat.storagemanagement import (
    StorageActionStatus,
    StorageManager,
    StorageManagerConfig,
    StorageQueryError,
)


@dataclass
class _MockRunner:

    results: dict = field(default_factory=dict)
    default_result: Optional[RunResult] = None
    calls: list = field(default_factory=list)

    def run(
        self,
        args: list[str],
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict[str, str]] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
        stdin: Optional[str] = None,
    ) -> RunResult:
        self.calls.append({"args": list(args)})
        key = tuple(args)
        if key in self.results:
            return self.results[key]
        if self.default_result is not None:
            return self.default_result
        return RunResult(exit_code=0, stdout="", stderr="", command=list(args))

    def add_aspect(self, aspect) -> None:
        return

    def remove_aspect(self, aspect) -> None:
        return

    def get_metrics(self):
        return None


def test_list_block_devices_parses_lsblk_json():
    """
        list_block_devices() parses lsblk output into BlockDevice records.
    """
    body = json.dumps({
        "blockdevices": [
            {"name": "sda", "size": 100, "type": "disk", "mountpoint": None},
        ],
    })
    runner = _MockRunner()
    runner.results[(
        "lsblk", "-J", "-b", "-o", "NAME,SIZE,TYPE,MOUNTPOINT",
    )] = RunResult(exit_code=0, stdout=body, stderr="", command=["lsblk"])
    sm = StorageManager(runner, StorageManagerConfig())
    devices = sm.list_block_devices()
    testbase.assert_equal(len(devices), 1)
    testbase.assert_equal(devices[0].name, "sda")
    return


def test_create_filesystem_dispatches_mkfs():
    """
        create_filesystem() dispatches ``mkfs.<type> -L label <device>``.
    """
    runner = _MockRunner(default_result=RunResult(
        exit_code=0, stdout="", stderr="", command=["mkfs.ext4"],
    ))
    sm = StorageManager(runner, StorageManagerConfig(elevated=True))
    result = sm.create_filesystem("/dev/sdb1", "ext4", label="data")
    testbase.assert_equal(result.status, StorageActionStatus.SUCCESS)
    testbase.assert_equal(
        runner.calls[-1]["args"],
        ["mkfs.ext4", "-L", "data", "/dev/sdb1"],
    )
    return


def test_create_pv_and_vg_dispatch():
    """
        create_pv() and create_vg() build the expected commands.
    """
    runner = _MockRunner(default_result=RunResult(
        exit_code=0, stdout="", stderr="", command=["pvcreate"],
    ))
    sm = StorageManager(runner, StorageManagerConfig(elevated=True))
    sm.create_pv("/dev/sdb1")
    sm.create_vg("datavg", ["/dev/sdb1", "/dev/sdc1"])
    testbase.assert_equal(runner.calls[0]["args"], ["pvcreate", "/dev/sdb1"])
    testbase.assert_equal(
        runner.calls[1]["args"],
        ["vgcreate", "datavg", "/dev/sdb1", "/dev/sdc1"],
    )
    return


def test_create_lv_requires_size_or_extents():
    """
        create_lv() fails when neither size nor extents is supplied.
    """
    runner = _MockRunner()
    sm = StorageManager(runner, StorageManagerConfig())
    result = sm.create_lv("datavg", "data")
    testbase.assert_equal(result.status, StorageActionStatus.FAILED)
    return


def test_create_lv_with_size_dispatches_lvcreate():
    """
        create_lv() dispatches ``lvcreate -n name -L size vg``.
    """
    runner = _MockRunner(default_result=RunResult(
        exit_code=0, stdout="", stderr="", command=["lvcreate"],
    ))
    sm = StorageManager(runner, StorageManagerConfig(elevated=True))
    result = sm.create_lv("datavg", "data", size="100G")
    testbase.assert_equal(result.status, StorageActionStatus.SUCCESS)
    testbase.assert_equal(
        runner.calls[-1]["args"],
        ["lvcreate", "-n", "data", "-L", "100G", "datavg"],
    )
    return


def test_list_pvs_parses_json_report():
    """
        list_pvs() parses the JSON report from ``pvs``.
    """
    body = json.dumps({
        "report": [
            {"pv": [
                {
                    "pv_name": "/dev/sdb1",
                    "vg_name": "datavg",
                    "pv_size": "10000B",
                    "pv_free": "5000B",
                },
            ]},
        ],
    })
    runner = _MockRunner()
    runner.results[("pvs", "--units", "b", "--reportformat", "json")] = RunResult(
        exit_code=0, stdout=body, stderr="", command=["pvs"],
    )
    sm = StorageManager(runner, StorageManagerConfig())
    pvs = sm.list_pvs()
    testbase.assert_equal(len(pvs), 1)
    testbase.assert_equal(pvs[0].vg_name, "datavg")
    testbase.assert_equal(pvs[0].size_bytes, 10000)
    testbase.assert_equal(pvs[0].free_bytes, 5000)
    return


def test_create_filesystem_xfs_force_flag():
    """
        MYT-475: mkfs.xfs forces with ``-f`` (``-F`` is rejected).
    """
    runner = _MockRunner(default_result=RunResult(
        exit_code=0, stdout="", stderr="", command=["mkfs.xfs"],
    ))
    sm = StorageManager(runner, StorageManagerConfig(elevated=True))
    sm.create_filesystem("/dev/sdb1", "xfs", label="data", force=True)
    testbase.assert_equal(
        runner.calls[-1]["args"],
        ["mkfs.xfs", "-f", "-L", "data", "/dev/sdb1"],
    )
    return


def test_create_filesystem_vfat_label_flag_and_no_force_flag():
    """
        MYT-475: mkfs.vfat labels with ``-n`` and has no force flag
        (its ``-F`` takes the FAT size as an argument).
    """
    runner = _MockRunner(default_result=RunResult(
        exit_code=0, stdout="", stderr="", command=["mkfs.vfat"],
    ))
    sm = StorageManager(runner, StorageManagerConfig(elevated=True))
    sm.create_filesystem("/dev/sdb1", "vfat", label="EFI", force=True)
    testbase.assert_equal(
        runner.calls[-1]["args"],
        ["mkfs.vfat", "-n", "EFI", "/dev/sdb1"],
    )
    return


def test_create_filesystem_ext4_force_flag_unchanged():
    """
        MYT-475: ext4 keeps ``-F``.
    """
    runner = _MockRunner(default_result=RunResult(
        exit_code=0, stdout="", stderr="", command=["mkfs.ext4"],
    ))
    sm = StorageManager(runner, StorageManagerConfig(elevated=True))
    sm.create_filesystem("/dev/sdb1", "ext4", force=True)
    testbase.assert_equal(
        runner.calls[-1]["args"], ["mkfs.ext4", "-F", "/dev/sdb1"],
    )
    return


def test_list_vgs_raises_on_failure():
    """
        MYT-619: a failed ``vgs`` is a query error, not "no volume
        groups".
    """
    runner = _MockRunner()
    runner.results[("vgs", "--units", "b", "--reportformat", "json")] = RunResult(
        exit_code=5, stdout="",
        stderr="WARNING: Running as a non-root user.", command=["vgs"],
    )
    sm = StorageManager(runner, StorageManagerConfig())
    raised = False
    try:
        sm.list_vgs()
    except StorageQueryError as err:
        raised = True
        testbase.assert_equal(err.exit_code, 5)
    testbase.assert_true(raised)
    return


def test_list_lvs_raises_on_failure():
    """
        MYT-619: the same holds for ``lvs``.
    """
    runner = _MockRunner()
    runner.results[("lvs", "--units", "b", "--reportformat", "json")] = RunResult(
        exit_code=5, stdout="", stderr="permission denied", command=["lvs"],
    )
    sm = StorageManager(runner, StorageManagerConfig())
    raised = False
    try:
        sm.list_lvs()
    except StorageQueryError:
        raised = True
    testbase.assert_true(raised)
    return
