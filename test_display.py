import contextvars
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import display


class DisplaySmokeTests(unittest.TestCase):
    def test_format_command_quotes_words_with_spaces(self):
        self.assertEqual(display.format_command(["echo", "a b"]), 'echo "a b"')

    def test_render_markdown_plain_text(self):
        self.assertEqual(
            display.render_markdown("# Title\n\nsome `code` here"),
            ["Title", "", "some `code` here"],
        )


class SessionStatsTests(unittest.TestCase):
    def setUp(self):
        display.clear_status()

    def tearDown(self):
        display.clear_status()

    def test_records_pass_reject_and_formats_status(self):
        with patch.object(display, "time") as mock_time:
            mock_time.monotonic.return_value = 100.0
            display.reset_session_stats()
            mock_time.monotonic.return_value = 161.0
            display.record_submission_ok()
            display.record_submission_ok()
            display.record_completed_task()
            display.record_reject(retry=True)
            display.record_reject(retry=False)
            status = display.session_status()
        self.assertRegex(
            status,
            r"^0:01:01 :: completed=1 aborted=1 running=0 ",
        )
        self.assertLess(status.index("completed=1"), status.index("aborted=1"))
        self.assertLess(status.index("aborted=1"), status.index("running=0"))
        self.assertLess(status.index("running=0"), status.index("ok=2"))
        self.assertLess(status.index("ok=2"), status.index("retry=1"))
        self.assertNotIn("pass=", status)
        self.assertNotIn("reject=", status)

    def test_status_colors_completed_green_and_aborted_red(self):
        with patch.object(display, "time") as mock_time:
            mock_time.monotonic.return_value = 100.0
            display.reset_session_stats()
            display.record_completed_task()
            display.record_reject(retry=False)
            segments = display.session_status_segments()
            with (
                patch.object(display, "color_enabled", return_value=True),
                redirect_stdout(io.StringIO()) as captured,
            ):
                display.log_session_status()
        self.assertEqual(segments[2], ("completed=1", "green"))
        self.assertEqual(segments[3], ("aborted=1", "red"))
        output = captured.getvalue()
        self.assertIn("\x1b[32mcompleted=1\x1b[0m", output)
        self.assertIn("\x1b[31maborted=1\x1b[0m", output)

    def test_log_session_status_prints_without_newline_and_clears(self):
        with (
            redirect_stdout(io.StringIO()) as captured,
            patch.object(display, "session_status", return_value="status"),
        ):
            display.log_session_status()
            self.assertEqual(captured.getvalue(), "status")
            display.log("next")
            output = captured.getvalue()
        spaces = " " * len("status")
        self.assertEqual(output, f"status\r{spaces}\r[loop] next\n")
        self.assertNotIn("status\n", output)

    def test_print_session_status_prints_final_line_with_newline(self):
        with (
            redirect_stdout(io.StringIO()) as captured,
            patch.object(display, "session_status", return_value="status"),
            patch.object(display, "color_enabled", return_value=False),
        ):
            display.log_session_status()
            display.print_session_status()
            display.log("next")
        spaces = " " * len("status")
        self.assertEqual(
            captured.getvalue(),
            f"status\r{spaces}\rstatus\n[loop] next\n",
        )


class TaskStageTrackingTests(unittest.TestCase):
    def setUp(self):
        display.reset_session_stats()

    def tearDown(self):
        display.reset_session_stats()

    def test_tracks_running_tasks_with_stage_breakdown(self):
        with display.running_task(), display.task_stage("plan"):
            status = display.session_status()
            self.assertIn("running=1", status)
            self.assertIn("plan=1", status)
            self.assertNotIn("implementation=", status)
            with display.task_stage("implementation"):
                status = display.session_status()
                self.assertIn("running=1", status)
                self.assertNotIn("plan=", status)
                self.assertIn("implementation=1", status)
            self.assertIn("plan=1", display.session_status())
        status = display.session_status()
        self.assertIn("running=0", status)
        self.assertNotIn("plan=", status)
        self.assertNotIn("implementation=", status)

    def test_counts_multiple_running_tasks_across_stages(self):
        other_context = contextvars.copy_context()
        with display.running_task(), display.task_stage("plan"):
            def other_task():
                with display.running_task(), display.task_stage("tests/proofs"):
                    return display.session_status()

            status = other_context.run(other_task)
            self.assertIn("running=2", status)
            self.assertIn("plan=1", status)
            self.assertIn("tests/proofs=1", status)
            status = display.session_status()
            self.assertIn("running=1", status)
            self.assertIn("plan=1", status)
            self.assertNotIn("tests/proofs=", status)


class TaskOutputTests(unittest.TestCase):
    def setUp(self):
        display.clear_status()

    def tearDown(self):
        display.clear_status()

    def test_task_output_is_buffered_until_task_finishes(self):
        with (
            redirect_stdout(io.StringIO()) as captured,
            patch.object(display, "color_enabled", return_value=False),
        ):
            with display.task_output("task one", 0):
                display.log("hello")
                self.assertEqual(captured.getvalue(), "")
            output = captured.getvalue()
        self.assertEqual(output.count("[loop] task output:"), 1)
        self.assertIn("[loop] task output: task one\n", output)
        self.assertIn("[loop] hello\n", output)

    def test_task_output_uses_distinct_task_colors(self):
        with (
            redirect_stdout(io.StringIO()) as captured,
            patch.object(display, "color_enabled", return_value=True),
        ):
            with display.task_output("task one", 0):
                display.log("hello")
            with display.task_output("task two", 1):
                display.log("world")
            output = captured.getvalue()
        self.assertIn(display.TASK_COLORS[0] + "[loop] task output: task one", output)
        self.assertIn(display.TASK_COLORS[1] + "[loop] task output: task two", output)
        self.assertIn(display.ANSI_RESET, output)

    def test_session_status_update_flushes_pending_task_output(self):
        with (
            redirect_stdout(io.StringIO()) as captured,
            patch.object(display, "session_status", return_value="status"),
            patch.object(display, "color_enabled", return_value=False),
        ):
            with display.task_output("task one", 0):
                display.log("hello")
                self.assertEqual(captured.getvalue(), "")
                display.log_session_status()
                self.assertEqual(
                    captured.getvalue(),
                    "[loop] task output: task one\n"
                    "[loop] hello\n"
                    "status",
                )
            output = captured.getvalue()
        self.assertIn("[loop] task output: task one\n", output)
        self.assertIn("[loop] hello\n", output)
        self.assertEqual(output.count("[loop] task output: task one"), 1)
        self.assertEqual(output.count("status"), 1)

    def test_session_status_update_flushes_new_output_only(self):
        with (
            redirect_stdout(io.StringIO()) as captured,
            patch.object(display, "session_status", return_value="status"),
            patch.object(display, "color_enabled", return_value=False),
        ):
            with display.task_output("task one", 0):
                display.log("first")
                display.log_session_status()
                display.log("second")
                display.log_session_status()
                display.log("third")
            output = captured.getvalue()
        self.assertEqual(output.count("[loop] task output: task one"), 3)
        self.assertLess(output.index("[loop] first"), output.index("[loop] second"))
        self.assertLess(output.index("[loop] second"), output.index("[loop] third"))
        self.assertEqual(output.count("status"), 2)

    def test_session_status_update_flushes_all_active_task_outputs(self):
        with (
            redirect_stdout(io.StringIO()) as captured,
            patch.object(display, "session_status", return_value="status"),
            patch.object(display, "color_enabled", return_value=False),
        ):
            with display.task_output("task one", 0):
                display.log("from one")
                with display.task_output("task two", 1):
                    display.log("from two")
                    display.log_session_status()
            output = captured.getvalue()
        self.assertIn("[loop] task output: task one\n[loop] from one\n", output)
        self.assertIn("[loop] task output: task two\n[loop] from two\n", output)
        self.assertIn("status", output)


if __name__ == "__main__":
    unittest.main()