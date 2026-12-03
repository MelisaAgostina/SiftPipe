import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException

import api


class FakeThread:
    """
    Stands in for threading.Thread so /api/validate doesn't actually spawn
    B7->B9 (which would hit Playwright + a live Mattermost + Anthropic). Records
    what it was asked to run instead of running it.
    """

    started = []
    started_args = []

    def __init__(self, target=None, args=(), daemon=None):
        self.target = target
        self.args = args

    def start(self):
        FakeThread.started.append(self.target)
        FakeThread.started_args.append(self.args)


class TestApiRoutes(unittest.TestCase):
    def setUp(self):
        FakeThread.started = []
        FakeThread.started_args = []
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

        api.pipeline_state.update(
            {
                "running": False,
                "current_block": None,
                "waiting_for_human": False,
                "completed": False,
                "error": None,
                "logs": [],
                "run_id": None,
                "stop_requested": False,
                "discard_requested": False,
            }
        )
        api.env_state.update({"running": False, "completed": False, "error": None, "logs": []})
        api.pipeline_results.clear()

        # ACTIVE_TARGET is a module-level global that POST /api/target
        # reassigns at runtime (MULTI_TARGET_PLAN.md Phase 5) — save/restore
        # it so a test that switches targets can't leak "naviq" into
        # whichever test runs next.
        self._active_target = api.ACTIVE_TARGET

        self._thread_patch = patch.object(api.threading, "Thread", FakeThread)
        self._thread_patch.start()

    def tearDown(self):
        self._thread_patch.stop()
        api.ACTIVE_TARGET = self._active_target
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_health(self):
        self.assertEqual(
            api.health(),
            {"status": "ok", "pipeline_running": False, "pipeline_waiting": False},
        )

    def test_health_reports_an_active_run(self):
        """scripts/ssm-deploy.sh's pre-deploy guard reads this field to
        refuse deploying over a run that's actually in progress."""
        api.pipeline_state["running"] = True
        self.assertEqual(api.health()["pipeline_running"], True)

    def test_health_reports_a_run_waiting_for_human_review(self):
        # Paused for B6 still occupies the pipeline - not "idle" just because
        # nothing is actively executing at this exact moment.
        api.pipeline_state["waiting_for_human"] = True
        self.assertEqual(api.health()["pipeline_waiting"], True)

    def test_reset_clears_state(self):
        api.pipeline_state["error"] = "boom"
        api.pipeline_state["logs"] = ["x"]

        api.reset_pipeline()

        self.assertIsNone(api.pipeline_state["error"])
        self.assertEqual(api.pipeline_state["logs"], [])

    def test_reset_rejects_while_running(self):
        api.pipeline_state["running"] = True
        with self.assertRaises(HTTPException) as ctx:
            api.reset_pipeline()
        self.assertEqual(ctx.exception.status_code, 409)

    def test_run_starts_pipeline_thread(self):
        api.run_pipeline()
        self.assertEqual(len(FakeThread.started), 1)
        self.assertEqual(FakeThread.started[0], api._run_fresh_pipeline)

    def test_run_passes_requested_mode_to_the_pipeline_thread(self):
        """Real bug found live: the Sidebar's fresh/restore toggle was never
        reaching run_history - every run got recorded as mode="api" regardless
        of what the user picked, so past-run cards showed "api" instead of
        "fresh"/"restore". /api/run must forward body.mode into the thread's
        args so _run_fresh_pipeline records the actual selection."""
        api.run_pipeline(api.RunPipelineRequest(mode="restore"))
        self.assertEqual(FakeThread.started_args[0], ("restore",))

    def test_run_defaults_mode_to_unknown_when_no_body_is_sent(self):
        api.run_pipeline()
        self.assertEqual(FakeThread.started_args[0], ("unknown",))

    def test_run_rejects_when_already_running(self):
        api.pipeline_state["running"] = True
        with self.assertRaises(HTTPException) as ctx:
            api.run_pipeline()
        self.assertEqual(ctx.exception.status_code, 409)

    def test_get_block_result_404_when_missing(self):
        with self.assertRaises(HTTPException) as ctx:
            api.get_block_result("B3_static")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_get_block_result_rejects_path_traversal(self):
        """block_name goes straight into RESULTS_DIR / f"{name}_{block_name}.json"
        with no containment check - unlike /media and /evidence, which both
        route through _safe_file_path. "/../../secret" builds the string
        "<target>_/../../secret.json", which splits into ["<target>_", "..",
        "..", "secret.json"] and walks back out past results/ into whatever
        the process cwd holds."""
        os.makedirs("results", exist_ok=True)
        Path("secret.json").write_text('{"leaked": true}')

        with self.assertRaises(HTTPException) as ctx:
            api.get_block_result("/../../secret")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_get_results_merges_all_json_files(self):
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete"}, f)

        data = api.get_results()

        self.assertIn("B3_static", data)
        self.assertEqual(data["B3_static"]["status"], "complete")

    def test_get_results_only_returns_active_targets_files(self):
        """Real bug fixed 2026-08-10: this endpoint used to glob every JSON
        in results/ regardless of which target wrote it, so switching
        targets in the UI could still show a stale, different target's data."""
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete", "owner": "active"}, f)
        other_name = next(t for t in api.TARGETS if t != api.ACTIVE_TARGET.name)
        with open(f"results/{other_name}_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete", "owner": "other"}, f)

        data = api.get_results()

        self.assertEqual(data["B3_static"]["owner"], "active")

    @staticmethod
    def _approve(*pairs, comment=""):
        """Builds a request approving individual payloads: (group, payload) pairs."""
        return api.ValidatePayloadsRequest(
            approved=[api.ApprovedPayload(group=g, payload=p) for g, p in pairs], comment=comment
        )

    def _write_b5(self, groups):
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B5_payloads.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete", "payloads": groups}, f)

    def _read_validated(self):
        return json.loads(Path(f"results/{api.ACTIVE_TARGET.name}_validated_payloads.json").read_text(encoding="utf-8"))

    def test_validate_rejects_when_not_waiting_for_human(self):
        with self.assertRaises(HTTPException) as ctx:
            api.validate_payloads(self._approve((0, 0)))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_validate_writes_validated_payloads_matching_b7_contract(self):
        api.pipeline_state["waiting_for_human"] = True
        self._write_b5(
            [
                {"target": "a", "page_url": "http://x/a", "field_id": "a", "payloads": ["p1"]},
                {"target": "b", "page_url": "http://x/b", "field_id": "b", "payloads": ["p2"]},
                {"target": "c", "page_url": "http://x/c", "field_id": "c", "payloads": ["p3"]},
            ]
        )

        # Group 99 / payload 99 are out of range and must be silently dropped, not crash the request.
        response = api.validate_payloads(self._approve((0, 0), (2, 0), (99, 0), (1, 99), comment="ok"))

        self.assertIn("Validation received", response["message"])

        saved = self._read_validated()
        self.assertEqual(len(saved["payloads"]), 2)
        self.assertEqual({p["target"] for p in saved["payloads"]}, {"a", "c"})
        self.assertEqual(saved["comment"], "ok")

        self.assertEqual(api.pipeline_results["B6"]["total_validated"], 2)
        self.assertEqual(len(FakeThread.started), 1)
        self.assertEqual(FakeThread.started[0], api._run_from_b7)

    def test_approving_one_payload_does_not_approve_the_others_in_its_group(self):
        api.pipeline_state["waiting_for_human"] = True
        self._write_b5([{"target": "a", "field_id": "a", "payloads": ["p0", "p1", "p2", "p3", "p4"]}])

        api.validate_payloads(self._approve((0, 1)))

        saved = self._read_validated()
        self.assertEqual(len(saved["payloads"]), 1)
        self.assertEqual(saved["payloads"][0]["payloads"], ["p1"])
        # The group's other metadata is carried over so B7 can still target the field.
        self.assertEqual(saved["payloads"][0]["field_id"], "a")

    def test_a_subset_of_a_group_keeps_original_order_and_ignores_duplicates(self):
        api.pipeline_state["waiting_for_human"] = True
        self._write_b5([{"target": "a", "payloads": ["p0", "p1", "p2", "p3", "p4"]}])

        api.validate_payloads(self._approve((0, 3), (0, 0), (0, 3), (0, 4)))

        self.assertEqual(self._read_validated()["payloads"][0]["payloads"], ["p0", "p3", "p4"])

    def test_groups_with_nothing_approved_are_left_out(self):
        api.pipeline_state["waiting_for_human"] = True
        self._write_b5([{"target": "a", "payloads": ["a0", "a1"]}, {"target": "b", "payloads": ["b0", "b1"]}])

        api.validate_payloads(self._approve((1, 0)))

        saved = self._read_validated()
        self.assertEqual([g["target"] for g in saved["payloads"]], ["b"])
        self.assertEqual(saved["payloads"][0]["payloads"], ["b0"])
        self.assertEqual(api.pipeline_results["B6"]["total_validated"], 1)

    def test_the_old_group_level_request_is_rejected_not_treated_as_approve_whole_group(self):
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            api.ValidatePayloadsRequest(approved_indices=[0])

    def test_a_destructive_payload_in_an_old_b5_file_is_dropped_even_if_approved(self):
        """B5 files saved before the filter existed may still hold one."""
        api.pipeline_state["waiting_for_human"] = True
        self._write_b5([{"target": "a", "payloads": ["ok", "'; DROP TABLE users;--"]}])

        api.validate_payloads(self._approve((0, 0), (0, 1)))

        saved = self._read_validated()
        self.assertEqual(saved["payloads"][0]["payloads"], ["ok"])
        self.assertNotIn("DROP", json.dumps(saved))

    def test_validate_404_without_b5_output(self):
        api.pipeline_state["waiting_for_human"] = True
        with self.assertRaises(HTTPException) as ctx:
            api.validate_payloads(self._approve((0, 0)))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_fresh_pipeline_recovers_when_naviq_server_check_raises(self):
        """Critical regression: before this fix, ensure_naviq_server_running()
        raising (e.g. RuntimeError if the dev-server process exits
        immediately, TimeoutError if it never becomes reachable) escaped
        _run_fresh_pipeline's background thread entirely — pipeline_state
        stayed "running": True forever with error never set, and every
        recovery endpoint (/api/run, /api/run/resume, /api/reset) 409'd with
        no in-app way out. It must instead route through _fail_pipeline like
        every other step failure."""
        api.set_active_target(api.SetTargetRequest(name="naviq"))

        with patch.object(
            api, "ensure_naviq_server_running", side_effect=RuntimeError("dev server exited immediately")
        ):
            api._run_fresh_pipeline("fresh")

        self.assertFalse(api.pipeline_state["running"])
        self.assertIsNotNone(api.pipeline_state["error"])

    def test_run_pipeline_from_skips_earlier_steps(self):
        """The core resume mechanism: _run_pipeline_from(start_index) must
        never call any step before start_index. Patches B4 onward to no-ops
        and B3 to a spy that must never fire when starting from B4."""
        api.pipeline_state["run_id"] = 1
        b3_called = []
        with (
            patch.object(api, "run_static_analysis", lambda *a, **k: b3_called.append(True)),
            patch.object(api, "run_dynamic_discovery", lambda *a, **k: None),
            patch.object(api, "generate_payloads", lambda *a, **k: None),
        ):
            api._run_pipeline_from(1)  # index 1 == "B4" in PIPELINE_STEPS

        self.assertEqual(b3_called, [])
        self.assertTrue(api.pipeline_state["waiting_for_human"])
        self.assertEqual(api.pipeline_state["current_block"], "B6")

    # ── /api/target (MULTI_TARGET_PLAN.md Phase 5 Task 5.3) ────────────────

    def test_get_active_target_lists_both_profiles(self):
        # Asserts against api.TARGETS itself, not a hardcoded {"mattermost",
        # "naviq"} literal - the real invariant is "available" mirrors
        # TARGETS exactly, whatever it currently holds. A hardcoded set broke
        # the moment JUICESHOP_ENABLED=true in the environment legitimately
        # added a third profile (blocks/targets.py's _build_targets()) - this
        # version stays correct either way, which is what it should test.
        result = api.get_active_target()
        self.assertEqual(result["name"], self._active_target.name)
        self.assertEqual({t["name"] for t in result["available"]}, set(api.TARGETS))

    def test_set_active_target_switches_and_clears_state(self):
        api.pipeline_state["error"] = "leftover from the previous target"
        api.pipeline_state["logs"] = ["stale"]

        result = api.set_active_target(api.SetTargetRequest(name="naviq"))

        self.assertEqual(result["name"], "naviq")
        self.assertEqual(api.ACTIVE_TARGET.name, "naviq")
        self.assertIsNone(api.pipeline_state["error"])
        self.assertEqual(api.pipeline_state["logs"], [])

    def test_set_active_target_rejects_unknown_name(self):
        with self.assertRaises(HTTPException) as ctx:
            api.set_active_target(api.SetTargetRequest(name="not-a-real-target"))
        self.assertEqual(ctx.exception.status_code, 400)
        # Rejected switch must not leave a partially-applied ACTIVE_TARGET behind.
        self.assertEqual(api.ACTIVE_TARGET.name, self._active_target.name)

    def test_set_active_target_rejects_while_running(self):
        api.pipeline_state["running"] = True
        with self.assertRaises(HTTPException) as ctx:
            api.set_active_target(api.SetTargetRequest(name="naviq"))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_set_active_target_rejects_while_waiting_for_human(self):
        api.pipeline_state["waiting_for_human"] = True
        with self.assertRaises(HTTPException) as ctx:
            api.set_active_target(api.SetTargetRequest(name="naviq"))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_set_active_target_rejects_while_env_resetting(self):
        api.env_state["running"] = True
        with self.assertRaises(HTTPException) as ctx:
            api.set_active_target(api.SetTargetRequest(name="naviq"))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_environment_health_pings_active_targets_base_url(self):
        """Mattermost has a real ping endpoint; a generic (non-Mattermost)
        target has none, so environment_health() falls back to a plain GET
        on its base_url instead (api.py's own comment on this)."""
        api.set_active_target(api.SetTargetRequest(name="naviq"))

        with patch.object(api.requests, "get") as mock_get:
            mock_get.return_value.status_code = 200
            result = api.environment_health()

        mock_get.assert_called_once_with(api.ACTIVE_TARGET.base_url, timeout=3)
        self.assertEqual(result, {"target_up": True, "target": "naviq"})

    def test_environment_health_down_on_connection_error(self):
        with patch.object(api.requests, "get", side_effect=api.requests.exceptions.ConnectionError):
            result = api.environment_health()
        self.assertFalse(result["target_up"])

    # ── /api/runs/{run_id}/compare (business-logic checklist item) ─────────

    def test_get_run_comparison_404s_for_unknown_run(self):
        with self.assertRaises(HTTPException) as ctx:
            api.get_run_comparison(9999)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_get_run_comparison_returns_compare_with_previous_result(self):
        from blocks import run_history as rh

        first = rh.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B9_correlation.json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "results": [
                        {
                            "vulnerability": "Injection",
                            "cwe_id": "CWE-89",
                            "target": "h.go",
                            "severity": "HIGH",
                            "source": "Dynamic",
                        }
                    ]
                },
                f,
            )
        rh.finish_run(first, "completed")

        second = rh.start_run(mode="restore", target=api.ACTIVE_TARGET.name)
        with open(f"results/{api.ACTIVE_TARGET.name}_B9_correlation.json", "w", encoding="utf-8") as f:
            json.dump(
                {"results": [{"vulnerability": "XSS", "cwe_id": "CWE-79", "target": "v.go", "severity": "LOW"}]}, f
            )
        rh.finish_run(second, "completed")

        result = api.get_run_comparison(second)

        self.assertEqual(result["previous_run_id"], first)
        self.assertEqual([f["cwe_id"] for f in result["new_findings"]], ["CWE-79"])
        self.assertEqual([f["cwe_id"] for f in result["resolved_findings"]], ["CWE-89"])

    # ── Mid-pipeline resume (POST /api/run/resume) ──────────────────────────

    def test_find_resume_point_returns_none_with_no_runs(self):
        self.assertIsNone(api._find_resume_point(api.ACTIVE_TARGET.name))

    def test_find_resume_point_returns_none_for_a_completed_run(self):
        run_id = api.run_history.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        api.run_history.finish_run(run_id, "completed")
        self.assertIsNone(api._find_resume_point(api.ACTIVE_TARGET.name))

    def test_find_resume_point_returns_none_when_dismissed(self):
        run_id = api.run_history.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete"}, f)
        api.run_history.finish_run(run_id, "error")
        api.run_history.dismiss_resume(api.ACTIVE_TARGET.name)

        self.assertIsNone(api._find_resume_point(api.ACTIVE_TARGET.name))

    def test_find_resume_point_starts_after_the_last_completed_block(self):
        run_id = api.run_history.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete"}, f)
        with open(f"results/{api.ACTIVE_TARGET.name}_B4_dynamic.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete"}, f)
        api.run_history.finish_run(run_id, "error")

        result = api._find_resume_point(api.ACTIVE_TARGET.name)

        self.assertEqual(result, (run_id, 2, "B5"))

    def test_find_resume_point_also_finds_a_stopped_run(self):
        run_id = api.run_history.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete"}, f)
        api.run_history.finish_run(run_id, "stopped")

        result = api._find_resume_point(api.ACTIVE_TARGET.name)

        self.assertEqual(result, (run_id, 1, "B4"))

    def test_resume_endpoint_rejects_when_nothing_resumable(self):
        with self.assertRaises(HTTPException) as ctx:
            api.resume_pipeline()
        self.assertEqual(ctx.exception.status_code, 409)

    def test_resume_endpoint_dispatches_from_the_right_step(self):
        run_id = api.run_history.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete"}, f)
        api.run_history.finish_run(run_id, "error")

        response = api.resume_pipeline()

        self.assertEqual(response, {"resuming_from": "B4"})
        self.assertEqual(len(FakeThread.started), 1)
        self.assertEqual(FakeThread.started[0], api._run_resumed_pipeline)
        self.assertEqual(FakeThread.started_args[0], (run_id, 1))

    def test_resume_endpoint_rejects_while_running(self):
        api.pipeline_state["running"] = True
        with self.assertRaises(HTTPException) as ctx:
            api.resume_pipeline()
        self.assertEqual(ctx.exception.status_code, 409)

    def test_status_reports_resumable_from(self):
        run_id = api.run_history.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete"}, f)
        api.run_history.finish_run(run_id, "error")

        self.assertEqual(api.get_status()["resumable_from"], "B4")

    def test_status_resumable_from_is_none_while_pipeline_is_running(self):
        """An errored+resumable run sitting in run_history must not surface
        as resumable_from while a resume of that same run is actively
        executing — _run_resumed_pipeline never re-marks the DB row as
        "running" (it keeps the original run_id), so without this guard
        get_status() could report "running": true and a non-null
        resumable_from for the same target at once."""
        run_id = api.run_history.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete"}, f)
        api.run_history.finish_run(run_id, "error")

        api.pipeline_state["running"] = True

        self.assertIsNone(api.get_status()["resumable_from"])

    def test_status_resumable_from_is_none_with_nothing_to_resume(self):
        self.assertIsNone(api.get_status()["resumable_from"])

    def test_environment_reset_dismisses_resume_on_success(self):
        run_id = api.run_history.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        api.run_history.finish_run(run_id, "error")

        with patch.object(api, "dispatch_fresh_reset", lambda *a, **k: None):
            api.run_environment_reset()

        self.assertFalse(api.run_history.get_latest_run(api.ACTIVE_TARGET.name)["resumable"])

    def test_environment_reset_does_not_dismiss_resume_on_failure(self):
        run_id = api.run_history.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        api.run_history.finish_run(run_id, "error")

        def _boom(*a, **k):
            raise RuntimeError("reset failed")

        with patch.object(api, "dispatch_fresh_reset", _boom):
            api.run_environment_reset()

        self.assertTrue(api.run_history.get_latest_run(api.ACTIVE_TARGET.name)["resumable"])

    def test_crash_during_b8_then_resume_reaches_actual_completion(self):
        """The headline end-to-end resume test: a run that crashes
        partway through, gets resumed, and reaches "completed" with every
        block present exactly once. Every other resume test covers a
        sub-piece (_find_resume_point against hand-placed files,
        _run_pipeline_from skipping earlier steps) — this is the one that
        exercises the actual crash -> resume -> completion mechanism
        end-to-end, and would have caught Finding 2 (stale leftover files
        corrupting resume) immediately."""
        os.makedirs("results", exist_ok=True)
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)

        # Get past B3-B6 the simple way: real-looking result files snapshotted
        # onto this run_id directly, without actually running B3-B5.
        for stored_name in ("B3_static", "B4_dynamic", "B5_payloads"):
            with open(f"results/{target_name}_{stored_name}.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)
        api.run_history.snapshot_new_result_files(run_id, target_name)

        def _fake_execute_attacks(*a, **k):
            with open(f"results/{target_name}_B7_dynamic_attacks.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)

        b8_calls = {"n": 0}

        def _fake_analyze_results(*a, **k):
            # First call (the original, crashing attempt) raises; the second
            # call (after resume) succeeds and writes B8's output for real.
            b8_calls["n"] += 1
            if b8_calls["n"] == 1:
                raise RuntimeError("simulated B8 crash")
            with open(f"results/{target_name}_B8_dynamic.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)

        def _fake_correlate_results(*a, **k):
            with open(f"results/{target_name}_B9_correlation.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete", "results": []}, f)

        api.pipeline_state["run_id"] = run_id

        with (
            patch.object(api, "execute_attacks", side_effect=_fake_execute_attacks),
            patch.object(api, "analyze_results", side_effect=_fake_analyze_results),
            patch.object(api, "correlate_results", side_effect=_fake_correlate_results),
        ):
            # Crash: B7 (index 3) succeeds, B8 raises on its first call,
            # landing in _fail_pipeline.
            api._run_pipeline_from(3)

            self.assertIsNotNone(api.pipeline_state["error"])
            crashed_run = api.run_history.get_run(run_id)
            self.assertEqual(
                set(crashed_run["blocks"].keys()),
                {"B3_static", "B4_dynamic", "B5_payloads", "B7_dynamic_attacks"},
            )
            self.assertEqual(crashed_run["status"], "error")

            # Resume: dispatch straight to _run_resumed_pipeline, exactly as
            # POST /api/run/resume's background thread target would. B8 (index
            # 4) now succeeds on its second call, and B9 completes normally.
            api.pipeline_state["error"] = None
            api._run_resumed_pipeline(run_id, 4)

        self.assertTrue(api.pipeline_state["completed"])
        completed_run = api.run_history.get_run(run_id)
        self.assertEqual(
            set(completed_run["blocks"].keys()),
            {
                "B3_static",
                "B4_dynamic",
                "B5_payloads",
                "B7_dynamic_attacks",
                "B8_dynamic",
                "B9_correlation",
            },
        )
        self.assertEqual(completed_run["status"], "completed")

    # ── Voluntary stop (POST /api/run/stop) ─────────────────────────────────

    def test_stop_endpoint_rejects_when_not_running(self):
        with self.assertRaises(HTTPException) as ctx:
            api.stop_pipeline()
        self.assertEqual(ctx.exception.status_code, 409)

    def test_stop_endpoint_sets_stop_requested_and_echoes_current_block(self):
        api.pipeline_state["running"] = True
        api.pipeline_state["current_block"] = "B4"

        response = api.stop_pipeline()

        self.assertTrue(api.pipeline_state["stop_requested"])
        self.assertEqual(response, {"stopping_after": "B4"})

    def test_status_reports_stop_requested(self):
        api.pipeline_state["running"] = True
        api.pipeline_state["stop_requested"] = True

        self.assertTrue(api.get_status()["stop_requested"])

    def test_pipeline_stops_after_current_block_when_stop_requested(self):
        """Stop takes effect at the next block boundary, not mid-block: B3's
        fake implementation both writes its own result file (simulating a
        real completed block) and flips stop_requested (simulating the user
        clicking Stop while B3 was still running) — B4 must never run."""
        os.makedirs("results", exist_ok=True)
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True

        def _fake_b3(*a, **k):
            api.pipeline_state["stop_requested"] = True
            with open(f"results/{target_name}_B3_static.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)

        with (
            patch.object(api, "run_static_analysis", side_effect=_fake_b3),
            patch.object(api, "run_dynamic_discovery") as mock_b4,
        ):
            api._run_pipeline_from(0)

        mock_b4.assert_not_called()
        self.assertFalse(api.pipeline_state["running"])
        self.assertFalse(api.pipeline_state["stop_requested"])
        stopped_run = api.run_history.get_run(run_id)
        self.assertEqual(stopped_run["status"], "stopped")
        self.assertEqual(set(stopped_run["blocks"].keys()), {"B3_static"})

    def test_stop_during_b5_is_absorbed_by_the_b6_pause_not_recorded_as_stopped(self):
        """Critical fix: B5 (index 2) sits directly before the B6
        human-review pause in PIPELINE_STEPS, so a stop request that lands
        while B5 is still running must not race the pause - if it did,
        _find_resume_point would see B7 as the next missing step and resume
        would run execute_attacks() with nobody ever having reviewed the
        payloads B5 just generated. The B6 pause must always win: the run
        parks in waiting_for_human exactly like a normal B5 completion, the
        DB row is never marked "stopped", and B7 never runs."""
        os.makedirs("results", exist_ok=True)
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True

        def _fake_b3(*a, **k):
            with open(f"results/{target_name}_B3_static.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)

        def _fake_b4(*a, **k):
            with open(f"results/{target_name}_B4_dynamic.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)

        def _fake_b5(*a, **k):
            # Simulates the user clicking Stop while B5 was still running.
            api.pipeline_state["stop_requested"] = True
            with open(f"results/{target_name}_B5_payloads.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete", "payloads": []}, f)

        with (
            patch.object(api, "run_static_analysis", side_effect=_fake_b3),
            patch.object(api, "run_dynamic_discovery", side_effect=_fake_b4),
            patch.object(api, "generate_payloads", side_effect=_fake_b5),
            patch.object(api, "execute_attacks") as mock_b7,
        ):
            api._run_pipeline_from(0)

        mock_b7.assert_not_called()
        self.assertTrue(api.pipeline_state["waiting_for_human"])
        self.assertEqual(api.pipeline_state["current_block"], "B6")
        run_row = api.run_history.get_run(run_id)
        self.assertNotEqual(run_row["status"], "stopped")

    def test_stop_during_b9_still_reaches_completed_not_stopped(self):
        """Same absorption rule as the B5/B6 case, but for the other edge:
        B9 is the last PIPELINE_STEPS entry, so a stop requested while B9 is
        running must not downgrade an otherwise fully-completed run to
        "stopped" - it must reach status="completed" with stop_requested
        cleared."""
        os.makedirs("results", exist_ok=True)
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True

        for stored_name in ("B3_static", "B4_dynamic", "B5_payloads", "B7_dynamic_attacks", "B8_dynamic"):
            with open(f"results/{target_name}_{stored_name}.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)
        api.run_history.snapshot_new_result_files(run_id, target_name)

        def _fake_b9(*a, **k):
            # Simulates the user clicking Stop while B9 was still running.
            api.pipeline_state["stop_requested"] = True
            with open(f"results/{target_name}_B9_correlation.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete", "results": []}, f)

        with patch.object(api, "correlate_results", side_effect=_fake_b9):
            api._run_pipeline_from(5)  # index 5 == "B9" in PIPELINE_STEPS

        self.assertTrue(api.pipeline_state["completed"])
        self.assertFalse(api.pipeline_state["stop_requested"])
        run_row = api.run_history.get_run(run_id)
        self.assertEqual(run_row["status"], "completed")

    def test_stop_then_resume_reaches_actual_completion(self):
        """Mirrors test_crash_during_b8_then_resume_reaches_actual_completion,
        but for a voluntary stop instead of a crash — the spec's headline
        claim that a stopped run is exactly as resumable as a crashed one."""
        os.makedirs("results", exist_ok=True)
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True

        def _fake_b3(*a, **k):
            api.pipeline_state["stop_requested"] = True
            with open(f"results/{target_name}_B3_static.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)

        def _fake_b4(*a, **k):
            with open(f"results/{target_name}_B4_dynamic.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)

        with (
            patch.object(api, "run_static_analysis", side_effect=_fake_b3),
            patch.object(api, "run_dynamic_discovery", side_effect=_fake_b4),
        ):
            api._run_pipeline_from(0)

        resume_point = api._find_resume_point(target_name)
        self.assertEqual(resume_point, (run_id, 1, "B4"))

        with (
            patch.object(api, "run_dynamic_discovery", side_effect=_fake_b4),
            patch.object(api, "generate_payloads") as mock_b5,
        ):
            api._run_resumed_pipeline(run_id, resume_point[1])

        self.assertTrue(api.pipeline_state["waiting_for_human"])  # paused at B6, as designed
        mock_b5.assert_called_once()
        resumed_run = api.run_history.get_run(run_id)
        self.assertEqual(set(resumed_run["blocks"].keys()), {"B3_static", "B4_dynamic"})

    # ── Failed discovery (B4 could not log in) ──────────────────────────────

    def _write_result(self, target_name, stored_name, data):
        os.makedirs("results", exist_ok=True)
        with open(f"results/{target_name}_{stored_name}.json", "w", encoding="utf-8") as f:
            json.dump(data, f)

    def _fake_b3_writing_result(self, target_name):
        def _fake(*a, **k):
            self._write_result(target_name, "B3_static", {"status": "complete"})

        return _fake

    def _fake_b4_returning(self, target_name, status, errors=None):
        """Mimics run_dynamic_discovery: writes B4's two result files, returns its summary."""
        summary = {"status": status, "forms_found": 0, "errors": errors or []}

        def _fake(*a, **k):
            self._write_result(target_name, "B4_dynamic", summary)
            self._write_result(target_name, "attack_surface", {"status": status})
            return summary

        return _fake

    def test_failed_b4_ends_the_run_as_error_and_never_reaches_b5(self):
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True
        login_error = [{"stage": "login", "message": "Login failed: Still on /login 15s after submitting\nlogs..."}]

        with (
            patch.object(api, "run_static_analysis", side_effect=self._fake_b3_writing_result(target_name)),
            patch.object(
                api, "run_dynamic_discovery", side_effect=self._fake_b4_returning(target_name, "failed", login_error)
            ),
            patch.object(api, "generate_payloads") as mock_b5,
        ):
            api._run_pipeline_from(0)

        mock_b5.assert_not_called()
        self.assertFalse(api.pipeline_state["running"])
        self.assertFalse(api.pipeline_state["completed"])
        self.assertFalse(api.pipeline_state["waiting_for_human"])
        self.assertIn("B4 dynamic discovery failed", api.pipeline_state["error"])
        self.assertIn("Login failed: Still on /login", api.pipeline_state["error"])
        self.assertNotIn("logs...", api.pipeline_state["error"])  # only the first line of the reason
        self.assertEqual(api.run_history.get_run(run_id)["status"], "error")

    def test_failed_b4_resume_reruns_b4_and_keeps_b3(self):
        """The reason B4's files are removed on failure: finish_run() snapshots every
        result file, so a left-behind failed B4 would look "done" and Resume would skip it."""
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True

        with (
            patch.object(api, "run_static_analysis", side_effect=self._fake_b3_writing_result(target_name)),
            patch.object(api, "run_dynamic_discovery", side_effect=self._fake_b4_returning(target_name, "failed")),
            patch.object(api, "generate_payloads"),
        ):
            api._run_pipeline_from(0)

        self.assertEqual(set(api.run_history.get_run(run_id)["blocks"].keys()), {"B3_static"})
        self.assertEqual(api._find_resume_point(target_name), (run_id, 1, "B4"))

        # Credentials fixed: Resume re-runs B4 only (B3 must not run again) and reaches B6.
        b3_reruns = []
        api.pipeline_state["error"] = None
        with (
            patch.object(api, "run_static_analysis", side_effect=lambda *a, **k: b3_reruns.append(True)),
            patch.object(api, "run_dynamic_discovery", side_effect=self._fake_b4_returning(target_name, "complete")),
            patch.object(api, "generate_payloads") as mock_b5,
        ):
            api._run_resumed_pipeline(run_id, 1)

        self.assertEqual(b3_reruns, [])
        mock_b5.assert_called_once()
        self.assertTrue(api.pipeline_state["waiting_for_human"])
        self.assertEqual(
            set(api.run_history.get_run(run_id)["blocks"].keys()),
            {"B3_static", "B4_dynamic", "attack_surface"},
        )

    def _fake_b3_returning(self, target_name, status):
        """Mimics run_static_analysis: writes B3's result file, returns its summary."""
        summary = {
            "status": status,
            "total_scanned": 4,
            "failed_files": 4 if status == "error" else 1,
            "failures": [{"file": "a.go", "reason": "API Error: 401 invalid x-api-key"}],
            "findings": [],
        }

        def _fake(*a, **k):
            self._write_result(target_name, "B3_static", summary)
            return summary

        return _fake

    def test_failed_b3_ends_the_run_as_error_and_never_reaches_b4(self):
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True

        with (
            patch.object(api, "run_static_analysis", side_effect=self._fake_b3_returning(target_name, "error")),
            patch.object(api, "run_dynamic_discovery") as mock_b4,
        ):
            api._run_pipeline_from(0)

        mock_b4.assert_not_called()
        self.assertFalse(api.pipeline_state["completed"])
        self.assertIn("B3 static analysis failed for 4 of 4 files", api.pipeline_state["error"])
        self.assertIn("401 invalid x-api-key", api.pipeline_state["error"])
        self.assertEqual(api.run_history.get_run(run_id)["status"], "error")
        # B3's file is removed so Resume re-runs B3 instead of skipping past the empty result.
        self.assertEqual(api._find_resume_point(target_name), (run_id, 0, "B3"))

    def test_partial_b3_continues_and_logs_a_warning(self):
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True
        api.pipeline_state["logs"] = []

        with (
            patch.object(api, "run_static_analysis", side_effect=self._fake_b3_returning(target_name, "partial")),
            patch.object(api, "run_dynamic_discovery", side_effect=self._fake_b4_returning(target_name, "complete")),
            patch.object(api, "generate_payloads"),
        ):
            api._run_pipeline_from(0)

        self.assertTrue(api.pipeline_state["waiting_for_human"])
        self.assertTrue(any("B3 partial" in line for line in api.pipeline_state["logs"]))

    def test_partial_b4_still_continues_to_b5_and_the_b6_pause(self):
        """Only a failed login stops the run - a partial discovery still has usable data."""
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True

        with (
            patch.object(api, "run_static_analysis", side_effect=self._fake_b3_writing_result(target_name)),
            patch.object(api, "run_dynamic_discovery", side_effect=self._fake_b4_returning(target_name, "partial")),
            patch.object(api, "generate_payloads") as mock_b5,
        ):
            api._run_pipeline_from(0)

        mock_b5.assert_called_once()
        self.assertTrue(api.pipeline_state["waiting_for_human"])
        self.assertIsNone(api.pipeline_state["error"])

    # ── Voluntary discard (POST /api/run/discard) ───────────────────────────

    def test_discard_endpoint_rejects_when_not_running(self):
        with self.assertRaises(HTTPException) as ctx:
            api.discard_pipeline()
        self.assertEqual(ctx.exception.status_code, 409)

    def test_discard_endpoint_sets_discard_requested_and_echoes_current_block(self):
        api.pipeline_state["running"] = True
        api.pipeline_state["current_block"] = "B4"

        response = api.discard_pipeline()

        self.assertTrue(api.pipeline_state["discard_requested"])
        self.assertEqual(response, {"discarding_after": "B4"})

    def test_status_reports_discard_requested(self):
        api.pipeline_state["running"] = True
        api.pipeline_state["discard_requested"] = True

        self.assertTrue(api.get_status()["discard_requested"])

    def test_discarded_run_is_never_offered_for_resume(self):
        """_find_resume_point only recognizes status in ("error", "stopped")
        as resumable-eligible - "discarded" falls outside that set by
        construction, so a discarded run is never offered for resume with
        no extra code needed beyond using a distinct status string."""
        run_id = api.run_history.start_run(mode="fresh", target=api.ACTIVE_TARGET.name)
        os.makedirs("results", exist_ok=True)
        with open(f"results/{api.ACTIVE_TARGET.name}_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"status": "complete"}, f)
        api.run_history.finish_run(run_id, "discarded")

        self.assertIsNone(api._find_resume_point(api.ACTIVE_TARGET.name))

    def test_discard_during_b5_skips_the_b6_pause_and_finalizes_immediately(self):
        """Unlike Stop, Discard doesn't need to protect the B6 human-review
        pause - a discarded run is never resumable in the first place (see
        test_discarded_run_is_never_offered_for_resume above), so there is
        no resume-into-B7 path to protect. Discarding during B5 finalizes
        the run the moment B5 finishes, skipping the pause entirely."""
        os.makedirs("results", exist_ok=True)
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True

        def _fake_b3(*a, **k):
            with open(f"results/{target_name}_B3_static.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)

        def _fake_b4(*a, **k):
            with open(f"results/{target_name}_B4_dynamic.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)

        def _fake_b5(*a, **k):
            # Simulates the user clicking Discard while B5 was still running.
            api.pipeline_state["discard_requested"] = True
            with open(f"results/{target_name}_B5_payloads.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete", "payloads": []}, f)

        with (
            patch.object(api, "run_static_analysis", side_effect=_fake_b3),
            patch.object(api, "run_dynamic_discovery", side_effect=_fake_b4),
            patch.object(api, "generate_payloads", side_effect=_fake_b5),
            patch.object(api, "execute_attacks") as mock_b7,
        ):
            api._run_pipeline_from(0)

        mock_b7.assert_not_called()
        self.assertFalse(api.pipeline_state["waiting_for_human"])
        self.assertFalse(api.pipeline_state["running"])
        self.assertFalse(api.pipeline_state["discard_requested"])
        run_row = api.run_history.get_run(run_id)
        self.assertEqual(run_row["status"], "discarded")

    def test_discard_during_b9_still_reaches_completed_not_discarded(self):
        """Same last-step exemption Stop already has: a discard requested
        while B9 (the last block) is running must not downgrade an
        otherwise fully-completed run to "discarded" - there is nothing
        left to abandon once every block has actually finished."""
        os.makedirs("results", exist_ok=True)
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True

        for stored_name in ("B3_static", "B4_dynamic", "B5_payloads", "B7_dynamic_attacks", "B8_dynamic"):
            with open(f"results/{target_name}_{stored_name}.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)
        api.run_history.snapshot_new_result_files(run_id, target_name)

        def _fake_b9(*a, **k):
            # Simulates the user clicking Discard while B9 was still running.
            api.pipeline_state["discard_requested"] = True
            with open(f"results/{target_name}_B9_correlation.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete", "results": []}, f)

        with patch.object(api, "correlate_results", side_effect=_fake_b9):
            api._run_pipeline_from(5)  # index 5 == "B9" in PIPELINE_STEPS

        self.assertTrue(api.pipeline_state["completed"])
        self.assertFalse(api.pipeline_state["discard_requested"])
        run_row = api.run_history.get_run(run_id)
        self.assertEqual(run_row["status"], "completed")

    def test_discard_wins_if_both_stop_and_discard_are_requested(self):
        """Two independent buttons could in principle both get clicked
        before the current block finishes - Discard is the more final of
        the two, so it wins the race rather than leaving the outcome to
        click order."""
        os.makedirs("results", exist_ok=True)
        target_name = api.ACTIVE_TARGET.name
        run_id = api.run_history.start_run(mode="fresh", target=target_name)
        api.pipeline_state["run_id"] = run_id
        api.pipeline_state["running"] = True

        def _fake_b3(*a, **k):
            api.pipeline_state["stop_requested"] = True
            api.pipeline_state["discard_requested"] = True
            with open(f"results/{target_name}_B3_static.json", "w", encoding="utf-8") as f:
                json.dump({"status": "complete"}, f)

        with (
            patch.object(api, "run_static_analysis", side_effect=_fake_b3),
            patch.object(api, "run_dynamic_discovery") as mock_b4,
        ):
            api._run_pipeline_from(0)

        mock_b4.assert_not_called()
        run_row = api.run_history.get_run(run_id)
        self.assertEqual(run_row["status"], "discarded")


if __name__ == "__main__":
    unittest.main()
