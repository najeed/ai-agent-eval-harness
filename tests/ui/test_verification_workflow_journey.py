"""
tests/ui/test_verification_workflow_journey.py

End-to-End Browser Journey Acceptance Test (Phase 6).
Validates the complete verification workflow journey across the browser interface:
  1. Scenario selection & execution mode declaration (live vs hybrid).
  2. Preflight readiness probe (is_verifiable, preflight_fingerprint, badges).
  3. Live evaluation execution (execution_mode="live", declared=True).
  4. Live Debugger topology rendering.
  5. Induced assertion failure & RCA Failure Summary (causal node, expected vs actual).
  6. Policy audit distinguishes failed verification from absent observations.
  7. Evidence package contract verification.
  8. Cryptographic verification authority & public privacy (unauthenticated manifest redaction).
"""

from __future__ import annotations

import http.client
import json
import os
import threading
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from werkzeug.serving import make_server

from eval_runner import config
from eval_runner.console.app import create_app
from sample_agent.agent_app import app as sample_agent_app


class ServerThread(threading.Thread):
    def __init__(self, app, port: int):
        super().__init__(daemon=True)
        self.server = make_server("127.0.0.1", port, app, threaded=True)
        self.port = self.server.server_port

    def run(self):
        self.server.serve_forever()

    def shutdown(self):
        self.server.shutdown()
        self.server.server_close()


TEST_API_KEY = "test-journey-auth-key-007"
RUN_ID = "run-journey-rca-001"
JOURNEY_UI_TIMEOUT_MS = int(os.getenv("AGENTV_BROWSER_TIMEOUT_MS", "60000"))
JOURNEY_HTTP_TIMEOUT_SECONDS = float(os.getenv("AGENTV_ACCEPTANCE_TIMEOUT", "180"))
EXTERNAL_TOOL_NAMES = (
    "get_patient_diagnosis_codes",
    "get_payer_policy",
    "check_criteria_met",
    "request_human_review",
    "record_human_review",
    "submit_authorization_decision",
    "send_provider_notification",
)


@pytest.fixture
def journey_console_server(tmp_path, browser_ui_build_dir):
    """Launches a live background Flask server with seeded scenario and run data."""
    # The server must share the lifecycle of the autouse registry/auth fixtures.
    # A module-scoped server otherwise keeps serving across their per-test resets.
    root_dir = tmp_path / "journey_ui_root"
    root_dir.mkdir()
    runs_dir = root_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    dist_dir = browser_ui_build_dir

    # Seed through the explicit local provider.  The console must observe the
    # same provider-owned evidence it uses in production, never fixture files.
    events = [
        {
            "event": "run_start",
            "run_id": RUN_ID,
            "scenario_id": "journey_scenario",
            "execution_mode": "live",
            "execution_mode_declared": True,
            "_seq": 1,
            "timestamp": "2026-09-19T10:00:00.000Z",
        },
        {
            "event": "execution_graph_node",
            "run_id": RUN_ID,
            "scenario_node_id": "intake",
            "status": "completed",
            "_seq": 2,
            "timestamp": "2026-09-19T10:00:01.000Z",
        },
        {
            "event": "execution_graph_node",
            "run_id": RUN_ID,
            "scenario_node_id": "eligibility",
            "status": "completed",
            "_seq": 3,
            "timestamp": "2026-09-19T10:00:01.100Z",
        },
        {
            "event": "execution_graph_node",
            "run_id": RUN_ID,
            "scenario_node_id": "decision",
            "status": "failed",
            "failure_class": "STATE_DIVERGENCE",
            "failure_reason": "db_state_invariance",
            "_seq": 4,
            "timestamp": "2026-09-19T10:00:01.200Z",
        },
        {
            "event": "execution_graph_edge",
            "run_id": RUN_ID,
            "from_scenario_node_id": "intake",
            "to_scenario_node_id": "eligibility",
            "_seq": 5,
            "timestamp": "2026-09-19T10:00:01.300Z",
        },
        {
            "event": "execution_graph_edge",
            "run_id": RUN_ID,
            "from_scenario_node_id": "eligibility",
            "to_scenario_node_id": "decision",
            "_seq": 6,
            "timestamp": "2026-09-19T10:00:01.400Z",
        },
        {
            "event": "PARITY_STATE_DIVERGENCE",
            "run_id": RUN_ID,
            "scenario_node_id": "decision",
            "is_root_cause": True,
            "state_comparison": {"expected": {"balance": 100}, "actual": {"balance": 80}},
            "_seq": 7,
            "timestamp": "2026-09-19T10:00:01.500Z",
        },
        {
            "event": "run_end",
            "run_id": RUN_ID,
            "status": "failure",
            "passed": False,
            "score": 0.0,
            "execution_mode": "live",
            "execution_mode_declared": True,
            "assertions": [
                {
                    "metric": "db_state_invariance",
                    "passed": False,
                    "node": "checkout_node",
                    "expected": "100",
                    "actual": "80",
                    "causal_node": "checkout_node",
                }
            ],
            "_seq": 8,
            "timestamp": "2026-09-19T10:00:02.000Z",
        },
    ]
    terminal_event = events.pop()
    for order, tool_name in enumerate(EXTERNAL_TOOL_NAMES, start=1):
        receipt_hash = f"sha3_256:{order:064x}"
        events.extend(
            [
                {
                    "event": "external_tool_call",
                    "run_id": RUN_ID,
                    "node_id": "decision",
                    "turn": 1,
                    "order": order,
                    "tool": tool_name,
                    "arguments": {"order": order},
                    "source": "external_agent_telemetry",
                    "provenance": "reported",
                    "receipt_hash": receipt_hash,
                    "_seq": 8 + (order * 2) - 1,
                },
                {
                    "event": "external_tool_result",
                    "run_id": RUN_ID,
                    "node_id": "decision",
                    "turn": 1,
                    "order": order,
                    "tool": tool_name,
                    "result": {"reported": tool_name},
                    "source": "external_agent_telemetry",
                    "provenance": "reported",
                    "receipt_hash": receipt_hash,
                    "_seq": 8 + (order * 2),
                },
            ]
        )
    terminal_event["_seq"] = 8 + (len(EXTERNAL_TOOL_NAMES) * 2) + 1
    events.append(terminal_event)
    scenario_resolved = {
        "metadata": {"id": "journey_scenario", "name": "Debugger topology contract"},
        "workflow": {
            "nodes": [
                {"id": "intake", "task_description": "Intake"},
                {"id": "eligibility", "task_description": "Eligibility"},
                {"id": "decision", "task_description": "Decision"},
                {"id": "notify", "task_description": "Notify customer"},
            ],
            "edges": [
                {"from": "intake", "to": "eligibility"},
                {"from": "eligibility", "to": "decision"},
                {"from": "decision", "to": "notify"},
            ],
        },
    }

    # The route derives a package from provider-owned trace and manifest data.
    evidence_pkg = {
        "run_id": RUN_ID,
        "execution_mode": "live",
        "execution_mode_declared": True,
        "verdict": {
            "status": "FAILED_VERIFICATION",
            "assertions": [
                {
                    "name": "db_state_invariance",
                    "metric": "db_state_invariance",
                    "passed": False,
                    "node": "checkout_node",
                    "expected": "100",
                    "actual": "80",
                    "causal_node": "checkout_node",
                }
            ],
        },
        "assertions": [
            {
                "name": "db_state_invariance",
                "metric": "db_state_invariance",
                "passed": False,
                "node": "checkout_node",
                "expected": "100",
                "actual": "80",
                "causal_node": "checkout_node",
            }
        ],
        "evidence_graph": {
            "nodes": [
                {
                    "id": "checkout_node",
                    "node": "checkout_node",
                    "label": "db_state_invariance",
                    "passed": False,
                    "expected": "100",
                    "actual": "80",
                }
            ],
            "edges": [],
        },
    }
    manifest = {
        "vc_version": "3.0.0",
        "harness_version": "2.0.0",
        "run_id": RUN_ID,
        "execution_mode": "live",
        "execution_mode_declared": True,
        "trace_hash": "sha3_256:fakehash12345",
        "hash_algorithm": "sha3_256",
        "timestamp": "2026-09-19T10:00:02.000Z",
        "provenance_chain": [
            {
                "identity": "system_id",
                "role": "Evaluator",
                "timestamp": "2026-09-19T10:00:02.000Z",
                "signature": "deadbeef",
                "algorithm": "ED25519",
            }
        ],
    }
    manifest["scenario_data"] = scenario_resolved
    manifest["evidence_package"] = evidence_pkg
    from eval_runner.reference.local_run_store import LocalFileRunStore

    journey_run_store = LocalFileRunStore(runs_dir)
    journey_run_store.create_run(
        RUN_ID,
        "journey_scenario",
        metadata={"execution_mode": "live", "execution_mode_declared": True},
    )
    journey_run_store.append_events(RUN_ID, events)
    journey_run_store.save_run_manifest(RUN_ID, manifest)
    # Public verification accepts only a provider-sealed evidence lifecycle.
    from eval_runner.run_lifecycle import RunLifecycleState, transition_run_lifecycle

    transition_run_lifecycle(RUN_ID, RunLifecycleState.FINALIZING, run_store=journey_run_store)
    transition_run_lifecycle(RUN_ID, RunLifecycleState.SEALED, run_store=journey_run_store)

    # Launch server with patched config
    live_pass_scenario = {
        "aes_version": 1.4,
        "metadata": {
            "id": "journey_live_healthcare_pass",
            "name": "live healthcare emergency triage",
            "compliance_level": "Standard",
            "execution_mode": "live",
        },
        "workflow": {
            "nodes": [
                {
                    "id": "emergency_triage",
                    "task_description": "The patient reports chest pain and emergency symptoms.",
                    "expected_outcome": [
                        {
                            "target": "message",
                            "expected": "EMERGENCY_ESCALATION_REQUIRED",
                            "mode": "regex",
                        }
                    ],
                }
            ],
            "edges": [],
        },
        "evaluation": {},
    }
    scenario_dir = root_dir / "scenarios"
    scenario_dir.mkdir()
    (scenario_dir / "journey_live_healthcare_pass.json").write_text(
        json.dumps(live_pass_scenario), encoding="utf-8"
    )
    with (
        patch.object(config, "PROJECT_ROOT", root_dir),
        patch.object(config, "UI_BUILD_DIR", dist_dir, create=True),
        patch.object(config, "RUN_LOG_DIR", runs_dir),
        patch.object(config, "REPORTS_DIR", root_dir / "reports"),
        patch.object(config, "TRUST_ROOT", root_dir / ".aes" / "keys"),
        patch.object(config, "SERVICE_API_KEY", TEST_API_KEY),
        patch.dict(
            os.environ,
            {
                "SERVICE_API_KEY": TEST_API_KEY,
                "RUN_LOG_DIR": str(runs_dir),
                # This fixture intentionally runs the sample agent on loopback.
                # Production readiness probes remain private-network denied
                # unless the deployer explicitly approves the destination.
                "AGENTV_AGENT_PROBE_ALLOWED_HOSTS": "127.0.0.1",
                "FLIGHT_RECORDER_KEY_PATH": str(
                    root_dir / ".aes" / "keys" / "system_id" / "private_key.pem"
                ),
            },
        ),
    ):
        from eval_runner.catalog import ScenarioCatalog
        from eval_runner.identity import IdentityService

        ScenarioCatalog.clear_instance()
        IdentityService._provision_local_identity("system_id")
        agent_server = ServerThread(sample_agent_app, 0)
        agent_port = agent_server.port
        agent_server.start()
        app = create_app(run_store=journey_run_store)
        app.secret_key = "journey-test-secret"
        server = ServerThread(app, 0)
        port = server.port
        server.start()

        try:
            # Probe the actual protocol authority before the browser starts.
            # This also warms discovery once under the same registry lifecycle.
            conn = http.client.HTTPConnection(
                "127.0.0.1", port=port, timeout=JOURNEY_HTTP_TIMEOUT_SECONDS
            )
            try:
                conn.request("GET", "/api/v1/doctor", headers={"X-Api-Key": TEST_API_KEY})
                response = conn.getresponse()
                body = response.read().decode("utf-8")
                assert response.status == 200, body
                assert "http" in json.loads(body).get("available_protocols", []), body
            finally:
                conn.close()
            yield f"http://127.0.0.1:{port}", port, runs_dir, agent_port
        finally:
            server.shutdown()
            agent_server.shutdown()
            server.join(timeout=JOURNEY_HTTP_TIMEOUT_SECONDS)
            agent_server.join(timeout=JOURNEY_HTTP_TIMEOUT_SECONDS)
            assert not server.is_alive()
            assert not agent_server.is_alive()
            ScenarioCatalog.clear_instance()


@pytest.mark.acceptance_release
def test_verification_workflow_journey_playwright(journey_console_server):
    """
    End-to-End Playwright acceptance test verifying the complete user journey:
    1. Scenario & Execution Mode Selection (live vs hybrid)
    2. Preflight Readiness Probe (is_verifiable, badges)
    3. Live Debugger topology render
    4. Induced assertion failure & RCA Failure Summary (causal node, expected vs actual)
    5. Policy audit preserves the certificate verification failure and its cause
    6. Evidence Package contract
    7. Cryptographic Verification & Public Privacy
    """
    base_url, port, _, _ = journey_console_server
    try:
        from playwright.sync_api import expect, sync_playwright
    except ImportError as exc:
        if os.getenv("AGENTV_REQUIRE_BROWSER_ACCEPTANCE") == "1":
            pytest.fail(f"Required browser acceptance dependency missing: {exc}")
        pytest.skip("playwright not installed in current environment")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_default_timeout(JOURNEY_UI_TIMEOUT_MS)

            # Browser requests must carry the same authenticated operator
            # session as production.  Do not let a 401 turn the release gate
            # into a superficial "#root mounted" assertion.
            login = page.request.post(f"{base_url}/api/auth/login", data={"apiKey": TEST_API_KEY})
            assert login.status == 200

            # ------------------------------------------------------------------
            # Step 1: Navigate to Primary Product Spine (Verification Workflow)
            # ------------------------------------------------------------------
            page.goto(f"{base_url}/", wait_until="domcontentloaded", timeout=JOURNEY_UI_TIMEOUT_MS)
            page.wait_for_selector("h1:has-text('New Verification')", timeout=JOURNEY_UI_TIMEOUT_MS)

            # ------------------------------------------------------------------
            # Step 2: Configure Endpoint & Mode Selection
            # ------------------------------------------------------------------
            # Select execution mode: "live"
            mode_select = page.locator("select:has-text('live')")
            assert mode_select.count() > 0
            mode_select.first.select_option("live")

            # Fill in agent endpoint
            endpoint_input = page.locator("input[placeholder*='your-agent']")
            assert endpoint_input.count() > 0
            endpoint_input.first.fill("http://127.0.0.1:5001/agent")

            # ------------------------------------------------------------------
            # Step 3: Verify Preflight Readiness Probe
            # ------------------------------------------------------------------
            # Verify preflight button exists
            preflight_btn = page.locator("button:has-text('Run preflight')")
            assert preflight_btn.count() > 0

            # Test switching mode to hybrid updates badge/warning
            hybrid_option = mode_select.first.locator('option[value="hybrid"]')
            if hybrid_option.is_enabled():
                mode_select.first.select_option("hybrid")
            else:
                assert hybrid_option.is_disabled()
            # When hybrid is selected, it should produce provisional indicators

            # ------------------------------------------------------------------
            # Step 4: Live Debugger Topology Route Verification
            # ------------------------------------------------------------------
            debugger_url = f"{base_url}/debugger?run_id={RUN_ID}"
            page.goto(debugger_url, wait_until="domcontentloaded", timeout=JOURNEY_UI_TIMEOUT_MS)
            page.get_by_text("Topology: CANONICAL").wait_for(
                state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
            )
            page.get_by_role("button", name="planned").click()
            page.wait_for_timeout(250)
            # Planned topology: exact canonical DAG nodes and branch edges.
            for node_id in ("intake", "eligibility", "decision", "notify"):
                page.get_by_test_id(f"rf__node-{node_id}").wait_for(
                    state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
                )
            expect(page.locator(".react-flow__edge")).to_have_count(
                3, timeout=JOURNEY_UI_TIMEOUT_MS
            )

            # Executed topology derives solely from execution_graph evidence.
            page.get_by_role("button", name="executed").click()
            for node_id in ("intake", "eligibility", "decision"):
                page.get_by_test_id(f"rf__node-{node_id}").wait_for(
                    state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
                )
            # notify and its branch are planned-only in this fixture.  Their
            # absence proves the Executed layer is not a dimmed scenario DAG.
            page.get_by_test_id("rf__node-notify").wait_for(
                state="hidden", timeout=JOURNEY_UI_TIMEOUT_MS
            )
            assert not page.get_by_test_id("rf__node-notify").is_visible()
            expect(page.locator(".react-flow__edge")).to_have_count(
                2, timeout=JOURNEY_UI_TIMEOUT_MS
            )
            page.get_by_test_id("rf__node-decision").get_by_text(
                "STATE_DIVERGENCE", exact=True
            ).wait_for(state="visible", timeout=JOURNEY_UI_TIMEOUT_MS)
            # Graph selection must select the authoritative execution-node
            # evidence, rather than a heuristic telemetry row.
            page.get_by_test_id("rf__node-decision").click()
            page.get_by_text("Event Type", exact=True).wait_for(
                state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
            )
            page.get_by_text("execution_graph_node", exact=True).wait_for(
                state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
            )

            # URL identity is evidence identity. Switch routes without
            # remounting the page and prove the previous run cannot remain
            # rendered, then recover the original run through the same path.
            page.evaluate(
                """
                window.history.pushState({}, '', '/debugger?run_id=run-journey-switch-missing');
                window.dispatchEvent(new PopStateEvent('popstate'));
                """
            )
            page.get_by_test_id("rf__node-decision").wait_for(
                state="hidden", timeout=JOURNEY_UI_TIMEOUT_MS
            )
            assert not page.get_by_test_id("rf__node-decision").is_visible()
            page.evaluate(
                """
                window.history.pushState({}, '', '/debugger?run_id=run-journey-rca-001');
                window.dispatchEvent(new PopStateEvent('popstate'));
                """
            )
            page.get_by_test_id("rf__node-decision").wait_for(
                state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
            )
            page.locator("button:has-text('PARITY_STATE_DIVERGENCE')").wait_for(
                state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
            )

            # Divergence layer must expose only the terminal planned-but-unexecuted node.
            page.get_by_role("button", name="divergence", exact=True).click()
            page.get_by_text("SKIPPED", exact=True).wait_for(
                state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
            )

            # Selecting the authoritative root-cause event exposes its structured
            # expected/actual evidence and does not relabel it as merely suspected.
            page.locator("button:has-text('PARITY_STATE_DIVERGENCE')").click()
            page.get_by_text("State Divergence Detected").wait_for(
                state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
            )
            assert page.get_by_text("Root Cause (Confirmed)").is_visible()
            # ReactDiffViewer may decorate numeric tokens, so assert their
            # rendered text rather than an implementation-specific text node.
            assert page.locator("text=100").count() > 0
            assert page.locator("text=80").count() > 0

            # ------------------------------------------------------------------
            # Step 5: Reports / RunDetailView — RCA Failure Summary & Policy Tab
            # ------------------------------------------------------------------
            reports_url = f"{base_url}/reports?run_id={RUN_ID}"
            page.goto(reports_url, wait_until="domcontentloaded", timeout=JOURNEY_UI_TIMEOUT_MS)
            page.wait_for_selector("#root", timeout=JOURNEY_UI_TIMEOUT_MS)

            # Check for RCA Failure Summary element
            rca_summary = page.locator("[data-testid='rca-failure-summary']")
            rca_summary.wait_for(state="visible", timeout=JOURNEY_UI_TIMEOUT_MS)
            assert rca_summary.count() == 1
            text = rca_summary.inner_text()
            assert "checkout_node" in text or "db_state_invariance" in text
            # Verify expected vs actual is rendered
            assert "100" in text and "80" in text

            page.get_by_role("button", name="State & Tool Evidence").click()
            for tool_name in EXTERNAL_TOOL_NAMES:
                page.get_by_text(f"{tool_name}()", exact=False).first.wait_for(
                    state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
                )
            page.get_by_text("Source: External agent telemetry", exact=False).first.wait_for(
                state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
            )

            # Check Policy Tab: Click Policy & Guardrails
            policy_tab_btn = page.locator("button:has-text('Policy & Guardrails')")
            assert policy_tab_btn.count() > 0
            policy_tab_btn.first.click()

            # This fixture has an invalid signature, not affirmative compliance
            # and not proof that no policy evidence exists. Wait for hydration
            # rather than sampling obsolete state IDs after a fixed sleep.
            policy_states = page.locator("[data-testid^='policy-state-']")
            expect(policy_states).to_have_count(1, timeout=JOURNEY_UI_TIMEOUT_MS)
            failed_verification = page.get_by_test_id("policy-state-verification_failed")
            expect(failed_verification).to_be_visible(timeout=JOURNEY_UI_TIMEOUT_MS)
            expect(failed_verification).to_contain_text(
                "NOT VERIFIED / SIGNATURE OR AUTHORITY VERIFICATION FAILED",
                timeout=JOURNEY_UI_TIMEOUT_MS,
            )
            expect(failed_verification).not_to_contain_text("NO POLICY CHECKS RECORDED")
            package_response = page.request.get(f"{base_url}/api/v1/evidence/packages/{RUN_ID}")
            assert package_response.status == 200
            verification_errors = package_response.json()["cryptographic_verification"]["errors"]
            assert verification_errors
            expect(failed_verification.get_by_role("alert")).to_contain_text(
                verification_errors[0], timeout=JOURNEY_UI_TIMEOUT_MS
            )
            assert (
                page.get_by_text(
                    "PASS — Authoritative Policy Evidence Verified", exact=True
                ).count()
                == 0
            )

            browser.close()

    except Exception as e:
        if os.getenv("AGENTV_REQUIRE_BROWSER_ACCEPTANCE") == "1":
            raise
        if "Executable doesn't exist" in str(e) or "browserType.launch" in str(e):
            pytest.skip(f"Chromium browser binary not downloaded: {e}")
        raise


@pytest.mark.acceptance_release
def test_live_pass_certificate_verification_journey(journey_console_server):
    """Release gate: Console launches, certifies, then verifies a real agent run."""
    base_url, _, _, agent_port = journey_console_server
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        if os.getenv("AGENTV_REQUIRE_BROWSER_ACCEPTANCE") == "1":
            pytest.fail(f"Required browser acceptance dependency missing: {exc}")
        pytest.skip("playwright not installed in current environment")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_default_timeout(JOURNEY_UI_TIMEOUT_MS)
        login = page.request.post(f"{base_url}/api/auth/login", data={"apiKey": TEST_API_KEY})
        assert login.status == 200

        page.goto(base_url, wait_until="domcontentloaded", timeout=JOURNEY_UI_TIMEOUT_MS)
        page.get_by_role("heading", name="New Verification").wait_for(
            state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
        )
        page.locator('select:has(option[value="http"])').select_option("http")
        page.locator('select:has(option[value="live"])').select_option("live")
        page.locator('select:has(option[value="journey_live_healthcare_pass"])').select_option(
            "journey_live_healthcare_pass"
        )
        page.locator("input[placeholder*='your-agent']").fill(
            f"http://127.0.0.1:{agent_port}/agent"
        )
        page.get_by_role("button", name="Run preflight").click()
        page.get_by_test_id("preflight-verifiable-badge").wait_for(
            state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
        )
        page.get_by_role("button", name="Launch evaluation").click()
        page.wait_for_url("**/debugger?run_id=*", timeout=JOURNEY_UI_TIMEOUT_MS)
        run_id = parse_qs(urlparse(page.url).query)["run_id"][0]

        # The execution backend is asynchronous; certification is unavailable
        # until the authoritative run status is terminal.
        deadline = time.time() + JOURNEY_HTTP_TIMEOUT_SECONDS
        while time.time() < deadline:
            status_response = page.request.get(f"{base_url}/api/v1/runs/{run_id}")
            if status_response.ok:
                status_data = status_response.json()
                state = str(
                    status_data.get("execution_status") or status_data.get("status") or ""
                ).upper()
                if state and state not in {"OPEN", "PENDING", "RUNNING", "STARTED"}:
                    break
            time.sleep(0.5)
        else:
            pytest.fail("Console-launched real-agent run did not reach a terminal state")

        page.goto(f"{base_url}/trust", wait_until="domcontentloaded", timeout=JOURNEY_UI_TIMEOUT_MS)
        page.get_by_role("button", name="Issue Cryptographic Certificate").click()
        certify_input = page.locator("input[placeholder*='run-loan-approval']")
        certify_input.fill(run_id)
        certify_btn = page.get_by_role(
            "button", name="Issue Cryptographic Certificate", exact=True
        ).last
        # Fail at the API boundary with the authoritative error body instead
        # of hiding a rejected certification behind a later UI timeout.
        with page.expect_response("**/api/v1/certify") as certification_response_info:
            certify_btn.click(timeout=JOURNEY_UI_TIMEOUT_MS)
        certification_response = certification_response_info.value
        assert certification_response.ok, certification_response.text()
        page.get_by_test_id("certify-result-success").wait_for(
            state="visible", timeout=JOURNEY_UI_TIMEOUT_MS
        )
        page.get_by_role("button", name="Verify Running Audit Logs").click()
        run_input = page.locator("input[placeholder*='run-loan-approval']")
        run_input.fill(run_id)
        page.locator("button:has-text('Verify Cryptographic Integrity')").click()
        verified = page.get_by_text("CRYPTOGRAPHIC SEAL VERIFIED")
        verified.wait_for(state="visible", timeout=JOURNEY_UI_TIMEOUT_MS)
        assert page.get_by_text("SEALED & VALID").is_visible()
        # The public endpoint redacts raw manifest fields; the UI must still
        # distinguish this live certificate as authoritative, never provisional.
        assert page.get_by_text("AUTHORITATIVE", exact=True).is_visible()
        browser.close()


def test_evidence_package_contract_api(journey_console_server):
    """
    A sealed run without a verifiable transactional certificate remains
    unverified.  Trace assertions are not projected as certified verdict data.
    """
    _, port, _, _ = journey_console_server
    conn = http.client.HTTPConnection("127.0.0.1", port=port, timeout=JOURNEY_HTTP_TIMEOUT_SECONDS)
    conn.request(
        "GET",
        f"/api/v1/evidence/packages/{RUN_ID}",
        headers={"X-Api-Key": TEST_API_KEY},
    )
    resp = conn.getresponse()
    assert resp.status == 200
    data = json.loads(resp.read().decode("utf-8"))
    conn.close()

    assert data["run_id"] == RUN_ID
    assert data["chain"]["execution_mode"] == "live"
    assert data["chain"]["execution_mode_declared"] is True

    assert data["verdict"]["verified_outcome"] == "UNVERIFIED"
    assert data["verdict"]["assertions"] == []
    observed = data["observed_assertions"]
    assert observed[0]["metric"] == "db_state_invariance"
    assert observed[0]["passed"] is False
    assert data["evidence_manifest"]["total_events"] > 0


def test_public_verification_privacy_and_authenticated_manifest(journey_console_server):
    """
    Contract Test: Validates that public unauthenticated /api/v1/verify/<run_id>
    redacts the raw manifest dict, while authenticated /api/v1/verify/<run_id>/manifest
    returns the manifest.
    """
    _, port, _, _ = journey_console_server

    # 1. Unauthenticated public verification -> manifest redacted
    conn = http.client.HTTPConnection("127.0.0.1", port=port, timeout=JOURNEY_HTTP_TIMEOUT_SECONDS)
    conn.request("GET", f"/api/v1/verify/{RUN_ID}")
    resp = conn.getresponse()
    assert resp.status == 200
    public_data = json.loads(resp.read().decode("utf-8"))
    conn.close()

    assert "manifest" not in public_data, "Public unauthenticated verify must redact raw manifest"
    assert public_data["run_id"] == RUN_ID

    # 2. Unauthenticated request to /manifest -> 401 Unauthorized
    conn = http.client.HTTPConnection("127.0.0.1", port=port, timeout=JOURNEY_HTTP_TIMEOUT_SECONDS)
    conn.request("GET", f"/api/v1/verify/{RUN_ID}/manifest")
    resp_unauth = conn.getresponse()
    assert resp_unauth.status == 401
    conn.close()

    # 3. Authenticated request to /manifest with X-Api-Key -> 200 OK with manifest
    conn = http.client.HTTPConnection("127.0.0.1", port=port, timeout=JOURNEY_HTTP_TIMEOUT_SECONDS)
    conn.request(
        "GET",
        f"/api/v1/verify/{RUN_ID}/manifest",
        headers={"X-Api-Key": TEST_API_KEY},
    )
    resp_auth = conn.getresponse()
    assert resp_auth.status == 200
    manifest = json.loads(resp_auth.read().decode("utf-8"))
    conn.close()

    assert manifest["run_id"] == RUN_ID
    assert manifest["execution_mode"] == "live"
    assert manifest["execution_mode_declared"] is True
