# Contributing

Bug reports and pull requests are welcome. For a larger change, please open an issue first.
Report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md).

You need Linux, the OpenSSH client and [uv](https://docs.astral.sh/uv/). Before opening a pull request, run:

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

[Develop](README.md#develop) in the README explains how the tests work.

- Add a test for every change in behavior.
- Update the README when options or output change.
- Say in the pull request if a change affects approval, credentials or what the terminal shows.

Contributions are licensed under the [MIT License](LICENSE).
