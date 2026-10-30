"""Focused stdlib tests: python -m unittest discover -s backend/tests -p test_research_context_usage.py."""

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "research_context_usage.py"
SPEC = importlib.util.spec_from_file_location("research_context_usage", SCRIPT)
usage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(usage)
NOW = datetime(2026, 10, 16, 10, tzinfo=timezone.utc)
STAMP = "2026-10-16T10:00:00Z"


def tokens(input_tokens=10, output=2, cached=3):
    return dict(input_tokens=input_tokens, cached_input_tokens=cached,
                output_tokens=output, reasoning_output_tokens=1,
                total_tokens=input_tokens + output)


def event(total=None, step=None, stamp=STAMP):
    return {"type": "event_msg", "timestamp": stamp, "payload": {
        "type": "token_count", "info": {
            "total_token_usage": total, "last_token_usage": step}}}


class ContextUsageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "rollout.jsonl"

    def write(self, events, suffix=""):
        self.path.write_text("".join(json.dumps(row) + "\n" for row in events) + suffix,
                             encoding="utf-8")

    def analyze(self, **kwargs):
        return usage.analyze_rollout(self.path, now=NOW, **kwargs)

    def test_inherited_baseline_and_duplicates_are_not_new_usage(self):
        self.write([event(tokens(500000), tokens(60000)),
                    event(tokens(500000), tokens(60000)),
                    event(tokens(500100, 12, 43), tokens(100))])
        row = self.analyze()
        self.assertEqual(row["cumulative"]["observed_increase"], {
            "input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 10,
            "reasoning_output_tokens": 0, "total_tokens": 110})
        self.assertEqual(row["counts"]["token_count_events"], 3)
        self.assertEqual(row["counts"]["duplicate_cumulative_totals"], 1)
        self.assertEqual(row["step"]["last_observed"]["input_tokens"], 100)
        self.assertEqual(row["step"]["max_observed"]["input_tokens"], 60000)
        self.assertEqual(row["advisory"]["action"], "below_warn_threshold")
        self.assertIn("not new-task usage", row["scope"])

    def test_single_total_is_baseline_and_increase_unknown(self):
        self.write([event(tokens(900000), tokens(20))])
        row = self.analyze()
        self.assertEqual(row["cumulative"]["first_observed_baseline"], tokens(900000))
        self.assertTrue(all(v is None for v in row["cumulative"]["observed_increase"].values()))

    def test_resets_exclude_reset_baseline_then_resume_comparable_pairs(self):
        self.write([event(tokens(100)), event(tokens(120)), event(tokens(5)),
                    event(tokens(15)), event(tokens(15))])
        row = self.analyze()
        self.assertEqual(row["counts"]["cumulative_resets"], 1)
        self.assertEqual(row["counts"]["duplicate_cumulative_totals"], 1)
        self.assertEqual(row["cumulative"]["observed_increase"]["input_tokens"], 30)
        self.assertEqual(row["cumulative"]["max_observed"]["input_tokens"], 120)

    def test_any_counter_decrease_is_reset_not_clamped_or_summed(self):
        self.write([event(tokens(100, 50)), event(tokens(200, 10))])
        row = self.analyze()
        self.assertEqual(row["counts"]["cumulative_resets"], 1)
        self.assertIsNone(row["cumulative"]["observed_increase"]["input_tokens"])

    def test_malformed_and_partial_tail_are_counted_without_bodies(self):
        self.write([event(tokens(), tokens())], 'private-malformed-body\n{"payload":')
        row = self.analyze()
        self.assertEqual(row["counts"]["malformed_lines"], 2)
        self.assertEqual(row["counts"]["incomplete_trailing_lines"], 1)
        self.assertEqual(row["advisory"]["action"], "unknown")
        self.assertNotIn("private-malformed-body", json.dumps(row))

    def test_malformed_gap_breaks_comparison_and_later_observation_recovers(self):
        self.path.write_text(json.dumps(event(tokens(100))) + '\ninvalid\n' +
                             json.dumps(event(tokens(500), tokens(10))) + '\n' +
                             json.dumps(event(tokens(510), tokens(10))), encoding="utf-8")
        row = self.analyze()
        self.assertEqual(row["cumulative"]["observed_increase"]["input_tokens"], 10)
        self.assertEqual(row["advisory"]["freshness"], "fresh")

    def test_valid_final_line_without_newline(self):
        self.write([], json.dumps(event(tokens(), tokens(60000))))
        row = self.analyze()
        self.assertEqual(row["counts"]["malformed_lines"], 0)
        self.assertEqual(row["advisory"]["action"], "warn")

    def test_invalid_utf8_is_malformed(self):
        self.path.write_bytes(b'\xff\n')
        row = self.analyze()
        self.assertEqual(row["counts"]["malformed_lines"], 1)
        self.assertEqual(row["advisory"]["action"], "unknown")

    def test_missing_or_invalid_latest_fields_do_not_reuse_old_step(self):
        self.write([event(tokens(), tokens(100000)), event({}, {
            "input_tokens": True, "cached_input_tokens": -1, "output_tokens": "12"})])
        row = self.analyze()
        self.assertTrue(all(v is None for v in row["step"]["last_observed"].values()))
        self.assertEqual(row["counts"]["unknown_step_events"], 1)
        self.assertEqual(row["counts"]["unknown_cumulative_events"], 1)
        self.assertEqual(row["advisory"]["action"], "unknown")

    def test_partial_fields_preserve_unknowns_and_zero(self):
        self.write([event({"input_tokens": 10}, {"input_tokens": 0}),
                    event({"input_tokens": 20}, {"input_tokens": 60000})])
        row = self.analyze()
        self.assertEqual(row["counts"]["partial_step_events"], 2)
        self.assertEqual(row["cumulative"]["observed_increase"]["input_tokens"], 10)
        self.assertIsNone(row["cumulative"]["observed_increase"]["output_tokens"])
        self.assertEqual(row["advisory"]["action"], "warn")

    def test_unknown_cumulative_event_breaks_comparison(self):
        self.write([event(tokens(10)), event(), event(tokens(30))])
        self.assertIsNone(self.analyze()["cumulative"]["observed_increase"]["input_tokens"])

    def test_threshold_boundaries_and_override(self):
        for size, action in [(59999, "below_warn_threshold"), (60000, "warn"),
                             (99999, "warn"), (100000, "checkpoint_then_handoff")]:
            with self.subTest(size=size):
                self.write([event(tokens(999999), tokens(size))])
                self.assertEqual(self.analyze()["advisory"]["action"], action)
        self.write([event(tokens(), tokens(200))])
        self.assertEqual(self.analyze(warn_input=100, handoff_input=200)["advisory"]["action"],
                         "checkpoint_then_handoff")

    def test_stale_missing_invalid_naive_and_future_timestamps_unknown(self):
        for stamp in [None, "bad", "2026-10-16T10:00:00", "2026-10-16T10:01:00Z",
                      "2026-10-16T09:00:00Z"]:
            with self.subTest(stamp=stamp):
                self.write([event(tokens(), tokens(100000), stamp)])
                row = self.analyze()
                self.assertEqual(row["advisory"]["action"], "unknown")
                self.assertEqual(row["advisory"]["observed_pressure"], "checkpoint_then_handoff")

    def test_latest_timestamp_missing_does_not_fall_back(self):
        self.write([event(tokens(), tokens()), event(tokens(), tokens(), None)])
        self.assertIsNone(self.analyze()["step"]["timestamp"])
        self.assertEqual(self.analyze()["advisory"]["action"], "unknown")

    def test_timestamp_regression_unknown(self):
        self.write([event(tokens(), tokens()),
                    event(tokens(), tokens(), "2026-10-16T09:59:59Z")])
        row = self.analyze()
        self.assertEqual(row["counts"]["timestamp_regressions"], 1)
        self.assertEqual(row["advisory"]["action"], "unknown")

    def test_empty_and_invalid_shapes(self):
        self.write([None, [], {"type": "event_msg", "payload": []},
                    {"type": "event_msg", "payload": {"type": "token_count", "info": []}}])
        row = self.analyze()
        self.assertEqual(row["counts"]["invalid_records"], 3)
        self.assertEqual(row["counts"]["token_count_events"], 1)
        self.assertEqual(row["advisory"]["action"], "unknown")
        self.write([])
        self.assertEqual(self.analyze()["counts"]["token_count_events"], 0)

    def test_ignores_chat_and_non_event_token_count(self):
        self.write([{"type": "response_item", "payload": {"type": "token_count",
                    "body": "private-chat-body"}},
                    {"type": "event_msg", "payload": {"type": "agent_message",
                     "message": "private-chat-body"}}, event(tokens(), tokens())])
        before = self.path.read_bytes()
        row = self.analyze()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertNotIn("private-chat-body", json.dumps(row))
        self.assertEqual(row["counts"]["token_count_events"], 1)

    def test_missing_file_returns_structured_unknown_and_cli_nonzero(self):
        row = self.analyze()
        self.assertEqual(row["read_error"], "FileNotFoundError")
        self.assertEqual(row["advisory"]["action"], "unknown")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = usage.main(["--rollout", str(self.path)])
        self.assertEqual(code, 1)
        self.assertEqual(len(json.loads(output.getvalue())["rollouts"]), 1)

    def test_cli_explicit_multiple_paths_deduplicates_paths_not_files(self):
        self.write([event(tokens(), tokens())])
        other = self.path.with_name("other.jsonl")
        other.write_bytes(self.path.read_bytes())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = usage.main(["--rollout", str(self.path), str(other),
                               "--rollout", str(self.path)])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(output.getvalue())["rollouts"]), 2)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            usage.main([])

    def test_invalid_thresholds_and_freshness_configuration(self):
        for options in [dict(warn_input=0), dict(warn_input=100000),
                        dict(handoff_input=50000), dict(stale_after_seconds=0)]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.analyze(**options)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            usage.main(["--rollout", str(self.path), "--warn-input", "100001"])


if __name__ == "__main__":
    unittest.main()
