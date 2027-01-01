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
from urllib.parse import urlencode

import pytest

from novare import cli, commands, web
from novare.changes import UntiedChange
from novare.plan import Run
from novare.queue import PlannedRun, Queue, QueueError

POLICY = "The host's policy is ask."
SHARED = "roles/base/tasks/main.yml"


def fetch(app, path, host="localhost", method="GET", headers=(), body=b""):
    """Ask the app for a page without a server, and return the status, headers and text."""
    sent = []
    path, _, query = path.partition("?")
    sent_headers = [(name.encode(), value.encode()) for name, value in dict(headers).items()]

    async def ask():
        done = asyncio.Event()
        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": body}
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
            "query_string": query.encode(),
            "headers": ([] if host is None else [(b"host", host.encode())]) + sent_headers,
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
    assert '<li class="stop held" id=' in page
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
    assert re.search(r'<li class="stop held" id=.*?<span class="state">Held</span>', page, re.DOTALL)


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


def test_a_running_run_with_no_log_yet_has_no_output_yet(settings, queue, visit):
    queue.add_merge("a" * 40, [planned("dns", "a")])
    run = queue.start_next()
    assert "No output yet." in visit(f"/runs/{run.id}")
    with pytest.raises(QueueError, match="No output yet"):
        commands.log(settings, queue, run.id)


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
    (settings.logs / busy["failed"].log_file).unlink()
    done = visit(f"/runs/{busy['done'].id}")
    assert "Its output was deleted." in done and "failed before" not in done
    assert "It failed before writing any, or its output was deleted." in visit(f"/runs/{busy['failed'].id}")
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
    for path in ("/", "/hosts", "/runs/1", "/runs/2"):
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
    for path in ("/", "/hosts", "/runs/1", "/style.css"):
        status, headers, page = fetch(web.create_app(settings), path, host=host)
        assert (status, page) == (400, "Open this page as localhost or 127.0.0.1.\n")
        assert "Content-Security-Policy".lower() in headers


def test_every_answer_stops_scripts_and_other_sites(busy, settings):
    app = web.create_app(settings)
    paths = ("/", "/hosts", "/runs/1", "/no")
    for path, host in (*((path, "localhost") for path in paths), ("/", "x")):
        _, headers, page = fetch(app, path, host=host)
        assert headers["content-security-policy"] == (
            "default-src 'none'; style-src 'self'; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'none'"
        )
        assert headers["cache-control"] == "no-store"
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["referrer-policy"] == "same-origin"
        assert "<script" not in page and " style=" not in page
        assert all(
            link.startswith("/") and link[1:2] != "/"
            for link in re.findall('(?:href|src|action)="(.*?)"', page)
        )
    status, headers, style = fetch(app, "/style.css")
    assert status == 200 and headers["content-type"].startswith("text/css")
    assert "url(" not in style and "@import" not in style


def test_looking_at_a_page_changes_nothing(busy, settings, queue):
    app = web.create_app(settings)
    changes = {"/runs/{number}/{action}", "/pause", "/resume"}
    for route in app.routes:
        assert route.methods == ({"POST"} if route.path in changes else {"GET"}), route.path
    before = settings.queue_file.read_bytes()
    for number in range(1, 9):
        assert fetch(app, f"/runs/{number}")[0] == 200
        assert fetch(app, f"/runs/{number}?skip={number}")[0] == 200
        for action in ("approve", "retry", "skip"):
            assert fetch(app, f"/runs/{number}/{action}")[0] == 405
    for path in ("/pause", "/resume"):
        assert fetch(app, path)[0] == 405
    assert fetch(app, "/")[0] == 200
    assert fetch(app, "/hosts")[0] == 200
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert fetch(app, path)[0] == 404
    assert settings.queue_file.read_bytes() == before
    # The service's lock file only appears when something takes the lock
    assert not settings.queue_file.with_name("queue.db.lock").exists()


# What a browser sends with a form on the page itself
OWN = {"origin": "http://localhost", "sec-fetch-site": "same-origin"}


def post(app, path, fields=None, headers=OWN, host="localhost"):
    """Send a form as a browser would."""
    headers = {**headers, "content-type": "application/x-www-form-urlencoded"}
    return fetch(app, path, host, "POST", headers, urlencode(fields or {}).encode())


def forms(page):
    """The forms on a page, by where each posts to, with their hidden fields."""
    return {
        action: dict(re.findall(r'name="(\w+)" value="(.*?)"', body))
        for action, body in re.findall(r'<form method="post" action="(.*?)">(.*?)</form>', page, re.DOTALL)
    }


def said(page):
    """The answer to a click that a page shows."""
    found = re.search(r'<div class="banner answer (\w+)" role="status">\s*<span>(.*?)</span>', page)
    return found and (found[1], found[2])


@pytest.fixture
def press(settings):
    """Load a page, press one of its buttons later, and follow the redirect to what it shows."""
    app = web.create_app(settings)

    def load(path="/"):
        shown = forms(html.unescape(fetch(app, path)[2]))

        def click(action):
            status, headers, text = post(app, action, shown[action])
            assert status == 303, text
            return html.unescape(fetch(app, headers["location"])[2])

        return click

    return load


def status_of(queue, run):
    return queue.find_run(run.id).status


def test_each_run_has_the_buttons_its_state_allows(busy, visit):
    page = visit()
    dns, failed = busy["dns"].id, busy["failed"].id
    held_or_ready = [busy[name].id for name in ("blog", "first", "second")]
    assert set(forms(page)) == {"/pause", f"/runs/{dns}/approve", f"/runs/{failed}/retry"}
    assert set(re.findall(r'href="/\?skip=(\d+)#run-\1"', page)) == {
        str(number) for number in (dns, failed, *held_or_ready)
    }
    assert forms(page)[f"/runs/{dns}/approve"] == {"commit": "d" * 40, "page": "/", "was": ""}
    assert f">Approve run #{dns}</button>" in page and f">Retry run #{failed}</button>" in page
    assert f'aria-label="Skip run #{dns}">Skip</a>' in page  # Says which run, without the card around it
    assert "Every user of the computer that runs Novare can use these buttons" in page
    for name in ("running", "done"):  # Nothing can be done to them
        assert set(forms(visit(f"/runs/{busy[name].id}"))) == {"/pause"}
    assert set(forms(visit(f"/runs/{dns}"))) == {"/pause", f"/runs/{dns}/approve"}


def test_approves_as_the_command_does(busy, queue, press, settings_file, capsys):
    dns = busy["dns"]
    page = press()(f"/runs/{dns.id}/approve")
    assert said(page) == ("done", f"Approved run #{dns.id}.")
    approved = queue.find_run(dns.id)
    assert (approved.status, approved.approved_by) == ("ready", "the web page")
    assert cli.main(["show", str(dns.id), "--settings", str(settings_file)]) == 0
    assert "Approved by the web page at " in capsys.readouterr().out


def test_retries_a_failed_run_and_goes_back_to_its_page(busy, queue, press):
    failed = busy["failed"]
    page = press(f"/runs/{failed.id}")(f"/runs/{failed.id}/retry")
    new = queue.history()[0]
    assert (new.follows, new.status, new.commit) == (failed.id, "ready", failed.commit)
    assert said(page) == ("done", f"Run #{failed.id} was queued again as run #{new.id}.")
    assert f"<title>Run #{failed.id} - Novare</title>" in page
    assert status_of(queue, failed) == "replaced"


@pytest.mark.parametrize("name", ["dns", "failed", "blog", "first"])
def test_asks_before_it_skips(busy, queue, press, visit, name):
    run = busy[name]
    for path in ("/", f"/runs/{run.id}"):
        page = visit(f"{path}?skip={run.id}")
        assert 'http-equiv="refresh"' not in page  # A reload would close the question
        assert said(page) is None
        question = re.search(r'<div class="confirm">\s*(.*?)\s*<div class="actions">', page, re.DOTALL)[1]
        after = " Runs that this failure holds back can then start." if name == "failed" else ""
        assert question == (
            f"Skip run #{run.id}? A later merge that changes the same hosts includes its change, "
            f"and asks first.{after}"
        )
        assert f'<a class="button" href="{path}#run-{run.id}">Keep it</a>' in page
        assert f"?skip={run.id}" not in page  # The buttons give way to the question
    assert status_of(queue, run) != "skipped"
    page = press(f"/?skip={run.id}")(f"/runs/{run.id}/skip")
    assert status_of(queue, run) == "skipped"
    kind, text = said(page)
    assert kind == "done"
    assert text == (
        f"Skipped run #{run.id}. A later merge that changes the same hosts includes its change, "
        "and asks first."
    )


def test_skip_asks_about_one_run_only(busy, visit):
    page = visit(f"/?skip={busy['dns'].id}")
    assert set(forms(page)) == {
        "/pause",
        f"/runs/{busy['dns'].id}/skip",
        f"/runs/{busy['failed'].id}/retry",
    }
    question = "? A later merge that changes the same hosts"
    assert question not in visit()
    assert question not in visit(f"/runs/{busy['failed'].id}?skip={busy['dns'].id}")


@pytest.mark.parametrize("name", ["running", "done"])
def test_says_so_when_there_is_no_longer_anything_to_skip(busy, visit, name):
    number = busy[name].id
    for path in ("/", f"/runs/{number}"):
        page = visit(f"{path}?skip={number}")
        assert said(page) == ("not", f"Run #{number} can't be skipped any more.")
        assert f"/runs/{number}/skip" not in forms(page)
    assert 'http-equiv="refresh"' in visit(f"/?skip={number}")


def test_pauses_and_resumes(busy, queue, press, visit):
    page = press()("/pause")
    assert queue.snapshot().paused
    running = busy["running"].id
    assert said(page) == ("done", "Paused.")
    still = f"Run #{running} is still running, and will finish."
    assert f"<span>Paused. Nothing new starts until you resume. {still}</span>" in page
    queue.finish(running, 0)  # The answer stays in the address, and the banner says what's so now
    assert still not in visit()
    assert set(forms(page)) >= {"/resume"} and "/pause" not in forms(page)
    page = press(f"/runs/{running}")("/resume")
    assert not queue.snapshot().paused and said(page) == ("done", "Resumed.")
    assert f"<title>Run #{running} - Novare</title>" in page and "Nothing new starts" not in page
    assert f'<a href="/runs/{running}">Close</a>' in page
    assert f"<title>Run #{running} - Novare</title>" in press(f"/runs/{running}")("/pause")


def test_a_runs_page_has_the_banners_too(busy, queue, visit):
    queue.set_paused(True)
    queue.set_problem("e" * 40, "playbooks/wiki.yml")
    page = visit(f"/runs/{busy['done'].id}")
    assert "Nothing new starts until you resume." in page and "Nothing will deploy until" in page


@pytest.mark.parametrize("action", ["approve", "skip"])
def test_a_run_that_a_merge_replaced_is_left_alone(busy, queue, press, action):
    dns = busy["dns"]
    click = press(f"/?skip={dns.id}" if action == "skip" else "/")
    queue.add_merge("e" * 40, [planned("dns", "roles/dns/a", policy="ask", book="dns")])
    page = click(f"/runs/{dns.id}/{action}")
    nothing = "approved" if action == "approve" else "skipped"
    assert said(page) == (
        "not",
        f"A newer merge replaced run #{dns.id}, so nothing was {nothing}. Check what's queued now.",
    )
    new = queue.history()[0]
    assert (new.status, new.approved_by, new.hosts) == ("waiting", None, dns.hosts)


@pytest.mark.parametrize(
    "name, action, path",
    [("dns", "approve", "/"), ("failed", "retry", "/"), ("first", "skip", "/?skip={}")],
)
def test_only_the_commit_the_page_showed_is_changed(busy, settings, queue, name, action, path):
    """A queue that was made again numbers its runs from 1, so the number alone doesn't name a run."""
    run = busy[name]
    app = web.create_app(settings)
    address = f"/runs/{run.id}/{action}"
    fields = forms(fetch(app, path.format(run.id))[2])[address]
    assert fields["commit"] == run.commit
    before = settings.queue_file.read_bytes()
    for wrong in ({**fields, "commit": "f" * 40}, {"page": "/", "was": fields["was"]}):
        status, headers, _ = post(app, address, wrong)
        assert status == 303
        page = html.unescape(fetch(app, headers["location"])[2])
        assert said(page)[1].startswith(f"Run #{run.id} isn't the run the page showed, so nothing was ")
    assert settings.queue_file.read_bytes() == before


@pytest.mark.parametrize(
    "name, action, path, again",
    [
        ("dns", "approve", "/", r"Run #{n} was already approved by the web page, \d\d:\d\d\."),
        (
            "failed",
            "retry",
            "/",
            "A retry or a newer merge replaced run #{n}, so nothing was retried. Check what's queued now.",
        ),
        ("first", "skip", "/?skip={}", "Run #{n} is already skipped."),
    ],
)
def test_the_second_press_says_what_already_happened(busy, queue, press, name, action, path, again):
    run = busy[name]
    path = path.format(run.id)
    one_tab, another = press(path), press(path)
    assert said(one_tab(f"/runs/{run.id}/{action}"))[0] == "done"
    runs = queue.history()
    kind, text = said(another(f"/runs/{run.id}/{action}"))
    assert kind == "not" and re.fullmatch(again.format(n=run.id), text), text
    assert queue.history() == runs


@pytest.mark.parametrize(
    "shown, then, action, answer",
    [
        ("dns", "skip", "approve", "Run #{n} is already skipped."),
        ("first", "start", "skip", "Run #{n} was running, so nothing was skipped."),
    ],
)
def test_says_what_became_of_the_run(queue, press, shown, then, action, answer):
    queue.add_merge("a" * 40, [planned(shown, "a", policy="ask" if action == "approve" else "auto")])
    click = press("/?skip=1" if action == "skip" else "/")
    queue.skip(1) if then == "skip" else queue.start_next()
    assert said(click(f"/runs/1/{action}")) == ("not", answer.format(n=1))


def test_a_skip_of_an_approved_run_that_started_says_it_is_running(queue, press):
    queue.add_merge("a" * 40, [planned("dns", "a", policy="ask")])
    queue.approve(1, "me")
    click = press("/?skip=1")
    queue.start_next()
    assert said(click("/runs/1/skip")) == ("not", "Run #1 was running, so nothing was skipped.")


def test_a_replaced_run_that_was_approved_says_it_was_replaced(queue, press):
    queue.add_merge("a" * 40, [planned("dns", "a", policy="ask")])
    click = press()
    queue.approve(1, "me")
    queue.add_merge("b" * 40, [planned("dns", "a", policy="ask")])
    assert said(click("/runs/1/approve"))[1].startswith("A newer merge replaced run #1, ")


@pytest.mark.parametrize(
    "paused, action, answer",
    [(False, "/pause", "Already paused."), (True, "/resume", "The queue isn't paused.")],
)
def test_the_second_press_of_pause_or_resume_writes_nothing(queue, settings, press, paused, action, answer):
    queue.set_paused(paused)
    one_tab, another = press(), press()
    assert said(one_tab(action))[0] == "done"
    before = settings.queue_file.read_bytes()
    assert said(another(action)) == ("not", answer)
    assert settings.queue_file.read_bytes() == before


def test_a_form_far_larger_than_a_buttons_is_refused(queue, settings):
    app = web.create_app(settings)
    assert post(app, "/pause", {"page": "x" * web.FORM_BYTES})[0] == 413
    assert not queue.snapshot().paused


def test_a_run_that_failed_after_the_page_showed_it_is_not_skipped(queue, press, settings):
    queue.add_merge("a" * 40, [planned("dns", "a")])
    click = press("/?skip=1")
    queue.start_next()
    queue.finish(1, 2)
    assert said(click("/runs/1/skip")) == (
        "not",
        "Run #1 failed after the page showed it, so nothing was skipped. Skip it again if you still want to.",
    )
    assert queue.find_run(1).status == "failed"
    press("/?skip=1")("/runs/1/skip")  # The page shows the failure now
    assert queue.find_run(1).status == "skipped"


def test_a_run_that_is_not_there(queue, settings):
    app = web.create_app(settings)
    status, headers, _ = post(app, "/runs/9/approve", {"commit": "a"})
    assert status == 303
    assert said(html.unescape(fetch(app, headers["location"])[2])) == ("not", "Run #9 doesn't exist.")
    for path in ("/runs/x/approve", "/runs/-1/skip", "/runs/1/delete", "/runs/99999999999999999999/skip"):
        assert post(app, path)[0] == 404, path


def requests(busy):
    """Each button, filled in correctly, with whether the queue must be paused for it to change something."""
    dns, failed = busy["dns"], busy["failed"]
    return [
        (f"/runs/{dns.id}/approve", {"commit": dns.commit}, False),
        (f"/runs/{failed.id}/retry", {"commit": failed.commit}, False),
        (f"/runs/{dns.id}/skip", {"commit": dns.commit}, False),
        ("/pause", {}, False),
        ("/resume", {}, True),
    ]


@pytest.mark.parametrize(
    "host, headers",
    [
        ("localhost", {}),
        ("localhost", {"origin": "https://example.com"}),
        ("localhost", {"origin": "null"}),  # A sandboxed frame, or a page that hides where it is
        ("localhost", {"origin": "https://localhost"}),
        ("localhost:8731", {"origin": "http://localhost:3000"}),  # Another program's page
        ("localhost:8731", {"origin": "http://127.0.0.1:8731"}),
        ("localhost:8731", {"origin": "http://localhost"}),
        ("localhost", {"origin": "http://localhost.example.com"}),
        ("localhost", {"sec-fetch-site": "cross-site"}),
        ("localhost", {"sec-fetch-site": "none"}),
        ("localhost", {"origin": "http://localhost", "sec-fetch-site": "same-site"}),
        ("localhost", {"origin": "http://localhost", "sec-fetch-site": "cross-site"}),
        ("localhost", {"origin": "https://example.com", "sec-fetch-site": "same-origin"}),
        ("localhost", {"referer": "http://localhost/"}),
    ],
)
def test_another_website_cannot_press_a_button(busy, settings, queue, host, headers):
    app = web.create_app(settings)
    for path, fields, paused in requests(busy):
        queue.set_paused(paused)
        before = settings.queue_file.read_bytes()
        status, answered, page = post(app, path, fields, headers, host)
        assert (status, page) == (
            403,
            "This request didn't come from Novare's own page, so nothing changed.\n",
        )
        assert answered["cache-control"] == "no-store"
        assert settings.queue_file.read_bytes() == before


@pytest.mark.parametrize(
    "host, headers",
    [
        ("localhost:9000", {"origin": "http://localhost:9000"}),  # Forwarded over SSH from another port
        ("127.0.0.1:8731", {"origin": "http://127.0.0.1:8731", "sec-fetch-site": "same-origin"}),
        ("[::1]:9000", {"origin": "http://[::1]:9000"}),
        ("localhost", {"sec-fetch-site": "same-origin"}),
    ],
)
def test_every_button_works_from_the_page_itself(busy, settings, queue, host, headers):
    app = web.create_app(settings)
    for path, fields, paused in requests(busy):
        queue.set_paused(paused)
        before = settings.queue_file.read_bytes()
        assert post(app, path, fields, headers, host)[0] == 303
        assert settings.queue_file.read_bytes() != before, path


def test_a_wrong_host_cannot_press_a_button(busy, settings, queue):
    """A website whose name resolves to this computer sends an Origin and a Host that agree."""
    before = settings.queue_file.read_bytes()
    for path, fields, _ in requests(busy):
        headers = {"origin": "http://example.com", "sec-fetch-site": "same-origin"}
        assert post(web.create_app(settings), path, fields, headers, "example.com")[0] == 400
    assert settings.queue_file.read_bytes() == before


@pytest.mark.parametrize(
    "back",
    ["https://example.com", "//example.com", "/runs/1/../../x", "/runs/1?skip=1", "/\nSet-Cookie: a=b"],
)
def test_goes_back_only_to_its_own_pages(queue, settings, back):
    status, headers, _ = post(web.create_app(settings), "/pause", {"page": back})
    assert status == 303 and headers["location"].startswith("/?said=")


def test_a_pause_from_the_hosts_page_comes_back_to_it(queue, settings, visit):
    app = web.create_app(settings)
    assert forms(visit("/hosts"))["/pause"] == {"page": "/hosts"}
    location = post(app, "/pause", {"page": "/hosts"})[1]["location"]
    assert location.startswith("/hosts?said=")
    page = html.unescape(fetch(app, location)[2])
    assert said(page) == ("done", "Paused.") and forms(page)["/resume"] == {"page": "/hosts"}


def test_only_the_server_can_write_an_answer(queue, settings, visit):
    app = web.create_app(settings)
    location = post(app, "/pause", {"page": "/"})[1]["location"]
    page = html.unescape(fetch(app, location)[2])
    assert said(page) == ("done", "Paused.")
    assert said(html.unescape(fetch(app, location)[2])) == said(page)  # A reload keeps it
    assert 'http-equiv="refresh" content="10"' in page and '<a href="/">Close</a>' in page
    for forged in (
        location.replace("Paused", "Approved"),
        "/?said=done%3APaused.&sig=%C3%A9",
        "/?said=done%3APaused.",
        "/runs/1?said=done%3APaused.&sig=" + "0" * 64,
    ):
        assert said(fetch(app, forged)[2]) is None, forged
    other = web.create_app(settings)  # As after a restart
    assert said(fetch(other, location)[2]) is None


def test_a_button_says_why_the_queue_cannot_be_changed(settings, queue):
    app = web.create_app(settings)
    settings.queue_file.write_bytes(b"")
    for path in ("/pause", "/runs/1/approve"):
        status, headers, _ = post(app, path, {"commit": "a"})
        assert status == 303
        assert "is+damaged" in headers["location"] and "said=not%3A" in headers["location"]
    settings.queue_file.unlink()
    assert "There%27s+no+queue" in post(app, "/resume")[1]["location"]
    assert not settings.queue_file.exists()


def test_the_buttons_never_take_the_services_lock(queue, settings, press):
    queue.add_merge("a" * 40, [planned("dns", "a", policy="ask")])
    with queue.service():
        press()("/runs/1/approve")
    assert queue.find_run(1).status == "ready"
    settings.queue_file.with_name("queue.db.lock").unlink()
    press()("/pause")
    assert not settings.queue_file.with_name("queue.db.lock").exists()


def test_it_works_while_the_service_holds_the_lock(queue, visit):
    with queue.service():
        assert "Nothing is queued." in visit()
        assert "No hosts yet." in visit("/hosts")


def test_it_never_creates_or_replaces_a_queue(settings, visit):
    assert "There's no queue at" in visit(status=503)
    assert "There's no queue at" in visit("/runs/1", status=503)
    assert "There's no queue at" in visit("/hosts", status=503)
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

        forwarded = f"localhost:{port + 1}"  # Forwarded from another port
        status, page, headers = get("127.0.0.1", forwarded)
        assert status == 200 and "Nothing is queued." in page and headers["server"] is None

        def pause(origin):
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=30)) as connection:
                connection.request("POST", "/pause", "page=%2F", {"Host": forwarded, "Origin": origin})
                return connection.getresponse().status

        assert pause(f"http://localhost:{port}") == 403 and not queue.snapshot().paused
        assert pause(f"http://{forwarded}") == 303 and queue.snapshot().paused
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


def hosts(page):
    """Each heading on the hosts page, with what it says of every host under it, by name."""
    found = {}
    for part in page.split("<h2>")[1:]:
        title, _, body = part.partition("</h2>")
        found[title] = {
            name: " ".join(re.sub(r"<[^>]*>", " ", rest).split())
            for name, rest in re.findall(r"<strong>(.*?)\.example\.com</strong>(.*?)</li>", body, re.DOTALL)
        }
    return found


NEVER = "No successful Novare deploy yet"
NOON = datetime(2026, 1, 5, 12, 0).timestamp()


@pytest.fixture
def timed(settings):
    """A queue that isn't paused, whose clock is the first item of the list beside it."""
    now = [NOON]
    queue = Queue(settings.queue_file, clock=lambda: now[0])
    queue.set_paused(False)
    return queue, now


def deploy(queue, now, commit, *runs, exit_code=0, minutes=1):
    """Plan these runs and finish the next one."""
    queue.add_merge(commit * 40, list(runs))
    run = queue.start_next()
    now[0] += minutes * 60
    queue.finish(run.id, exit_code)
    return run


def test_a_host_shows_when_its_last_successful_run_finished(timed, visit):
    queue, now = timed
    deploy(queue, now, "a", planned("web", "a"), minutes=5)
    deploy(queue, now, "b", planned("web", "a"), minutes=5)
    page = visit("/hosts")
    assert hosts(page) == {"All hosts": {"web": "Deployed 2026-01-05 12:10 run #2 · bbbbbbbbbbbb"}}
    assert '<a href="/runs/2">run #2</a>' in page
    assert "last successful Novare deploy" in page
    assert 'http-equiv="refresh" content="10"' in page


def test_each_host_of_a_run_gets_it(timed, visit):
    queue, now = timed
    both = Run("playbooks/app.yml", ("one.example.com", "two.example.com"), ())
    deploy(queue, now, "a", PlannedRun(both, "base" * 10, ()))
    assert hosts(visit("/hosts"))["All hosts"] == dict.fromkeys(
        ("one", "two"), "Deployed 2026-01-05 12:01 run #1 · aaaaaaaaaaaa"
    )


@pytest.mark.parametrize("end", ["failed", "skipped", "replaced"])
def test_a_run_that_does_not_succeed_leaves_the_last_success(timed, visit, end):
    queue, now = timed
    deploy(queue, now, "a", planned("web", "a"))
    if end == "failed":
        deploy(queue, now, "b", planned("web", "a"), exit_code=2)
    else:
        queue.add_merge("b" * 40, [planned("web", "a", policy="ask")])
        if end == "skipped":
            queue.skip(2)
        else:
            queue.add_merge("c" * 40, [planned("web", "a", policy="ask")])
    [shown] = [text for group in hosts(visit("/hosts")).values() for text in group.values()]
    assert shown.endswith("Deployed 2026-01-05 12:01 run #1 · aaaaaaaaaaaa")


def test_a_retried_run_that_finishes_last_is_the_last_success(timed, visit):
    """It carries an older commit than the newer merge's run, and it's what the host has now."""
    queue, now = timed
    queue.add_merge("a" * 40, [planned("web", "a")])
    queue.start_next()
    queue.add_merge("b" * 40, [planned("web", "a")])  # Run 2 is queued while run 1 runs
    queue.finish(1, 2)
    queue.retry(1)  # Run 3, which waits for run 2
    for number in (2, 3):
        now[0] += 60
        assert queue.start_next().id == number
        queue.finish(number, 0)
    assert "run #3 · aaaaaaaaaaaa" in hosts(visit("/hosts"))["All hosts"]["web"]


def test_a_host_never_deployed_says_so_after_the_first_start_and_other_merges(queue, visit):
    queue.set_first_commit("a" * 40, ["web.example.com", "db.example.com"])
    queue.add_merge("b" * 40, [], unchanged_hosts=["web.example.com", "db.example.com"])
    page = visit("/hosts")
    assert hosts(page) == {"All hosts": {"db": NEVER, "web": NEVER}}


def test_a_host_that_left_the_inventory_stays(timed, visit):
    queue, now = timed
    queue.set_first_commit("a" * 40, ["gone.example.com"])
    deploy(queue, now, "b", planned("web", "a"))
    queue.add_merge("c" * 40, [], unchanged_hosts=["web.example.com"])
    assert list(hosts(visit("/hosts"))["All hosts"]) == ["gone", "web"]


def test_hosts_that_need_you_come_first(busy, queue, visit):
    queue.set_first_commit("d" * 40, ["Zulu.example.com", "able.example.com"])
    page = visit("/hosts")
    found = hosts(page)
    assert list(found) == ["2 hosts need you", "Other hosts"]
    # Approval first, then failed. The rest go by name, whatever its case.
    assert list(found["2 hosts need you"]) == ["dns", "wiki"]
    assert list(found["Other hosts"]) == ["able", "blog", "first", "mail", "mon", "old", "second", "Zulu"]
    assert found["2 hosts need you"]["dns"].startswith(f"Run #{busy['dns'].id} needs your approval")
    assert re.fullmatch(
        rf"Run #{busy['failed'].id} failed at \d\d:\d\d {NEVER}", found["2 hosts need you"]["wiki"]
    )
    others = found["Other hosts"]
    assert others["mon"].startswith(f"Run #{busy['running'].id} is running")
    assert others["blog"].startswith(f"Run #{busy['blog'].id} is held")
    assert others["first"].startswith(f"Run #{busy['first'].id} is next in line")
    assert others["second"].startswith(f"Run #{busy['second'].id} is ready")
    assert others["mail"].startswith("Deployed ") and others["old"] == NEVER
    found = re.findall(r'<li class="host (\w+)">.*?<strong>(\w+)\.', page, re.DOTALL)
    states = {name: state for state, name in found}
    assert (states["dns"], states["wiki"], states["mon"]) == ("waiting", "failed", "running")
    assert (states["blog"], states["first"], states["mail"], states["old"]) == (
        "held",
        "ready",
        "done",
        "never",
    )


def test_a_host_in_two_unfinished_runs_shows_both_and_counts_once(queue, visit):
    queue.add_merge("a" * 40, [planned("web", "a")])
    queue.start_next()
    queue.add_merge("b" * 40, [planned("web", "a", policy="ask")])
    found = hosts(visit("/hosts"))
    assert list(found) == ["1 host needs you"]
    assert found["1 host needs you"]["web"].startswith("Run #2 needs your approval Run #1 is running")


def test_a_row_shows_its_most_urgent_run_first(queue, visit):
    def row():
        body = visit("/hosts")
        [(state, runs)] = re.findall(
            r'<li class="host (\w+)">(?:(?!</li>).)*?<strong>web\.(.*?)</li>', body, re.DOTALL
        )
        return state, re.findall(r"Run #(\d+)</a> ([\w ]+)", runs)

    # Run 3 has the same playbook as db's failed run, so it's held and web's other run goes first
    queue.add_merge("a" * 40, [planned("db", "a")])
    queue.start_next()
    queue.finish(1, 2)
    queue.add_merge("b" * 40, [planned("web", "b"), planned("web", "a")])
    assert row() == ("ready", [("2", "is next in line"), ("3", "is held")])
    queue.start_next()
    queue.add_merge("c" * 40, [planned("web", "c")])  # Run 4 replaces run 3
    assert row() == ("running", [("2", "is running"), ("4", "is next in line")])


def test_the_hosts_page_does_not_read_what_only_planning_needs(queue):
    queue.add_merge("a" * 40, [planned("web", "a", policy="ask")])
    queue.skip(1)
    assert queue.snapshot().skipped
    assert queue.deploys()[0].skipped == {}


def test_a_failed_run_from_another_day_is_dated(timed, visit):
    queue, now = timed
    deploy(queue, now, "a", planned("web", "a"), exit_code=2)
    assert "Run #1 failed 2026-01-05 12:01" in hosts(visit("/hosts"))["1 host needs you"]["web"]


def test_only_the_hosts_page_is_marked_as_current(queue, visit):
    queue.add_merge("a" * 40, [planned("web", "a")])
    assert '<a href="/hosts" aria-current="page">' in visit("/hosts")
    assert '<a href="/" aria-current="page">' in visit("/")
    assert '<a href="/" aria-current="true">' in visit("/runs/1")
