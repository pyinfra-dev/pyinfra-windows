"""
.. warning::
    This connector is in alpha and may change in future releases.

The ``@psrp`` connector runs commands on Windows hosts with the PowerShell Remoting
Protocol (PSRP), over WinRM. It uses HTTPS and checks the certificate by default.

Examples using ``@psrp``:

.. code:: shell

    # Run a PowerShell command (PowerShell is the default shell)
    pyinfra @psrp/192.168.3.232 --user vagrant --password vagrant exec -- Get-Date

    # Run a command with cmd
    pyinfra @psrp/192.168.3.232 --user vagrant --password vagrant \\
        --shell-executable cmd exec -- date /T

    # Use HTTP. Messages are still encrypted with the default "negotiate" auth
    pyinfra @psrp/192.168.3.232 --user vagrant --password vagrant \\
        --data psrp_ssl=False exec -- hostname
"""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from pyinfra import logger
from pyinfra.api.command import StringCommand
from pyinfra.api.exceptions import ConnectError, InventoryError
from pyinfra.api.util import get_file_io, memoize
from pyinfra.connectors.base import BaseConnector, DataMeta
from pyinfra.connectors.util import read_output_buffers
from pypsrp.client import Client
from pypsrp.complex_objects import CultureInfo, PSInvocationState
from pypsrp.exceptions import WinRMError
from pypsrp.host import PSHost, PSHostUserInterface
from pypsrp.powershell import DEFAULT_CONFIGURATION_NAME, PowerShell, RunspacePool
from pypsrp.shell import Process, SignalCode, WinRS
from requests.exceptions import RequestException
from typing_extensions import TypedDict, Unpack

if TYPE_CHECKING:
    from pyinfra.api.arguments import ConnectorArguments

UTF8_CODEPAGE = 65001

# The default width would cut long lines.
OUTPUT_WIDTH = 512

# Match powershell.exe: the last statement decides if the script worked. The status goes
# back through the host, like "exit N" does, so it never mixes with the output.
EXIT_CODE_SCRIPT = """
$__pyinfra_ok = $?
if ($__pyinfra_ok) { $Host.SetShouldExit(0) }
elseif ($global:LASTEXITCODE) { $Host.SetShouldExit($global:LASTEXITCODE) }
else { $Host.SetShouldExit(1) }
"""

REMOTE_ERRORS = (WinRMError, RequestException)

UNSUPPORTED_ARGUMENTS = (
    "_sudo",
    "_su_user",
    "_doas",
    "_dzdo",
    "_chdir",
    "_timeout",
    "_get_pty",
    "_stdin",
)


class ConnectorData(TypedDict):
    psrp_hostname: str
    psrp_port: int
    psrp_user: str
    psrp_password: str
    psrp_auth: str
    psrp_ssl: bool
    psrp_cert_validation: bool | str
    psrp_configuration_name: str
    psrp_connection_timeout: int
    psrp_operation_timeout: int
    psrp_read_timeout: int


connector_data_meta: dict[str, DataMeta] = {
    "psrp_hostname": DataMeta("Hostname to connect to"),
    "psrp_port": DataMeta(
        "Port to connect to, defaults to ssh_port, then 5986 (HTTPS) or 5985 (HTTP)"
    ),
    "psrp_user": DataMeta("Username, defaults to ssh_user"),
    "psrp_password": DataMeta("Password, defaults to ssh_password"),
    "psrp_auth": DataMeta(
        "Auth method: basic, credssp, kerberos, negotiate or ntlm", "negotiate"
    ),
    "psrp_ssl": DataMeta("Whether to use HTTPS", True),
    "psrp_cert_validation": DataMeta(
        "Whether to check the certificate, or the path to a CA file", True
    ),
    "psrp_configuration_name": DataMeta(
        "PowerShell endpoint to use, for example PowerShell.7",
        DEFAULT_CONFIGURATION_NAME,
    ),
    "psrp_connection_timeout": DataMeta("Connection timeout in seconds", 30),
    "psrp_operation_timeout": DataMeta("Operation timeout in seconds", 20),
    "psrp_read_timeout": DataMeta("Read timeout in seconds", 30),
}


@memoize
def show_warning():
    logger.warning("The @psrp connector is alpha!")


def _split_lines(text: str) -> list[str]:
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _split_output_item(item: Any) -> list[str]:
    # An empty item is a blank line, not "no output"
    return _split_lines(str(item)) or [""]


def _get_raw_command(command: str | StringCommand) -> str:
    if isinstance(command, StringCommand):
        return command.get_raw_value()
    return str(command)


def _get_raw_env(env) -> dict[str, str]:
    # Hidden values turn into a mask with str()
    return {
        key: str(value.unmask() if hasattr(value, "unmask") else value)
        for key, value in (env or {}).items()
    }


@contextmanager
def _open_shell(shell):
    """
    Open and close a remote shell. An error on close is only logged: the command is done by
    then, and commands like a reboot can drop the connection.
    """
    try:
        shell.open()
        yield shell
    finally:
        try:
            shell.close()
        except Exception as e:  # noqa: BLE001
            logger.debug("Could not close remote shell: %s", e)


class PSRPConnector(BaseConnector):
    handles_execution = True

    data: ConnectorData
    data_cls = ConnectorData
    data_meta = connector_data_meta

    client: Client | None = None

    @staticmethod
    def make_names_data(name=None):
        if not name:
            raise InventoryError("No psrp hostname provided!")

        show_warning()

        yield f"@psrp/{name}", {"psrp_hostname": name}, []

    def _make_client_kwargs(self) -> dict[str, Any]:
        host_data = self.host.data
        return {
            "port": self.data["psrp_port"] or host_data.get("ssh_port"),
            "username": self.data["psrp_user"] or host_data.get("ssh_user"),
            "password": self.data["psrp_password"] or host_data.get("ssh_password"),
            "auth": self.data["psrp_auth"],
            "ssl": self.data["psrp_ssl"],
            "cert_validation": self.data["psrp_cert_validation"],
            "connection_timeout": self.data["psrp_connection_timeout"],
            "operation_timeout": self.data["psrp_operation_timeout"],
            "read_timeout": self.data["psrp_read_timeout"],
        }

    def _make_pool(self, client: Client, host: PSHost | None = None) -> RunspacePool:
        return RunspacePool(
            client.wsman,
            host=host,
            configuration_name=self.data["psrp_configuration_name"],
        )

    def connect(self) -> None:
        hostname = self.data["psrp_hostname"] or self.host.name
        kwargs = self._make_client_kwargs()
        # Never log all of kwargs: it has the password
        logger.debug(
            "Connecting to: %s (user=%s, port=%s, auth=%s, ssl=%s)",
            hostname,
            kwargs["username"],
            kwargs["port"],
            kwargs["auth"],
            kwargs["ssl"],
        )

        client = None
        try:
            client = Client(hostname, **kwargs)
            # Nothing is sent until a shell opens, so open one to check the login
            with _open_shell(self._make_pool(client)):
                pass
        except Exception as e:
            if client:
                client.close()
            raise ConnectError(
                f"PSRP error connecting to {hostname} as {kwargs['username']}: {e}"
            ) from e

        self.client = client

    def disconnect(self) -> None:
        if self.client:
            self.client.close()
            self.client = None

    def _get_client(self) -> Client:
        if self.client is None:
            raise ConnectError("The psrp connector is not connected")
        return self.client

    def _run_cmd(
        self, command: str, env: dict[str, str]
    ) -> tuple[int, list[str], list[str]]:
        shell = WinRS(
            self._get_client().wsman,
            codepage=UTF8_CODEPAGE,
            environment=env or None,
        )
        with _open_shell(shell):
            process = Process(shell, command)
            process.invoke()
            try:
                process.signal(SignalCode.CTRL_C)
            except REMOTE_ERRORS as e:
                logger.debug("Could not clean up remote process: %s", e)

        return (
            process.rc if process.rc is not None else 1,
            _split_lines(process.stdout.decode("utf-8", errors="replace")),
            _split_lines(process.stderr.decode("utf-8", errors="replace")),
        )

    def _run_ps(
        self, script: str, env: dict[str, str]
    ) -> tuple[int, list[str], list[str]]:
        ui = PSHostUserInterface()
        ps_host = PSHost(
            CultureInfo(), CultureInfo(), False, "pyinfra", None, ui, "1.0"
        )

        # Each command gets a new pool, so env vars, variables and the working directory do
        # not leak, and changes like a new PATH are picked up.
        with _open_shell(self._make_pool(self._get_client(), ps_host)) as pool:
            powershell = PowerShell(pool)
            for key, value in env.items():
                powershell.add_cmdlet("New-Item").add_parameters(
                    {"Path": "env:", "Name": key, "Value": value, "Force": True}
                )
                powershell.add_cmdlet("Out-Null").add_statement()

            powershell.add_script(script + EXIT_CODE_SCRIPT)
            powershell.add_cmdlet("Out-String").add_parameters(
                {"Stream": True, "Width": OUTPUT_WIDTH}
            )
            powershell.invoke()

        return_code = ps_host.rc or 0
        # A script that throws never gets to set its exit code
        failed = (
            powershell.had_errors or powershell.state != PSInvocationState.COMPLETED
        )
        if failed and not return_code:
            return_code = 1

        stdout = [
            line for item in powershell.output for line in _split_output_item(item)
        ]
        stdout.extend(_split_lines("".join(ui.stdout)))

        stderr = [
            line
            for error in powershell.streams.error
            for line in _split_lines(str(error))
        ]
        stderr.extend(_split_lines("".join(ui.stderr)))
        stderr.extend(
            f"WARNING: {warning.message}" for warning in powershell.streams.warning
        )

        return return_code, stdout, stderr

    def run_shell_command(
        self,
        command,
        print_output: bool = False,
        print_input: bool = False,
        **arguments: Unpack[ConnectorArguments],
    ):
        """
        Execute a command on the host, with PowerShell or with cmd when ``_shell_executable``
        is ``cmd``.

        Returns:
            tuple: (bool, CommandOutput)
        """
        self._warn_unsupported(arguments)

        env = _get_raw_env(arguments.get("_env"))
        success_exit_codes = arguments.get("_success_exit_codes") or [0]
        run = (
            self._run_cmd
            if arguments.get("_shell_executable") == "cmd"
            else self._run_ps
        )

        logger.debug("Running command on %s: %s", self.host.name, command)
        if print_input:
            print(f"{self.host.print_prefix}>>> {command}", file=sys.stderr)

        try:
            return_code, stdout, stderr = run(_get_raw_command(command), env)
            status = return_code in success_exit_codes
            logger.debug("Command exit code: %s", return_code)
        except REMOTE_ERRORS as e:
            status, stdout, stderr = False, [], _split_lines(f"PSRP error: {e}")
        except NotImplementedError:
            # Raised by the pypsrp host, for example on Read-Host
            status, stdout, stderr = False, [], ["PSRP error: command needs user input"]

        return status, read_output_buffers(
            stdout,
            stderr,
            timeout=None,  # required by older pyinfra versions
            print_output=print_output,
            print_prefix=self.host.print_prefix,
        )

    def _warn_unsupported(self, arguments) -> None:
        ignored = [key for key in UNSUPPORTED_ARGUMENTS if arguments.get(key)]
        if ignored:
            logger.warning(
                "%sThe @psrp connector ignores: %s",
                self.host.print_prefix,
                ", ".join(ignored),
            )

    def put_file(
        self,
        filename_or_io,
        remote_filename,
        remote_temp_filename=None,  # ignored, pypsrp uses its own temp file
        print_output: bool = False,
        print_input: bool = False,
        **arguments: Unpack[ConnectorArguments],
    ) -> bool:
        """
        Upload a file. pypsrp checks the hash before the file is moved in place.
        """
        self._warn_unsupported(arguments)
        client = self._get_client()

        with TemporaryDirectory() as temp_dir:
            local_filename = os.path.join(temp_dir, "upload")
            with (
                get_file_io(filename_or_io) as source,
                open(local_filename, "wb") as target,
            ):
                copyfileobj(source, target)

            try:
                client.copy(
                    local_filename,
                    remote_filename,
                    configuration_name=self.data["psrp_configuration_name"],
                )
            except REMOTE_ERRORS as e:
                logger.error("%sFile upload error: %s", self.host.print_prefix, e)
                return False

        if print_output:
            print(
                f"{self.host.print_prefix}file uploaded: {remote_filename}",
                file=sys.stderr,
            )
        return True

    def get_file(
        self,
        remote_filename,
        filename_or_io,
        remote_temp_filename=None,  # ignored, not needed
        print_output: bool = False,
        print_input: bool = False,
        **arguments: Unpack[ConnectorArguments],
    ) -> bool:
        """
        Download a file. The local target is only written once the hash is checked.
        """
        self._warn_unsupported(arguments)
        client = self._get_client()

        with TemporaryDirectory() as temp_dir:
            local_filename = os.path.join(temp_dir, "download")
            try:
                client.fetch(
                    remote_filename,
                    local_filename,
                    configuration_name=self.data["psrp_configuration_name"],
                )
            except REMOTE_ERRORS as e:
                logger.error("%sFile download error: %s", self.host.print_prefix, e)
                return False

            with (
                open(local_filename, "rb") as source,
                get_file_io(filename_or_io, "wb") as target,
            ):
                copyfileobj(source, target)

        if print_output:
            print(
                f"{self.host.print_prefix}file downloaded: {remote_filename}",
                file=sys.stderr,
            )
        return True
