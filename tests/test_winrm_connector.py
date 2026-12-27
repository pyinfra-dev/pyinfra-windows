from io import BytesIO
from unittest import TestCase
from unittest.mock import MagicMock, patch

from pyinfra.api import Config, State, StringCommand
from pyinfra.api.command import MaskString
from pyinfra.api.connect import connect_all
from pyinfra.api.exceptions import PyinfraError

from .util import make_inventory


class TestWinrmConnector(TestCase):
    def setUp(self):
        self.fake_connect_patch = patch(
            "pyinfra_windows.connectors.winrm.WinRMConnector.connect"
        )
        self.fake_connect_mock = self.fake_connect_patch.start()

    def tearDown(self):
        self.fake_connect_patch.stop()

    def test_connect_host(self):
        inventory = make_inventory(hosts=[("@winrm/somehost", {})])
        state = State(inventory, Config())
        host = inventory.get_host("@winrm/somehost")
        host.connect(reason=True)
        assert len(state.active_hosts) == 0
        assert host.data.winrm_hostname == "somehost"

    def test_connect_all_password(self):
        inventory = make_inventory(
            hosts=(
                (
                    "@winrm/somehost",
                    {"winrm_username": "testuser", "winrm_password": "testpass"},
                ),
                (
                    "@winrm/anotherhost",
                    {"winrm_username": "testuser2", "winrm_password": "testpass2"},
                ),
            ),
        )
        state = State(inventory, Config())
        connect_all(state)

        # Get a host
        somehost = inventory.get_host("@winrm/somehost")
        assert somehost.data.winrm_username == "testuser"
        assert somehost.data.winrm_password == "testpass"

        assert len(state.active_hosts) == 2

    @patch("pyinfra_windows.connectors.winrm.PyinfraWinrmSession")
    def test_run_shell_command(self, fake_winrm_session):
        p = patch("pyinfra_windows.connectors.winrm.WinRMConnector.session")
        fake_session = p.start()

        fake_resp = MagicMock()
        fake_resp.status_code = 1
        fake_session.run_ps.return_value = fake_resp
        inventory = make_inventory(hosts=("@winrm/somehost",))
        State(inventory, Config())
        host = inventory.get_host("@winrm/somehost")
        host.connect()

        command = "echo hi"

        out = host.run_shell_command(
            command, print_output=True, _stdin="hello", _success_exit_codes=[1]
        )
        assert len(out) == 2

        status, output = out
        assert status is True

        combined_out = host.run_shell_command(
            command,
            print_output=True,
        )
        assert len(combined_out) == 2
        fake_session.run_ps.assert_called_with("echo hi", env={})


class HiddenValue:
    """Same interface as the HiddenValue of pyinfra 3.10 and newer."""

    def unmask(self):
        return "hunter2"

    def __str__(self):
        return "*MASKED*"


def make_response(status_code=0, std_out=b"", std_err=b""):
    return MagicMock(status_code=status_code, std_out=std_out, std_err=std_err)


class TestWinrmConnectorSession(TestCase):
    def setUp(self):
        inventory = make_inventory(hosts=("@winrm/somehost",))
        State(inventory, Config())
        self.host = inventory.get_host("@winrm/somehost")
        self.session = MagicMock()
        self.session.run_ps.return_value = make_response()
        self.session.run_cmd.return_value = make_response()
        self.host.connector.session = self.session

        get_fact_patch = patch.object(self.host, "get_fact", return_value="C:\\Temp")
        get_fact_patch.start()
        self.addCleanup(get_fact_patch.stop)

    @property
    def scripts(self):
        return [call.args[0] for call in self.session.run_ps.call_args_list]

    def test_output(self):
        self.session.run_ps.return_value = make_response(
            std_out=b"one\r\ntwo", std_err=b"oops"
        )
        status, output = self.host.run_shell_command("hostname")
        assert status is True
        assert output.stdout_lines == ["one", "two"]
        assert output.stderr_lines == ["oops"]

    def test_printing(self):
        with patch("pyinfra_windows.connectors.winrm.echo") as echo:
            self.host.run_shell_command("hostname", print_input=True)
        echo.assert_called_once_with(f"{self.host.print_prefix}>>> hostname", err=True)

    def test_masked_command_is_sent_unmasked(self):
        command = StringCommand("login", MaskString("hunter2"))
        with patch("pyinfra_windows.connectors.winrm.echo") as echo:
            self.host.run_shell_command(command, print_input=True)
        assert self.scripts == ["login hunter2"]
        assert "hunter2" not in echo.call_args.args[0]

    def test_hidden_env_is_sent_unmasked(self):
        env = {"PASSWORD": HiddenValue(), "NAME": "me"}
        expected = {"PASSWORD": "hunter2", "NAME": "me"}
        self.host.run_shell_command("hostname", _env=env)
        assert self.session.run_ps.call_args.kwargs["env"] == expected
        self.host.run_shell_command("ver", _env=env, _shell_executable="cmd")
        assert self.session.run_cmd.call_args.kwargs["env"] == expected

    def test_put_file(self):
        with patch("pyinfra_windows.connectors.winrm.echo") as echo:
            status = self.host.put_file(
                BytesIO(b"x" * 3000), "C:\\file", print_output=True
            )
        assert status is True
        first, second, move = self.scripts
        assert "Set-Content" in first
        assert "Add-Content" in second
        assert move.startswith("Move-Item -Path C:\\Temp\\pyinfra-")
        assert move.endswith("-Destination C:\\file -Force")
        assert "file uploaded: C:\\file" in echo.call_args.args[0]

    def test_put_file_write_error(self):
        self.session.run_ps.return_value = make_response(1, std_err=b"disk full")
        with patch("pyinfra_windows.connectors.winrm.logger.error") as error:
            assert self.host.put_file(BytesIO(b"x"), "C:\\file") is False
        error.assert_called_once_with("File upload error: disk full")
        assert len(self.scripts) == 1

    def test_put_file_move_error(self):
        self.session.run_ps.side_effect = [
            make_response(),
            make_response(1, std_err=b"access denied"),
        ]
        with patch("pyinfra_windows.connectors.winrm.logger.error") as error:
            assert self.host.put_file(BytesIO(b"x"), "C:\\file") is False
        error.assert_called_once_with("File upload error: access denied")

    def test_get_file_is_not_implemented(self):
        with self.assertRaisesRegex(PyinfraError, "Not implemented"):
            self.host.get_file("C:\\file", BytesIO(), remote_temp_filename=None)
