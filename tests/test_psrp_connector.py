import logging
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pyinfra.api import Config, State, StringCommand
from pyinfra.api.command import MaskString
from pyinfra.api.connect import connect_all, disconnect_all
from pyinfra.api.exceptions import ConnectError, InventoryError
from pypsrp.complex_objects import PSInvocationState, RunspacePoolState
from pypsrp.exceptions import AuthenticationError, WinRMError
from pypsrp.messages import WarningRecord
from pypsrp.shell import CommandState
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ReadTimeout

from pyinfra_windows.connectors import psrp
from pyinfra_windows.connectors.psrp import EXIT_CODE_SCRIPT, PSRPConnector

from .util import make_inventory

PASSWORD = "s3cret-pass"


class FakeRemote:
    """
    Stands in for the Windows host. Real pypsrp objects are used, only the methods that
    would send data are replaced.
    """

    def __init__(self):
        self.pools = []
        self.closed_pools = []
        self.pipelines = []
        self.winrs_shells = []
        self.closed_winrs_shells = []
        self.processes = []
        self.signals = []

        self.open_error = None
        self.close_error = None
        self.invoke_error = None
        self.signal_error = None

        self.output = []
        self.errors = []
        self.warnings = []
        self.host_stdout = []
        self.host_stderr = []
        self.exit_code = 0
        self.state = PSInvocationState.COMPLETED

        self.process_stdout = b""
        self.process_stderr = b""
        self.process_exit_code = 0

    def open_pool(self, pool):
        self.pools.append(pool)
        if self.open_error:
            raise self.open_error
        pool.state = RunspacePoolState.OPENED
        pool.protocol_version = "2.3"

    def close_pool(self, pool):
        self.closed_pools.append(pool)
        if self.close_error:
            raise self.close_error

    def invoke(self, powershell):
        self.pipelines.append(powershell)
        if self.invoke_error:
            raise self.invoke_error
        host = powershell.runspace_pool.host
        host.ui.stdout.extend(self.host_stdout)
        host.ui.stderr.extend(self.host_stderr)
        if self.exit_code is not None:
            host.SetShouldExit(powershell.runspace_pool, powershell, self.exit_code)
        powershell.output.extend(self.output)
        powershell.streams.error.extend(self.errors)
        powershell.streams.warning.extend(self.warnings)
        powershell.state = self.state
        powershell.had_errors = self.state == PSInvocationState.FAILED

    def open_winrs(self, shell):
        self.winrs_shells.append(shell)

    def close_winrs(self, shell):
        self.closed_winrs_shells.append(shell)
        if self.close_error:
            raise self.close_error

    def invoke_process(self, process):
        self.processes.append(process)
        if self.invoke_error:
            raise self.invoke_error
        process.stdout = self.process_stdout
        process.stderr = self.process_stderr
        process.rc = self.process_exit_code
        process.state = CommandState.DONE

    def signal_process(self, process, code):
        self.signals.append(code)
        if self.signal_error:
            raise self.signal_error

    @property
    def commands(self):
        return self.pipelines[-1].commands

    @property
    def script(self):
        (script,) = [command.cmd for command in self.commands if command.is_script]
        return script


@pytest.fixture
def remote(monkeypatch):
    fake = FakeRemote()
    monkeypatch.setattr(psrp.RunspacePool, "open", lambda self: fake.open_pool(self))
    monkeypatch.setattr(psrp.RunspacePool, "close", lambda self: fake.close_pool(self))
    monkeypatch.setattr(psrp.PowerShell, "invoke", lambda self: fake.invoke(self))
    monkeypatch.setattr(psrp.WinRS, "open", lambda self: fake.open_winrs(self))
    monkeypatch.setattr(psrp.WinRS, "close", lambda self: fake.close_winrs(self))
    monkeypatch.setattr(psrp.Process, "invoke", lambda self: fake.invoke_process(self))
    monkeypatch.setattr(
        psrp.Process, "signal", lambda self, code: fake.signal_process(self, code)
    )
    return fake


def make_host(data=None, name="@psrp/somehost", **override_data):
    override_data = {"ssh_password": PASSWORD, **override_data}
    inventory = make_inventory(hosts=((name, data or {}),), override_data=override_data)
    State(inventory, Config())
    return inventory.get_host(name)


@pytest.fixture
def host(remote):
    host = make_host()
    host.connect(raise_exceptions=True)
    remote.pools.clear()
    remote.closed_pools.clear()
    return host


def parameters(command):
    return {arg.name: arg.value for arg in command.args}


class TestInventory:
    def test_connector_is_registered(self):
        assert isinstance(make_host().connector, PSRPConnector)

    def test_make_names_data(self):
        assert list(PSRPConnector.make_names_data("somehost")) == [
            ("@psrp/somehost", {"psrp_hostname": "somehost"}, [])
        ]

    @pytest.mark.parametrize("name", [None, ""])
    def test_hostname_is_required(self, name):
        with pytest.raises(InventoryError):
            list(PSRPConnector.make_names_data(name))


class TestConnect:
    @pytest.fixture
    def client_cls(self, remote):
        with patch.object(psrp, "Client", wraps=psrp.Client) as client_cls:
            yield client_cls

    def test_defaults(self, client_cls):
        make_host().connect(raise_exceptions=True)
        client_cls.assert_called_once_with(
            "somehost",
            port=None,
            username="vagrant",
            password=PASSWORD,
            auth="negotiate",
            ssl=True,
            cert_validation=True,
            connection_timeout=30,
            operation_timeout=20,
            read_timeout=30,
        )

    def test_all_options(self, client_cls):
        host = make_host(
            {
                "psrp_hostname": "10.0.0.1",
                "psrp_port": 1234,
                "psrp_user": "admin",
                "psrp_password": "other",
                "psrp_auth": "ntlm",
                "psrp_ssl": False,
                "psrp_cert_validation": False,
                "psrp_connection_timeout": 1,
                "psrp_operation_timeout": 2,
                "psrp_read_timeout": 3,
            },
            ssh_port=22,
        )
        host.connect(raise_exceptions=True)
        client_cls.assert_called_once_with(
            "10.0.0.1",
            port=1234,
            username="admin",
            password="other",
            auth="ntlm",
            ssl=False,
            cert_validation=False,
            connection_timeout=1,
            operation_timeout=2,
            read_timeout=3,
        )

    def test_port_falls_back_to_ssh_port(self, client_cls):
        make_host(ssh_port=5999).connect(raise_exceptions=True)
        assert client_cls.call_args.kwargs["port"] == 5999

    def test_cert_validation_accepts_a_path(self, client_cls):
        make_host({"psrp_cert_validation": "/ca.pem"}).connect(raise_exceptions=True)
        assert client_cls.call_args.kwargs["cert_validation"] == "/ca.pem"

    @pytest.mark.parametrize(
        ("ssl", "endpoint"),
        [(True, "https://somehost:5986/wsman"), (False, "http://somehost:5985/wsman")],
    )
    def test_endpoint(self, remote, ssl, endpoint):
        host = make_host({"psrp_ssl": ssl})
        host.connect(raise_exceptions=True)
        assert host.connector.client.wsman.transport.endpoint == endpoint

    def test_login_is_checked(self, remote):
        make_host().connect(raise_exceptions=True)
        assert len(remote.pools) == 1
        assert remote.closed_pools == remote.pools

    def test_configuration_name(self, remote):
        host = make_host({"psrp_configuration_name": "PowerShell.7"})
        host.connect(raise_exceptions=True)
        host.run_shell_command("hostname")
        assert [pool.shell.resource_uri for pool in remote.pools] == [
            "http://schemas.microsoft.com/powershell/PowerShell.7"
        ] * 2

    @pytest.mark.parametrize(
        "error",
        [
            AuthenticationError("bad login"),
            WinRMError("bad reply"),
            RequestsConnectionError("refused"),
        ],
    )
    def test_error(self, remote, error):
        remote.open_error = error
        host = make_host()
        with (
            patch.object(psrp.Client, "close") as close,
            pytest.raises(ConnectError, match=f"somehost as vagrant: {error}"),
        ):
            host.connect(raise_exceptions=True)
        close.assert_called_once_with()
        assert not host.connected
        assert host.connector.client is None

    def test_bad_auth_method(self, remote):
        with pytest.raises(ConnectError, match="nope"):
            make_host({"psrp_auth": "nope"}).connect(raise_exceptions=True)
        assert remote.pools == []

    @pytest.mark.parametrize("error", [None, AuthenticationError("bad login")])
    def test_password_is_not_logged(self, remote, caplog, error):
        remote.open_error = error
        host = make_host()
        # The pyinfra logger does not always propagate to the caplog handler
        logger = logging.getLogger("pyinfra")
        logger.addHandler(caplog.handler)
        level = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            host.connect()
        finally:
            logger.removeHandler(caplog.handler)
            logger.setLevel(level)
        assert "somehost" in caplog.text
        assert PASSWORD not in caplog.text

    def test_password_is_not_in_error(self, remote):
        remote.open_error = AuthenticationError("bad login")
        with pytest.raises(ConnectError) as e:
            make_host().connect(raise_exceptions=True)
        assert PASSWORD not in str(e.value)

    def test_disconnect(self, host):
        with patch.object(host.connector.client, "close") as close:
            host.disconnect()
        close.assert_called_once_with()
        assert host.connector.client is None

    def test_disconnect_when_not_connected(self, remote):
        make_host().connector.disconnect()

    def test_reconnect(self, host):
        host.disconnect()
        host.connect(raise_exceptions=True)
        assert host.run_shell_command("hostname")[0] is True

    def test_command_needs_a_connection(self, remote):
        with pytest.raises(ConnectError, match="not connected"):
            make_host().run_shell_command("hostname")

    def test_connect_all(self, remote):
        inventory = make_inventory(hosts=("@psrp/one", "@psrp/two"))
        state = State(inventory, Config())
        connect_all(state)
        assert len(state.active_hosts) == 2
        one, two = (inventory.get_host(f"@psrp/{name}") for name in ("one", "two"))
        assert one.connector.client is not two.connector.client
        disconnect_all(state)
        assert one.connector.client is None
        assert two.connector.client is None


class TestPowerShell:
    def test_script(self, remote, host):
        remote.output = ["hello"]
        status, output = host.run_shell_command("Write-Output hello")
        assert status is True
        assert output.stdout_lines == ["hello"]
        assert output.stderr_lines == []

        script, out_string = remote.commands
        assert script.cmd == "Write-Output hello" + EXIT_CODE_SCRIPT
        assert out_string.cmd == "Out-String"
        assert parameters(out_string) == {"Stream": True, "Width": 512}

    def test_exit_code_script_starts_on_its_own_line(self, remote, host):
        host.run_shell_command("hostname # comment")
        assert remote.script.startswith("hostname # comment\n$__pyinfra_ok = $?\n")

    @pytest.mark.parametrize(
        "command",
        ["Get-Item 'C:\\a b'", "Write-Output 'é ü 漢字'", '$a = "x"\n$a', "'quoted'"],
    )
    def test_script_is_sent_unchanged(self, remote, host, command):
        host.run_shell_command(command)
        assert remote.script == command + EXIT_CODE_SCRIPT

    @pytest.mark.parametrize("shell", [None, "ps", "sh"])
    def test_is_the_default_shell(self, remote, host, shell):
        host.run_shell_command("hostname", _shell_executable=shell)
        assert len(remote.pipelines) == 1
        assert remote.processes == []

    @pytest.mark.parametrize(
        ("exit_code", "state", "success_exit_codes", "expected"),
        [
            (0, PSInvocationState.COMPLETED, None, True),
            (3, PSInvocationState.COMPLETED, None, False),
            (3, PSInvocationState.COMPLETED, [0, 3], True),
            (0, PSInvocationState.COMPLETED, [3], False),
            # "return" skips the exit code script
            (None, PSInvocationState.COMPLETED, None, True),
            # "throw" skips it too
            (None, PSInvocationState.FAILED, None, False),
            (None, PSInvocationState.FAILED, [1], True),
            (0, PSInvocationState.FAILED, None, False),
            (None, PSInvocationState.STOPPED, None, False),
        ],
    )
    def test_status(self, remote, host, exit_code, state, success_exit_codes, expected):
        remote.exit_code = exit_code
        remote.state = state
        status, _ = host.run_shell_command(
            "hostname", _success_exit_codes=success_exit_codes
        )
        assert status is expected

    def test_error_stream_alone_is_not_a_failure(self, remote, host):
        remote.errors = ["not fatal"]
        status, output = host.run_shell_command("hostname")
        assert status is True
        assert output.stderr_lines == ["not fatal"]

    @pytest.mark.parametrize(
        ("remote_output", "expected"),
        [
            ([], []),
            (["a", "", "b"], ["a", "", "b"]),
            ([""], [""]),
            (["a\r\nb\nc"], ["a", "b", "c"]),
            (["  padded  "], ["  padded  "]),
            (["é ü 漢字"], ["é ü 漢字"]),
        ],
    )
    def test_stdout(self, remote, host, remote_output, expected):
        remote.output = remote_output
        _, output = host.run_shell_command("hostname")
        assert output.stdout_lines == expected

    def test_write_host(self, remote, host):
        remote.output = ["from output"]
        remote.host_stdout = ["from ", "host\r\n", "again\r\n"]
        _, output = host.run_shell_command("Write-Host hello")
        assert output.stdout_lines == ["from output", "from host", "again"]

    def test_stderr(self, remote, host):
        remote.errors = ["one\r\ntwo"]
        remote.host_stderr = ["three\r\n"]
        remote.warnings = [WarningRecord(message="careful")]
        _, output = host.run_shell_command("hostname")
        assert output.stderr_lines == ["one", "two", "three", "WARNING: careful"]

    def test_env(self, remote, host):
        host.run_shell_command("hostname", _env={"A": "1", "B": 2})
        assert [command.cmd for command in remote.commands] == [
            "New-Item",
            "Out-Null",
            "New-Item",
            "Out-Null",
            "hostname" + EXIT_CODE_SCRIPT,
            "Out-String",
        ]
        assert parameters(remote.commands[0]) == {
            "Path": "env:",
            "Name": "A",
            "Value": "1",
            "Force": True,
        }
        assert parameters(remote.commands[2])["Value"] == "2"
        assert [command.end_of_statement for command in remote.commands] == [
            False,
            True,
            False,
            True,
            False,
            False,
        ]

    def test_hidden_env_value_is_unmasked(self, remote, host):
        class Hidden:
            def unmask(self):
                return "real"

            def __str__(self):
                return "*MASKED*"

        host.run_shell_command("hostname", _env={"A": Hidden()})
        assert parameters(remote.commands[0])["Value"] == "real"

    def test_each_command_gets_a_new_pool(self, remote, host):
        remote.exit_code = 3
        assert host.run_shell_command("one", _env={"A": "1"})[0] is False
        remote.exit_code = None
        assert host.run_shell_command("two")[0] is True

        assert len(remote.pools) == 2
        assert remote.pools[0] is not remote.pools[1]
        assert remote.pools[0].host is not remote.pools[1].host
        assert remote.closed_pools == remote.pools
        assert "New-Item" not in [command.cmd for command in remote.commands]

    def test_masked_command(self, remote, host, capsys):
        command = StringCommand("login", MaskString("hunter2"))
        host.run_shell_command(command, print_input=True)
        assert remote.script == "login hunter2" + EXIT_CODE_SCRIPT
        printed = capsys.readouterr().err
        assert f">>> {command.get_masked_value()}" in printed
        assert "hunter2" not in printed

    @pytest.mark.parametrize(
        "error",
        [
            WinRMError("broken"),
            ReadTimeout("broken"),
            RequestsConnectionError("broken"),
        ],
    )
    def test_remote_error(self, remote, host, error):
        remote.invoke_error = error
        status, output = host.run_shell_command("hostname")
        assert status is False
        assert output.stderr_lines == ["PSRP error: broken"]
        assert remote.closed_pools == remote.pools

    def test_pool_open_error(self, remote, host):
        remote.open_error = WinRMError("no more shells")
        status, output = host.run_shell_command("hostname")
        assert status is False
        assert output.stderr_lines == ["PSRP error: no more shells"]

    def test_command_that_needs_input(self, remote, host):
        remote.invoke_error = NotImplementedError()
        status, output = host.run_shell_command("Read-Host")
        assert status is False
        assert output.stderr_lines == ["PSRP error: command needs user input"]

    def test_close_error_keeps_the_result(self, remote, host):
        remote.output = ["bye"]
        remote.close_error = RequestsConnectionError("host went away")
        status, output = host.run_shell_command("Restart-Computer -Force")
        assert status is True
        assert output.stdout_lines == ["bye"]

    def test_unknown_error_is_raised(self, remote, host):
        remote.invoke_error = RuntimeError("bug")
        with pytest.raises(RuntimeError, match="bug"):
            host.run_shell_command("hostname")


class TestCmd:
    def run(self, host, command="ver", **kwargs):
        return host.run_shell_command(command, _shell_executable="cmd", **kwargs)

    def test_command(self, remote, host):
        remote.process_stdout = b"one\r\n\r\ntwo\r\n"
        remote.process_stderr = b"oops\r\n"
        status, output = self.run(host)
        assert status is True
        assert output.stdout_lines == ["one", "", "two"]
        assert output.stderr_lines == ["oops"]
        assert remote.processes[0].executable == "ver"
        assert remote.pipelines == []
        assert remote.closed_winrs_shells == remote.winrs_shells

    def test_no_output(self, remote, host):
        status, output = self.run(host)
        assert status is True
        assert output.combined_lines == []

    def test_utf8(self, remote, host):
        remote.process_stdout = "é 漢字\r\n".encode()
        _, output = self.run(host)
        assert output.stdout_lines == ["é 漢字"]
        assert remote.winrs_shells[0].codepage == 65001

    def test_bad_bytes_do_not_crash(self, remote, host):
        remote.process_stdout = b"caf\xe9"
        _, output = self.run(host)
        assert output.stdout_lines == ["caf\ufffd"]

    @pytest.mark.parametrize(
        ("exit_code", "success_exit_codes", "expected"),
        [(0, None, True), (2, None, False), (2, [2], True), (None, None, False)],
    )
    def test_status(self, remote, host, exit_code, success_exit_codes, expected):
        remote.process_exit_code = exit_code
        status, _ = self.run(host, _success_exit_codes=success_exit_codes)
        assert status is expected

    @pytest.mark.parametrize(
        ("env", "expected"), [(None, None), ({}, None), ({"A": 1}, {"A": "1"})]
    )
    def test_env(self, remote, host, env, expected):
        self.run(host, _env=env)
        assert remote.winrs_shells[0].environment == expected

    def test_remote_error(self, remote, host):
        remote.invoke_error = WinRMError("broken")
        status, output = self.run(host)
        assert status is False
        assert output.stderr_lines == ["PSRP error: broken"]
        assert remote.closed_winrs_shells == remote.winrs_shells

    def test_cleanup_errors_keep_the_result(self, remote, host):
        remote.signal_error = WinRMError("gone")
        remote.close_error = WinRMError("gone")
        assert self.run(host, "shutdown /r /t 0")[0] is True
        assert len(remote.signals) == 1


@pytest.mark.parametrize("shell", ["ps", "cmd"])
@pytest.mark.parametrize("enabled", [True, False])
def test_printing(remote, host, capsys, shell, enabled):
    # pyinfra only prints the output lines when the CLI is running
    with patch.object(
        psrp, "read_output_buffers", wraps=psrp.read_output_buffers
    ) as read_output_buffers:
        host.run_shell_command(
            "hostname",
            print_input=enabled,
            print_output=enabled,
            _shell_executable=shell,
        )
    assert read_output_buffers.call_args.kwargs == {
        "timeout": None,
        "print_output": enabled,
        "print_prefix": host.print_prefix,
    }
    assert capsys.readouterr().err.count(">>> hostname") == int(enabled)


class TestUnsupportedArguments:
    def test_warning(self, host):
        with patch.object(psrp.logger, "warning") as warning:
            host.run_shell_command("hostname", _sudo=True, _chdir="C:\\", _timeout=None)
        assert warning.call_args.args[-1] == "_sudo, _chdir"

    def test_no_warning(self, host):
        with patch.object(psrp.logger, "warning") as warning:
            host.run_shell_command("hostname", _sudo=False, _env={"A": "1"})
        warning.assert_not_called()


BINARY = bytes(range(256)) * 20


class TestPutFile:
    @pytest.fixture
    def copied(self, host):
        copied = SimpleNamespace(calls=[], error=None)

        def copy(src, dest, configuration_name):
            with open(src, "rb") as f:
                copied.calls.append((f.read(), dest, configuration_name))
            if copied.error:
                raise copied.error
            return dest

        with patch.object(host.connector.client, "copy", copy):
            yield copied

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            (BytesIO(BINARY), BINARY),
            (BytesIO(b""), b""),
            (StringIO("é\r\n"), "é\r\n".encode()),
        ],
    )
    def test_io(self, host, copied, source, expected):
        assert host.put_file(source, "C:\\a b.txt") is True
        assert copied.calls == [(expected, "C:\\a b.txt", "Microsoft.PowerShell")]

    def test_io_is_read_from_the_start(self, host, copied):
        source = BytesIO(b"content")
        source.read()
        assert host.put_file(source, "C:\\a") is True
        assert copied.calls[0][0] == b"content"

    def test_filename(self, host, copied, tmp_path):
        source = tmp_path / "source"
        source.write_bytes(BINARY)
        assert host.put_file(str(source), "C:\\a", remote_temp_filename="x") is True
        assert copied.calls[0][:2] == (BINARY, "C:\\a")

    def test_missing_local_file(self, host, copied, tmp_path):
        with pytest.raises(FileNotFoundError):
            host.put_file(str(tmp_path / "missing"), "C:\\a")
        assert copied.calls == []

    @pytest.mark.parametrize("error", [WinRMError("bad hash"), ReadTimeout("slow")])
    def test_error(self, host, copied, error):
        copied.error = error
        with patch.object(psrp.logger, "error") as log_error:
            assert host.put_file(BytesIO(b"x"), "C:\\a") is False
        assert log_error.call_args.args[-1] is error

    @pytest.mark.parametrize("print_output", [True, False])
    def test_print(self, host, copied, capsys, print_output):
        host.put_file(BytesIO(b"x"), "C:\\a", print_output=print_output)
        assert ("file uploaded: C:\\a" in capsys.readouterr().err) is print_output


class TestGetFile:
    @pytest.fixture
    def fetched(self, host):
        fetched = SimpleNamespace(calls=[], error=None, content=BINARY)

        def fetch(src, dest, configuration_name):
            fetched.calls.append((src, configuration_name))
            if fetched.error:
                raise fetched.error
            with open(dest, "wb") as f:
                f.write(fetched.content)

        with patch.object(host.connector.client, "fetch", fetch):
            yield fetched

    @pytest.mark.parametrize("content", [BINARY, b""])
    def test_io(self, host, fetched, content):
        fetched.content = content
        target = BytesIO()
        assert host.get_file("C:\\a", target) is True
        assert target.getvalue() == content
        assert fetched.calls == [("C:\\a", "Microsoft.PowerShell")]

    def test_filename(self, host, fetched, tmp_path):
        target = tmp_path / "target"
        assert host.get_file("C:\\a", str(target), remote_temp_filename="x") is True
        assert target.read_bytes() == BINARY

    @pytest.mark.parametrize("error", [WinRMError("missing"), ReadTimeout("slow")])
    def test_error_keeps_the_local_file(self, host, fetched, tmp_path, error):
        target = tmp_path / "target"
        target.write_bytes(b"old")
        fetched.error = error
        with patch.object(psrp.logger, "error") as log_error:
            assert host.get_file("C:\\a", str(target)) is False
        assert log_error.call_args.args[-1] is error
        assert target.read_bytes() == b"old"

    @pytest.mark.parametrize("print_output", [True, False])
    def test_print(self, host, fetched, capsys, print_output):
        host.get_file("C:\\a", BytesIO(), print_output=print_output)
        assert ("file downloaded: C:\\a" in capsys.readouterr().err) is print_output


def test_pipeline_can_be_serialized(monkeypatch):
    """
    Run the real PowerShell.invoke up to the point where it would send the pipeline.
    """

    class Sent(WinRMError):
        pass

    sent = []

    def open_pool(pool):
        pool.state = RunspacePoolState.OPENED
        pool.protocol_version = "2.3"

    def command(shell, executable, arguments, **kwargs):
        sent.append(arguments[0])
        raise Sent("stop here")

    monkeypatch.setattr(psrp.RunspacePool, "open", open_pool)
    monkeypatch.setattr(psrp.RunspacePool, "close", lambda pool: None)
    monkeypatch.setattr(psrp.WinRS, "command", command)

    host = make_host()
    host.connect(raise_exceptions=True)
    status, output = host.run_shell_command("Write-Output 'é'", _env={"A": "1"})
    assert status is False
    assert output.stderr_lines == ["PSRP error: stop here"]
    assert len(sent) == 1
