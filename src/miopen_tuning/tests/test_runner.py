# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from miopen_tuning.databases import DatabaseIdentity, read_records
from miopen_tuning.runner import RunOptions, run_tuning


IDENTITY = DatabaseIdentity("gfx950100", "3.6.3", "37f616f6")
GOOD = (
    "MIOpenDriver convbfp16 -n 1 -c 16 -H 16 -W 16 -k 16 -y 3 -x 3 -p 1 -q 1 -u 1 -v 1 -l 1 -j 1 -m conv -g 1 -F 1 -t 1"
)
OTHER = (
    "MIOpenDriver convfp16 -n 1 -c 32 -H 17 -W 19 -k 32 -y 3 -x 3 -p 1 -q 1 -u 2 -v 2 -l 1 -j 1 -m conv -g 2 -F 1 -t 1"
)
FAIL = "MIOpenDriver convbfp16 -n 99 -c 16 -H 16 -W 16 -k 16 -y 3 -x 3 -p 1 -q 1 -u 1 -v 1 -l 1 -j 1 -m conv -g 1 -F 1 -t 1"
NO_FIND_RECORD = GOOD.replace("-n 1 ", "-n 2 ")
SYSTEM_PERF = GOOD.replace("-n 1 ", "-n 3 ")
LOST_PERF = GOOD.replace("-n 1 ", "-n 4 ")
WRITES_NOTHING = GOOD.replace("-n 1 ", "-n 5 ")


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)
        self.driver = self.root / "MIOpenDriver"
        source = Path(__file__).resolve().parents[2]
        self.driver.write_text(
            textwrap.dedent(
                f"""\
                #!{sys.executable}
                import json
                import os
                import sys
                from pathlib import Path
                sys.path.insert(0, {str(source)!r})
                from miopen_tuning.problem import MIOpenConvolution

                if sys.argv[1:] == ["--version"]:
                    print("MIOpen (version: 3.6.3)")
                    raise SystemExit(0)
                command = "MIOpenDriver " + " ".join(sys.argv[1:])
                print("MIOpen: Info [Do] 8: warning: argument unused during compilation: '-dD' [-Wunused-command-line-argument]", file=sys.stderr)
                if " -n 99 " in command:
                    print("MIOpen Error: synthetic failure", file=sys.stderr)
                    raise SystemExit(7)
                problem = MIOpenConvolution.from_miopendriver_command(command)
                find_key = problem.to_find_db_key()
                perf_key = problem.to_perf_db_key()
                directory = Path(os.environ["MIOPEN_USER_DB_PATH"])
                directory.mkdir(parents=True, exist_ok=True)
                stem = "{IDENTITY.stem}"
                batch = int(sys.argv[sys.argv.index("-n") + 1])
                adjustment = os.environ.get("MIOPEN_DRIVER_CONV_WORKSPACE_SIZE_ADJUST")
                if " -n 3 " in command or " -n 5 " in command:
                    print(f"MIOpen: Info [GetValues] {{perf_key}}=SolverA:system-config", file=sys.stderr)
                elif " -n 4 " not in command:
                    print(f"MIOpen: Info [FindSolutionImpl] Search Started: {{perf_key}} : SolverA, enforce: SEARCH(3)", file=sys.stderr)
                if batch in (2, 5, 6, 7, 8, 9) and adjustment is None:
                    required = {{6: 134217728, 7: 134217729}}.get(batch, 2097152)
                    for size in (1048577, required):
                        print(f"MIOpen: Warning [IsEnoughWorkspace] [EvaluateInvokers] Solver <GemmFwdRest>, workspace required: {{size}}, provided ptr: 0x1 size: 1048576", file=sys.stderr)
                if batch in (2, 5) and adjustment is not None:
                    print("MIOpen: Warning [IsEnoughWorkspace] [EvaluateInvokers] Solver <GemmFwdRest>, workspace required: 2097152, provided ptr: 0x1 size: 1048576", file=sys.stderr)
                if batch == 9 and adjustment is not None:
                    raise SystemExit(7)
                if batch not in (2, 5, 6, 7, 9) or (batch == 6 and adjustment == "134217728"):
                    with (directory / f"{{stem}}.ufdb.txt").open("a") as handle:
                        handle.write(f"{{find_key}}=SolverA:0.1,0,miopenConvolutionFwdAlgoGEMM\\n")
                if not any(f" -n {{mode}} " in command for mode in (3, 4, 5)):
                    with (directory / f"{{stem}}.udb.txt").open("a") as handle:
                        handle.write(f"{{perf_key}}=SolverA:config\\n")
                print(json.dumps({{"performance": {{"direction": "forward", "solution": "1/SolverA", "db_key": find_key, "perf_db_key": perf_key, "results": {{"average_time_ms": 0.1}}}}}}))
                """
            )
        )
        self.driver.chmod(0o755)
        self.identity = self.root / "identity.json"
        self.identity.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "captured_at": "2026-11-12T00:00:00Z",
                    "image": "test-image",
                    "image_digest": "",
                    "rocm_release": "test",
                    "miopen_version": IDENTITY.miopen_version,
                    "miopen_build": IDENTITY.miopen_build,
                    "driver_path": str(self.driver),
                    "driver_version_output": "MIOpen (version: 3.6.3)",
                    "device_names": ["AMD Instinct MI350X"],
                    "db_prefix": IDENTITY.db_prefix,
                }
            )
        )
        self.db_dir = self.root / "userdb"
        self.db_dir.mkdir()

    def options(self, workloads, **overrides):
        values = {
            "output_dir": self.root / "run",
            "workloads": workloads,
            "db_dir": self.db_dir,
            "identity_path": self.identity,
            "devices": "0,1",
            "install_db": True,
            "run_contracts": False,
            "timeout": 30,
        }
        values.update(overrides)
        return RunOptions(**values)

    def test_adjacent_duplicate_commands_are_tuned_once(self):
        first = self.root / "a.txt"
        second = self.root / "b.txt"
        first.write_text(f"{GOOD}\n")
        second.write_text(f"{GOOD}\n{OTHER}\n")

        exit_code, report = run_tuning(self.options([first, second]))

        self.assertEqual(exit_code, 0, report["errors"])
        self.assertEqual(report["plan"]["counts"]["tune"], 2)
        good = next(entry for entry in report["plan"]["entries"] if entry["command"] == GOOD)
        self.assertEqual([source["path"] for source in good["sources"]], [str(first), str(second)])
        self.assertEqual(report["tuning"]["succeeded"], 2)
        self.assertEqual(len(read_records(IDENTITY.path(self.db_dir, "ufdb.txt")).records), 2)
        log = self.root / "run" / report["tuning"]["results"][0]["log_dir"] / "stderr.log"
        self.assertIn("\n", log.read_text())
        summary = (self.root / "run" / "summary.md").read_text()
        self.assertIn("| Find DB changes | 2 added, 0 replaced, 0 removed |", summary)
        self.assertIn("| Perf DB changes | 2 added, 0 replaced, 0 removed |", summary)
        self.assertTrue((self.root / "run" / "report.md").is_file())

    def test_failures_are_reported_after_all_commands_finish(self):
        workloads = self.root / "workloads.txt"
        workloads.write_text(f"{FAIL}\n{GOOD}\n")

        exit_code, report = run_tuning(self.options([workloads]))

        self.assertEqual(exit_code, 1)
        self.assertEqual(report["tuning"]["succeeded"], 1)
        self.assertEqual(report["tuning"]["failed"], 1)
        self.assertFalse(IDENTITY.path(self.db_dir, "ufdb.txt").exists())
        self.assertIn("1 MIOpen tuning commands failed", report["errors"])

    def test_missing_find_record_warns_with_bug_report_details(self):
        workloads = self.root / "workloads.txt"
        recovered = GOOD.replace("-n 1 ", "-n 6 ")
        workloads.write_text(f"{recovered}\n{NO_FIND_RECORD}\n")

        exit_code, report = run_tuning(self.options([workloads]))

        self.assertEqual(exit_code, 0, report["errors"])
        self.assertEqual(report["status"], "passed")
        self.assertEqual(len(report["warnings"]), 2)
        self.assertIn("Shapes retried: 2. FindDb rows recovered: 1.", " ".join(report["warnings"]))
        [entry] = report["db"]["missing_find_records"]
        self.assertEqual(entry["command"], NO_FIND_RECORD)
        self.assertTrue((self.root / "run" / entry["log_dir"] / "stderr.log").is_file())
        self.assertEqual(
            entry["insufficient_workspace"],
            [{"solver": "GemmFwdRest", "required_bytes": 2097152, "provided_bytes": 1048576}],
        )
        self.assertTrue(read_records(IDENTITY.path(self.db_dir, "ufdb.txt")).records)
        annotations = (self.root / "run" / "annotations.txt").read_text()
        self.assertIn("::warning title=MIOpen tuning::", annotations)
        self.assertIn(entry["command_id"], (self.root / "run" / "summary.md").read_text())
        index = self.root / "run" / "tune" / "logs" / "index.jsonl"
        phases = [
            row["phase"]
            for row in map(json.loads, index.read_text().splitlines())
            if row["command_id"] == entry["command_id"]
        ]
        self.assertEqual(phases, ["tune", "workspace-retry"])

    def test_workspace_retry_respects_cap_and_existing_key(self):
        workloads = self.root / "workloads.txt"
        commands = [GOOD.replace("-n 1 ", f"-n {batch} ") for batch in (6, 7, 8)]
        workloads.write_text("\n".join(commands) + "\n")
        exit_code, report = run_tuning(self.options([workloads], devices="0"))
        self.assertEqual(exit_code, 0, report["errors"])
        self.assertEqual([entry["command"] for entry in report["db"]["missing_find_records"]], [commands[1]])
        results = {entry["command"]: entry for entry in report["tuning"]["results"]}
        for command in commands:
            result = results[command]
            log = self.root / "run" / "tune" / "logs" / result["command_id"]
            first = json.loads((log / "metadata.json").read_text())
            retry_path = log / "workspace-retry" / "metadata.json"
            self.assertEqual(retry_path.exists(), command == commands[0])
            if retry_path.exists():
                retry = json.loads(retry_path.read_text())
                self.assertEqual(retry["gpu_id"], first["gpu_id"])
                self.assertEqual(
                    retry["environment"]["MIOPEN_USER_DB_PATH"], first["environment"]["MIOPEN_USER_DB_PATH"]
                )
                self.assertEqual(retry["environment"]["MIOPEN_DRIVER_CONV_WORKSPACE_SIZE_ADJUST"], "134217728")
                self.assertEqual(self.root / "run" / result["log_dir"], retry_path.parent)

    def test_failed_workspace_retry_blocks_installation(self):
        workloads = self.root / "workloads.txt"
        workloads.write_text(GOOD.replace("-n 1 ", "-n 9 ") + "\n")
        exit_code, report = run_tuning(self.options([workloads]))
        self.assertEqual(exit_code, 1)
        self.assertEqual(report["tuning"]["failed"], 1)
        self.assertEqual(report["tuning"]["results"][0]["exit_code"], 7)
        self.assertFalse(report["db"]["installed"])
        self.assertIn("Shapes retried: 1. FindDb rows recovered: 0.", " ".join(report["warnings"]))

    def test_successful_retry_warns_in_summary_and_annotations(self):
        workloads = self.root / "workloads.txt"
        workloads.write_text(GOOD.replace("-n 1 ", "-n 6 ") + "\n")
        with patch.dict("os.environ", {"ARCH": "gfx950"}):
            exit_code, report = run_tuning(self.options([workloads]))

        self.assertEqual(exit_code, 0, report["errors"])
        [warning] = report["warnings"]
        self.assertIn("gfx950", warning)
        self.assertIn("Shapes retried: 1. FindDb rows recovered: 1.", warning)
        self.assertIn("https://github.com/ROCm/rocm-libraries/issues/15227", warning)
        self.assertIn(warning, (self.root / "run" / "summary.md").read_text())
        self.assertEqual(
            (self.root / "run" / "annotations.txt").read_text().splitlines(),
            [f"::warning title=MIOpen tuning::{warning}"],
        )

    def test_perf_record_served_by_system_db_does_not_block(self):
        workloads = self.root / "workloads.txt"
        workloads.write_text(f"{SYSTEM_PERF}\n")

        exit_code, report = run_tuning(self.options([workloads]))

        self.assertEqual(exit_code, 0, report["errors"])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(len(report["db"]["perf_records_from_existing_db"]), 1)
        self.assertEqual(report["db"]["missing_after_tuning"], [])

    def test_perf_record_without_system_db_evidence_blocks(self):
        workloads = self.root / "workloads.txt"
        workloads.write_text(f"{LOST_PERF}\n")

        exit_code, report = run_tuning(self.options([workloads]))

        self.assertEqual(exit_code, 1)
        self.assertIn("1 successful tuning commands are missing performance DB records", report["errors"])
        self.assertFalse(IDENTITY.path(self.db_dir, "udb.txt").exists())

    def test_all_failed_commands_still_produce_a_failed_report(self):
        workloads = self.root / "workloads.txt"
        workloads.write_text(f"{FAIL}\n")

        exit_code, report = run_tuning(self.options([workloads]))

        self.assertEqual(exit_code, 1)
        self.assertEqual(report["errors"], ["1 MIOpen tuning commands failed"])
        self.assertTrue((self.root / "run" / "report.json").is_file())
        self.assertIn("1 MIOpen tuning commands failed", (self.root / "run" / "summary.md").read_text())
        self.assertFalse(IDENTITY.path(self.db_dir, "ufdb.txt").exists())

    def test_successful_tuning_that_writes_no_db_files_passes_with_warning(self):
        workloads = self.root / "workloads.txt"
        workloads.write_text(f"{WRITES_NOTHING}\n")

        exit_code, report = run_tuning(self.options([workloads], force_retuning=True))

        self.assertEqual(exit_code, 0, report["errors"])
        self.assertEqual(len(report["db"]["missing_find_records"]), 1)
        self.assertEqual(len(report["db"]["perf_records_from_existing_db"]), 1)
        self.assertEqual(read_records(IDENTITY.path(self.db_dir, "ufdb.txt")).records, {})

    def test_skips_problem_when_exact_pair_has_both_records(self):
        workloads = self.root / "workloads.txt"
        workloads.write_text(f"{GOOD}\n")
        exit_code, _report = run_tuning(self.options([workloads]))
        self.assertEqual(exit_code, 0)

        exit_code, report = run_tuning(self.options([workloads], output_dir=self.root / "second-run"))

        self.assertEqual(exit_code, 0)
        self.assertEqual(report["plan"]["counts"], {"tune": 0, "skip": 1, "reject": 0})


if __name__ == "__main__":
    unittest.main()
