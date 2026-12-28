"""Run all repository tests away from the developer's active bot and accounts."""
import contextlib
import logging
import os
from pathlib import Path

import pytest

from testing_sandbox import cleanup_leaked_servers, install_guards, is_sandbox, run_isolated, snapshot_servers


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config):
    if not is_sandbox(Path(__file__).resolve().parent):
        capture = config.pluginmanager.get_plugin("capturemanager")
        if capture is not None:
            capture.suspend_global_capture(in_=True)
        return run_isolated(config.invocation_params.args, config.invocation_params.dir)
    return None


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if is_sandbox(Path(__file__).resolve().parent):
        install_guards()
    else:
        raise pytest.UsageError("Tests must be bootstrapped into the disposable qqbot checkout.")


@pytest.fixture(scope="module", autouse=True)
def cleanup_module_servers():
    install_guards()
    baseline = snapshot_servers()
    yield
    cleanup_leaked_servers(baseline)


@pytest.fixture(autouse=True)
def require_offline_test(request):
    state = install_guards()
    count = state["blocked_count"]
    baseline = snapshot_servers()
    prev_qqbot_home = os.environ.get("QQBOT_HOME")
    try:
        yield
    finally:
        if prev_qqbot_home is None:
            os.environ.pop("QQBOT_HOME", None)
        else:
            os.environ["QQBOT_HOME"] = prev_qqbot_home
        for lname in list(logging.Logger.manager.loggerDict):
            if lname == "botpy" or lname.startswith("botpy."):
                lg = logging.getLogger(lname)
                for handler in list(lg.handlers):
                    if isinstance(handler, logging.FileHandler):
                        lg.removeHandler(handler)
                        with contextlib.suppress(Exception):
                            handler.close()
        cleanup_leaked_servers(baseline)
    if request.node.path.name != "test_test_isolation.py" and state["blocked_count"] > count:
        pytest.fail("Test attempted live access; replace its external dependency with a fixture: "
                    + str(state["blocked"][count:]))

