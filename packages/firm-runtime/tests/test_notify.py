import subprocess
import sys

import pytest

from firm_runtime.errors import FirmError
from firm_runtime.notify import OwnerNotifier, script, validate_owner
from firm_runtime.runtime import Runtime
from firm_runtime.store import OWNER, Store


def notifier(**kwargs):
    now = [0.0]
    posted = []
    sender = OwnerNotifier(runner=posted.append, clock=lambda: now[0], **kwargs)
    return sender, posted, now


def test_text_becomes_one_escaped_applescript_line():
    line = script('Say "hi"', 'a\\b "quoted"\nnext\tline')
    assert line == (
        'display notification "a\\\\b \\"quoted\\" next line" with title "Say \\"hi\\""'
    )
    assert len(script("t", "x" * 1000)) < 260


def test_one_notification_per_key_per_ten_minutes():
    sender, posted, now = notifier(platform="darwin")
    assert sender.notify_owner("T", "one", key=("e1", "mail"))
    assert not sender.notify_owner("T", "two", key=("e1", "mail"))
    assert sender.notify_owner("T", "other kind", key=("e1", "request"))
    assert sender.notify_owner("T", "other role", key=("e2", "mail"))
    now[0] += 600
    assert sender.notify_owner("T", "later", key=("e1", "mail"))
    assert [argv[:2] for argv in posted] == [["osascript", "-e"]] * 4


def test_nothing_is_posted_off_macos_or_when_the_owner_turned_it_off():
    sender, posted, _ = notifier(platform="linux")
    assert not sender.notify_owner("T", "B", key=("e1", "mail"))
    sender, posted, _ = notifier(platform="darwin")
    assert not sender.notify_owner("T", "B", key=("e1", "mail"), enabled=False)
    assert posted == []


def test_a_failing_runner_never_raises():
    def broken(argv):
        raise OSError("no osascript")

    sender = OwnerNotifier(runner=broken, platform="darwin")
    assert sender.notify_owner("T", "B", key=("e1", "mail")) is False


def test_a_failed_post_does_not_start_the_quiet_period():
    attempts = []

    def flaky(argv):
        attempts.append(argv)
        if len(attempts) == 1:
            raise OSError("busy")

    sender = OwnerNotifier(runner=flaky, clock=lambda: 0.0, platform="darwin")
    assert sender.notify_owner("T", "B", key=("e1", "mail")) is False
    assert sender.notify_owner("T", "B", key=("e1", "mail")) is True
    assert not sender.notify_owner("T", "B", key=("e1", "mail"))
    assert len(attempts) == 2


def test_finished_notifier_processes_are_reaped_without_waiting():
    children = []

    def launch(argv):
        child = subprocess.Popen(
            [sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        children.append(child)
        return child

    sender = OwnerNotifier(runner=launch, platform="darwin")
    assert sender.notify_owner("T", "B", key=("e1", "mail"))
    assert sender._children == children
    children[0].wait(timeout=10)
    assert sender.notify_owner("T", "B", key=("e2", "mail"))
    assert children[0] not in sender._children
    children[1].wait(timeout=10)
    sender._reap()
    assert sender._children == []


def test_a_rolled_back_message_posts_no_banner(tmp_path):
    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    runtime.lifecycle.initialize(
        "test",
        "Build",
        {"max_active": 1, "staffing": False, "founder_profile": "d", "profiles": {"d": {}}},
    )
    posted = []
    runtime.messaging.notifier = OwnerNotifier(runner=posted.append, platform="darwin")
    with pytest.raises(RuntimeError, match="abandon"):
        with runtime.store.transaction() as db:
            runtime.messaging.notice(db, [OWNER], "Body", subject="Undone")
            assert posted == []
            raise RuntimeError("abandon")
    assert posted == []
    with runtime.store.transaction() as db:
        runtime.messaging.notice(db, [OWNER], "Body", subject="Kept")
        assert posted == []
    (argv,) = posted
    assert "Kept" in argv[2]


@pytest.mark.parametrize(
    "owner", [{"notifications": "no"}, {"notifications": True, "email": "x"}, "off"]
)
def test_owner_settings_are_validated(owner):
    with pytest.raises(FirmError):
        validate_owner({"owner": owner})
    validate_owner({"owner": {"notifications": False}})
    validate_owner({})
