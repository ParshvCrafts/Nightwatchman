import pytest
from patches import BAD, GOOD, NAME, NEW_TEST, PAGE, TESTS

from nightwatchman import config, gates
from nightwatchman import git as g
from nightwatchman.runners import runner

MESSAGE = "ZeroDivisionError: division by zero"


def judge(shop, files, test=NAME, message=MESSAGE, main=None):
    head = shop.commit(files)
    return gates.judge(shop.w.repo, shop.main(), head, test, message, shop.cfg, main or gates.Baseline(passing=5))


def test_the_good_fix_passes_every_check(shop, local):
    v = judge(shop, GOOD)
    assert v.ok, v.why
    assert [c.name for c in v.checks] == ["scope", "tests", "secrets", "red", "green", "suite"]


@pytest.mark.parametrize("name", BAD)
def test_a_bad_fix_is_refused_by_the_right_check(shop, local, name):
    files, test, check = BAD[name]
    v = judge(shop, files, test)
    assert not v.ok
    assert v.checks[-1].name == check, v.why


def test_a_fix_for_a_name_error_can_be_reproduced(shop, local):
    """The bug itself may be the kind of error that usually means `the test could not run`."""
    broken = PAGE.replace("def render(teas):", "def footer():\n    import shop.legal\n    return shop.legal.TEXT\n\n\ndef render(teas):")
    shop.push_main({"shop/page.py": broken})
    fix = {"shop/page.py": broken.replace("import shop.legal\n    return shop.legal.TEXT", "return 'Tea shop'"),
           "tests/test_page.py": TESTS + "\n\ndef test_footer():\n    from shop.page import footer\n    assert footer() == 'Tea shop'\n"}
    test = "tests/test_page.py::test_footer"
    assert judge(shop, fix, test, "ModuleNotFoundError: No module named 'shop.legal'").ok
    assert judge(shop, fix, test, "ValueError: something else").checks[-1].name == "red"


def test_a_test_that_is_red_on_main_is_not_blamed_on_the_fix(shop, local):
    red = TESTS + "\n\ndef test_old_and_broken():\n    assert False\n"
    shop.push_main({"tests/test_page.py": red})
    main = gates.baseline(shop.w.repo, shop.main(), shop.cfg)
    assert main.red == ["tests/test_page.py::test_old_and_broken"] and main.passing == 5 and not main.problem
    v = judge(shop, {**GOOD, "tests/test_page.py": red + NEW_TEST}, main=main)
    assert v.ok and v.already_red == main.red


def test_fewer_tests_than_on_main_is_refused(shop, local):
    v = judge(shop, GOOD, main=gates.Baseline(passing=50))
    assert v.checks[-1].name == "suite" and "fewer tests" in v.why


def test_a_flaky_test_is_run_again_and_reported(shop, local, monkeypatch):
    real, runs = gates.run_tests, []

    def once_red(cfg, tree, argv, replace=None):
        runs.append(argv)
        res = real(cfg, tree, argv, replace)
        if "-rfE" in argv and sum("-rfE" in a for a in runs) == 1:
            return gates.sandbox.Result(1, "short test summary info\nFAILED tests/test_page.py::test_flaky - x\n1 failed, 5 passed")
        return res
    monkeypatch.setattr(gates, "run_tests", once_red)
    v = judge(shop, GOOD)
    assert v.ok and v.flaky == ["tests/test_page.py::test_flaky"]


@pytest.mark.parametrize("output, code", [("5 failed", 1), ("no tests ran", 5), ("ModuleNotFoundError: x\n1 error", 2)])
def test_a_suite_that_cannot_run_on_main_is_a_setup_problem(shop, monkeypatch, output, code):
    shop.commit({"a.txt": "x"})                             # makes the trusted clone
    monkeypatch.setattr(gates, "run_tests", lambda *a: gates.sandbox.Result(code, output))
    assert gates.baseline(shop.w.repo, shop.main(), shop.cfg).problem


@pytest.mark.parametrize("path", ["shop/.claude.json", "tests/.pytest.ini", "tests/pytest.toml", "shop/AGENTS.override.md", "shop/opencode.json",
                                  "tests/sitecustomize.py", "tests/ConfTest.py", ".github/workflows/ci.yml", "shop/../deploy.sh"])
def test_files_that_configure_tests_or_agents_are_protected(shop, path):
    assert gates.protected(path, shop.cfg)


def test_a_test_that_was_red_before_is_not_a_new_test(shop, local):
    shop.push_main({"tests/test_page.py": TESTS + NEW_TEST})
    main = gates.baseline(shop.w.repo, shop.main(), shop.cfg)
    fix = {k: v for k, v in GOOD.items() if not k.startswith("tests/")}
    assert judge(shop, fix, main=main).checks[-1].name == "red"
    assert judge(shop, {**fix, "tests/test_page.py": TESTS + NEW_TEST + "\n# touched\n"}, main=main).checks[-1].name == "red"


def test_the_agents_own_key_is_found_whatever_it_looks_like(shop, local, monkeypatch):
    monkeypatch.setenv("SHOP_KEY", "plain-looking-words")
    shop.cfg.agent.env = ["SHOP_KEY"]
    v = judge(shop, {**GOOD, "shop/page.py": GOOD["shop/page.py"] + "\nX = 'plain-looking-words'\n"})
    assert v.checks[-1].name == "secrets" and not v.ok


def test_what_a_test_prints_cannot_act_on_your_terminal(shop, local):
    v = judge(shop, {**GOOD, "tests/test_page.py": TESTS + "\n\ndef test_t():\n    print('\\x1b]0;x\\x07\\x1b[2J')\n    assert average([]) == 1\n"},
              "tests/test_page.py::test_t")
    assert not v.ok and "\x1b" not in v.why


# ---- found by the second independent review ------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["shop/poetry.lock", "shop/uv.lock", "shop/yarn.lock", "shop/pnpm-lock.yaml", "shop/Pipfile", "shop/go.mod",
                                  "shop/Gemfile", "shop/environment.yml", "shop/Jenkinsfile", "shop/app.Dockerfile", "shop/constraints.txt", "shop/requirements-dev.in", "shop/Dockerfile.prod",
                                  "shop/compose.yaml", "shop/docker-compose.dev.yml", "shop/AGENTS.md"])
def test_files_that_choose_dependencies_or_drive_ci_are_protected(shop, path):
    assert gates.protected(path, shop.cfg)


@pytest.mark.parametrize("path, stray", [
    ("src/test_a.py", True), ("src/a_test.py", True), ("src/a.test.ts", True), ("src/test/a.js", True), ("src/test.mjs", True), ("src/tests.py", True),
    ("src/latest.py", False), ("src/contest.js", False), ("src/testing.py", False), ("src/attest/a.js", False)])
def test_what_a_runner_would_pick_up_as_a_test(path, stray):
    assert bool(gates.LOOKS_LIKE_TEST.search(path)) is stray


def test_an_import_in_an_old_test_file_may_grow(shop, local):
    grown = TESTS.replace("import pytest\n", "import pytest, json\n")
    assert grown != TESTS
    assert judge(shop, {**GOOD, "tests/test_page.py": grown + NEW_TEST}).ok


def test_what_the_program_logs_is_not_the_name_of_a_failed_test(shop, local):
    pay = "import logging\n\n\ndef charge():\n    logging.getLogger('shop').error('card declined')\n    return False\n"
    shop.push_main({"shop/pay.py": pay, "tests/test_pay.py": "from shop.pay import charge\n\n\ndef test_charge():\n    assert charge()\n"})
    main = gates.baseline(shop.w.repo, g.refresh(shop.w.repo, shop.cfg.repo.url, "main"), shop.cfg)
    v = judge(shop, {**GOOD, "shop/pay.py": "import os\n" + pay}, main=main)        # the logged line number moves
    assert v.ok and v.already_red == ["tests/test_pay.py::test_charge"], v.why


def test_a_test_that_fails_now_and_then_is_not_excused(shop, monkeypatch):
    runs = iter(["FAILED tests/a.py::one - x\nFAILED tests/a.py::two - x\n2 failed, 3 passed", "FAILED tests/a.py::two - x\n1 failed, 4 passed"])
    main = g.refresh(shop.w.repo, shop.cfg.repo.url, "main")
    monkeypatch.setattr(gates, "run_tests", lambda *a: gates.sandbox.Result(1, "short test summary info\n" + next(runs)))
    assert gates.baseline(shop.w.repo, main, shop.cfg).red == ["tests/a.py::two"]


def test_a_broken_case_of_a_parametrised_test_is_not_confused_with_its_neighbour():
    out = "short test summary info\nFAILED tests/a.py::t[f - red] - assert x[1] == 2\nFAILED tests/a.py::t[f - green]\nERROR tests/b.py - boom\n"
    assert runner(config.Tests()).failed_tests(out) == {"tests/a.py::t[f - red]", "tests/a.py::t[f - green]", "tests/b.py"}


def test_tests_that_a_project_leaves_out_of_its_archives_still_run(shop, local):
    shop.push_main({".gitattributes": "/tests export-ignore\n"})
    assert gates.baseline(shop.w.repo, g.refresh(shop.w.repo, shop.cfg.repo.url, "main"), shop.cfg).passing == 5


def test_a_node_test_that_cannot_load_shows_nothing(shop, monkeypatch):
    shop.cfg.tests.runner = "node"
    monkeypatch.setattr(gates, "run_tests", lambda *a: gates.sandbox.Result(1, "Error [ERR_MODULE_NOT_FOUND]: x\n# fail 1\n"))
    v = judge(shop, {"tests/a.test.js": "import './missing.js'\n"}, "tests/a.test.js::a")
    assert v.checks[-1].name == "red" and "could not run" in v.why


@pytest.mark.parametrize("path", ["shop/agents.py", "shop/constraints.py", "shop/dockerfile_parser.py", "shop/requirements.py", "shop/compose.py"])
def test_ordinary_source_files_stay_editable(shop, path):
    assert not gates.protected(path, shop.cfg)


OLD = b"import a\nX = 1\n\n@mark\nclass TestK:\n    y = 2\n    def test_m(self):\n        assert a\n\ndef test_f():\n    assert X\n"


@pytest.mark.parametrize("change, says", [
    (lambda s: s + b"\ndef test_new():\n    assert 1\n", ""),
    (lambda s: s.replace(b"import a", b"import a, b") + b"\nY = 2\n\nclass TestNew:\n    pass\n", ""),
    (lambda s: s.replace(b"    y = 2\n", b"    y = 2\n    def test_n(self):\n        assert 1\n"), ""),
    (lambda s: s.replace(b"@mark", b"@mark\n@skip('flaky')"), "changes the class TestK"),
    (lambda s: s.replace(b"        assert a", b"        return\n        assert a"), "changes test_m"),
    (lambda s: s + b"\ndel test_f\n", "not a test: del test_f"),
    (lambda s: s + b"\nTestK.test_m = None\n", "not a test"),
    (lambda s: s + b"\npytestmark = skip\n", "not a test"),
    (lambda s: s + b"\nX = 0\n", "defines X again"),
    (lambda s: s + b"\nfrom b import c as test_f\n", "defines test_f again"),
    (lambda s: s + b"\nif 1:\n    test_f = 0\n", "not a test"),
    (lambda s: s + b"\ndef (\n", "no longer be read")])
def test_an_old_test_file_may_only_grow(change, says):
    got = gates._touched(OLD, change(OLD))
    assert says in got if says else got == ""


@pytest.mark.parametrize("line, refused", [("  return;", True), ("  t.skip();", True), ("  const more = 1;", False)])
def test_an_old_node_test_is_not_switched_off(shop, line, refused):
    old = "test('a', (t) => {\n  assert.ok(1);\n});\n"
    shop.push_main({"tests/a.test.js": old})
    head = shop.commit({"tests/a.test.js": old.replace("  assert", line + "\n  assert")})
    shop.cfg.tests.runner = "node"
    assert bool(gates.examine(shop.w.repo, shop.main(), head, shop.cfg).test_problems) is refused


def test_one_flaky_failure_on_main_does_not_stop_the_work(shop, monkeypatch):
    main = g.refresh(shop.w.repo, shop.cfg.repo.url, "main")
    runs = iter([(1, "short test summary info\nFAILED tests/a.py::one\n1 failed, 4 passed"), (0, "5 passed")])
    monkeypatch.setattr(gates, "run_tests", lambda *a: gates.sandbox.Result(*next(runs)))
    b = gates.baseline(shop.w.repo, main, shop.cfg)
    assert (b.problem, b.red, b.passing) == ("", [], 5)
