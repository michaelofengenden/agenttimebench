# Pinned CLIs

Every agent runs the exact CLI version its model file names, put into the task container from a folder on your machine:
`~/.agenttime/packages`, or the folder in `AGENTTIME_PACKAGES`.

| File | How to get it |
| --- | --- |
| `claude-…`, `codex-…`, `agy-…`, `muse-…` | `python -m packages.fetch_clis` downloads them and checks the checksum in the model file |
| `dsh-0.3.0-rc.2-linux-x64.tar.gz` and `-musl` | `bash packages/build_dsh.sh BUILD_FOLDER` (Linux, Docker) |
| `mcode-0.8.8-linux-x64.tar.gz` | `bash packages/build_mcode.sh BUILD_FOLDER` |
| `vibe-3.2.9-linux-x64.tar.gz` | `bash packages/build_vibe.sh BUILD_FOLDER` |
| `cpython-3.12.7+20241016-x86_64-unknown-linux-gnu-install_only.tar.gz` and the `musl` one | release 20241016 of [python-build-standalone](https://github.com/astral-sh/python-build-standalone/releases/tag/20241016); the timer uses it in containers without Python 3.9 |

The build scripts pin every dependency (the two `package-lock.json` files and `vibe-requirements.txt`). A build made at
another time can differ in its archive's sha256 even with the same contents, so put the one the script prints into the model
file.

# Logins

One file per maker in `~/.agenttime/private`, or the folder in `AGENTTIME_PRIVATE`. Each must be a regular file of yours with
mode 0600.

| File | What it holds |
| --- | --- |
| `anthropic/claude-oauth-token` | the token `claude setup-token` prints |
| `openai/codex-auth.json` | `auth.json` of a Codex home that is signed in. Codex renews it during a run, and the renewed file is written back |
| `google/antigravity-oauth-token` | the sign-in file agy saves (1.5.30 names it `antigravity-oauth-token-unified`) |
| `openrouter/api-key` | an OpenRouter key, used by DeepSeek Harness, Muse Code, MiniMax Code and Mistral Vibe |

An agent works in the container that holds its own login. Use one you can revoke.
