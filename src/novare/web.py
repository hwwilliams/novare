"""The web page that shows the queue, the history and the output of runs. It only reads."""

import contextlib
import io
import ipaddress
import os
import re
import socket
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from importlib.resources import files
from typing import Annotated

import uvicorn
from fastapi import FastAPI, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from jinja2 import Environment, PackageLoader, StrictUndefined
from starlette.exceptions import HTTPException

from novare import NovareError
from novare.commands import (
    host_names,
    last_time,
    note_lines,
    open_output,
    open_state,
    output_lines,
    plain,
    why_stopped,
)
from novare.merges import shown_address
from novare.queue import NoSuchRun, Queue, QueuedRun, QueueError
from novare.settings import Settings

# The page has no sign-in, so only this computer may reach it. No setting changes this.
ADDRESS = "127.0.0.1"
HISTORY = 20  # As many runs as `novare history` lists
SHOWN = 500_000  # Bytes of a run's output, from its end
REFRESH = 10  # Seconds between reloads of a page that can still change
HEADERS = {
    # Nothing loads but the page's own style sheet, so text that slips through can't run anything.
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",  # A run's output can hold secrets
}
# The page reports nothing about its requests to anyone, whatever else is installed.
NO_TELEMETRY = dict.fromkeys(("tracing", "metrics", "logs", "operation_spans", "auto_configure"), False)
WORDS = {
    "waiting": "Needs your approval",
    "failed": "Failed",
    "held": "Held",
    "ready": "Ready",
    "running": "Running",
    "done": "Done",
    "skipped": "Skipped",
    "replaced": "Replaced",
}


@dataclass(frozen=True)
class Stop:
    """One run on the queue page's line."""

    run: QueuedRun
    state: str  # The run's status, or "held". It picks the dot and its colour.
    word: str
    lines: tuple[str, ...] = ()  # Why it isn't going ahead


def serve_page(settings: Settings, port: int, say: Callable[[str], None]) -> None:
    """Serve the page to this computer until interrupted."""
    Queue(settings.queue_file, create=False)  # Fail now, as `status` does, not at the first visit
    with socket.create_server((ADDRESS, port)) as listener:
        config = uvicorn.Config(
            create_app(settings),
            ws="none",
            lifespan="off",
            proxy_headers=False,
            server_header=False,
            log_level="warning",
        )
        address = f"http://{ADDRESS}:{listener.getsockname()[1]}/"
        say(f"The page is at {address}. Press Ctrl+C to stop.")
        with contextlib.suppress(KeyboardInterrupt):  # Uvicorn raises it again once it has stopped
            uvicorn.Server(config).run(sockets=[listener])


def names_this_computer(host: str) -> bool:
    """Whether a Host header names a loopback address, with or without a port.

    A name of someone else's that resolves here is refused, so their website can't read the page through
    your browser. The port doesn't matter, so an SSH forward from any port works.
    """
    match = re.fullmatch(r"(\[[^\]]*\]|[^:\[\]]*)(:[0-9]*)?", host)
    if match is None:
        return False
    name = match[1]
    if name.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        return False
    return address.is_loopback and name.startswith("[") == (address.version == 6)


def create_app(settings: Settings) -> FastAPI:
    pages = Environment(
        loader=PackageLoader("novare"),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=StrictUndefined,
        # Text from the repo and from playbooks can hold control characters and bytes that aren't UTF-8.
        finalize=lambda value: plain(value) if type(value) is str else value,
    )
    style = files("novare").joinpath("templates/style.css").read_text()
    address = shown_address(settings.repo)
    # FastAPI's pages of documentation load scripts from other sites. Without a schema it has none.
    app = FastAPI(openapi_url=None, telemetry=NO_TELEMETRY)

    def page(name: str, status: int = 200, refresh: int | None = None, **values) -> HTMLResponse:
        template = pages.get_template(name)
        html = template.render(branch=settings.branch, repo=address, refresh=refresh, **values)
        return HTMLResponse(html, status)

    def queue() -> Queue:
        return Queue(settings.queue_file, create=False)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if names_this_computer(request.headers.get("host", "")):
            response = await call_next(request)
        else:
            response = PlainTextResponse("Open this page as localhost or 127.0.0.1.\n", 400)
        response.headers.update(HEADERS)
        return response

    @app.exception_handler(NovareError)
    @app.exception_handler(OSError)
    def trouble(request: Request, err: Exception) -> HTMLResponse:
        if isinstance(err, NoSuchRun):
            return page("error.html", 404, message=str(err))
        return page("error.html", 503, refresh=REFRESH, message=str(err))  # It may have passed by then

    @app.exception_handler(HTTPException)
    @app.exception_handler(RequestValidationError)  # A run number that isn't one
    def no_page(request: Request, err: Exception) -> HTMLResponse:
        return page("error.html", getattr(err, "status_code", 404), message="There's no page here.")

    @app.get("/")
    def front() -> HTMLResponse:
        return page("queue.html", refresh=REFRESH, **_front(*queue().overview(HISTORY)))

    @app.get("/runs/{number}")
    def run_page(number: Annotated[int, Path(ge=0, lt=2**63)]) -> HTMLResponse:  # SQLite's integers
        values = _details(settings, queue(), number)
        refresh = REFRESH if values["run"].status in ("waiting", "ready", "running") else None
        return page("run.html", refresh=refresh, **values)

    @app.get("/style.css")
    def style_sheet() -> Response:
        return Response(style, media_type="text/css")

    return app


def _front(now, finished) -> dict:
    """What the queue page shows."""
    opened = [(item, open_state(item)) for item in now.opened]
    next_in_line = None  # Nothing starts while the newest commit can't be planned
    if now.problem is None:
        next_in_line = next((item.run.id for item, state in opened if state == "ready"), None)
    stops = [
        _stop(item.run, state, item.blocking_reason, next_in_line=item.run.id == next_in_line)
        for item, state in opened
    ]
    yours = [stop for state in ("waiting", "failed") for stop in stops if stop.state == state]
    sections = [
        ("1 run needs you" if len(yours) == 1 else f"{len(yours)} runs need you", yours),
        # The next to start is at the bottom, beside what's running
        ("In line", [stop for stop in reversed(stops) if stop.state in ("held", "ready")]),
        (
            "Finishing" if now.paused else "Running now",
            [] if now.running is None else [_stop(now.running, "running")],
        ),
    ]
    return {
        "paused": now.paused,
        "problem": None if now.problem is None else now.problem.message.split("\n"),
        "empty": now.running is None and not now.opened,
        "sections": sections,
        "history": [_stop(run, run.status) for run in finished],
    }


def _stop(run: QueuedRun, state: str, blocked: str | None = None, next_in_line: bool = False) -> Stop:
    word = "Next in line" if next_in_line else WORDS[state]
    if state == "running":
        word = f"{word}, started {shown_time(run.started_at)}"
    elif state in ("done", "skipped", "replaced"):
        # A failed run that's skipped or replaced keeps the time it failed
        word = f"{word}, {'failed ' if run.failure else ''}{shown_time(last_time(run))}"
    lines = why_stopped(run)
    if blocked:
        lines += (blocked if state == "held" else f"Held: {blocked}",)
    return Stop(run, state, word, lines)


def shown_time(seconds: float, today: date | None = None) -> str:
    """A time on this computer's clock, with the date only when it's needed."""
    then = datetime.fromtimestamp(seconds)
    today = today or date.today()
    if then.date() == today:
        return f"{then:%H:%M}"
    if then.date() == today - timedelta(days=1):
        return f"yesterday {then:%H:%M}"
    return f"{then:%Y-%m-%d %H:%M}"


def _details(settings: Settings, queue: Queue, number: int) -> dict:
    """What a run's page shows, which is what `show` and `log` print."""
    item = next((item for item in queue.snapshot().opened if item.run.id == number), None)
    run = item.run if item else queue.find_run(number)
    state = open_state(item) if item else run.status
    approved = run.approved_by and f"{run.approved_by}, {shown_time(run.approved_at)}"
    # Each row is a label, its text or texts, and whether it's code or file names
    rows = [
        ("Hosts", ", ".join(host_names(run)), False),
        ("Commit", run.commit, True),
        ("Changes since", run.base, True),
        ("Policy", run.policy, False),
        ("Why", run.reasons, False),
        ("Failure", run.failure, False),
        ("Held", item.blocking_reason if item else None, False),
        ("Approved by", approved, False),
        ("Started", run.started_at and shown_time(run.started_at), False),
        ("Ended", run.ended_at and shown_time(run.ended_at), False),
        ("Changed files", run.paths, True),
        ("Also changed, tied to no run", note_lines(queue, run), True),
    ]
    output, cut, missing = [], False, None
    try:
        output, cut = _end_of_output(settings, run)
    except QueueError as err:
        missing = str(err)
        if run.status == "running":  # The queue names the log just before the playbook creates it
            missing = "No output yet."
        elif run.log_file is None and run.status in ("waiting", "ready"):
            missing = "This run hasn't started, so it has no output."
    return {
        "run": run,
        "state": state,
        "word": WORDS[state],
        "rows": [row for row in rows if row[1]],
        "output": output,
        "cut": cut,
        "missing": missing,
    }


def _end_of_output(settings: Settings, run: QueuedRun) -> tuple[list[str], bool]:
    """The last lines of a run's output, and whether earlier ones are left out."""
    with open_output(settings, run) as file:
        size = file.seek(0, os.SEEK_END)
        file.seek(max(0, size - SHOWN - 1))  # One byte more shows whether a line starts at the cut
        data = file.read(SHOWN + 1)  # A running playbook can add more while it's read
    cut = size > SHOWN
    if cut:  # Start at a whole line, unless one line is all there is
        data = data.partition(b"\n")[2] or data[1:]
    return list(output_lines(io.BytesIO(data), "utf-8")), cut
