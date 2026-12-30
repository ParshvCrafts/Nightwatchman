"""What happens around a fix: retries, outages, merging, watching and undoing. The agent is a function here."""
import json
import sys
from datetime import timedelta

import pytest
from patches import BAD, GOOD, NAME, PAGE

from nightwatchman import agent, cli, gates, sandbox, ship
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


def test_what_the_agent_writes_cannot_mention_people_or_close_issues(shop, play):
    shop.crash()
    shop.w.tick()
    inc = shop.incident()
    inc["report"]["cause"] = "Fixes #12, thanks @octocat <img src=x> `x`"
    text = ship.body(inc)
    assert "#12" not in text and "@octocat" not in text and "<img" not in text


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


def test_small_fixes_can_skip_the_review_and_larger_ones_cannot(shop, play):
    shop.cfg.review.when = "larger"
    shop.crash()
    shop.w.tick()
    assert shop.incident()["status"] == "pr_open" and play.calls["review"] == 0
    assert "not reviewed" in shop.incident()["report"]["checks"][-1]["detail"]
    shop.w.store.set(1, "open")
    play({**GOOD, "shop/page.py": "import os\n" + GOOD["shop/page.py"]})
    shop.w.tick()
    assert play.calls["review"] == 1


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
    assert events == ["seen", "status:working", "agent_answered", "checks", "status:in_review", "agent_answered", "status:pr_open"]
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
