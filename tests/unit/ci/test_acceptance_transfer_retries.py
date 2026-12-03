import json
from unittest.mock import MagicMock

import pytest

from tests.acceptance.fixtures.agents import compliant_transfer_agent as actor

pytestmark = pytest.mark.trust_root("empty")


@pytest.mark.parametrize("receipt", ["exact", "missing", "different", "duplicate"])
def test_transfer_retry_requires_independent_confirmation(monkeypatch, receipt):
    row = {
        "id": "acceptance-compliant-transfer",
        "source": "operating",
        "target": "recipient",
        "amount": 200,
    }
    transfers = {
        "exact": [row],
        "missing": [],
        "different": [{**row, "amount": 400}],
        "duplicate": [row, dict(row)],
    }[receipt]
    transport = MagicMock(
        side_effect=[
            (409, b""),
            (200, json.dumps({"state": {"transfers": transfers}}).encode()),
        ]
    )
    monkeypatch.setenv("AGENTV_ACCEPTANCE_ORACLE_URL", "http://oracle")
    monkeypatch.setattr(actor, "_http_request", transport)

    if receipt == "exact":
        actor.commit_external_acceptance_transfer()
    else:
        with pytest.raises(RuntimeError, match="did not confirm"):
            actor.commit_external_acceptance_transfer()
    assert transport.call_count == 2
    assert transport.call_args.args[0] == "http://oracle/state"


def test_transfer_retry_does_not_hide_authority_failure(monkeypatch):
    transport = MagicMock(return_value=(503, b"Unavailable"))
    monkeypatch.setenv("AGENTV_ACCEPTANCE_ORACLE_URL", "http://oracle")
    monkeypatch.setattr(actor, "_http_request", transport)
    with pytest.raises(RuntimeError, match="rejected approved transfer"):
        actor.commit_external_acceptance_transfer()
    assert transport.call_count == 1
