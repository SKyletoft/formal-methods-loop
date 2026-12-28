import asyncio
import math
import queue
import threading
from contextlib import suppress

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Grid
from textual.widgets import RichLog, Static

import display
import workflow
from config import DEFAULT_JOBS


def grid_dimensions(count):
    if count <= 0:
        return 1, 1
    if count <= 3:
        return count, 1
    columns = math.ceil(math.sqrt(count))
    rows = math.ceil(count / columns)
    return columns, rows


class TuiBackend:
    def __init__(self):
        self._events = queue.SimpleQueue()
        self._pending = {}
        self._lock = threading.Lock()

    def get_nowait(self):
        return self._events.get_nowait()

    def open_task(self, label, color_index):
        self._events.put(("open", label, color_index))

    def write_task(self, label, color_index, text):
        if not text:
            return
        with self._lock:
            pending = self._pending.get(label, "") + text
            parts = pending.split("\n")
            tail = parts.pop()
            if tail:
                self._pending[label] = tail
            else:
                self._pending.pop(label, None)
        for line in parts:
            self._events.put(("line", label, color_index, line))

    def close_task(self, label, color_index):
        with self._lock:
            tail = self._pending.pop(label, "")
        if tail:
            self._events.put(("line", label, color_index, tail))
        self._events.put(("close", label))

    def write_system(self, text):
        if text:
            self._events.put(("system", text))

    def update_status(self, status):
        self._events.put(("status", status))

    def finish(self, error):
        self._events.put(("finished", error))


class LoopTui(App):
    CSS = """
    Screen {
        layout: vertical;
    }
    #jobs {
        height: 1fr;
        layout: grid;
        grid-gutter: 0 1;
    }
    RichLog.job {
        height: 100%;
        width: 100%;
        border: round $primary;
    }
    #notice {
        height: 1;
        background: $surface;
        color: $foreground;
        padding: 0 1;
    }
    #status {
        height: 1;
        background: $surface;
        color: $foreground;
        text-style: bold;
        padding: 0 1;
    }
    """

    BINDINGS = [
        Binding("ctrl+d", "request_stop", "Request stop"),
    ]

    def __init__(self, backend, max_parallel=DEFAULT_JOBS):
        super().__init__()
        self.backend = backend
        self.max_parallel = max_parallel
        self.workflow_error = None
        self._panes = {}
        self._exiting = False
        self._workflow_task = None
        self._status_text = None
        self._notice_text = None

    def compose(self) -> ComposeResult:
        yield Grid(id="jobs")
        yield Static("", id="notice", markup=False)
        yield Static("", id="status", markup=False)

    async def on_mount(self):
        self._refresh_status()
        self.set_interval(0.05, self._tick)
        self._workflow_task = asyncio.create_task(self._run_workflow())

    async def on_unmount(self):
        if self._workflow_task is not None and not self._workflow_task.done():
            self._workflow_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._workflow_task

    async def _run_workflow(self):
        try:
            await workflow.run_loop_async(
                watch_input=False,
                max_parallel=self.max_parallel,
            )
        except asyncio.CancelledError:
            return
        except BaseException as error:
            self.workflow_error = error
        self.backend.finish(self.workflow_error)

    def action_request_stop(self):
        workflow.request_stop()
        workflow.notify_stop()

    def _tick(self):
        self._drain_events()
        self._refresh_status()

    def _refresh_status(self):
        segments = display.session_status_segments()
        status = " ".join(text for text, _ in segments)
        if status != self._status_text:
            self._status_text = status
            line = Text("")
            for index, (text, color) in enumerate(segments):
                if index:
                    line.append(" ")
                line.append(text, style=color)
            self.query_one("#status", Static).update(line)

    def _show_system(self, text):
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return
        line = lines[-1]
        if line != self._notice_text:
            self._notice_text = line
            self.query_one("#notice", Static).update(Text(line))

    def _relayout(self):
        jobs = self.query_one("#jobs", Grid)
        columns, rows = grid_dimensions(len(self._panes))
        jobs.styles.grid_size_columns = columns
        jobs.styles.grid_size_rows = rows

    def _open_pane(self, label, color_index):
        if label in self._panes:
            return
        pane = RichLog(
            wrap=True,
            markup=False,
            highlight=False,
            auto_scroll=True,
            classes="job",
        )
        pane.border_title = Text(label)
        color = display.TASK_COLOR_NAMES[color_index % len(display.TASK_COLOR_NAMES)]
        pane.styles.border = ("round", color)
        self._panes[label] = pane
        self.query_one("#jobs", Grid).mount(pane)
        self._relayout()

    def _close_pane(self, label):
        pane = self._panes.pop(label, None)
        if pane is None:
            return
        pane.remove()
        self._relayout()

    def _write_line(self, label, color_index, line):
        pane = self._panes.get(label)
        if pane is None:
            self._open_pane(label, color_index)
            pane = self._panes[label]
        color = display.TASK_COLOR_NAMES[color_index % len(display.TASK_COLOR_NAMES)]
        pane.write(Text(line, style=color), scroll_end=True)

    def _drain_events(self):
        finished = False
        while True:
            try:
                event = self.backend.get_nowait()
            except queue.Empty:
                break
            kind = event[0]
            if kind == "open":
                self._open_pane(event[1], event[2])
            elif kind == "line":
                self._write_line(event[1], event[2], event[3])
            elif kind == "close":
                self._close_pane(event[1])
            elif kind == "system":
                self._show_system(event[1])
            elif kind == "status":
                self._status_text = None
            elif kind == "finished":
                self.workflow_error = event[1]
                finished = True
        if finished and not self._exiting:
            self._exiting = True
            self._refresh_status()
            self.exit()


def run(max_parallel=DEFAULT_JOBS):
    backend = TuiBackend()
    app = LoopTui(backend, max_parallel=max_parallel)
    display.set_tui_backend(backend)
    interrupted = False
    try:
        app.run()
    except KeyboardInterrupt:
        interrupted = True
    finally:
        display.set_tui_backend(None)
    if not interrupted:
        reason = workflow.close_reason(app.workflow_error)
        if reason is not None:
            print(reason, flush=True)
    if display.stdout_is_tty():
        display.print_session_status()
    if interrupted:
        return
    if app.workflow_error is not None:
        raise app.workflow_error
