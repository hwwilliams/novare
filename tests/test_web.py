import asyncio
import contextlib
import html
import http.client
import io
import re
import select
import signal
import subprocess
import sys
import tracemalloc
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pytest

from novare import cli, commands, web
from novare.changes import UntiedChange
from novare.plan import Run
from novare.queue import PlannedRun, Queue

POLICY = "The host's policy is ask."
SHARED = "roles/base/tasks/main.yml"


def fetch(app, path, host="localhost", method="GET"):
    """Ask the app for a page without a server, and return the status, headers and text."""
    sent = []

    async def ask():
        done = asyncio.Event()
        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": b""}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                done.set()

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "root_path": "",
            "query_string": b"",
            "headers": [] if host is None else [(b"host", host.encode())],
            "server": ("127.0.0.1", 80),
        }
        await app(scope, receive, send)

    asyncio.run(ask())
    headers = {name.decode(): value.decode() for name, value in sent[0]["headers"]}
    return sent[0]["status"], headers, b"".join(part.get("body", b"") for part in sent[1:]).decode()


@pytest.fixture
def visit(settings):
    """Read one page as a browser on this computer would, with its entities turned back into characters."""

    def visit(path="/", status=200):
        code, _, text = fetch(web.create_app(settings), path)
        assert code == status, text
        return html.unescape(text)

    return visit


def planned(host, *paths, policy="auto", book="app"):
    reasons = (POLICY,) if policy == "ask" else ()
    return PlannedRun(Run(f"playbooks/{book}.yml", (f"{host}.example.com",), reasons), "base" * 10, paths)


def output(settings, run, data):
    settings.logs.mkdir(exist_ok=True)
    (settings.logs / run.log_file).write_bytes(data)


@pytest.fixture
def busy(settings, queue):
    """A queue with a run in each state, and the runs by name."""
    queue.add_merge("a" * 40, [planned("mail", "roles/mail/a"), planned("old", "roles/old/a")])
    done = queue.start_next()
    queue.finish(done.id, 0)
    output(settings, done, b"mail went well\n")
    queue.skip(2)
    queue.add_merge("b" * 40, [planned("wiki", SHARED, book="wiki")])
    failed = queue.start_next()
    queue.finish(failed.id, 2)
    output(settings, failed, b"wiki did not\n")
    queue.add_merge("c" * 40, [planned("mon", "roles/mon/a", book="monitoring")])
    running = queue.start_next()
    output(settings, running, b"TASK [targets]\n")
    queue.add_merge(
        "d" * 40,
        [
            planned("dns", "roles/dns/a", policy="ask", book="dns"),
            planned("blog", SHARED, book="blog"),
            planned("first", "roles/first/a"),
            planned("second", "roles/second/a"),
        ],
        notes=[UntiedChange("ansible.cfg", "Ansible settings can affect any run.")],
        critical_hosts={"dns.example.com"},
    )
    runs = {item.run.hosts[0].split(".")[0]: item.run for item in queue.snapshot().opened}
    return runs | {"done": done, "failed": failed, "running": running}


def sections(text):
    """Each heading on the queue page, with the number, state and host of every run under it."""
    found = {}
    for part in text.split("<h2>")[1:]:
        title, _, body = part.partition("</h2>")
        found[title] = [
            (int(number), " ".join(word.split()), host)
            for number, word, host in re.findall(
                r'href="/runs/(\d+)".*?<span class="state">(.*?)</span>.*?<div class="hosts">(.*?)\.example',
                body,
                re.DOTALL,
            )
        ]
    return found


def test_the_front_page_lines_up_every_run(busy, queue, visit):
    page = visit()
    found = sections(page)
    assert list(found) == ["2 runs need you", "In line", "Running now", "History"]
    assert [(word, host) for _, word, host in found["2 runs need you"]] == [
        ("Needs your approval", "dns"),
        ("Failed", "wiki"),
    ]
    # The next to start is at the bottom, beside what's running
    assert [(word, host) for _, word, host in found["In line"]] == [
        ("Ready", "second"),
        ("Next in line", "first"),
        ("Held", "blog"),
    ]
    assert re.fullmatch(r"Running, started \d\d:\d\d", found["Running now"][0][1])
    history = found["History"]
    assert [host for _, _, host in history] == ["old", "mail"]
    assert history[0][1].startswith("Skipped, ") and history[1][1].startswith("Done, ")
    assert POLICY in page and "The playbook exited with code 2." in page
    assert f"Run #{busy['failed'].id} has an open failure." in page
    assert '<li class="stop held">' in page
    assert "Paused" not in page and "Nothing is queued" not in page and "banner" not in page
    assert '<meta http-equiv="refresh" content="10">' in page


def test_a_pause_and_a_commit_that_cannot_deploy_show_at_the_top(busy, queue, visit):
    queue.set_paused(True)
    queue.set_problem("e" * 40, "playbooks/wiki.yml\n  It shares a host.")
    page = visit()
    assert "Paused. Nothing new starts until you resume." in page
    assert f"<strong>Nothing will deploy until {'e' * 12} is fixed:</strong>" in page
    assert "<pre>\nplaybooks/wiki.yml\n  It shares a host.\n</pre>" in page
    assert list(sections(page)) == ["2 runs need you", "In line", "Finishing", "History"]


def test_a_blocked_run_that_waits_says_both_why(queue, settings, visit):
    queue.add_merge("a" * 40, [planned("wiki", SHARED)])
    queue.finish(queue.start_next().id, 1)
    queue.add_merge("b" * 40, [planned("blog", SHARED, policy="ask")])
    page = visit()
    assert "Needs your approval" in page and POLICY in page and "Held: Run #1 has an open failure." in page
    assert "Held: Run #1 has an open failure." not in visit("/runs/1")
    assert re.search(r"<dt>Held</dt>\s*<dd>\s*Run #1 has an open failure.", visit("/runs/2"))


def test_a_held_runs_page_says_it_is_held(busy, visit):
    page = visit(f"/runs/{busy['blog'].id}")
    assert re.search(r'<li class="stop held">.*?<span class="state">Held</span>', page, re.DOTALL)


def test_an_approved_runs_card_no_longer_says_why_it_waited(busy, queue, visit):
    queue.approve(busy["dns"].id, "operator")
    assert POLICY not in visit()


def test_history_includes_replaced_runs(queue, visit):
    for commit in ("a", "b"):
        queue.add_merge(commit * 40, [planned("dns", "a", policy="ask")])
    assert [(number, word.split(",")[0]) for number, word, _ in sections(visit())["History"]] == [
        (1, "Replaced")
    ]


def test_history_goes_by_when_runs_finished(queue, visit):
    queue.add_merge("a" * 40, [planned("slow", "a", policy="ask"), planned("fast", "b")])
    queue.finish(queue.start_next().id, 0)
    queue.approve(1, "operator")
    queue.finish(queue.start_next().id, 0)
    assert [host for _, _, host in sections(visit())["History"]] == ["slow", "fast"]


@pytest.mark.parametrize("end", ["Skipped", "Replaced"])
def test_a_failed_run_in_history_is_dated_as_when_it_failed(queue, visit, end):
    queue.add_merge("a" * 40, [planned("dns", "a")])
    queue.finish(queue.start_next().id, 2)
    queue.skip(1) if end == "Skipped" else queue.retry(1)
    word = sections(visit())["History"][0][1]
    assert re.fullmatch(rf"{end}, failed \d\d:\d\d", word), word


def test_nothing_is_next_while_the_newest_commit_cannot_be_planned(busy, queue, visit):
    queue.set_problem("f" * 40, "Nothing will deploy.")
    page = visit()
    assert "Nothing will deploy." in page and "Next in line" not in page
    assert ">Ready<" in page


def test_a_running_run_with_no_log_yet_has_no_output_yet(queue, visit):
    queue.add_merge("a" * 40, [planned("dns", "a")])
    run = queue.start_next()
    assert "No output yet." in visit(f"/runs/{run.id}")


def test_a_finished_run_is_dated_by_when_it_ended(busy):
    run = replace(busy["done"], created_at=1, started_at=2, ended_at=3)
    assert commands.last_time(run) == 3
    assert commands.last_time(replace(run, ended_at=None)) == 2


def test_nothing_queued(queue, visit):
    page = visit()
    assert "Nothing is queued. Merge a change to the <code>main</code> branch" in page
    assert "<h2>" not in page


def test_history_lists_the_newest_finished_runs(queue, visit):
    queue.add_merge("a" * 40, [planned(f"h{n}", f"roles/h{n}/a") for n in range(21)])
    for number in range(1, 22):
        queue.skip(number)
    queue.add_merge("b" * 40, [planned("open", "a")])  # An open run takes none of the history's room
    listed = [number for number, _, _ in sections(visit())["History"]]
    assert listed == list(range(21, 1, -1))  # 20, as `novare history` lists


def test_counts_one_run_that_needs_you(queue, visit):
    queue.add_merge("a" * 40, [planned("dns", "a", policy="ask")])
    page = visit()
    assert "<h2>1 run needs you</h2>" in page and "Nothing is queued" not in page


def test_a_running_run_alone_is_something_queued(queue, visit):
    queue.add_merge("a" * 40, [planned("dns", "a")])
    queue.start_next()
    assert "Nothing is queued" not in visit()


def test_a_run_page_has_what_show_and_log_print(busy, queue, visit):
    dns = busy["dns"]
    queue.approve(dns.id, "operator")
    page = visit(f"/runs/{dns.id}")
    for text in (
        "playbooks/dns.yml",
        "dns.example.com (critical)",
        "d" * 40,
        "base" * 10,
        POLICY,
        "roles/dns/a",
        "ansible.cfg: Ansible settings can affect any run.",
        "This run hasn't started, so it has no output.",
    ):
        assert text in page, text
    assert re.search(r"<dt>Policy</dt>\s*<dd>\s*ask", page)
    assert re.search(r"<dt>Approved by</dt>\s*<dd>\s*operator, \d\d:\d\d", page)
    assert "<dt>Failure</dt>" not in page and "<dt>Started</dt>" not in page
    done = visit(f"/runs/{busy['done'].id}")
    assert '<pre class="log" tabindex="0">\nmail went well\n</pre>' in done
    assert "<dt>Started</dt>" in done and "<dt>Ended</dt>" in done
    assert "<li>roles/mail/a</li>" in done
    failed = visit(f"/runs/{busy['failed'].id}")
    assert "wiki did not" in failed and re.search(r"<dt>Failure</dt>\s*<dd>\s*The playbook", failed)


def test_a_page_reloads_only_while_it_can_change(busy, visit):
    refresh = 'http-equiv="refresh"'
    for name in ("dns", "first", "running"):
        assert refresh in visit(f"/runs/{busy[name].id}"), name
    for name in ("done", "failed"):
        assert refresh not in visit(f"/runs/{busy[name].id}"), name


def test_says_why_there_is_no_output(busy, settings, visit):
    (settings.logs / busy["done"].log_file).unlink()
    assert "it's more than 30 days old" in visit(f"/runs/{busy['done'].id}")
    assert "Run #2 never started, so it has no output." in visit("/runs/2")
    output(settings, busy["running"], b"")
    assert "No output yet." in visit(f"/runs/{busy['running'].id}")


def test_says_so_when_a_runs_output_cannot_be_read(busy, settings, visit):
    log = settings.logs / busy["done"].log_file
    log.unlink()
    log.mkdir()
    page = visit(f"/runs/{busy['done'].id}", status=503)
    assert "Is a directory" in page and 'http-equiv="refresh"' in page  # It tries again
    assert 'http-equiv="refresh"' not in visit("/runs/99", status=404)


def test_a_runs_output_comes_from_the_queue(queue, settings, visit):
    both = Run("playbooks/app.yml", ("one.example.com", "two.example.com"), ())
    queue.add_merge("a" * 40, [PlannedRun(both, "base", (SHARED,))])
    run = queue.start_next()
    queue.finish(run.id, 1)
    output(settings, run, b"from the first try\n")
    queue.add_merge("b" * 40, [planned("one", SHARED)])  # What's left of run #1 keeps its output
    kept = next(item.run for item in queue.snapshot().opened if item.run.status == "failed")
    assert kept.id != run.id and "from the first try" in visit(f"/runs/{kept.id}")


@pytest.mark.parametrize("path", ["/runs/9", "/runs/-1", "/runs/x", "/runs/99999999999999999999", "/logs"])
def test_pages_that_are_not_there(queue, visit, path):
    page = visit(path, status=404)
    assert "There's no page here." in page or "doesn't exist." in page


def test_only_the_end_of_long_output_is_shown(busy, settings, visit, monkeypatch):
    monkeypatch.setattr(web, "SHOWN", 20)
    run = busy["done"]
    output(settings, run, b"the first line\nthe second line\nlast\r\n")
    page = visit(f"/runs/{run.id}")
    assert '<pre class="log" tabindex="0">\nlast\n</pre>' in page and "second" not in page
    assert f"only its end is shown. <code>novare log {run.id}</code>" in page
    output(settings, run, b"an earlier line\n" + b"x" * 19 + b"\n")  # The cut is where a line starts
    assert "\n" + "x" * 19 + "\n</pre>" in visit(f"/runs/{run.id}")
    output(settings, run, b"0123456789" * 3)  # One line is all there is, so its end is shown
    assert "\n01234567890123456789\n" in visit(f"/runs/{run.id}")
    output(settings, run, b"short\n")
    assert "only its end" not in visit(f"/runs/{run.id}")
    output(settings, run, b"x" * 19 + b"\n")  # Exactly what's shown, so nothing is left out
    assert "only its end" not in visit(f"/runs/{run.id}")


def test_output_that_grows_while_it_is_read_stays_bounded(busy, settings, visit, monkeypatch):
    class Growing(io.BytesIO):
        def read(self, size=-1):
            start = self.tell()
            self.seek(0, io.SEEK_END)
            self.write(b"added\n")
            self.seek(start)
            return super().read(size)

    monkeypatch.setattr(web, "SHOWN", 20)
    monkeypatch.setattr(web, "open_output", lambda settings, run: Growing(b"first\n" * 10))
    page = visit(f"/runs/{busy['done'].id}")
    assert "first" in page and "added" not in page


def test_long_output_is_not_read_into_memory(busy, settings):
    run = busy["done"]
    with (settings.logs / run.log_file).open("wb") as file:
        file.truncate(50_000_000)
    tracemalloc.start()
    try:
        web._end_of_output(settings, run)
        _, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert most < 4_000_000  # A few times what's shown, and far less than the log


def test_text_from_the_repo_and_the_playbooks_stays_text(settings, queue):
    evil = '<script>alert("x")</script>'
    control = "\x1b[31m\u202e"  # A terminal's colour code and a right-to-left override
    broken = "\udcff" + control  # A file name in the queue's lists can hold bytes that aren't UTF-8
    run = Run(f"playbooks/{evil}{control}.yml", (evil + control,), (evil + broken,))
    queue.add_merge("a" * 40, [PlannedRun(run, evil, (evil + control,))], notes=[UntiedChange(evil, broken)])
    queue.approve(1, evil + control)
    queue.start_next()
    output(settings, queue.find_run(1), f"{evil}\n".encode() + b"\xff\xfe\x1b[2J\x00<img src=x>\n")
    queue.finish(1, None, failure=evil + control)
    other = Run("playbooks/other.yml", ("other.example.com",), ("waits",))
    queue.add_merge("c" * 40, [PlannedRun(other, evil, (evil + broken,))])
    queue.set_problem("b" * 40, f"{evil}\n{control}")
    settings = replace(settings, repo=f"/srv/{evil}{broken}", branch=evil + broken)
    for path in ("/", "/runs/1", "/runs/2"):
        status, _, page = fetch(web.create_app(settings), path)
        assert status == 200, page
        assert "<script" not in page and "<img" not in page and "&lt;script&gt;" in page
        assert not set("\x1b\x00\u202e\udcff") & set(page)
        assert "\\udcff\\x1b[31m\\u202e" in page
    _, _, page = fetch(web.create_app(settings), "/runs/1")
    assert "\ufffd\ufffd\\x1b[2J\\x00&lt;img src=x&gt;" in page


def test_the_address_of_the_repo_shows_no_login(settings, queue):
    settings = replace(settings, repo="https://someone:token123@git.example.com/you/ansible.git")
    _, _, page = fetch(web.create_app(settings), "/")
    assert "token123" not in page and "someone" not in page
    assert "of https://git.example.com/you/ansible.git</p>" in page


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "LocalHost:9000",
        "127.0.0.1",
        "127.0.0.1:8731",
        "127.1.2.3:1",
        "[::1]",
        "[::1]:9000",
        "[0:0:0:0:0:0:0:1]:80",
    ],
)
def test_answers_this_computer_on_any_port(settings, queue, host):
    status, _, page = fetch(web.create_app(settings), "/", host=host)
    assert status == 200 and "Novare" in page


@pytest.mark.parametrize(
    "host",
    [
        None,
        "",
        "example.com",
        "example.com:8731",
        "127.0.0.1.example.com",
        "localhost.example.com",
        "localhost:80.example.com",
        "example.com@127.0.0.1",
        "192.0.2.1",
        "0.0.0.0",
        "[::]",
        "[2001:db8::1]",
        "::1",
        "[127.0.0.1]",
        "[::1].example.com",
        "[::1]:x",
        "[localhost]",
    ],
)
def test_refuses_any_other_host_name(settings, queue, host):
    for path in ("/", "/runs/1", "/style.css"):
        status, headers, page = fetch(web.create_app(settings), path, host=host)
        assert (status, page) == (400, "Open this page as localhost or 127.0.0.1.\n")
        assert "Content-Security-Policy".lower() in headers


def test_every_answer_stops_scripts_and_other_sites(busy, settings):
    app = web.create_app(settings)
    for path, host in (("/", "localhost"), ("/runs/1", "localhost"), ("/no", "localhost"), ("/", "x")):
        _, headers, page = fetch(app, path, host=host)
        assert headers["content-security-policy"] == (
            "default-src 'none'; style-src 'self'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'"
        )
        assert headers["cache-control"] == "no-store"
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["referrer-policy"] == "no-referrer"
        assert "<script" not in page and " style=" not in page
        assert all(
            link.startswith("/") and link[1:2] != "/" for link in re.findall('(?:href|src)="(.*?)"', page)
        )
    status, headers, style = fetch(app, "/style.css")
    assert status == 200 and headers["content-type"].startswith("text/css")
    assert "url(" not in style and "@import" not in style


def test_it_only_reads(busy, settings, queue):
    app = web.create_app(settings)
    for route in app.routes:
        assert route.methods == {"GET"}, route.path
    before = settings.queue_file.read_bytes()
    for path in ("/", *(f"/runs/{number}" for number in range(1, 9))):
        assert fetch(app, path)[0] == 200
        assert fetch(app, path, method="POST")[0] == 405
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert fetch(app, path)[0] == 404
    assert settings.queue_file.read_bytes() == before
    # The service's lock file only appears when something takes the lock
    assert not settings.queue_file.with_name("queue.db.lock").exists()


def test_it_works_while_the_service_holds_the_lock(queue, visit):
    with queue.service():
        assert "Nothing is queued." in visit()


def test_it_never_creates_or_replaces_a_queue(settings, visit):
    assert "There's no queue at" in visit(status=503)
    assert "There's no queue at" in visit("/runs/1", status=503)
    assert list(settings.data.iterdir()) == []
    settings.queue_file.write_bytes(b"")
    assert "is damaged." in visit(status=503)
    assert settings.queue_file.read_bytes() == b""


def test_reports_nothing_about_its_requests(queue, settings, monkeypatch):
    asked = []
    monkeypatch.setattr("opentelemetry.trace.get_tracer_provider", lambda: asked.append("traces"))
    monkeypatch.setattr("opentelemetry.metrics.get_meter_provider", lambda: asked.append("metrics"))
    assert fetch(web.create_app(settings), "/")[0] == 200
    assert asked == []


def test_shows_the_date_only_when_it_is_needed():
    today = date(2026, 3, 1)

    def shown(*time):
        return web.shown_time(datetime(*time).timestamp(), today)

    assert shown(2026, 3, 1, 14, 2) == "14:02"
    assert shown(2026, 2, 28, 21, 15) == "yesterday 21:15"
    assert shown(2026, 2, 27, 8, 0) == "2026-02-27 08:00"


def test_the_command_serves_this_computer_only(queue, settings_file):
    command = [Path(sys.executable).with_name("novare"), "web", "--port", "0"]
    server = subprocess.Popen(
        [*command, "--settings", settings_file], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    try:
        assert select.select([server.stdout], [], [], 30)[0], "the server said nothing"
        said = server.stdout.readline()
        found = re.fullmatch(r"The page is at http://127\.0\.0\.1:(\d+)/\. Press Ctrl\+C to stop\.\n", said)
        assert found, said or server.stderr.read()
        port = int(found[1])

        def get(address, host):
            with contextlib.closing(http.client.HTTPConnection(address, port, timeout=30)) as connection:
                connection.request("GET", "/", headers={"Host": host})
                response = connection.getresponse()
                return response.status, response.read().decode(), response.headers

        status, page, headers = get("127.0.0.1", f"localhost:{port + 1}")  # Forwarded from another port
        assert status == 200 and "Nothing is queued." in page and headers["server"] is None
        assert get("127.0.0.1", "example.com")[0] == 400
        with pytest.raises(ConnectionRefusedError):
            get("127.0.0.2", "localhost")  # It listens on one address, not on all of them
        server.send_signal(signal.SIGINT)
        _, errors = server.communicate(timeout=30)
        assert (server.returncode, errors) == (0, "")
    finally:
        server.kill()
        server.communicate()


def test_the_page_is_on_port_8731_unless_told_otherwise(queue, settings_file, monkeypatch):
    ports = []
    monkeypatch.setattr(web, "serve_page", lambda settings, port, say: ports.append(port))
    assert cli.main(["web", "--settings", str(settings_file)]) == 0
    assert ports == [8731]


def test_the_command_needs_a_queue_and_a_free_port(settings, settings_file, capsys):
    assert cli.main(["web", "--settings", str(settings_file)]) == 2
    assert "There's no queue" in capsys.readouterr().err and not settings.queue_file.exists()
    Queue(settings.queue_file)
    with web.socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        assert cli.main(["web", "--settings", str(settings_file), "--port", str(port)]) == 2
    assert "Address already in use" in capsys.readouterr().err
    for wrong in (["--port", "65536"], ["--port", "-1"], ["--host", "0.0.0.0"]):
        with pytest.raises(SystemExit):
            cli.main(["web", "--settings", str(settings_file), *wrong])
