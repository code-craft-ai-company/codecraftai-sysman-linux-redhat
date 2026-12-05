# Tests for UserManager and GroupManager.

from dataclasses import dataclass, field
from typing import Callable, Optional

from ccai import testbase

from ccai.sysman.linux.redhat.featurebase import is_atomic_write_command
from ccai.sysman.linux.redhat.runners.models import RunResult
from ccai.sysman.linux.redhat.usergroupmanagement import (
    ActionStatus,
    GroupManager,
    GroupSpec,
    PasswordAgeSpec,
    UserGroupManagerConfig,
    UserManager,
    UserModSpec,
    UserNotFoundError,
    UserSpec,
)


@dataclass
class _MockRunner:
    """
        Stub runner that replays predefined results and records every call.
    """

    results: dict = field(default_factory=dict)
    default_result: Optional[RunResult] = None
    calls: list = field(default_factory=list)

    def run(
        self,
        args: list[str],
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict[str, str]] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
        stdin: Optional[str] = None,
    ) -> RunResult:
        self.calls.append({
            "args": list(args),
            "elevated": elevated,
            "stdin": stdin,
        })
        key = tuple(args)
        if key in self.results:
            return self.results[key]
        if self.default_result is not None:
            return self.default_result
        default = RunResult(
            exit_code=0, stdout="", stderr="", command=list(args)
        )
        return default

    def add_aspect(self, aspect) -> None:
        return

    def remove_aspect(self, aspect) -> None:
        return

    def get_metrics(self):
        return None


def _user_row(name: str, *, uid: int = 1000, home: str = "/home/joe") -> RunResult:
    """
        Build a getent passwd RunResult for a single user.
    """
    stdout = "{}:x:{}:1000:Joe User:{}:/bin/bash\n".format(name, uid, home)
    result = RunResult(
        exit_code=0, stdout=stdout, stderr="", command=["getent"],
    )
    return result


def _absent() -> RunResult:
    """
        Build a getent RunResult signalling absence (exit 2).
    """
    return RunResult(exit_code=2, stdout="", stderr="", command=["getent"])


def _group_row(name: str, *, gid: int = 2000, members: str = "") -> RunResult:
    """
        Build a getent group RunResult for a single group.
    """
    stdout = "{}:x:{}:{}\n".format(name, gid, members)
    result = RunResult(
        exit_code=0, stdout=stdout, stderr="", command=["getent"],
    )
    return result


def test_user_query_returns_info_when_present():
    """
        query() parses getent passwd output into a UserInfo record.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "joe")] = _user_row("joe")
    runner.results[("passwd", "-S", "joe")] = RunResult(
        exit_code=0, stdout="joe P 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    um = UserManager(runner, UserGroupManagerConfig())
    info = um.query("joe")
    testbase.assert_true(info is not None)
    testbase.assert_equal(info.username, "joe")
    testbase.assert_equal(info.uid, 1000)
    testbase.assert_false(info.locked)
    return


def test_user_query_returns_none_when_absent():
    """
        query() returns None when getent passwd exits non-zero.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "ghost")] = _absent()
    um = UserManager(runner, UserGroupManagerConfig())
    testbase.assert_equal(um.query("ghost"), None)
    return


def test_user_create_when_absent():
    """
        create() dispatches useradd with the configured options.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "alice")] = _absent()
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.create(UserSpec(username="alice", uid=1500, shell="/bin/bash"))
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    write_call = runner.calls[-1]
    testbase.assert_equal(
        write_call["args"],
        ["useradd", "-u", "1500", "-s", "/bin/bash", "alice"],
    )
    testbase.assert_true(write_call["elevated"])
    return


def test_user_create_skipped_when_present():
    """
        create() returns SKIPPED when the user already exists.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "alice")] = _user_row("alice")
    runner.results[("passwd", "-S", "alice")] = RunResult(
        exit_code=0, stdout="alice P 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    um = UserManager(runner, UserGroupManagerConfig())
    result = um.create(UserSpec(username="alice"))
    testbase.assert_equal(result.status, ActionStatus.SKIPPED)
    return


def test_user_delete_when_present():
    """
        delete() dispatches userdel including -r when remove_home is set.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "alice")] = _user_row("alice")
    runner.results[("passwd", "-S", "alice")] = RunResult(
        exit_code=0, stdout="alice P 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.delete("alice", remove_home=True)
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    testbase.assert_equal(runner.calls[-1]["args"], ["userdel", "-r", "alice"])
    return


def test_user_delete_skipped_when_absent():
    """
        delete() on an absent user returns SKIPPED.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "ghost")] = _absent()
    um = UserManager(runner, UserGroupManagerConfig())
    result = um.delete("ghost")
    testbase.assert_equal(result.status, ActionStatus.SKIPPED)
    return


def test_user_modify_requires_existing_user():
    """
        modify() raises UserNotFoundError when the user is absent.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "ghost")] = _absent()
    um = UserManager(runner, UserGroupManagerConfig())
    raised = False
    try:
        um.modify("ghost", UserModSpec(shell="/bin/zsh"))
    except UserNotFoundError:
        raised = True
    testbase.assert_true(raised)
    return


def test_user_modify_dispatches_usermod():
    """
        modify() dispatches usermod with the specified fields.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "joe")] = _user_row("joe")
    runner.results[("passwd", "-S", "joe")] = RunResult(
        exit_code=0, stdout="joe P 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    um.modify("joe", UserModSpec(shell="/bin/zsh"))
    testbase.assert_equal(
        runner.calls[-1]["args"], ["usermod", "-s", "/bin/zsh", "joe"]
    )
    return


def test_user_add_to_group_skipped_when_already_member():
    """
        add_to_group() returns SKIPPED when the user is already a member.
    """
    runner = _MockRunner()
    runner.results[("getent", "group", "wheel")] = _group_row(
        "wheel", members="root,joe",
    )
    um = UserManager(runner, UserGroupManagerConfig())
    result = um.add_to_group("joe", "wheel")
    testbase.assert_equal(result.status, ActionStatus.SKIPPED)
    return


def test_user_add_to_group_dispatches_usermod():
    """
        add_to_group() dispatches ``usermod -aG`` when the user is absent.
    """
    runner = _MockRunner()
    runner.results[("getent", "group", "wheel")] = _group_row("wheel")
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.add_to_group("joe", "wheel")
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    testbase.assert_equal(
        runner.calls[-1]["args"], ["usermod", "-aG", "wheel", "joe"]
    )
    return


def test_user_remove_from_group_skipped_when_not_member():
    """
        remove_from_group() returns SKIPPED when the user is not a member.
    """
    runner = _MockRunner()
    runner.results[("getent", "group", "wheel")] = _group_row("wheel")
    um = UserManager(runner, UserGroupManagerConfig())
    result = um.remove_from_group("joe", "wheel")
    testbase.assert_equal(result.status, ActionStatus.SKIPPED)
    return


def test_user_lock_and_unlock():
    """
        lock() and unlock() honour the current locked state.
    """
    runner = _MockRunner()
    runner.results[("passwd", "-S", "joe")] = RunResult(
        exit_code=0, stdout="joe P 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.lock("joe")
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    testbase.assert_equal(runner.calls[-1]["args"], ["usermod", "-L", "joe"])

    # Flip the state to locked and call unlock.
    runner.results[("passwd", "-S", "joe")] = RunResult(
        exit_code=0, stdout="joe L 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    result = um.unlock("joe")
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    testbase.assert_equal(runner.calls[-1]["args"], ["usermod", "-U", "joe"])
    return


def test_user_set_password_age_dispatches_chage():
    """
        set_password_age() emits chage with the configured flags.
    """
    runner = _MockRunner()
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.set_password_age(
        "joe",
        PasswordAgeSpec(max_days=90, min_days=7, expiry_date="2030-01-01"),
    )
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    testbase.assert_equal(
        runner.calls[-1]["args"],
        ["chage", "-M", "90", "-m", "7", "-E", "2030-01-01", "joe"],
    )
    return


def test_user_add_ssh_key_skipped_when_present():
    """
        add_ssh_key() returns SKIPPED when the key is already authorised.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "joe")] = _user_row("joe")
    runner.results[("passwd", "-S", "joe")] = RunResult(
        exit_code=0, stdout="joe P 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    runner.results[("cat", "/home/joe/.ssh/authorized_keys")] = RunResult(
        exit_code=0,
        stdout="ssh-rsa AAA some-key\n",
        stderr="",
        command=["cat"],
    )
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.add_ssh_key("joe", "ssh-rsa AAA some-key")
    testbase.assert_equal(result.status, ActionStatus.SKIPPED)
    return


def test_user_add_ssh_key_writes_keys_file():
    """
        add_ssh_key() writes a new authorized_keys via tee with stdin payload.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "joe")] = _user_row("joe")
    runner.results[("passwd", "-S", "joe")] = RunResult(
        exit_code=0, stdout="joe P 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    runner.results[("cat", "/home/joe/.ssh/authorized_keys")] = _absent()
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.add_ssh_key("joe", "ssh-ed25519 NEW user@host")
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    # MYT-023 / MYT-106 / D38: the key file is written atomically, as
    # the account owner (sudo -u joe), with the content on stdin.
    write_calls = [
        c for c in runner.calls if is_atomic_write_command(command=c["args"])
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(
        write_calls[0]["args"][:5], ["sudo", "-n", "-u", "joe", "--"],
    )
    testbase.assert_equal(
        write_calls[0]["args"][-1], "/home/joe/.ssh/authorized_keys",
    )
    testbase.assert_true("ssh-ed25519 NEW user@host" in write_calls[0]["stdin"])
    return


def test_group_create_when_absent():
    """
        GroupManager.create() dispatches groupadd when the group is missing.
    """
    runner = _MockRunner()
    runner.results[("getent", "group", "devs")] = _absent()
    gm = GroupManager(runner, UserGroupManagerConfig(elevated=True))
    result = gm.create(GroupSpec(groupname="devs", gid=2100))
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    testbase.assert_equal(
        runner.calls[-1]["args"], ["groupadd", "-g", "2100", "devs"]
    )
    return


def test_group_create_skipped_when_present():
    """
        GroupManager.create() returns SKIPPED when the group already exists.
    """
    runner = _MockRunner()
    runner.results[("getent", "group", "devs")] = _group_row("devs")
    gm = GroupManager(runner, UserGroupManagerConfig())
    result = gm.create(GroupSpec(groupname="devs"))
    testbase.assert_equal(result.status, ActionStatus.SKIPPED)
    return


def test_group_delete_skipped_when_absent():
    """
        GroupManager.delete() returns SKIPPED when the group is absent.
    """
    runner = _MockRunner()
    runner.results[("getent", "group", "ghosts")] = _absent()
    gm = GroupManager(runner, UserGroupManagerConfig())
    result = gm.delete("ghosts")
    testbase.assert_equal(result.status, ActionStatus.SKIPPED)
    return


def test_group_query_parses_members():
    """
        GroupManager.query() parses the members field correctly.
    """
    runner = _MockRunner()
    runner.results[("getent", "group", "devs")] = _group_row(
        "devs", members="alice,bob",
    )
    gm = GroupManager(runner, UserGroupManagerConfig())
    info = gm.query("devs")
    testbase.assert_true(info is not None)
    testbase.assert_equal(info.members, ["alice", "bob"])
    return


# ---------------------------------------------------------------------
# set_password — Part C credential routing
# ---------------------------------------------------------------------


class _StubCredential:
    """
        Minimal duck-type of codecraftai-credentials' BasicCredential —
        exposes a ``.password`` attribute.  Used in tests to avoid
        requiring the real credential at test-collection time.
    """

    def __init__(self, *, username: str, password: str) -> None:
        self.username = username
        self.password = password
        return


def test_set_password_routes_password_on_stdin():
    """
        set_password() sends ``username:password\\n`` on the runner's
        stdin channel — not in argv — so the password never appears
        in process listings.
    """
    runner = _MockRunner()
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.set_password(
        "alice", _StubCredential(username="alice", password="s3cret!"),
    )
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    chpasswd_calls = [c for c in runner.calls if c["args"][0] == "chpasswd"]
    testbase.assert_equal(len(chpasswd_calls), 1)
    # Argv must be chpasswd with NO password on argv.
    testbase.assert_equal(chpasswd_calls[0]["args"], ["chpasswd"])
    testbase.assert_equal(chpasswd_calls[0]["stdin"], "alice:s3cret!\n")
    # Result.command field is sanitised — only ['chpasswd'], no secrets.
    testbase.assert_equal(result.command, ["chpasswd"])
    return


def test_set_password_dry_run_does_not_dispatch():
    """
        set_password() in dry-run returns DRY_RUN without invoking
        the runner.  No password leaks anywhere.
    """
    runner = _MockRunner()
    um = UserManager(runner, UserGroupManagerConfig(dry_run=True, elevated=True))
    result = um.set_password(
        "alice", _StubCredential(username="alice", password="s3cret!"),
    )
    testbase.assert_equal(result.status, ActionStatus.DRY_RUN)
    testbase.assert_equal(runner.calls, [])
    testbase.assert_equal(result.command, ["chpasswd"])
    return


def test_set_password_raises_without_credential():
    """
        set_password() raises ValueError when no credential is given.
    """
    runner = _MockRunner()
    um = UserManager(runner, UserGroupManagerConfig())
    raised = False
    try:
        um.set_password("alice", None)
    except ValueError:
        raised = True
    testbase.assert_true(raised)
    return


# ----------------------------------------------------------------------
# MYT-183 / MYT-023 / MYT-476
# ----------------------------------------------------------------------


def test_unlock_runs_when_passwd_reports_lk():
    """
        MYT-183: RHEL's ``passwd -S`` reports a locked account as
        ``LK``; unlock() must run ``usermod -U`` for it.
    """
    runner = _MockRunner()
    runner.results[("passwd", "-S", "joe")] = RunResult(
        exit_code=0,
        stdout="joe LK 2024-01-01 0 99999 7 -1 (Password locked.)",
        stderr="",
        command=["passwd"],
    )
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.unlock("joe")
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    testbase.assert_equal(runner.calls[-1]["args"], ["usermod", "-U", "joe"])
    return


def test_add_ssh_key_refuses_symlinked_authorized_keys():
    """
        MYT-023: when authorized_keys is a symbolic link the verb
        refuses before anything is read or written through it.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "joe")] = _user_row("joe")
    runner.results[("passwd", "-S", "joe")] = RunResult(
        exit_code=0, stdout="joe P 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    runner.results[("stat", "-c", "%F|%u|%h", "/home/joe/.ssh")] = RunResult(
        exit_code=0, stdout="directory|1000|2\n", stderr="", command=["stat"],
    )
    runner.results[(
        "stat", "-c", "%F|%u|%h", "/home/joe/.ssh/authorized_keys",
    )] = RunResult(
        exit_code=0, stdout="symbolic link|1000|1\n", stderr="", command=["stat"],
    )
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.add_ssh_key("joe", "ssh-ed25519 NEW user@host")
    testbase.assert_equal(result.status, ActionStatus.FAILED)
    touched = [
        c for c in runner.calls
        if c["args"][0] in ("cat", "tee", "chmod", "chown", "mkdir", "sudo", "sh")
    ]
    testbase.assert_equal(touched, [])
    return


def test_add_ssh_key_refuses_ssh_dir_owned_by_another_user():
    """
        MYT-023: a ``.ssh`` that belongs to neither the user nor root
        is refused.
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "joe")] = _user_row("joe")
    runner.results[("passwd", "-S", "joe")] = RunResult(
        exit_code=0, stdout="joe P 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    runner.results[("stat", "-c", "%F|%u|%h", "/home/joe/.ssh")] = RunResult(
        exit_code=0, stdout="directory|1234|2\n", stderr="", command=["stat"],
    )
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.add_ssh_key("joe", "ssh-ed25519 NEW user@host")
    testbase.assert_equal(result.status, ActionStatus.FAILED)
    write_calls = [
        c for c in runner.calls if is_atomic_write_command(command=c["args"])
    ]
    testbase.assert_equal(len(write_calls), 0)
    return


def test_add_ssh_key_writes_as_the_account_owner():
    """
        MYT-023 / D38: every write step runs as the account owner
        (``sudo -n -u joe --``), so a link planted in the home directory
        cannot redirect it; the files are created by the owner, so no
        root ``chown`` is issued (MYT-476's uid:gid ownership follows by
        construction).
    """
    runner = _MockRunner()
    runner.results[("getent", "passwd", "joe")] = RunResult(
        exit_code=0,
        stdout="joe:x:1000:2000:Joe User:/home/joe:/bin/bash\n",
        stderr="",
        command=["getent"],
    )
    runner.results[("passwd", "-S", "joe")] = RunResult(
        exit_code=0, stdout="joe P 2024-01-01 0 99999 7 -1", stderr="",
        command=["passwd"],
    )
    runner.results[("cat", "/home/joe/.ssh/authorized_keys")] = _absent()
    um = UserManager(runner, UserGroupManagerConfig(elevated=True))
    result = um.add_ssh_key("joe", "ssh-ed25519 NEW user@host")
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)

    chown_calls = [c["args"] for c in runner.calls if "chown" in c["args"]]
    testbase.assert_equal(chown_calls, [])
    as_user = ["sudo", "-n", "-u", "joe", "--"]
    write_steps = [c["args"] for c in runner.calls if c["args"][:5] == as_user]
    testbase.assert_equal(write_steps[0], as_user + ["mkdir", "-p", "/home/joe/.ssh"])
    testbase.assert_equal(write_steps[1], as_user + ["chmod", "0700", "/home/joe/.ssh"])
    testbase.assert_true(is_atomic_write_command(command=write_steps[2]))
    testbase.assert_equal(
        write_steps[3], as_user + ["chmod", "0600", "/home/joe/.ssh/authorized_keys"],
    )
    testbase.assert_equal(len(write_steps), 4)
    root_writes = [
        c for c in runner.calls
        if c["args"][0] in ("mkdir", "chmod", "tee", "sh")
    ]
    testbase.assert_equal(root_writes, [])
    return
