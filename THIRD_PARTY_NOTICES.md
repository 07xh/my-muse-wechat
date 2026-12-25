# Third-Party Notices

This repository (`my-muse-wechat`) builds upon and reuses MIT-licensed open-source software:

## 1. wechat-ilink-muse-bridge
- Repository: https://github.com/gfydfhcf/wechat-ilink-muse-bridge
- License: MIT
- Reused components: `ilink.py`, `daemon.py`, `port_from_repo.py`, `examples/muse-hook/*`, `tests/*` (excluding `tests/test_push_tool.py` and `tests/test_reminders.py`), `SECURITY.md`, `requirements.txt`.

## 2. wechat-ilink-muse-kit
- Repository: https://github.com/firstdreamlh/wechat-ilink-muse-kit
- License: MIT
- Reused / adapted components: `tools/qr2png.py` (hardened with `0600` file permissions and atomic write) and design ideas for `tools/install.sh` and Chinese runbook structure.

Full MIT license text is preserved in [LICENSE](LICENSE).
