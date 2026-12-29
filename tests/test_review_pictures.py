"""moshpit's own pictures in the review step (flow/review_pictures.py): when they are taken, from what, and what the
reviewer is told. The browser is replaced by `flow.take_pictures`, the seam FlowService hands to the step."""

import asyncio
import threading

import pytest

from moshpit import stops
from moshpit.flow import evidence, picture_store, start_queue
from moshpit.flow.pictures import Shot, Taken
from tests import command_store
from tests.fakes import init_msg, result_msg, text_msg
from tests.flow_env import GOOD_ADD, commit_in, role_of, run_git, tools_of
from tests.test_task_evidence import NOT_RUN

URL = "http://127.0.0.1:{port}/"
SAID = {"scenarios": [NOT_RUN], "pages": ["/", "/login"]}


class Camera:
    def __init__(self, reason=None, old_packages=False, error=None):
        self.asked, self.reason, self.old, self.error = [], reason, old_packages, error

    def __call__(self, repo, **kw):
        self.asked.append(kw)
        if self.error:
            raise self.error
        shots = [] if self.reason else [Shot(p, p, "phone", b"png") for p in kw["pages"]]
        return Taken(kw["commit"], shots, self.reason, self.old)


def set_up(f, camera, *, url=True, start=True, evidence=True):
    path = f.repo / ".moshpit" / "project.yaml"
    path.write_text(path.read_text() + ("task_evidence: true\n" if evidence else "")
                    + (f'mobile_check: {{url: "{URL}"}}\n' if url else ""))
    run_git(f.repo, "commit", "-q", "-am", "evidence and a url")
    with f.c.app.state.flow.conn() as c:
        if start:
            command_store.set_command(c, "mobile_start", "serve {port}")
        command_store.set_command(c, "setup", "true")
        c.commit()
    f.c.app.state.flow.take_pictures = camera


def build(f, *, ui=True, said=SAID, review=True):
    """A builder's done and the review that follows: the task id and the reviewer's start message."""
    prompts, built = [], []

    async def behavior(client, text):
        if role_of(client) != "backend-dev":
            async for m in f.script.behavior(client, text):
                yield m
            return
        yield init_msg()
        commit_in(client.options.cwd, {"add.py": GOOD_ADD + "# again\n" * len(built)})
        built.append(1)
        await tools_of(client).done("implemented", [], None, said)
        yield text_msg("turn over")
        yield result_msg()

    async def reviewer(client, text, tools):
        prompts.append(text)
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = f.plan_and_approve_specs()[0]
    if ui:
        with f.c.app.state.flow.conn() as c:
            c.execute("UPDATE task SET owns = ? WHERE id = ?", ('["ui", "add.py"]', tid))
            c.commit()
    f.sdk.behavior = behavior
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.c.app.state.flow.auto_review = review
    f.ok(f.post("/build/dispatch"))
    if not review:
        f.until(lambda: f.task(tid)["status"] == "review", "the builder is done", 60)
        return tid, ""
    f.until(lambda: prompts, "the review", 60)
    return tid, prompts[0]


def back_in_review(f, tid):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
        c.commit()


def kept(f, tid):
    return picture_store.record(f.c.app.state.runs.data_dir, "demo", tid)


def test_pictures_are_taken_of_the_commit_under_review_and_kept(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera)
        tid, prompt = build(f)
        (asked,) = camera.asked
        head = run_git(f.repo, "rev-parse", f.task(tid)["branch"])
        with f.c.app.state.flow.conn() as c:
            base = c.execute("SELECT base_commit FROM task WHERE id = ?", (tid,)).fetchone()[0]
        assert (asked["commit"], asked["base"], asked["pages"]) == (head, base, ["/", "/login"])
        assert (asked["command"], asked["setup"], asked["url"]) == (["serve", "{port}"], ["true"], URL)
        assert str(f.c.app.state.runs.data_dir) in [str(p) for p in asked["app_hide"]]
        assert kept(f, tid)["commit"] == head and len(kept(f, tid)["shots"]) == 2
        assert "moshpit took 2 pictures of this commit. They are not copied to you." in prompt
        assert "A picture in the repository is not from moshpit." in prompt


def test_the_reviewer_is_told_why_there_is_no_picture_and_whose_packages_ran(build_api):
    client, f = build_api()
    with client:
        set_up(f, Camera(reason="/login: the page did not load", old_packages=True))
        _, prompt = build(f)
        assert 'moshpit has no pictures of this commit: "/login: the page did not load".' in prompt
        assert "The packages are from main, not from this branch." in prompt


@pytest.mark.parametrize("given, reason", [
    ({"start": False}, "no start command is accepted"),
    ({"url": False}, "the project file names no mobile_check url"),
], ids=["no-start-command", "no-url"])
def test_without_what_it_takes_nothing_runs_and_the_reason_is_kept(build_api, given, reason):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera, **given)
        tid, prompt = build(f)
        assert camera.asked == [] and kept(f, tid)["reason"] == reason and reason in prompt


@pytest.mark.parametrize("given, built", [({"evidence": False}, {}), ({}, {"ui": False})],
                         ids=["switched-off", "not-a-ui-task"])
def test_no_picture_of_other_work(build_api, given, built):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera, **given)
        tid, prompt = build(f, **built)
        assert camera.asked == [] and kept(f, tid) is None and "moshpit took" not in prompt


def test_evidence_switched_off_after_the_report_takes_no_more_pictures(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera)
        tid, _ = build(f)
        path = f.repo / ".moshpit" / "project.yaml"
        path.write_text(path.read_text().replace("task_evidence: true\n", "task_evidence: false\n"))
        run_git(f.repo, "commit", "-q", "-am", "evidence off")
        picture_store.save(f.c.app.state.runs.data_dir, "demo", tid, Taken("0" * 40), "2026-01-01")  # of another commit
        again(f, tid)
        assert len(camera.asked) == 1


def test_a_setup_command_that_waits_for_a_person_is_the_reason(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera)
        tid, _ = build(f)
        flow = f.c.app.state.flow
        picture_store.save(f.c.app.state.runs.data_dir, "demo", tid, Taken("0" * 40), "2026-01-01")  # of another commit
        with flow.conn() as c:
            command_store.clear(c, "setup")
            command_store.offer_setting(c, "setup", ["true"])
        back_in_review(f, tid)
        f.c.portal.call(flow.picture_task, "demo", tid)
        assert len(camera.asked) == 1 and "is not accepted yet" in kept(f, tid)["reason"]


def test_a_start_command_that_waits_for_a_person_is_not_run(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera, start=False)
        with f.c.app.state.flow.conn() as c:
            command_store.offer_setting(c, "mobile_start", ["serve", "{port}"])
            c.commit()
        tid, _ = build(f)
        assert camera.asked == [] and "is not accepted yet" in kept(f, tid)["reason"]


def test_a_refusal_does_not_keep_the_same_commit_from_being_pictured_later(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera, start=False)
        tid, _ = build(f)
        flow = f.c.app.state.flow
        with flow.conn() as c:
            command_store.set_command(c, "mobile_start", "serve {port}")
        back_in_review(f, tid)
        f.c.portal.call(flow.picture_task, "demo", tid)
        assert len(camera.asked) == 1 and len(kept(f, tid)["shots"]) == 2


def again(f, tid):
    """A new review start's picture step of the same task."""
    back_in_review(f, tid)
    f.c.portal.call(f.c.app.state.flow.picture_task, "demo", tid)


def test_pictures_of_the_same_inputs_are_not_taken_twice(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera)
        tid, _ = build(f)
        again(f, tid)
        assert len(camera.asked) == 1


@pytest.mark.parametrize("changed", ["setup", "start", "pages", "failed"])
def test_the_same_commit_is_pictured_again_when_an_input_changed_or_no_picture_came(build_api, changed):
    client, f = build_api()
    with client:
        camera = Camera(reason="the setup command failed" if changed == "failed" else None)
        set_up(f, camera)
        tid, _ = build(f)
        with f.c.app.state.flow.conn() as c:
            if changed == "setup":
                command_store.set_command(c, "setup", "true again")
            elif changed == "start":
                command_store.set_command(c, "mobile_start", "serve2 {port}")
            elif changed == "pages":
                c.execute("UPDATE run_event SET payload = json_set(payload, '$.evidence.pages', json('[\"/new\"]'))"
                          " WHERE json_extract(payload, '$.event') = 'done'")
            c.commit()
        again(f, tid)
        assert len(camera.asked) == 2


def test_a_camera_that_does_not_end_does_not_keep_the_review_from_starting(build_api):
    client, f = build_api()
    with client:
        end, stops_seen = threading.Event(), []

        def endless(repo, **kw):
            stops_seen.append(kw["stop"])
            assert end.wait(60)
            return Taken(kw["commit"])

        set_up(f, endless)
        f.c.app.state.flow.picture_limit = 0.5
        try:
            _, prompt = build(f)
            assert "moshpit has no pictures of this commit." in prompt
            assert stops_seen[0].wait(10)  # the camera is told to end
        finally:
            end.set()


def test_a_queued_review_that_waits_for_pictures_holds_up_no_other_start(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera)
        go, inside = threading.Event(), threading.Event()

        def slow(repo, **kw):
            inside.set()
            assert go.wait(30)
            return camera(repo, **kw)

        flow = f.c.app.state.flow
        flow.take_pictures = slow
        tid, _ = build(f, review=False)
        f.until(lambda: not flow.inflight, "the build step is over")
        with flow.conn() as c:
            start_queue.enqueue(c, "demo", tid, "review", "reviewer", {})
            c.commit()
        try:
            f.c.portal.call(flow.drain_start_queue)  # returns while the camera is still busy
            assert inside.wait(20) and f.sql("SELECT 1 FROM start_queue WHERE task_id = ?", tid)
        finally:
            go.set()
        f.until(lambda: not f.sql("SELECT 1 FROM start_queue WHERE task_id = ?", tid), "the queued review started")
        assert len(camera.asked) == 1


@pytest.mark.parametrize("stop", ["all", "task"])
def test_a_stop_during_the_pictures_reaches_the_camera(build_api, stop):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera)
        tid, _ = build(f)
        flow = f.c.app.state.flow
        f.until(lambda: f.sql("SELECT 1 FROM review"), "the first review")
        seen = []

        def waits(repo, **kw):
            with flow.conn() as c:
                if stop == "all":
                    stops.stop(c, "demo", stops.PROJECT)
                else:
                    stops.stop_work(c, "demo", tid)
                c.commit()
            seen.append(kw["stop"].wait(20))
            return Taken(kw["commit"], reason="stopped")

        flow.take_pictures = waits
        picture_store.save(f.c.app.state.runs.data_dir, "demo", tid, Taken("0" * 40), "2026-01-01")
        again(f, tid)
        assert seen == [True]


def test_a_persons_own_start_of_a_stopped_task_takes_pictures(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera)
        tid, _ = build(f)
        flow = f.c.app.state.flow
        f.until(lambda: f.sql("SELECT 1 FROM review"), "the first review")
        picture_store.save(f.c.app.state.runs.data_dir, "demo", tid, Taken("0" * 40), "2026-01-01")
        back_in_review(f, tid)
        with flow.conn() as c:
            stops.stop_work(c, "demo", tid)
            c.commit()

        async def by_person():
            with stops.by_person():
                await flow.picture_task("demo", tid)

        f.c.portal.call(by_person)
        assert len(camera.asked) == 2


def test_nothing_is_run_after_a_persons_stop(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera)
        tid, _ = build(f)
        flow = f.c.app.state.flow
        picture_store.save(f.c.app.state.runs.data_dir, "demo", tid, Taken("0" * 40), "2026-01-01")
        back_in_review(f, tid)
        assert f.c.post("/v1/stop-all").status_code == 200
        f.c.portal.call(flow.picture_task, "demo", tid)
        assert len(camera.asked) == 1


@pytest.mark.parametrize("case", ["not in review", "no report to take pages from"])
def test_a_task_with_nothing_to_picture_is_left_alone(build_api, case):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera)
        tid, _ = build(f)
        picture_store.save(f.c.app.state.runs.data_dir, "demo", tid, Taken("0" * 40), "2026-01-01")  # of another commit
        f.until(lambda: f.sql("SELECT 1 FROM review"), "the review")
        with f.c.app.state.flow.conn() as c:
            if case == "not in review":
                c.execute("UPDATE task SET status = 'building' WHERE id = ?", (tid,))
            else:
                c.execute("UPDATE task SET status = 'review' WHERE id = ?", (tid,))
                c.execute("DELETE FROM run_event WHERE json_extract(payload, '$.event') = 'done'")
            c.commit()
        f.c.portal.call(f.c.app.state.flow.picture_task, "demo", tid)
        assert len(camera.asked) == 1 and kept(f, tid)["commit"] == "0" * 40


def test_a_failure_of_the_pictures_does_not_stop_the_review(build_api):
    client, f = build_api()
    with client:
        set_up(f, Camera(error=OSError("disk full")))
        _, prompt = build(f)
        assert "moshpit has no pictures of this commit." in prompt


def test_two_starts_at_once_take_the_pictures_once(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        set_up(f, camera)
        tid, _ = build(f)
        flow = f.c.app.state.flow
        data = f.c.app.state.runs.data_dir
        picture_store.save(data, "demo", tid, Taken("0" * 40), "2026-01-01")  # of an older commit
        inside, go = threading.Event(), threading.Event()

        def slow(repo, **kw):
            inside.set()
            assert go.wait(20)
            return camera(repo, **kw)

        flow.take_pictures = slow
        back_in_review(f, tid)

        async def twice():
            first = asyncio.create_task(flow.picture_task("demo", tid))
            assert await asyncio.to_thread(inside.wait, 20)
            second = asyncio.create_task(flow.picture_task("demo", tid))
            await asyncio.sleep(0)
            go.set()
            await asyncio.gather(first, second)

        f.c.portal.call(twice)
        assert len(camera.asked) == 2  # the build's, and one for the two


def queue_review(f, tid):
    with f.c.app.state.flow.conn() as c:
        start_queue.enqueue(c, "demo", tid, "review", "reviewer", {})
        c.commit()


def queued(f, tid):
    return f.sql("SELECT 1 FROM start_queue WHERE task_id = ?", tid)


def not_built_on(build_api_pair, camera):
    """A task in review that no reviewer was started on."""
    client, f = build_api_pair
    set_up(f, camera)
    tid, _ = build(f, review=False)
    f.until(lambda: not f.c.app.state.flow.inflight, "the build step is over")
    return f, tid


class Held:
    """A camera that stays inside its first call until let go."""

    def __init__(self, camera):
        self.camera, self.inside, self.go, self.stops = camera, threading.Event(), threading.Event(), []

    def __call__(self, repo, **kw):
        self.stops.append(kw["stop"])
        if len(self.stops) == 1:
            self.inside.set()
            assert self.go.wait(60)
        return self.camera(repo, **kw)


def test_a_kill_during_the_pictures_of_a_persons_review_start_starts_no_reviewer(build_api):
    client, f = build_api()
    with client:
        f, tid = not_built_on((client, f), Camera())
        flow = f.c.app.state.flow
        camera = Camera()

        def killed_meanwhile(repo, **kw):
            assert f.c.post("/v1/stop-all").status_code == 200
            return camera(repo, **kw)

        flow.take_pictures = killed_meanwhile
        answer = f.post(f"/tasks/{tid}/review/start")
        assert answer.status_code == 409 and answer.json()["error"]["code"] == stops.STOPPED, answer.text
        assert not f.sql("SELECT 1 FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                         " WHERE r.task_id = ? AND a.role_id = 'reviewer'", tid)


def test_the_later_rounds_of_a_queued_review_are_pictured_too(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        f, tid = not_built_on((client, f), camera)
        rounds = []

        async def reviewer(client_, text, tools):
            rounds.append(text)
            finding = {"severity": "blocking", "file": "add.py", "line": 1, "text": "again"}
            await tools.review_report("changes" if len(rounds) == 1 else "approve", "s",
                                      [finding] if len(rounds) == 1 else [])

        f.script.on["reviewer"] = reviewer
        f.c.app.state.flow.auto_review = True
        queue_review(f, tid)
        f.c.portal.call(f.c.app.state.flow.drain_start_queue)
        f.until(lambda: len(rounds) == 2, "the second review", 60)
        first, second = [a["commit"] for a in camera.asked]
        assert first != second and "moshpit took 2 pictures of this commit" in rounds[1]


def test_a_queued_review_whose_pictures_failed_starts_without_a_second_try(build_api):
    client, f = build_api()
    with client:
        camera = Camera(reason="the setup command failed")
        f, tid = not_built_on((client, f), camera)
        queue_review(f, tid)
        f.c.portal.call(f.c.app.state.flow.drain_start_queue)
        f.until(lambda: not queued(f, tid), "the queued review started")
        assert len(camera.asked) == 1


def test_a_waiter_that_ends_after_the_start_leaves_nothing_for_the_next_queued_review(build_api):
    client, f = build_api()
    with client:
        camera = Camera(reason="the setup command failed")
        f, tid = not_built_on((client, f), camera)
        flow = f.c.app.state.flow
        held = Held(camera)
        flow.take_pictures, flow.picture_limit = held, 1
        queue_review(f, tid)
        try:
            f.c.portal.call(flow.drain_start_queue)
            assert held.inside.wait(20)
            flow.picture_limit = 60
            f.c.portal.call(flow.drain_start_queue)  # a second waiter, which outlasts the first
            f.until(lambda: not queued(f, tid), "the queued review started")
        finally:
            held.go.set()
        f.until(lambda: not flow.background and not flow.inflight, "the flow is at rest", 60)
        with flow.conn() as c:
            c.execute("DELETE FROM review")
            c.commit()
        back_in_review(f, tid)
        queue_review(f, tid)
        f.c.portal.call(flow.drain_start_queue)
        f.until(lambda: not queued(f, tid), "the next queued review started")
        assert len(camera.asked) == 2


@pytest.mark.parametrize("why", ["new commit", "told to stop"])
def test_who_asks_while_a_run_that_is_of_no_use_ends_gets_a_run_of_their_own(build_api, why):
    client, f = build_api()
    with client:
        camera = Camera()
        f, tid = not_built_on((client, f), camera)
        flow = f.c.app.state.flow
        held = Held(camera)
        flow.take_pictures = held
        branch = f.task(tid)["branch"]

        async def two():
            flow.picture_limit = 0.3 if why == "told to stop" else 60
            first = asyncio.create_task(flow.picture_task("demo", tid))
            assert await asyncio.to_thread(held.inside.wait, 20)
            if why == "told to stop":
                await first
                flow.picture_limit = 60
            else:
                more = run_git(f.repo, "commit-tree", f"{branch}^{{tree}}", "-p", branch, "-m", "more").strip()
                run_git(f.repo, "update-ref", f"refs/heads/{branch}", more)
            second = asyncio.create_task(flow.picture_task("demo", tid))
            await asyncio.wait({second}, timeout=3)
            assert held.stops[0].is_set()  # the run of no use is told to end
            assert not camera.asked  # none starts before the one before it has ended
            held.go.set()
            await asyncio.gather(first, second)

        f.c.portal.call(two)
        assert len(camera.asked) == 2 and kept(f, tid)["commit"] == run_git(f.repo, "rev-parse", branch).strip()
        assert kept(f, tid)["shots"]


def test_a_server_stop_ends_the_pictures_and_starts_none(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        f, tid = not_built_on((client, f), camera)
        flow = f.c.app.state.flow
        held = Held(camera)
        flow.take_pictures = held

        async def stop_meanwhile():
            waiting = asyncio.create_task(flow.picture_task("demo", tid))
            assert await asyncio.to_thread(held.inside.wait, 20)
            await flow.stop_pushes()
            told = held.stops[0].is_set()
            held.go.set()
            await waiting
            await flow.picture_task("demo", tid)
            return told

        assert f.c.portal.call(stop_meanwhile) is True
        assert len(camera.asked) == 1


def test_a_run_that_was_cut_short_is_taken_again(build_api):
    client, f = build_api()
    with client:
        camera = Camera()
        f, tid = not_built_on((client, f), camera)
        flow = f.c.app.state.flow

        def cut(repo, **kw):
            kw["stop"].set()
            return camera(repo, **kw)

        flow.take_pictures = cut
        f.c.portal.call(flow.picture_task, "demo", tid)
        assert kept(f, tid)["shots"]
        f.c.portal.call(flow.picture_task, "demo", tid)
        assert len(camera.asked) == 2


def test_a_new_stop_during_a_persons_own_start_reaches_the_camera(build_api):
    client, f = build_api()
    with client:
        f, tid = not_built_on((client, f), Camera())
        flow = f.c.app.state.flow
        seen = []

        def stop_the_task():
            with flow.conn() as c:
                stops.stop_work(c, "demo", tid)
                c.commit()

        def waits(repo, **kw):
            stop_the_task()  # a later one than the person started against
            seen.append(kw["stop"].wait(20))
            return Taken(kw["commit"], reason="stopped")

        flow.take_pictures = waits
        stop_the_task()
        with flow.conn() as c:  # stops are dated to the second: this one is an old one
            c.execute("UPDATE stop_work SET stopped_at = '2020-01-01T00:00:00+00:00'")
            c.commit()

        async def by_person():
            with stops.by_person():
                await flow.picture_task("demo", tid)

        f.c.portal.call(by_person)
        assert seen == [True]


@pytest.mark.parametrize("record", [None, {"commit": "0" * 40, "shots": [{}], "reason": None}], ids=["none", "older-commit"])
def test_pictures_of_another_commit_are_not_counted(record):
    said = evidence.pictures_line(record, "a" * 40)
    assert said == "This task changes the UI: moshpit has no pictures of this commit."
