# Security policy

## Reporting a vulnerability

Please do not open a public issue. Use **Report a vulnerability** on the repository's
[Security tab](https://github.com/arturormk/mcp-ssh/security), which keeps the report private.

Include the version or commit, the options `mcp-ssh` was started with, and the steps to reproduce.
Remove passwords, credentials and real addresses.

Fixes are made on the latest version only.

## Scope

Examples of what counts as a vulnerability:

- A command runs without the approval that the chosen options require.
- The terminal shows something other than the command that runs.
- A client without the session's credential, or a web page, can use the endpoint.
- A client can reach a target other than the one given at startup.
- The sudo password or the session credential leaks.

The limits listed under [Security](README.md#security) in the README are known and intended. For example,
programs running under your own user account can read the session credential.
