"""The web page that shows the queue, the hosts, the history and the output of runs, with buttons."""

import contextlib
import hmac
import io
import ipaddress
import os
import re
import secrets
import socket
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from importlib.resources import files
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlencode

import uvicorn
from fastapi import Depends, FastAPI, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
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
from novare.queue import OPEN, NoSuchRun, Queue, QueuedRun, QueueError, RunChanged, Snapshot
from novare.settings import Settings

# The page has no sign-in, so only this computer may reach it. No setting changes this.
ADDRESS = "127.0.0.1"
HISTORY = 20  # As many runs as `novare history` lists
SHOWN = 500_000  # Bytes of a run's output, from its end
REFRESH = 10  # Seconds between reloads of a page that can still change
FORM_BYTES = 10_000  # Far more than a button's form holds
HEADERS = {
    # Nothing loads but the page's own style sheet, so text that slips through can't run anything.
    # A form can post only to the page itself, and no other page can show this one in a frame.
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    # With `no-referrer`, a browser would send the buttons' forms with `Origin: null`
    "Referrer-Policy": "same-origin",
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
APPROVER = "the web page"  # Recorded as who approved. Any user of this computer can press the button.
NOTHING = {"approve": "nothing was approved", "retry": "nothing was retried", "skip": "nothing was skipped"}
NEEDS_YOU = ("waiting", "failed")  # The states that wait for a person
URGENT = (*NEEDS_YOU, "running", "ready", "held")  # Every state of an unfinished run, most urgent first
RunNumber = Annotated[int, Path(ge=0, lt=2**63)]  # SQLite's integers


@dataclass(frozen=True)
class Stop:
    """One run on the queue page's line."""

    run: QueuedRun
    state: str  # The run's status, or "held". It picks the dot and its colour.
    word: str
    lines: tuple[str, ...] = ()  # Why it isn't going ahead


@dataclass(frozen=True)
class Host:
    """One host on the hosts page."""

    name: str
    state: str  # Of its most urgent unfinished run, or "done" or "never". It picks the dot and the edge.
    unfinished: list[tuple[QueuedRun, str, str]]  # Each run, its state and what to say of it
    last: QueuedRun | None  # The run that last deployed it
    finished: str | None  # When that run finished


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


def from_this_page(headers: Mapping[str, str]) -> bool:
    """Whether the browser says a request comes from this page, so no other website can press a button.

    Origin has to name the address the browser opened, with its port, so a page on another port of this
    computer is refused. An SSH forward from any port still works. Sec-Fetch-Site, when a browser sends
    it, has to agree. A request with neither header is refused.
    """
    origin, site = headers.get("origin"), headers.get("sec-fetch-site")
    if origin is None and site is None:
        return False
    return origin in (None, f"http://{headers.get('host')}") and site in (None, "same-origin")


async def _form(request: Request) -> dict[str, str]:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > FORM_BYTES:
            raise HTTPException(413)
    return dict(parse_qsl(body.decode("latin-1")))


Form = Annotated[dict[str, str], Depends(_form)]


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
    key = secrets.token_bytes(32)  # Signs the answer to a click, so a link from elsewhere can't write one
    # FastAPI's pages of documentation load scripts from other sites. Without a schema it has none.
    app = FastAPI(openapi_url=None, telemetry=NO_TELEMETRY)

    def page(name: str, status: int = 200, refresh: int | None = None, **values) -> HTMLResponse:
        template = pages.get_template(name)
        html = template.render(branch=settings.branch, repo=address, refresh=refresh, **values)
        return HTMLResponse(html, status)

    def queue() -> Queue:
        return Queue(settings.queue_file, create=False)

    def signature(said: str) -> str:
        return hmac.new(key, said.encode(), "sha256").hexdigest()

    def answer(form: dict[str, str], done: bool, text: str) -> RedirectResponse:
        """Send the browser back to its page, so a reload doesn't repeat the change."""
        # Only an address of the page's own, whatever else the form says
        asked = re.fullmatch(r"/hosts|/runs/[0-9]{1,19}", form.get("page", ""))
        back = asked[0] if asked else "/"
        said = f"{'done' if done else 'not'}:{text}"
        # The answer stays in the address, so the page's own reloads keep showing it
        return RedirectResponse(f"{back}?{urlencode({'said': said, 'sig': signature(said)})}", 303)

    def heard(said: str, sig: str) -> tuple[str, str] | None:
        """The answer in a page's address, if this server wrote it."""
        if not hmac.compare_digest(signature(said).encode(), sig.encode()):
            return None
        kind, _, text = said.partition(":")
        return kind, text

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if not names_this_computer(request.headers.get("host", "")):
            response = PlainTextResponse("Open this page as localhost or 127.0.0.1.\n", 400)
        elif request.method not in ("GET", "HEAD") and not from_this_page(request.headers):
            response = PlainTextResponse(
                "This request didn't come from Novare's own page, so nothing changed.\n", 403
            )
        else:
            response = await call_next(request)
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
    def front(said: str = "", sig: str = "", skip: int | None = None) -> HTMLResponse:
        now, finished = queue().overview(HISTORY)
        asking = skip if any(item.run.id == skip for item in now.opened) else None
        return page(
            "queue.html",
            # A reload would close the question about a skip
            refresh=None if asking is not None else REFRESH,
            back="/",
            asking=asking,
            answer=_too_late(skip, asking) or heard(said, sig),
            **_front(now, finished),
        )

    @app.get("/hosts")
    def hosts_page(said: str = "", sig: str = "") -> HTMLResponse:
        now, deploys = queue().deploys()
        return page(
            "hosts.html",
            refresh=REFRESH,
            back="/hosts",
            answer=heard(said, sig),
            **_banners(now),
            groups=_host_groups(now, deploys),
        )

    @app.get("/runs/{number}")
    def run_page(number: RunNumber, said: str = "", sig: str = "", skip: int | None = None) -> HTMLResponse:
        values = _details(settings, queue(), number)
        status = values["run"].status
        asking = skip if skip == number and status in OPEN else None
        refresh = REFRESH if status in ("waiting", "ready", "running") and asking is None else None
        return page(
            "run.html",
            refresh=refresh,
            back=f"/runs/{number}",
            asking=asking,
            answer=_too_late(skip, asking) or heard(said, sig),
            **values,
        )

    @app.post("/runs/{number}/{action}")
    def change_run(
        number: RunNumber, action: Literal["approve", "retry", "skip"], form: Form
    ) -> RedirectResponse:
        commit = form.get("commit", "")  # A form without one matches no run
        try:
            store = queue()
            if action == "approve":
                store.approve(number, APPROVER, commit=commit)
                text = f"Approved run #{number}."
            elif action == "retry":
                again = store.retry(number, commit=commit)
                text = f"Run #{number} was queued again as run #{again.id}."
            else:
                # A run that failed after the page showed it stays, so it goes on holding others back
                shown = ("failed",) if form.get("was") == "failed" else ("waiting", "ready")
                store.skip(number, commit=commit, allowed=shown)
                text = (
                    f"Skipped run #{number}. A later merge that changes the same hosts includes "
                    "its change, and asks first."
                )
        except RunChanged as err:
            return answer(form, False, _why_not(err.run, action, commit))
        except (NovareError, OSError) as err:
            return answer(form, False, str(err))
        return answer(form, True, text)

    def set_paused(paused: bool, form: dict[str, str]) -> RedirectResponse:
        # The answer stays on the page, so it says only what the click did. The banner says what's so now.
        try:
            store = queue()
            if store.snapshot().paused == paused:
                return answer(form, False, "Already paused." if paused else "The queue isn't paused.")
            store.set_paused(paused)
        except (NovareError, OSError) as err:
            return answer(form, False, str(err))
        return answer(form, True, "Paused." if paused else "Resumed.")

    @app.post("/pause")
    def pause(form: Form) -> RedirectResponse:
        return set_paused(True, form)

    @app.post("/resume")
    def resume(form: Form) -> RedirectResponse:
        return set_paused(False, form)

    @app.get("/style.css")
    def style_sheet() -> Response:
        return Response(style, media_type="text/css")

    return app


def _why_not(run: QueuedRun, action: str, commit: str) -> str:
    """Why a button changed nothing, from the run as the change found it."""
    name, nothing = f"Run #{run.id}", NOTHING[action]
    if run.commit != commit:
        return f"{name} isn't the run the page showed, so {nothing}."
    if run.status == "replaced":
        # A retry only replaces a run that failed
        by = "A newer merge" if run.failure is None else "A retry or a newer merge"
        return f"{by} replaced run #{run.id}, so {nothing}. Check what's queued now."
    if action == "approve" and run.approved_by:
        return f"{name} was already approved by {run.approved_by}, {shown_time(run.approved_at)}."
    if run.status == "skipped":
        return f"{name} is already skipped."
    if action == "skip" and run.status == "failed":
        return f"{name} failed after the page showed it, so {nothing}. Skip it again if you still want to."
    return f"{name} was {run.status}, so {nothing}."


def _too_late(skip: int | None, asking: int | None) -> tuple[str, str] | None:
    """The answer when a run can no longer be skipped by the time the page asks about it."""
    if skip is None or asking is not None:
        return None
    return "not", f"Run #{skip} can't be skipped any more."


def _banners(now: Snapshot) -> dict:
    """Whether the queue is paused, what still runs then, and why nothing can deploy."""
    return {
        "paused": now.paused,
        "finishing": now.running.id if now.paused and now.running else None,
        "problem": None if now.problem is None else now.problem.message.split("\n"),
    }


def _front(now: Snapshot, finished: tuple[QueuedRun, ...]) -> dict:
    """What the queue page shows."""
    next_in_line = _next_in_line(now)
    stops = [
        _stop(item.run, open_state(item), item.blocking_reason, next_in_line=item.run.id == next_in_line)
        for item in now.opened
    ]
    sections = [
        _needing_you(stops, "run"),
        # The next to start is at the bottom, beside what's running
        ("In line", [stop for stop in reversed(stops) if stop.state in ("held", "ready")]),
        (
            "Finishing" if now.paused else "Running now",
            [] if now.running is None else [_stop(now.running, "running")],
        ),
    ]
    return {
        **_banners(now),
        "empty": now.running is None and not now.opened,
        "sections": sections,
        "history": [_stop(run, run.status) for run in finished],
    }


def _needing_you[T: (Stop, Host)](items: list[T], noun: str) -> tuple[str, list[T]]:
    """The runs or hosts that wait for a person, and the heading for them."""
    yours = [item for state in NEEDS_YOU for item in items if item.state == state]
    title = f"1 {noun} needs you" if len(yours) == 1 else f"{len(yours)} {noun}s need you"
    return title, yours


def _next_in_line(now: Snapshot) -> int | None:
    """The run that starts next. Nothing starts while the newest commit can't be planned."""
    if now.problem is not None:
        return None
    return next((item.run.id for item in now.opened if open_state(item) == "ready"), None)


def _host_groups(now: Snapshot, deploys: dict[str, QueuedRun | None]) -> list[tuple[str, list[Host]]]:
    """What the hosts page shows: the hosts that need you, and then the rest."""
    unfinished = [(item.run, open_state(item)) for item in now.opened]
    if now.running is not None:
        unfinished.append((now.running, "running"))
    next_in_line = _next_in_line(now)
    by_host = defaultdict(list)
    for run, state in sorted(unfinished, key=lambda pair: URGENT.index(pair[1])):
        words = _doing(run, state, run.id == next_in_line)
        for name in run.hosts:
            by_host[name].append((run, state, words))

    hosts = []
    for name in sorted(deploys, key=lambda name: (name.casefold(), name)):
        runs, last = by_host.get(name, []), deploys[name]
        state = runs[0][1] if runs else "done" if last else "never"
        hosts.append(Host(name, state, runs, last, last and shown_time(last.ended_at)))

    title, yours = _needing_you(hosts, "host")
    rest = [host for host in hosts if host.state not in NEEDS_YOU]
    groups = [(title, yours), ("Other hosts" if yours else "All hosts", rest)]
    return [(title, listed) for title, listed in groups if listed]


def _doing(run: QueuedRun, state: str, next_in_line: bool) -> str:
    """What an unfinished run is doing, to follow its number."""
    if state == "waiting":
        return "needs your approval"
    if state == "failed":
        when = shown_time(run.ended_at)
        return f"failed {when}" if " " in when else f"failed at {when}"
    if state == "ready":
        return "is next in line" if next_in_line else "is ready"
    return f"is {state}"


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
    now = queue.snapshot()
    item = next((item for item in now.opened if item.run.id == number), None)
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
        **_banners(now),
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
