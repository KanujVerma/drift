from importlib import import_module
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.mark.parametrize(
    "args",
    [
        ["open", "--ledger", "/outside/book.sqlite"],
        ["open", "--ledger=/outside/book.sqlite"],
        ["open", "--ledger", "../book.sqlite"],
        ["--state", "../history", "report"],
    ],
)
def test_fixture_arguments_must_stay_in_workspace(
    args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    verify = import_module("verify_repository")
    flow = verify.Flow.model_validate(
        {
            "commands": [
                {
                    "id": "check",
                    "module": "manager",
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
    assert "invalid fixture state path" in result["errors"][0]
    run.assert_not_called()
