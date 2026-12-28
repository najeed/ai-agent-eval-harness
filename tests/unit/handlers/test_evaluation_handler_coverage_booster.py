from unittest.mock import MagicMock, patch

import pytest

from eval_runner.handlers import evaluation

pytestmark = pytest.mark.trust_root("empty")


@pytest.mark.asyncio
async def test_handle_evaluate_metadata_error():
    """Exercises TypeError in vars(args) (lines 161-162)."""
    args = MagicMock()
    args.path = "some-path"
    args.format = "json"

    # To trigger TypeError: vars() argument must have __dict__ attribute
    # But MagicMock has __dict__. We need something that doesn't.
    class NoDict:
        __slots__ = ["path", "format", "plugin", "agent", "agent_name", "run_id"]

        def __init__(self):
            self.path = "p"
            self.format = "f"
            self.plugin = []
            self.agent = "a"
            self.agent_name = "n"
            self.run_id = "r"

    args_no_dict = NoDict()

    with (
        patch("eval_runner.loader.load_dataset", return_value=[{"id": "1"}]),
        patch("eval_runner.execution_service.submit_cli_evaluation") as mock_run,
    ):
        await evaluation.handle_evaluate(args_no_dict)
        mock_run.assert_called()
        call_args = mock_run.call_args[1]
        assert call_args["clean_args"] == {}
