# import shlex

try:
    from pyinfra.api.output import echo
except ImportError:  # pyinfra < 3.8
    from click import echo

__all__ = ["echo", "get_raw_command", "get_raw_env", "make_win_command"]


def get_raw_command(command):
    """
    Get the command to run. str() masks the secrets, so only use that for display.
    """
    if hasattr(command, "get_raw_value"):
        return command.get_raw_value()
    return str(command)


def get_raw_env(env):
    """
    Unwrap the HiddenValue objects that pyinfra 3.10 and newer allow in ``_env``.
    """
    return {
        key: value.unmask() if hasattr(value, "unmask") else value
        for key, value in (env or {}).items()
    }


def make_win_command(command):
    """
    Builds a windows command with various kwargs.
    """

    # TODO(ricky) I'm not sure why the following quote/format
    # was here
    # but it causes powershell commands
    # to echo as literal strings instead
    # of running as commands.
    # Just leaving incase, I run
    # odd behavior later.

    # Quote the command as a string
    # command = mslex.quote(str(command))
    # command = "{0}".format(command)
    return str(command)
