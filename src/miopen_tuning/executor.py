# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

"""Execute MIOpen tuning commands across GPUs."""

from __future__ import annotations

import queue
import shlex
import threading
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from .databases import FIND_SUFFIX, DatabaseIdentity, read_records
from .logs import ProcessResult, append_index, run_logged


MAX_RETRY_WORKSPACE_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True)
class TuningTask:
    command_id: str
    command: str
    problem: dict[str, Any]


@dataclass(frozen=True)
class TuningResult:
    task: TuningTask
    device_id: str
    db_directory: Path
    process: ProcessResult
    first_attempt: ProcessResult | None = None

    @property
    def succeeded(self) -> bool:
        return self.process.exit_code == 0 and not self.process.timed_out


def device_ids(value: str) -> list[str]:
    devices = [device.strip() for device in value.split(",") if device.strip()]
    if not devices:
        raise ValueError("At least one GPU device is required")
    return devices


def _retry_workspace_bytes(process: ProcessResult, find_db: Path, find_key: str) -> int:
    # Work around https://github.com/ROCm/rocm-libraries/issues/15227 until MIOpen
    # saves FindDb records when it skips a solver for insufficient workspace.
    if process.exit_code != 0 or process.timed_out:
        return 0
    required = max((entry["required_bytes"] for entry in process.summary["insufficient_workspace"]), default=0)
    # MIOpenDriver treats values 1 through 16 as switches rather than byte counts.
    if not 16 < required <= MAX_RETRY_WORKSPACE_BYTES:
        return 0
    if find_db.is_file() and find_key in read_records(find_db).records:
        return 0
    return required


def execute_tasks(
    tasks: list[TuningTask],
    *,
    devices: list[str],
    identity: DatabaseIdentity,
    driver: str,
    run_directory: Path,
    environment: dict[str, str],
    log_profile: str,
    timeout: int,
) -> list[TuningResult]:
    task_queue: queue.Queue[tuple[int, TuningTask]] = queue.Queue()
    for index, task in enumerate(tasks):
        task_queue.put((index, task))
    results: list[TuningResult | None] = [None] * len(tasks)
    lock = threading.Lock()
    logs_directory = run_directory / "tune" / "logs"
    logs_directory.mkdir(parents=True, exist_ok=True)

    def worker(device_id: str) -> None:
        db_directory = run_directory / "db" / "tuned" / f"device-{device_id}"
        db_directory.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                index, task = task_queue.get_nowait()
            except queue.Empty:
                return
            command = shlex.split(task.command)
            command[0] = driver
            log_dir = logs_directory / task.command_id
            driver_env = environment | {"HIP_VISIBLE_DEVICES": device_id, "MIOPEN_USER_DB_PATH": str(db_directory)}
            run_driver = partial(
                run_logged,
                command,
                command_id=task.command_id,
                log_profile=log_profile,
                timeout=timeout,
                gpu_id=device_id,
                problem=task.problem,
            )
            process = run_driver(log_dir=log_dir, environment=driver_env, phase="tune")
            required = _retry_workspace_bytes(
                process, identity.path(db_directory, FIND_SUFFIX), task.problem["find_db_key"]
            )
            first_attempt = None
            if required:
                first_attempt = process
                process = run_driver(
                    log_dir=log_dir / "workspace-retry",
                    environment=driver_env | {"MIOPEN_DRIVER_CONV_WORKSPACE_SIZE_ADJUST": str(required)},
                    phase="workspace-retry",
                )
            result = TuningResult(task, device_id, db_directory, process, first_attempt)
            with lock:
                results[index] = result
                if first_attempt:
                    append_index(logs_directory / "index.jsonl", first_attempt, run_directory)
                append_index(logs_directory / "index.jsonl", process, run_directory)
            task_queue.task_done()

    threads = [threading.Thread(target=worker, args=(device,), name=f"miopen-gpu-{device}") for device in devices]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if any(result is None for result in results):
        raise RuntimeError("Not every tuning task reached a terminal result")
    return [result for result in results if result is not None]
