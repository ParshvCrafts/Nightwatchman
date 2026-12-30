import pytest
from patches import BAD, GOOD, NAME, NEW_TEST, PAGE, TESTS

from nightwatchman import gates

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
            return gates.sandbox.Result(1, "FAILED tests/test_page.py::test_flaky - x\n1 failed, 5 passed")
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
