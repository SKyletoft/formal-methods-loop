import asyncio
import io
import queue
import unittest
from contextlib import redirect_stdout, suppress
from unittest.mock import patch

import display
import tui
import workflow


def drain(backend):
    events = []
    while True:
        try:
            events.append(backend.get_nowait())
        except queue.Empty:
            return events


class GridDimensionTests(unittest.TestCase):
    def test_layout_for_job_counts(self):
        cases = [
            (0, (1, 1)),
            (1, (1, 1)),
            (2, (2, 1)),
            (3, (3, 1)),
            (4, (2, 2)),
            (5, (3, 2)),
            (6, (3, 2)),
            (9, (3, 3)),
            (10, (4, 3)),
        ]
        for count, expected in cases:
            with self.subTest(count=count):
                self.assertEqual(tui.grid_dimensions(count), expected)


class TuiBackendTests(unittest.TestCase):
    def test_buffers_partial_lines_until_newline_or_close(self):
        backend = tui.TuiBackend()
        backend.open_task("job", 0)
        backend.write_task("job", 0, "hel")
        backend.write_task("job", 0, "lo\npar")
        events = drain(backend)
        self.assertEqual(
            events,
            [
                ("open", "job", 0),
                ("line", "job", 0, "hello"),
            ],
        )
        backend.close_task("job", 0)
        self.assertEqual(
            drain(backend),
            [
                ("line", "job", 0, "par"),
                ("close", "job"),
            ],
        )

    def test_display_routes_job_output_status_and_system_messages(self):
        backend = tui.TuiBackend()
        display.set_tui_backend(backend)
        try:
            with display.task_output("job", 0):
                display.log("hello")
                display.log_session_status()
            display.log("outside")
        finally:
            display.set_tui_backend(None)
        events = drain(backend)
        self.assertEqual(events[0], ("open", "job", 0))
        self.assertEqual(events[1], ("line", "job", 0, "[loop] hello"))
        self.assertEqual(events[2][0], "status")
        self.assertEqual(events[3], ("close", "job"))
        self.assertEqual(events[4], ("system", "[loop] outside\n"))


class TuiAppTests(unittest.IsolatedAsyncioTestCase):
    async def test_ctrl_d_requests_stop_and_notifies_loop(self):
        backend = tui.TuiBackend()
        app = tui.LoopTui(backend, max_parallel=3)
        release = asyncio.Event()

        async def fake_loop(watch_input=False, max_parallel=3):
            await release.wait()

        display.set_tui_backend(backend)
        try:
            with (
                patch.object(tui.workflow, "run_loop_async", new=fake_loop),
                patch.object(tui.workflow, "request_stop") as request_stop,
                patch.object(tui.workflow, "notify_stop") as notify_stop,
            ):
                with suppress(Exception):
                    async with app.run_test() as pilot:
                        await pilot.press("ctrl+d")
                        request_stop.assert_called_once_with()
                        notify_stop.assert_called_once_with()
                        release.set()
                        for _ in range(50):
                            if app._exiting:
                                break
                            await asyncio.sleep(0.02)
        finally:
            display.set_tui_backend(None)


    async def test_shows_job_panes_live_output_and_status_bar(self):
        backend = tui.TuiBackend()
        app = tui.LoopTui(backend, max_parallel=3)
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_loop(watch_input=False, max_parallel=3):
            with display.running_task(), display.task_stage("plan"):
                with display.task_output("one", 0):
                    display.log("hello one")
                    with display.task_output("two", 1):
                        display.log("hello two")
                        started.set()
                        await release.wait()

        display.set_tui_backend(backend)
        try:
            with patch.object(tui.workflow, "run_loop_async", new=fake_loop):
                with suppress(Exception):
                    async with app.run_test() as pilot:
                        await started.wait()
                        for _ in range(50):
                            if len(app._panes) == 2:
                                break
                            await asyncio.sleep(0.02)
                        await pilot.pause()
                        self.assertEqual(set(app._panes), {"one", "two"})
                        jobs = app.query_one("#jobs", tui.Grid)
                        self.assertEqual(jobs.styles.grid_size_columns, 2)
                        self.assertEqual(jobs.styles.grid_size_rows, 1)
                        one_lines = "".join(
                            strip.text for strip in app._panes["one"].lines
                        )
                        two_lines = "".join(
                            strip.text for strip in app._panes["two"].lines
                        )
                        self.assertIn("hello one", one_lines)
                        self.assertIn("hello two", two_lines)
                        self.assertIn("running=1", app._status_text)
                        self.assertIn("plan=1", app._status_text)
                        release.set()
                        for _ in range(50):
                            if app._exiting:
                                break
                            await asyncio.sleep(0.02)
                        self.assertTrue(app._exiting)
        finally:
            display.set_tui_backend(None)


class TuiRunCloseReasonTests(unittest.TestCase):
    def setUp(self):
        workflow.reset_stop()

    def tearDown(self):
        workflow.reset_stop()

    def test_run_prints_stop_message_after_tui_exits(self):
        captured = io.StringIO()
        workflow.request_stop("connection issue: refused; stopping")
        with (
            patch.object(tui.LoopTui, "run", return_value=None),
            redirect_stdout(captured),
        ):
            tui.run(max_parallel=1)
        self.assertIn("connection issue: refused; stopping", captured.getvalue())

    def test_run_prints_nothing_for_manual_stop(self):
        captured = io.StringIO()
        workflow.request_stop()
        with (
            patch.object(tui.LoopTui, "run", return_value=None),
            redirect_stdout(captured),
        ):
            tui.run(max_parallel=1)
        self.assertEqual(captured.getvalue(), "")

    def test_run_prints_nothing_for_interrupt(self):
        captured = io.StringIO()

        def interrupted_run(self):
            raise KeyboardInterrupt

        with (
            patch.object(tui.LoopTui, "run", interrupted_run),
            redirect_stdout(captured),
        ):
            tui.run(max_parallel=1)
        self.assertEqual(captured.getvalue(), "")

    def test_run_prints_final_status_line_on_exit(self):
        class TtyStringIO(io.StringIO):
            def isatty(self):
                return True

        captured = TtyStringIO()
        with (
            patch.object(tui.LoopTui, "run", return_value=None),
            patch.object(
                tui.display, "session_status", return_value="status"
            ),
            patch.object(tui.display, "color_enabled", return_value=False),
            redirect_stdout(captured),
        ):
            tui.run(max_parallel=1)
        self.assertTrue(captured.getvalue().endswith("status\n"))

    def test_run_prints_full_error_and_reraises_it(self):
        captured = io.StringIO()

        def failing_run(self):
            try:
                raise RuntimeError("boom")
            except RuntimeError as error:
                self.workflow_error = error

        with (
            patch.object(tui.LoopTui, "run", failing_run),
            redirect_stdout(captured),
        ):
            with self.assertRaises(RuntimeError):
                tui.run(max_parallel=1)
        output = captured.getvalue()
        self.assertIn("Traceback", output)
        self.assertIn("RuntimeError: boom", output)


if __name__ == "__main__":
    unittest.main()
