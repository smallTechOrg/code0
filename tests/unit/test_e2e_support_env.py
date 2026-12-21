"""The e2e server env builder copes with ``CODE0_CLAUDE_BIN: None`` (= the real CLI); no process is started."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))
from e2e_support import build_server_env  # noqa: E402


def test_none_claude_bin_means_real_cli(tmp_path):
    base = {"CODE0_CLAUDE_BIN": "/x/fake_claude", "PATH": "/bin"}
    env = build_server_env(base, {"CODE0_CLAUDE_BIN": None}, 8123, 9123, tmp_path)
    assert "CODE0_CLAUDE_BIN" not in env
    assert env["CODE0_PORT"] == "8123" and env["CODE0_DEMOS_PORT"] == "9123"


def test_none_with_no_base_value(tmp_path):
    env = build_server_env({}, {"CODE0_CLAUDE_BIN": None}, 8123, 9123, tmp_path)
    assert "CODE0_CLAUDE_BIN" not in env


def test_fake_claude_still_gets_retry_budget(tmp_path):
    env = build_server_env({}, {"CODE0_CLAUDE_BIN": "/x/fake_claude"}, 8123, 9123, tmp_path)
    assert env["CODE0_WORKER_API_RETRY_BUDGET_S"] == "20"
