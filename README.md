# pyinfra_windows

[`pyinfra`](https://github.com/pyinfra-dev/pyinfra) plugin to support windows facts/operations/connectors.

> **_NOTE:_** This repo is NOT ready for production.

## Install
```
uv tool install pyinfra --with https://github.com/pyinfra-dev/pyinfra-windows.git
```

## Ad-hoc pyinfra_windows facts/operations.
pyinfra supports [ad-hoc commands](https://docs.pyinfra.com/en/3.x/getting-started.html#ad-hoc-commands-with-pyinfra). Users can execute them to run a fact/opration on a specific host.

To use `pyinfra_windows` facts/operations, you must prefix the fact/operations
with `pyinfra_windows.facts.<module>.<cls>` or `pyinfra_windows.operations.<module>.<cls>`.

```
# pyinfra INVENTORY fact FACT
pyinfra @winrm/192.168.1.245 fact pyinfra_windows.facts.server.ComputerInfo

# pyinfra INVENTORY OPERATIONS
pyinfra @winrm/192.168.1.245 pyinfra_windows.operations.files.put src=test-file dest=test-file
```

## Connectors
There are two connectors. Both use WinRM on the Windows host:

- `@winrm`: uses `pywinrm`.
- `@psrp`: uses `pypsrp` and the PowerShell Remoting Protocol. It can also download files.

`@psrp` uses HTTPS on port 5986 and checks the certificate by default:

```
pyinfra @psrp/192.168.1.245 --user USER --password PASSWORD exec -- Get-Date

# HTTP on port 5985
pyinfra @psrp/192.168.1.245 --user USER --password PASSWORD --data psrp_ssl=False exec -- Get-Date
```

You can also set these as host data in the inventory:

| Name | Default | Use |
| --- | --- | --- |
| `psrp_hostname` | from the host name | Host to connect to |
| `psrp_port` | `ssh_port`, then 5986 or 5985 | Port |
| `psrp_user` | `ssh_user` | Username |
| `psrp_password` | `ssh_password` | Password |
| `psrp_auth` | `negotiate` | `basic`, `credssp`, `kerberos`, `negotiate` or `ntlm` |
| `psrp_ssl` | `True` | Use HTTPS |
| `psrp_cert_validation` | `True` | Check the certificate, or a path to a CA file |
| `psrp_configuration_name` | `Microsoft.PowerShell` | PowerShell endpoint, for example `PowerShell.7` |
| `psrp_connection_timeout` | `30` | Seconds |
| `psrp_operation_timeout` | `20` | Seconds |
| `psrp_read_timeout` | `30` | Seconds |

`credssp` and `kerberos` need the `pypsrp[credssp]` or `pypsrp[kerberos]` extra.
