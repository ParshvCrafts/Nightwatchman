"""What happens around a fix: retries, outages, merging, watching and undoing. The agent is a function here."""
import json
import sys
from datetime import timedelta

import pytest
from patches import BAD, GOOD, NAME, PAGE

from nightwatchman import agent, cli, gates, sandbox, ship
from nightwatchman import git as g
from nightwatchman.engine import Busy, Lock
from nightwatchman.store import now

CAUSE = "it divides by the number of reviews, which is zero"


@pytest.fixture
def play(shop, local, monkeypatch):
    """play(files or exception or Report, review=...) sets what the agent answers next."""
    calls = {"fix": [], "review": 0}

    def set_agent(answer, test=NAME, review=(True, [])):
        def fix(cfg, repo, inc, base):
            calls["fix"].append(dict(inc))
            if isinstance(answer, Exception):
                raise answer
            if isinstance(answer, agent.Report):
                return answer, ""
            return agent.Report("fixed", CAUSE, "Show new teas", test), shop.commit(answer, base=base)

        def look(*a):
            calls["review"] += 1
            if isinstance(review, Exception):
                raise review
            return review
        monkeypatch.setattr(agent, "fix", fix)
        monkeypatch.setattr(agent, "review", look)
    set_agent.calls = calls
    set_agent(GOOD)
    return set_agent


def again(shop):
    """Another tick, with every waiting time over."""
    for i in shop.w.store.all():
        shop.w.store.update(i["id"], next_try_at=None)
    shop.w.store.set_meta("agent_down_until", "")
    shop.w.tick()


def auto(shop, **ship_settings):
    shop.cfg.ship.mode = "auto"
    out = shop.folder / "deployed.txt"
    script = shop.folder / "deploy.py"
    script.write_text(f"import os\nopen({str(out)!r}, 'a').write(os.environ['NIGHTWATCHMAN_SHA'] + '\\n')\n")
    shop.cfg.ship.deploy = f'"{sys.executable}" "{script}"'
    for k, v in ship_settings.items():
        setattr(shop.cfg.ship, k, v)
    return lambda: out.read_text().split() if out.exists() else []


# ---- pull request mode --------------------------------------------------------------------------------------------
def test_a_good_fix_becomes_a_branch_and_main_stays_as_it_was(shop, play):
    before = shop.main()
    shop.crash()
    shop.w.tick()
    inc = shop.incident()
    assert inc["status"] == "pr_open" and inc["branch"] == "nightwatchman/1-zerodivisionerror-division-by-zero"
    assert "or 0" in shop.read("shop/page.py", inc["branch"]) and shop.main() == before
    assert len(shop.told) == 1
    assert "0.0 of 5" not in ship.body(inc) and "the new test fails on today's code" in ship.body(inc)


def test_a_merged_branch_is_watched_and_done_only_after_the_log_moved_on(shop, play):
    shop.crash()
    shop.w.tick()
    shop.git_merge = shop.incident()["fix_sha"]
    from nightwatchman import git as g
    g.git(shop.bare, "update-ref", "refs/heads/main", shop.git_merge)
    shop.w.tick()
    assert shop.incident()["status"] == "watching"
    shop.w.store.update(1, shipped_at=(now() - timedelta(hours=30)).isoformat())
    shop.w.store.set_meta("active:shop", (now() - timedelta(hours=40)).isoformat())
    shop.w.tick()
    assert shop.incident()["status"] == "watching"         # a silent log proves nothing
    shop.w.store.set_meta("active:shop", now().isoformat())
    shop.w.tick()
    assert shop.incident()["status"] == "done"


def test_text_in_a_pull_request_does_nothing_there():
    inc = {"id": 1, "count": 1, "source": "shop", "message": "bad `id` | <img src=x> #12",
           "report": {"cause": "ask @octocat\n\n# Heading [x](https://evil.example)", "test": "t", "checks": [{"name": "red", "ok": True, "detail": "a | b"}]}}
    text = ship.body(inc)
    assert "> `bad 'id' \\| <img src=x> #12`" in text and "> `ask @octocat # Heading [x](https://evil.example)`" in text
    assert "| red | `a \\| b` |" in text


# ---- refusals -----------------------------------------------------------------------------------------------------
def test_a_refused_fix_is_retried_with_the_reason_and_then_handed_over(shop, play):
    files, test, _ = BAD["it breaks something else"]
    play(files, test)
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "open" and shop.told == []
    again(shop)
    assert "test_a_review_without_stars_is_an_error" in play.calls["fix"][1]["feedback"]
    again(shop)
    again(shop)
    assert len(play.calls["fix"]) == 3 and shop.incident()["status"] == "needs_human"
    assert len(shop.told) == 1 and (shop.w.state / "patches" / "1.patch").exists()
    assert play.calls["review"] == 0


def test_a_rejected_review_blocks_a_fix_that_passes_every_test(shop, play):
    play(GOOD, review=(False, ["new teas should not be ranked"]))
    shop.crash()
    shop.w.tick()
    inc = shop.incident()
    assert inc["status"] == "open" and "should not be ranked" in inc["feedback"]


def test_the_review_can_be_turned_off_and_the_pull_request_says_so(shop, play):
    shop.cfg.review.when = "never"
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "pr_open" and play.calls["review"] == 0
    assert "not reviewed" in ship.body(shop.incident())


@pytest.mark.parametrize("status, ends", [("not_a_bug", "dormant"), ("needs_human", "needs_human"), ("cannot_fix", "open")])
def test_other_answers(shop, play, status, ends):
    play(agent.Report(status, "the supplier's API was down", "", ""))
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == ends


# ---- outages are not the incident's fault -------------------------------------------------------------------------
@pytest.mark.parametrize("where", ["fix", "review"])
def test_an_agent_that_is_down_costs_no_attempt_and_is_reported_once_a_day(shop, play, where):
    down = agent.AgentDown("quota used up")
    play(down) if where == "fix" else play(GOOD, review=down)
    shop.crash()
    for _ in range(5):
        again(shop)
    assert shop.incident()["attempts"] == 0 and len(shop.told) == 1
    assert shop.incident()["status"] == {"fix": "open", "review": "in_review"}[where]
    play(GOOD)
    again(shop)
    assert shop.incident()["status"] == "pr_open"


def test_a_checked_fix_waits_for_its_reviewer_instead_of_being_written_again(shop, play):
    play(GOOD, review=agent.AgentDown("quota used up"))
    shop.crash()
    again(shop)
    again(shop)
    assert shop.incident()["status"] == "in_review" and len(play.calls["fix"]) == 1
    fix = shop.incident()["fix_sha"]
    play(GOOD)
    again(shop)
    assert shop.incident()["status"] == "pr_open" and shop.incident()["fix_sha"] == fix and len(play.calls["fix"]) == 1


def test_checks_that_cannot_run_start_no_agent(shop, play, monkeypatch):
    monkeypatch.setattr(gates, "run_tests", lambda *a: gates.sandbox.Result(4, "no such option: --browser"))
    shop.crash()
    again(shop)
    again(shop)
    assert play.calls["fix"] == [] and shop.incident()["attempts"] == 0
    assert len(shop.told) == 1 and "cannot test any fix" in shop.told[0]


def test_the_daily_limit_leaves_room_for_a_review(shop, play):
    shop.cfg.limits.agent_runs_per_day = 1
    shop.crash()
    shop.w.tick()
    assert play.calls["fix"] == []


def test_pause_reads_but_does_not_act(shop, play):
    shop.w.store.set_meta("paused", "yes")
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "open" and play.calls["fix"] == []


def test_only_one_run_at_a_time(shop):
    with Lock(shop.w.state / "lock"), pytest.raises(Busy):
        shop.w.tick()


# ---- auto mode ----------------------------------------------------------------------------------------------------
def test_auto_ships_exactly_the_checked_commit_and_watches(shop, play):
    deployed = auto(shop)
    shop.crash()
    shop.w.tick()
    inc = shop.incident()
    assert inc["status"] == "watching" and shop.main() == inc["fix_sha"] and deployed() == [inc["fix_sha"]]


def test_errors_logged_while_the_fix_was_being_made_are_not_a_recurrence(shop, play, monkeypatch):
    auto(shop, grace_s=1)
    real = agent.fix

    def slow(*a):
        shop.crash()                                       # the old code is still running
        return real(*a)
    monkeypatch.setattr(agent, "fix", slow)
    shop.crash()
    shop.w.tick()
    shop.w.store.update(1, shipped_at=(now() - timedelta(seconds=5)).isoformat())
    shop.w.tick()
    assert shop.incident()["status"] == "watching"


def test_a_recurrence_undoes_exactly_the_fix_and_keeps_later_work(shop, play):
    deployed = auto(shop, grace_s=1)
    shop.crash()
    shop.w.tick()
    fix = shop.main()
    shop.push_main({"shop/legal.py": "TEXT = 'later work'\n"})
    shop.w.store.update(1, shipped_at=(now() - timedelta(minutes=5)).isoformat())
    shop.crash()
    shop.w.tick()
    assert shop.read("shop/page.py") == PAGE and "later work" in shop.read("shop/legal.py")
    assert deployed() == [fix, shop.main()] and shop.incident()["status"] == "needs_human"
    assert "undid the fix" in shop.told[-1]


def test_main_moves_before_the_merge_so_the_fix_is_checked_again_on_the_new_main(shop, play, monkeypatch):
    auto(shop)
    shop.w.store.set_meta("paused", "no")
    real = ship.merge

    def late(cfg, store, repo, inc, tell, rejudge):
        shop.push_main({"shop/legal.py": "TEXT = 'later work'\n"})
        monkeypatch.setattr(ship, "merge", real)
        return real(cfg, store, repo, inc, tell, rejudge)
    monkeypatch.setattr(ship, "merge", late)
    shop.crash()
    shop.w.tick()
    assert "or 0" in shop.read("shop/page.py") and "later work" in shop.read("shop/legal.py")
    assert sum(e["event"] == "checks" for e in shop.w.store.events(1)) == 2


def test_main_changes_the_same_lines_so_the_fix_is_written_again(shop, play, monkeypatch):
    auto(shop)
    real = ship.merge

    def late(*a):
        shop.push_main({"shop/page.py": PAGE.replace('average(tea["reviews"]), rev', 'average(tea["reviews"]) * 1, rev')})
        monkeypatch.setattr(ship, "merge", real)
        return real(*a)
    monkeypatch.setattr(ship, "merge", late)
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "open" and "* 1" in shop.read("shop/page.py")


def test_auto_mode_falls_back_to_a_branch_when_main_is_already_red(shop, play):
    auto(shop)
    from patches import NEW_TEST, TESTS
    red = TESTS + "\n\ndef test_old_and_broken():\n    assert False\n"
    shop.push_main({"tests/test_page.py": red})
    play({**GOOD, "tests/test_page.py": red + NEW_TEST})
    before = shop.main()
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "pr_open" and shop.main() == before


def test_a_failed_deploy_says_so(shop, play):
    auto(shop, deploy="exit 3")
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "needs_human" and "not live" in shop.told[-1]


def test_a_run_killed_between_merge_and_deploy_is_finished(shop, play, monkeypatch):
    deployed = auto(shop)

    def die(*a):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(ship, "deploy", die)
        shop.crash()
        with pytest.raises(KeyboardInterrupt):
            shop.w.tick()
    assert shop.incident()["status"] == "shipping"
    shop.w.tick()
    assert shop.incident()["status"] == "watching" and deployed() == [shop.main()]


def test_a_run_killed_while_the_agent_worked_goes_back_in_the_queue(shop, play):
    play(KeyboardInterrupt())
    monkey = KeyboardInterrupt
    shop.crash()
    import nightwatchman.agent as a

    def die(*_):
        raise monkey
    a.fix = die
    with pytest.raises(KeyboardInterrupt):
        shop.w.tick()
    play(GOOD)
    shop.w.tick()
    assert shop.incident()["status"] == "pr_open"


def test_the_trail_is_complete(shop, play):
    shop.crash()
    shop.w.tick()
    events = [e["event"] for e in shop.w.store.events(1)]
    assert events == ["seen", "status:working", "agent_started", "agent_answered", "checks", "status:in_review", "agent_started",
                      "agent_answered", "status:pr_open"]
    assert json.dumps(shop.w.store.events(1))


def test_a_fix_that_could_not_be_delivered_is_not_reviewed_twice(shop, play, monkeypatch):
    play(GOOD)
    real = ship.open_pr
    def fail(*a):
        raise ship.ShipError("the network is down")
    monkeypatch.setattr(ship, "open_pr", fail)
    shop.crash()
    again(shop)
    assert shop.incident()["status"] == "in_review" and shop.incident()["attempts"] == 0
    monkeypatch.setattr(ship, "open_pr", real)
    again(shop)
    inc = shop.incident()
    assert inc["status"] == "pr_open" and play.calls["review"] == 1
    assert [c["name"] for c in inc["report"]["checks"]].count("review") == 1


def test_a_failed_pass_does_not_end_the_watch(monkeypatch, tmp_path, capsys):
    passes, told = [], []

    class Fake:
        def tick(self):
            passes.append(1)
            if len(passes) == 1:
                raise sandbox.SandboxError("docker is not running")
            raise KeyboardInterrupt

        def tell_daily(self, key, text):
            told.append(text)
    monkeypatch.setattr(cli.config, "load", lambda p: None)
    monkeypatch.setattr(cli, "Watchman", lambda cfg: Fake())
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    assert cli.main(["run", "--every", "5"]) == 130
    assert len(passes) == 2 and "docker is not running" in told[0]


# ---- found by an independent review -------------------------------------------------------------------------------
@pytest.mark.parametrize("answer", [b'{"status":"cannot_fix","cause":"\\ud800"}', b'{"a":' + b"[" * 40000 + b"]" * 40000 + b"}"])
def test_an_answer_made_to_break_the_program_costs_attempts_like_any_other(shop, local, monkeypatch, answer):
    runs = []
    monkeypatch.setattr(sandbox, "run", lambda *a, **k: (runs.append(1), sandbox.Result(0, "", {"report.json": answer}))[1])
    shop.crash()
    for _ in range(6):
        again(shop)
    assert len(runs) == 3 and shop.incident()["status"] == "needs_human"


def test_a_mistake_in_this_program_does_not_send_an_incident_round_for_ever(shop, play):
    play(TypeError("a bug of ours"))
    shop.crash()
    for _ in range(6):
        again(shop)
    assert len(play.calls["fix"]) == 3 and shop.incident()["status"] == "needs_human"


def test_an_agent_that_keeps_crashing_on_one_incident_does_not_block_the_others(shop, play):
    shop.cfg.limits.agent_runs_per_day = 100
    play(agent.AgentCrashed("exit 1"))
    shop.crash()
    shop.crash()
    with open(shop.log, "a") as f:
        f.write("ERROR a second, rarer bug\n")
    for _ in range(4):
        again(shop)
    assert {i["id"] for i in play.calls["fix"]} == {1, 2}
    for _ in range(15):
        again(shop)
    assert [i["status"] for i in shop.w.store.all()] == ["needs_human"] * 2 and len(play.calls["fix"]) == 18


def test_crashes_count_against_the_daily_limit_and_outages_do_not(shop, play):
    shop.cfg.limits.agent_runs_per_day = 2
    play(agent.AgentCrashed("exit 1"))
    shop.crash()
    for _ in range(5):
        again(shop)
    assert len(play.calls["fix"]) == 1                      # one is left, and a fix needs two


def test_the_old_versions_last_words_do_not_undo_the_fix(shop, play):
    auto(shop)                                             # the default grace period, and a pass every five minutes
    shop.crash()
    shop.w.tick()
    five = (now() - timedelta(minutes=5)).isoformat()
    shop.w.store.update(1, shipped_at=five)
    shop.w.store.set_meta("read_ok:shop", five)
    shop.crash()                                           # written some time in those five minutes; nobody knows when
    shop.w.tick()
    assert shop.incident()["status"] == "watching"
    shop.crash()                                           # and this one certainly after them
    shop.w.tick()
    assert shop.incident()["status"] == "needs_human"


def test_a_push_that_arrived_but_lost_its_answer_is_finished(shop, play, monkeypatch):
    deployed, real = auto(shop), g.net

    def net(repo, *a, **k):
        out = real(repo, *a, **k)
        if a[0] == "push":
            raise g.GitError("the remote end hung up unexpectedly")
        return out
    monkeypatch.setattr(g, "net", net)
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "watching" and deployed() == [shop.main()]


def test_an_error_after_the_push_is_never_forgotten(shop, play, monkeypatch):
    auto(shop)

    def broken(*a):
        raise g.GitError("checkout failed")
    monkeypatch.setattr(ship, "deploy", broken)
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "needs_human" and "not live" in shop.told[-1]


def test_a_pull_request_that_cannot_be_looked_up_does_not_stop_an_undo(shop, play, monkeypatch):
    auto(shop, grace_s=1)
    shop.crash()
    shop.w.tick()
    shop.w.store.record("other", "shop", "other", "e", now())
    shop.w.store.set(2, "pr_open", pr_url="https://github.com/o/r/pull/1")

    def gone(*a, **k):
        raise ship.ShipError("could not resolve to a PullRequest")
    monkeypatch.setattr(ship, "gh", gone)
    shop.w.store.update(1, shipped_at=(now() - timedelta(minutes=5)).isoformat())
    shop.crash()
    shop.w.tick()
    assert shop.read("shop/page.py") == PAGE and any("undid the fix" in t for t in shop.told)


def test_a_fix_that_turns_flaky_on_the_new_main_goes_to_a_person(shop, play, monkeypatch):
    deployed, real, real_run, runs = auto(shop), ship.merge, gates.run_tests, []

    def late(*a):
        shop.push_main({"shop/legal.py": "TEXT = 'x'\n"})

        def flaky(cfg, tree, argv, replace=None):
            runs.append("-rfE" in argv)
            if runs[-1] and sum(runs) == 2:                # the first one is the new main itself
                return sandbox.Result(1, "FAILED tests/test_page.py::test_flaky - x\n1 failed, 5 passed")
            return real_run(cfg, tree, argv, replace)
        monkeypatch.setattr(gates, "run_tests", flaky)
        monkeypatch.setattr(ship, "merge", real)
        return real(*a)
    monkeypatch.setattr(ship, "merge", late)
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "pr_open" and deployed() == []


def test_a_squash_merge_is_noticed_without_github(shop, play):
    shop.crash()
    shop.w.tick()
    shop.push_main({"shop/legal.py": "TEXT = 'x'\n"})
    squashed = shop.commit(GOOD, message="squashed (#1)")
    g.git(shop.bare, "update-ref", "refs/heads/main", squashed)
    shop.w.tick()
    assert shop.incident()["status"] == "watching" and shop.incident()["shipped_sha"] == squashed


def test_ignoring_an_incident_while_the_agent_works_is_respected(shop, play, monkeypatch):
    real = agent.fix

    def slow(*a):
        shop.w.store.set(1, "ignored", "you ignored it")
        return real(*a)
    monkeypatch.setattr(agent, "fix", slow)
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "ignored"


def test_an_incident_you_filed_by_hand_can_be_done(shop, play):
    shop.w.store.record("r", "report", "the total is wrong", "e", now())
    shop.w.tick()
    g.git(shop.bare, "update-ref", "refs/heads/main", shop.incident()["fix_sha"])
    shop.w.tick()
    shop.w.store.update(1, shipped_at=(now() - timedelta(days=2)).isoformat())
    shop.w.tick()
    assert shop.incident()["status"] == "done"


def test_an_agents_words_carry_no_key_and_do_nothing_on_github(shop, local, monkeypatch):
    monkeypatch.setenv("SHOP_KEY", "plain-looking-words")
    shop.cfg.agent.env = ["SHOP_KEY"]
    head, base = shop.commit(GOOD), g.refresh(shop.w.repo, shop.cfg.repo.url, "main")
    bundle = shop.folder / "f.bundle"
    g.git(shop.w.repo, "update-ref", "HEAD", head)
    g.git(shop.w.repo, "bundle", "create", "-q", str(bundle), "HEAD", "^" + base)
    said = {"status": "fixed", "cause": "plain-looking-words sk-ant-api03-" + "Ab1" * 20 + " ![x](https://evil.example/p.png) fixes GH-1",
            "summary": "Fixes #7, GH-8 and https://github.com/o/r/issues/9 for @octocat plain-looking-words", "test": NAME}
    monkeypatch.setattr(sandbox, "run", lambda *a, **k: sandbox.Result(0, "", {"report.json": json.dumps(said).encode(), "fix.bundle": bundle.read_bytes()}))
    monkeypatch.setattr(agent, "review", lambda *a: (True, []))
    shop.crash()
    shop.w.tick()
    text = ship.body(shop.incident())
    title = g.git(shop.w.repo, "show", "-s", "--format=%s", shop.incident()["fix_sha"])
    assert shop.incident()["status"] == "pr_open"
    assert "Ab1Ab1" not in text + title and "plain-looking" not in text + title
    assert not any(x in title for x in ("#", "@", "GH-", "://"))
    assert all("`" in ln for ln in text.split("\n") if "evil.example" in ln)
