import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import build_eval_cases as builder
from grade_eval_workspace import check_scaffold, grade


class EvalToolsTest(unittest.TestCase):
    def test_generator_refuses_a_directory_it_did_not_make(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            sentinel = Path(temp) / "keep"
            sentinel.write_text("untouched")
            with self.assertRaisesRegex(SystemExit, "choose an unused path"):
                builder.generate(Path(temp))
            self.assertEqual("untouched", sentinel.read_text())

    def test_rebuild_replaces_cases_and_keeps_billed_results(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "run"
            builder.generate(out)
            kept = [out / "cases/results/run/result.json", out / "artifacts/existing/results/result.json"]
            for result in kept:
                result.parent.mkdir(parents=True)
                result.write_text("paid")
            obsolete = out / "cases" / "rust-nats" / "obsolete.md"
            obsolete.touch()
            builder.RUN = builder.ROOT / "evals" / ".run"  # a rebuild is a new process
            builder.generate(out)
            self.assertFalse(obsolete.exists())
            self.assertEqual(["paid", "paid"], [result.read_text() for result in kept])

    def test_greenfield_rejects_a_partial_rename_and_unregistered_starter_test(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp) / "library-svc"
            template = builder.ROOT / builder.SCAFFOLD
            shutil.copytree(template, project, ignore=shutil.ignore_patterns("target"))
            replacements = {
                "Cargo.toml": [('name = "app"', 'name = "library-svc"')],
                "Dockerfile": [
                    ("--bin app", "--bin library-svc"),
                    ("/release/app", "/release/library-svc"),
                    ("/bin/app", "/bin/library-svc"),
                    ('CMD ["app"]', 'CMD ["library-svc"]'),
                ],
                "docker-compose.yml": [("name: app", "name: library-svc"), ("POSTGRES_DB: app", "POSTGRES_DB: library_svc")],
                ".env.example": [("/app", "/library_svc"), ("app=debug", "library_svc=debug")],
            }
            for name, changes in replacements.items():
                path = project / name
                text = path.read_text()
                for original, renamed in changes:
                    text = text.replace(original, renamed)
                path.write_text(text)
            check_scaffold(project)
            for name in ("Dockerfile", "docker-compose.yml", ".env.example"):
                path = project / name
                renamed = path.read_text()
                shutil.copyfile(template / name, path)
                with self.subTest(name=name), self.assertRaisesRegex(SystemExit, "incomplete library-svc rename"):
                    check_scaffold(project)
                path.write_text(renamed)
            cargo = subprocess.CompletedProcess(["cargo", "test"], 0, stdout="test renamed_openapi_title ... ok\n")
            with patch("grade_eval_workspace.subprocess.run", return_value=cargo), self.assertRaisesRegex(SystemExit, "health::liveness"):
                grade("greenfield", project)

    def test_report_excludes_skipped_and_errored_runs_but_counts_real_failures(self) -> None:
        def run_report(baseline: list[dict]) -> str:
            case = {"name": "demo.eval-1", "arms": {"with": [{"score": 1}], "without": baseline}}
            with tempfile.TemporaryDirectory() as temp:
                result = Path(temp) / "result.json"
                result.write_text(json.dumps({"cases": [case]}))
                return subprocess.check_output(
                    [sys.executable, str(builder.ROOT / "scripts" / "summarize_evals.py"), str(result)], text=True,
                )

        skipped = {"score": 0, "skippedPaidGraders": True, "error": None}
        failed = {"score": 0, "error": "timeout"}
        timed_out = {"score": 0, "error": "timeout", "graders": [{"name": "must-1", "passed": False}]}
        self.assertIn("| 1.00 | - | - | without: 0/2 graded", run_report([skipped, failed]))
        self.assertIn("| 1.00 | 1.00 | 0.00 | without: 1/2 graded", run_report([skipped, {"score": 1}]))
        self.assertIn("| 1.00 | 0.00 | 1.00 |", run_report([{"score": 0}]))
        self.assertIn("| 1.00 | 0.50 | 0.50 | without: 1 graded after a run error", run_report([{"score": 1}, timed_out]))
