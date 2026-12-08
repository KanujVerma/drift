from importlib import import_module
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.mark.parametrize(
    "module, args, error",
    [
        (
            "manager",
            ["open", "--ledger", "/outside/book.sqlite"],
            "invalid fixture state path",
        ),
        (
            "manager",
            ["open", "--ledger=/outside/book.sqlite"],
            "invalid fixture state path",
        ),
        (
            "manager",
            ["open", "--ledger", "../book.sqlite"],
            "invalid fixture state path",
        ),
        (
            "historical",
            ["--state", "../history", "report"],
            "invalid fixture state path",
        ),
        (
            "prospective",
            ["daily", "--proposal", "demo=packet.json"],
            "unsupported fixture argument",
        ),
        (
            "prospective",
            ["daily", "--proposal=demo=packet.json"],
            "unsupported fixture argument",
        ),
    ],
)
def test_fixture_arguments_must_stay_in_workspace(
    module: str,
    args: list[str],
    error: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    verify = import_module("verify_repository")
    flow = verify.Flow.model_validate(
        {
            "commands": [
                {
                    "id": "check",
                    "module": module,
                    "args": args,
                    "invariant": "Keep fixture paths inside the workspace.",
                    "exit_code": 0,
                    "stdout": {"status": "ok"},
                }
            ]
        }
    )

    with patch.object(verify.subprocess, "run") as run:
        result = verify.run_flow("path-contract", flow, tmp_path)
    assert result["status"] == "failed"
    assert len(result["errors"]) == 1
    assert error in result["errors"][0]
    assert result["commands"] == []
    run.assert_not_called()
