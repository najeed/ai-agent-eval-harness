import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import eval_runner.simulators as simulators
from eval_runner.plugins import BaseEvalPlugin, manager
from eval_runner.tool_sandbox import ToolSandbox


@pytest.mark.parametrize("profile", ["offline", "live", "trusted_host", "invalid"])
def test_simulator_profile_validation_and_terminal_boundary(monkeypatch, profile):
    from eval_runner.simulation_safety import execution_profile, require_live, require_terminal

    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", profile)
    if profile == "invalid":
        with pytest.raises(ValueError, match="Unknown"):
            execution_profile()
        return
    assert execution_profile() == profile
    if profile == "offline":
        with pytest.raises(PermissionError, match="External"):
            require_live()
    else:
        require_live()
    host = simulators.SubprocessJailProvider()
    if profile == "trusted_host":
        require_terminal(host)
    else:
        with pytest.raises(PermissionError, match="isolated"):
            require_terminal(host)
    host.isolated = True
    require_terminal(host)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["api", "terminal", "iot", "base"])
@pytest.mark.parametrize("failure", ["before", "after", "twice", "none"])
async def test_simulator_middleware_aliases_are_fail_closed(action, failure, monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    sim, alias = {
        "api": (simulators.ApiSimulator(), "GET"),
        "terminal": (simulators.TerminalSimulator(), "echo ignored"),
        "iot": (simulators.IoTSimulator(), "iot_update"),
        "base": (simulators.BaseSimulator(), "custom"),
    }[action]
    handler = {
        "api": "api_request",
        "terminal": "terminal_execute",
        "iot": "iot_update",
        "base": "custom",
    }[action]
    calls = []

    async def operation(params):
        calls.append(params)
        return {"status": "success"}

    setattr(sim, f"handle_{handler}", operation)

    class Guard(simulators.SimulatorMiddleware):
        async def process_action(self, simulator, name, params, next_call):
            assert name == handler
            if failure == "before":
                raise RuntimeError("before")
            value = await next_call()
            if failure == "after":
                raise RuntimeError("after")
            if failure == "twice":
                await next_call()
            return value

    sim.register_middleware(Guard())
    if failure == "none":
        assert (await sim.execute(alias, {}))["status"] == "success"
    else:
        with pytest.raises(RuntimeError):
            await sim.execute(alias, {})
    assert len(calls) == (0 if failure == "before" else 1)
    await sim.cleanup()


def test_simulator_observation_validity_and_payload_normalization():
    from eval_runner.simulation_safety import SimulatorObservation, observation_value

    assert observation_value("db", SimulatorObservation("db", {"tables": {}})) == {"tables": {}}
    assert observation_value("legacy", {"state": 1}) == {"state": 1}
    for invalid in (
        SimulatorObservation("other"),
        SimulatorObservation("db", valid=False),
        SimulatorObservation("db", complete=False),
        SimulatorObservation("db", error="bad"),
        {"error": "bad"},
        {"complete": False},
        None,
    ):
        with pytest.raises(ValueError):
            observation_value("db", invalid)
    result = simulators.ShimResultProxy(
        {
            "status": "success",
            "issues": [1],
            "messages": [2],
            "matches": [3],
            "token": "test",
            "payload": {"business": 4},
            "dna": {"private": "secret"},
            "secret_key": "private",
        }
    )
    assert result["payload"] == {
        "issues": [1],
        "messages": [2],
        "matches": [3],
        "token": "test",
        "business": 4,
    }
    assert "dna" not in result and "secret_key" not in result


@pytest.mark.asyncio
async def test_simulator_business_results_support_followup_operations():
    jira = simulators.JiraSimulator()
    created = simulators.ShimResultProxy(
        await jira.execute("jira_create", {"summary": "New issue"})
    )
    issue_id = created["payload"]["id"]
    assert created["payload"]["issue"]["summary"] == "New issue"
    updated = simulators.ShimResultProxy(
        await jira.execute("jira_update", {"id": issue_id, "status": "Done"})
    )
    assert updated["payload"]["new_status"] == "Done"
    knowledge = simulators.KnowledgeBaseSimulator()
    searched = simulators.ShimResultProxy(
        await knowledge.execute("kb_search", {"query": "onboarding"})
    )
    assert searched["payload"]["results"]
    assert searched["payload"]["total"] >= 1
    await jira.cleanup()
    await knowledge.cleanup()


@pytest.mark.asyncio
async def test_database_guest_authorization_actual_state_and_bounds(tmp_path):
    from sqlalchemy import text
    from sqlalchemy.exc import DatabaseError

    from eval_runner.database_observation import actual_snapshot, sql_guard

    sim = simulators.DatabaseSimulator()
    sim.terminal_jail = tmp_path
    for query in (
        "DELETE FROM _forensic_audit_log",
        "SELECT * FROM _forensic_audit_log",
        "DROP TRIGGER _audit_insert_users",
        "PRAGMA writable_schema=ON",
        "ATTACH DATABASE ':memory:' AS other",
        "CREATE TRIGGER attack AFTER INSERT ON users BEGIN SELECT 1; END",
        "SELECT load_extension('untrusted')",
    ):
        result = await sim.handle_database_query({"query": query})
        assert result["status"] == "error", query
    assert (
        await sim.handle_database_query({"query": "UPDATE users SET role='operator' WHERE id=1"})
    )["status"] == "success"
    snapshot = (await sim.get_snapshot()).unwrap()
    assert snapshot["tables"]["users"][0]["role"] == "operator"
    assert "_forensic_audit_log" not in snapshot["tables"]
    reference = sim.query_bounded_reference(
        "users", "SELECT id FROM users ORDER BY id", max_items=2, max_bytes=100
    )
    assert reference.result_count == 1
    assert reference.provenance["complete"] is True
    for selector in ("DELETE FROM users", "PRAGMA journal_mode=OFF"):
        with pytest.raises(DatabaseError):
            sim.query_bounded_reference("users", selector)
    with pytest.raises(DatabaseError, match="too big"):
        sim.query_bounded_reference("users", "SELECT randomblob(1000000) AS oversized")
    for limits in ({"max_bytes": 1}, {"max_items": 0}, {"max_bytes": -1}, {"max_items": True}):
        with pytest.raises(ValueError):
            sim.query_bounded_reference(
                "users", {"query": "SELECT * FROM users ORDER BY id"}, **limits
            )
    with pytest.raises(ValueError, match="budget"):
        actual_snapshot(sim._engine, 1, 1)
    await sim.handle_database_query({"query": "INSERT INTO users(email) VALUES ('second@test')"})
    with pytest.raises(ValueError, match="budget"):
        sim.query_bounded_reference("users", "SELECT id FROM users ORDER BY id", max_items=1)
    # Trusted inspection establishes evidence survived rejected guest tampering.
    with sim._engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM _forensic_audit_log")).scalar() >= 2
        with sql_guard(conn, read_only=True):
            with pytest.raises(DatabaseError):
                conn.execute(text("CREATE TABLE forbidden(id INTEGER)"))
    await sim.cleanup()


@pytest.mark.asyncio
async def test_database_observation_enforces_complete_byte_and_query_budgets(tmp_path, monkeypatch):
    from sqlalchemy.exc import DatabaseError

    from agentv_runtime.canonical import canonical_json_encode
    from eval_runner.database_observation import actual_snapshot, sql_guard

    sim = simulators.DatabaseSimulator()
    sim.terminal_jail = tmp_path
    sim.observation_source = "loan_db"
    assert (await sim.get_snapshot()).source == "loan_db"
    snapshot = (await sim.get_snapshot()).unwrap()
    # Rows alone fit; the named table projection does not.
    row_budget = len(canonical_json_encode(snapshot["tables"]["users"]))
    with pytest.raises(ValueError, match="byte budget"):
        actual_snapshot(sim._engine, 100, row_budget)
    clock = iter([0.0, 3.0])
    with sim._engine.connect() as connection:
        with monkeypatch.context() as scoped:
            scoped.setattr(
                "eval_runner.database_observation.time.monotonic", lambda: next(clock, 3.0)
            )
            with (
                sql_guard(connection, read_only=True),
                pytest.raises(DatabaseError, match="interrupted"),
            ):
                connection.exec_driver_sql(
                    "WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 "
                    "FROM seq WHERE n<100000) SELECT sum(n) FROM seq"
                )
        # The authorization/progress callbacks are removed even after failure.
        assert connection.exec_driver_sql("SELECT 1").scalar() == 1
    await sim.cleanup()


@pytest.mark.asyncio
async def test_simulator_offline_resources_and_contracts(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENTV_SIMULATION_PROFILE", raising=False)
    for sim, action, params in (
        (simulators.TerminalSimulator(), "terminal_execute", {"cmd": "echo unsafe"}),
        (simulators.BrowserSimulator(), "browser_go", {"url": "https://example.com"}),
        (simulators.GitSimulator(), "git_clone", {"url": "https://example.com/repo"}),
        (simulators.GitSimulator(), "git_push", {}),
    ):
        with pytest.raises(PermissionError):
            await sim.execute(action, params)
        await sim.cleanup()
    db = simulators.DatabaseSimulator(
        config={"primary_db": {"connection": "postgresql://external/db"}}
    )
    with pytest.raises(PermissionError):
        db._get_engine()
    await db.cleanup()
    memory = simulators.DatabaseSimulator(
        config={"primary_db": {"connection": "sqlite:///:memory:"}}
    )
    assert (await memory.get_snapshot()).unwrap()["tables"]["users"]
    await memory.cleanup()
    api = simulators.ApiSimulator()
    assert (await api.execute("POST", {"path": "/api/v1/health"}))["status"] == "error"
    monkeypatch.setenv("IS_LIVE", "true")
    with pytest.raises(PermissionError):
        await api.execute("api_request", {"url": "https://example.com"})
    await api.cleanup()
    calendar = simulators.CalendarSimulator()
    assert calendar.handle_calendar_book({"time": "slot"})["status"] == "success"
    for params in ({"time": "slot"}, {}, {"time": "new", "end": "later"}):
        assert calendar.handle_calendar_book(params)["status"] == "error"
    vector = simulators.VectorDBSimulator()
    assert vector.handle_vector_upsert({"id": "a", "values": [1]})["upserted_count"] == 1
    assert (
        vector.handle_vector_upsert({"vectors": [{"id": "a", "values": [2]}]})["status"]
        == "success"
    )
    assert vector.state["vectors"] == [{"id": "a", "values": [2]}]
    for params in ({}, {"vectors": []}, {"vectors": "bad"}, {"vectors": [None]}, {"id": ""}):
        assert vector.handle_vector_upsert(params)["status"] == "error"
    security = simulators.SecuritySimulator(
        config={"identities": {"person": {"credential": "synthetic", "scopes": ["read"]}}}
    )
    for params in (
        {},
        {"identity": "person"},
        {"identity": "person", "credential": "bad"},
        {"identity": "person", "credential": "synthetic", "scope": "admin"},
    ):
        assert (await security.handle_security_auth(params))["status"] == "error"
    assert (
        await security.handle_security_auth(
            {"identity": "person", "credential": "synthetic", "scope": "read"}
        )
    )["status"] == "success"
    for sim in (calendar, vector, security):
        await sim.cleanup()


@pytest.mark.asyncio
async def test_base_simulator_logic():
    """Verify base simulator dispatch, state isolation, and hooks."""
    base = simulators.BaseSimulator({"init_key": "init_val", "active": True})
    assert base.state["init_key"] == "init_val"

    # 1. Dispatch
    res = await base.execute("invalid_action", {})
    assert res["status"] == "error"
    assert "Unknown action" in res["message"]

    # 2. Immutability
    snapshot = await base.get_snapshot()
    assert snapshot == base.state
    assert snapshot is not base.state

    # 3. on_poll (Liveness)
    assert await base.on_poll("active", {"expected_value": True}) is True
    assert await base.on_poll("active", {"expected_value": False}) is False
    assert await base.on_poll("active", {}) is True  # Truthiness
    with pytest.raises(ValueError, match="Unsupported polling"):
        await base.on_poll("missing", {})

    # 4. on_verify (Forensics)
    assert (await base.on_verify({}))["status"] == "error"
    assert (await base.on_verify({"criteria": {"active": True}}))["status"] == "success"
    res_err = await base.on_verify({"criteria": {"active": False}})
    assert res_err["status"] == "error"
    assert "State mismatch" in res_err["message"]


@pytest.mark.asyncio
async def test_git_simulator_logic(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    """Verify Git shim with mock repo and path safety."""
    git = simulators.GitSimulator()
    git.terminal_jail = tmp_path

    # A push cannot succeed without an active repository.
    assert (await git.execute("git_push", {}))["status"] == "error"

    # Error: No URL
    res = await git.execute("git_clone", {})
    assert res["status"] == "error"

    # Success: Clone
    with patch("git.Repo.clone_from") as mock_clone:
        res = await git.execute("git_clone", {"url": "https://github.com/test/repo"})
        assert res["status"] == "success"
        mock_clone.assert_called_once()

    # Hit _get_repo logic for existing repo
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / ".git").mkdir()
    with patch("git.Repo") as mock_repo_init:
        git._repo = None  # Force re-fetch
        repo = git._get_repo()
        assert repo is not None
        mock_repo_init.assert_called_with(repo_dir)

    # Success: Add & Commit
    with patch("git.Repo") as mock_repo_class:
        mock_repo = mock_repo_class.return_value
        git._repo = mock_repo

        res = await git.execute("git_add", {"files": ["file1.txt"]})
        assert res["status"] == "success"
        mock_repo.index.add.assert_called_with(["file1.txt"])

        mock_commit = MagicMock()
        mock_commit.hexsha = "abc123"
        mock_repo.index.commit.return_value = mock_commit

        res = await git.execute("git_commit", {"message": "feat: test"})
        assert res["status"] == "success"
        assert res["dna"]["commit_sha"] == "abc123"

    # Exception Handling (Add/Commit/Clone)
    with patch("git.Repo") as mock_repo_class:
        mock_repo = mock_repo_class.return_value
        git._repo = mock_repo
        mock_repo.index.add.side_effect = Exception("ADD FAIL")
        assert (await git.execute("git_add", {"files": ["x"]}))["status"] == "error"

        mock_repo.index.commit.side_effect = Exception("GIT FAIL")
        res = await git.execute("git_commit", {"message": "fail"})
        assert res["status"] == "error"
        assert "GIT FAIL" in res["message"]

    # No repo error path
    git._repo = None
    with patch("eval_runner.simulators.GitSimulator._get_repo", return_value=None):
        assert (await git.execute("git_commit", {}))["status"] == "error"

    with patch("git.Repo.clone_from", side_effect=Exception("CLONE FAIL")):
        assert (await git.execute("git_clone", {"url": "u"}))["status"] == "error"

    await git.cleanup()


@pytest.mark.asyncio
async def test_jira_simulator_logic():
    """Verify Jira shim issue lifecycle and errors."""
    jira = simulators.JiraSimulator()
    # Create
    res = await jira.execute("jira_create", {"summary": "critical bug"})
    assert res["status"] == "success"
    issue_id = res["id"]

    # Update
    res = await jira.execute("jira_update", {"id": issue_id, "status": "In Progress"})
    assert res["status"] == "success"

    # Error: Update missing
    res = await jira.execute("jira_update", {"id": "NON-EXISTENT", "status": "Done"})
    assert res["status"] == "error"

    # List/Verify
    res = await jira.execute("jira_list", {})
    assert res["status"] == "success"
    issue = next(i for i in jira.state["issues"] if i["id"] == issue_id)
    assert issue["status"] == "In Progress"


@pytest.mark.asyncio
async def test_database_simulator_logic(tmp_path):
    """Verify Database shim with SQLite engine and forensic snapshots."""
    db = simulators.DatabaseSimulator()
    db.terminal_jail = tmp_path

    # Query existing
    res = await db.execute("database_query", {"query": "SELECT * FROM users"})
    assert res["status"] == "success"
    assert len(res["payload"]["rows"]) >= 1

    # Insert
    await db.execute(
        "database_query", {"query": "INSERT INTO users (email, role) VALUES ('a@b.com', 'admin')"}
    )
    # Update & Delete
    await db.execute("database_query", {"query": "UPDATE users SET role='user' WHERE id=1"})
    await db.execute("database_query", {"query": "DELETE FROM users WHERE id=1"})

    # Actual state survives update/delete without reconstructing it from audit entries.
    snap = (await db.get_snapshot()).unwrap()
    assert snap["complete"] is True
    assert snap["tables"]["users"][0]["email"] == "a@b.com"
    assert all(row["id"] != 1 for row in snap["tables"]["users"])

    engine = db._engine
    db._engine = MagicMock()
    db._engine.connect.side_effect = RuntimeError("DB DEAD")
    with pytest.raises(ValueError, match="DB DEAD"):
        (await db.get_snapshot()).unwrap()
    db._engine = engine

    # Error: Invalid SQL
    db._engine = None  # Restore
    res = await db.execute("database_query", {"query": "DROP TABLE non_existent"})
    assert res["status"] == "error"

    # Exception in execution
    with patch("sqlalchemy.text", side_effect=Exception("SQL FAIL")):
        res_e = await db.execute("database_query", {"query": "SELECT"})
        assert res_e["status"] == "error"

    await db.cleanup()


@pytest.mark.asyncio
async def test_terminal_simulator_logic(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    """Verify Terminal shim with subprocess execution and security."""
    term = simulators.TerminalSimulator()
    term.terminal_jail = tmp_path

    # Security: Path traversal
    res = await term.execute("terminal_execute", {"cmd": "cd ../../etc/passwd"})
    assert res["status"] == "error"
    assert "Security Violation" in res["message"]

    # Execution: Python script
    cmd = f"{sys.executable} -c \"print('hello-world')\""
    res = await term.execute("terminal_execute", {"cmd": cmd})
    assert res["status"] == "success"
    assert "hello-world" in res["stdout"]

    # Subprocess Exception
    with patch("subprocess.run", side_effect=Exception("CRASH")):
        res = await term.execute("terminal_execute", {"cmd": "ls"})
        assert res["status"] == "error"
        assert "CRASH" in res["message"]

    # Timeout
    with patch("subprocess.run", side_effect=simulators.subprocess.TimeoutExpired(["echo"], 5.0)):
        res = await term.execute("terminal_execute", {"cmd": "sleep 10"})
        assert res["status"] == "error"
        assert "timed out" in res["message"]

    await term.cleanup()


@pytest.mark.asyncio
async def test_browser_simulator_logic(monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    """Verify Browser shim with Playwright mocks."""
    browser = simulators.BrowserSimulator()

    mock_pw = AsyncMock()
    mock_instance = AsyncMock()
    mock_browser = AsyncMock()
    mock_context = AsyncMock()
    mock_page = AsyncMock()

    mock_pw.start.return_value = mock_instance
    mock_instance.chromium.launch.return_value = mock_browser
    mock_browser.new_context.return_value = mock_context
    mock_context.new_page.return_value = mock_page

    mock_page.title.return_value = "AgentV Portal"
    mock_page.url = "https://agentv.ai"
    mock_page.goto = AsyncMock()

    with patch("playwright.async_api.async_playwright", return_value=mock_pw):
        res = await browser.execute("browser_go", {"url": "https://agentv.ai"})
        assert res["status"] == "success"
        assert res["title"] == "AgentV Portal"

        # Browser Exception
        mock_page.goto.side_effect = Exception("PAGE CRASH")
        res_err = await browser.execute("browser_go", {"url": "https://fail.com"})
        assert res_err["status"] == "error"

    await browser.cleanup()
    mock_browser.close.assert_called_once()


@pytest.mark.asyncio
async def test_api_simulator_logic(monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    """Verify API shim with mock/live modes and URL normalization."""
    api = simulators.ApiSimulator()

    # Invalid URL
    assert (await api.execute("api_request", {"url": ""}))["status"] == "error"

    # Mock Mode
    res = await api.execute("api_request", {"method": "GET", "path": "/api/v1/health"})
    assert res["status"] == "success"
    # Snapshot
    snap = await api.get_snapshot()
    assert "/api/v1/health" in snap["endpoints"]

    # Backward compatibility dispatch
    res_bc = await api.execute("POST", {"path": "/api/v1/health"})
    assert res_bc["status"] == "error"

    # Live Mode + Exception
    with patch("os.getenv", side_effect=lambda k, d=None: "true" if k == "IS_LIVE" else d):
        with patch("httpx.AsyncClient", side_effect=Exception("NET FAIL")):
            res = await api.execute("api_request", {"method": "GET", "url": "api.io"})
            assert res["status"] == "error"
            assert "NET FAIL" in res["message"]

    # Live Mode + Success + Normalization + Timeout Parse + Content
    with patch(
        "os.getenv",
        side_effect=lambda k, d=None: (
            "true" if k == "IS_LIVE" else "INVALID" if k == "SHIM_TIMEOUT" else d
        ),
    ):
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.is_success = True
        mock_resp.json.return_value = {"status": "ok"}
        mock_client.request.return_value = mock_resp

        with patch("httpx.AsyncClient", return_value=mock_client):
            res = await api.execute(
                "api_request", {"method": "POST", "url": "api.test/v1", "data": {"x": 1}}
            )
            assert res["status"] == "success"
            # Verify called correctly without positional mismatch
            args, kwargs = mock_client.request.call_args
            assert kwargs["method"] == "POST"
            assert kwargs["url"] == "http://api.test/v1"
            assert kwargs["json"] == {"x": 1}

    await api.cleanup()


@pytest.mark.asyncio
async def test_hotswap_and_discovery_guardrails(tmp_path):
    """Verify dynamic shim registration and discovery/filtering protocols."""

    class CustomShim:
        def __init__(self, **kwargs):
            pass

        async def execute(self, action, params):
            return {"status": "success", "payload": {"msg": "custom-ok"}}

    class CustomPlugin(BaseEvalPlugin):
        def on_register_simulators(self, registry):
            registry["custom"] = CustomShim

    plugin = CustomPlugin()
    manager.plugins.append(plugin)

    try:
        # Discovery
        registry = simulators.get_simulator_registry()
        assert "custom" in registry

        # Sandbox Filtering
        from eval_runner import config

        with patch.object(config, "GLOBAL_ENABLED_SHIMS", config.GLOBAL_ENABLED_SHIMS + ["custom"]):
            scen = {"id": "t", "enabled_shims": ["custom"]}
            sandbox = ToolSandbox(scen, workspace_root=tmp_path)
            res = await sandbox.execute("custom_action", {})
            assert res["status"] == "success"
            assert res["payload"]["msg"] == "custom-ok"

    finally:
        manager.plugins.remove(plugin)


# --- Coverage booster for simulators.py ---


@pytest.mark.asyncio
async def test_base_simulator_cleanup_no_instances():
    from eval_runner.simulators import BaseSimulator

    sim = BaseSimulator()
    # Delete _instances to trigger 171->exit branch
    if hasattr(BaseSimulator, "_instances"):
        delattr(BaseSimulator, "_instances")
    await sim.cleanup()


@pytest.mark.asyncio
async def test_git_simulator_no_git_exists(tmp_path):
    from eval_runner.simulators import GitSimulator

    sim = GitSimulator(config={"terminal_jail": str(tmp_path)})
    # Should return None if .git doesn't exist (242->244 branch)
    repo = sim._get_repo()
    assert repo is None


@pytest.mark.asyncio
async def test_database_simulator_db_uri_in_config(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    from eval_runner.simulators import DatabaseSimulator

    db_path = tmp_path / "custom.db"
    # Provide Connection string in connection config (462->468 branch)
    config = {"primary_db": {"connection": f"sqlite:///{str(db_path).replace('\\', '/')}"}}
    sim = DatabaseSimulator(config=config)
    # Triggers table provisioning on custom DB path
    snapshot = await sim.get_snapshot()
    assert snapshot.unwrap()["complete"] is True


@pytest.mark.asyncio
async def test_database_simulator_non_select_row_returning_query(tmp_path):
    from eval_runner.simulators import DatabaseSimulator

    sim = DatabaseSimulator()
    sim.terminal_jail = tmp_path
    # Guest PRAGMA cannot disable controls.
    res = await sim.handle_database_query({"query": "PRAGMA table_info(users)"})
    assert res["status"] == "error"


@pytest.mark.asyncio
async def test_database_simulator_delete_untracked_and_multiple_rows(tmp_path):
    from eval_runner.simulators import DatabaseSimulator

    sim = DatabaseSimulator()
    sim.terminal_jail = tmp_path

    # Initialize engine first
    engine = sim._get_engine()

    # 1. Log a DELETE audit entry for untracked row (695->664 branch)
    # We directly execute query to insert forensic event manually
    from sqlalchemy import text

    with engine.connect() as conn:
        conn.execute(
            text(
                "INSERT INTO _forensic_audit_log "
                "(table_name, action, row_identity, old_data) "
                "VALUES ('users', 'DELETE', '999', 'null')"
            )
        )

        # 2. Add multiple rows to the same table (702->704 branch)
        conn.execute(
            text(
                "INSERT INTO _forensic_audit_log "
                "(table_name, action, row_identity, new_data) "
                "VALUES ('users', 'INSERT', '1', '{\"username\": \"alice\"}')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO _forensic_audit_log "
                "(table_name, action, row_identity, new_data) "
                "VALUES ('users', 'INSERT', '2', '{\"username\": \"bob\"}')"
            )
        )
        conn.commit()

    snapshot = (await sim.get_snapshot()).unwrap()
    # Fabricated audit entries cannot override actual state.
    assert snapshot["tables"]["users"][0]["email"] == "admin@test.com"
    assert len(snapshot["tables"]["users"]) == 1
    await sim.cleanup()


@pytest.mark.asyncio
async def test_cloud_simulator_poll_instance_not_found():
    from eval_runner.simulators import CloudSimulator

    sim = CloudSimulator()
    sim.state["instances"] = []
    # Poll non-existent instance (851->855 branch)
    res = await sim.on_poll("instance_running", {"instance_id": "i-999"})
    assert res is False


@pytest.mark.asyncio
async def test_terminal_simulator_jail_cleanup_exceptions():
    from eval_runner.simulators import BaseJailProvider, TerminalSimulator

    # 1. Test when jail_provider is None (871->881 branch)
    sim = TerminalSimulator()
    sim.jail_provider = None
    await sim.cleanup()

    # 2. Test when cleanup raises exception (875-878 branch)
    class CrashingJailProvider(BaseJailProvider):
        async def execute_command(self, cmd, cwd, env, timeout):
            return {}

        async def cleanup(self, run_id):
            raise ValueError("Cleanup failure")

    sim2 = TerminalSimulator()
    sim2.set_jail_provider(CrashingJailProvider())
    await sim2.cleanup()  # should log error but not crash
    assert sim2.state["cleaned_up"] is False


@pytest.mark.asyncio
async def test_terminal_simulator_cd_absolute_and_execution_exception(monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    from eval_runner.simulators import BaseJailProvider, TerminalSimulator

    sim = TerminalSimulator()
    # Mock jail path
    sim.terminal_jail = "/"

    # 1. cd to absolute path (905 branch)
    # Using a path within jail to pass is_path_safe
    res = await sim.handle_terminal_execute({"cmd": "cd /"})
    assert res["status"] == "success"

    # 2. Execute command raises exception (926-927 branch)
    class ExceptionJailProvider(BaseJailProvider):
        async def execute_command(self, cmd, cwd, env, timeout):
            raise RuntimeError("Execution failed")

        async def cleanup(self, run_id):
            pass

    sim.set_jail_provider(ExceptionJailProvider())
    res_err = await sim.handle_terminal_execute({"cmd": "ls"})
    assert "Execution Error" in res_err["message"]


@pytest.mark.asyncio
async def test_browser_simulator_cleanup_no_browser():
    from eval_runner.simulators import BrowserSimulator

    sim = BrowserSimulator()
    sim._browser = None
    sim._playwright = None
    # cleanup when both are None (1015->1017 and 1017->exit branches)
    await sim.cleanup()


@pytest.mark.asyncio
async def test_cicd_simulator_poll_build_not_found():
    from eval_runner.simulators import CICDSimulator

    sim = CICDSimulator()
    sim.state["builds"] = []
    # Poll non-existent build (1112->1117 branch)
    res = await sim.on_poll("build_complete", {"build_id": "b-999"})
    assert res is False


@pytest.mark.asyncio
async def test_miscellaneous_shims_logic():
    """Verify high-level shims coverage."""
    # Cloud
    cloud = simulators.CloudSimulator()
    res = await cloud.execute("cloud_launch", {"type": "t2.micro"})
    iid = res["instance_id"]
    assert await cloud.on_poll("instance_running", {"instance_id": iid}) is True
    assert await cloud.on_poll("unknown", {}) is False
    assert next(i for i in cloud.state["instances"] if i["id"] == iid)["status"] == "running"

    # CICD
    cicd = simulators.CICDSimulator()
    res = await cicd.execute("cicd_deploy", {"environment": "prod"})
    bid = res["build_id"]
    await cicd.on_poll("build_complete", {"build_id": bid})
    assert cicd.state["builds"][-1]["status"] == "success"

    # ERP
    erp = simulators.ERPSimulator()
    assert (await erp.execute("erp_create_order", {"item": "X"}))["status"] == "success"

    # Social/Slack/Email/CRM/Stripe/KB/Support/Vector/IoT
    for shim_class, action, params in [
        (simulators.SocialMediaSimulator, "social_post", {"text": "hi"}),
        (simulators.SlackSimulator, "slack_send", {"channel": "#dev", "message": "hi"}),
        (simulators.EmailSimulator, "email_send", {"to": "a@b.com", "body": "hi"}),
        (simulators.EmailSimulator, "email_list", {}),
        (simulators.CalendarSimulator, "calendar_book", {"title": "X", "time": "2030-01-01T10:00"}),
        (simulators.CRMSimulator, "crm_update_lead", {"id": "L101", "status": "OK"}),
        (simulators.StripeSimulator, "stripe_charge", {"amount": 100}),
        (simulators.KnowledgeBaseSimulator, "kb_search", {"query": "q"}),
        (simulators.SupportDeskSimulator, "support_close", {"id": "TKT-123"}),
        (simulators.VectorDBSimulator, "vector_query", {"vec": [0, 1]}),
        (simulators.IoTSimulator, "iot_update", {"device": "lights", "state": "off"}),
    ]:
        shim = shim_class()
        res = await shim.execute(action, params)
        assert res["status"] == "success"
        # Hit truthiness on_poll for Social
        if shim_class == simulators.SocialMediaSimulator:
            assert await shim.on_poll("post_confirmed", {"post_id": res["id"]}) is True
            assert await shim.on_poll("post_confirmed", {"post_id": "missing"}) is False

        await shim.cleanup()

    # Specialized Errors
    assert (await simulators.CRMSimulator().execute("crm_update_lead", {"id": "MISSING"}))[
        "status"
    ] == "error"
    assert (await simulators.SupportDeskSimulator().execute("support_close", {"id": "MISSING"}))[
        "status"
    ] == "error"
    assert (
        await simulators.SocialMediaSimulator().on_poll("post_confirmed", {"post_id": "MISSING"})
    ) is False
    assert (await simulators.IoTSimulator().execute("iot_update", {"device": "OFFLINE"}))[
        "status"
    ] == "error"


@pytest.mark.asyncio
async def test_security_simulator_logic():
    """Verify Security shim authentication lifecycle."""
    sec = simulators.SecuritySimulator(
        config={"identities": {"user": {"credential": "test", "scopes": ["admin"]}}}
    )

    res = await sec.execute(
        "security_auth", {"identity": "user", "credential": "test", "scope": "admin"}
    )
    assert res["status"] == "success"
    token = res["token"]
    assert token in sec.state["active_tokens"]

    # Cleanup
    await sec.cleanup()


@pytest.mark.asyncio
async def test_git_simulator_extra_coverage(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    git = simulators.GitSimulator()
    git.terminal_jail = tmp_path

    # 1. git_add with no repo
    with patch.object(git, "_get_repo", return_value=None):
        res = await git.execute("git_add", {"files": ["x"]})
        assert res["status"] == "error"

    # 2. git.cleanup with self._repo present
    git._repo = MagicMock()
    await git.cleanup()
    assert git._repo is None


@pytest.mark.asyncio
async def test_api_simulator_timeout_type_error(monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    api = simulators.ApiSimulator()
    mock_str = MagicMock()
    mock_str.replace.side_effect = TypeError("mocked type error")
    with patch("os.getenv", return_value=mock_str):
        res = await api.execute("GET", {"path": "/api/v1/health"})
        assert res["status"] == "success"


@pytest.mark.asyncio
async def test_database_simulator_extra_coverage(tmp_path):
    db = simulators.DatabaseSimulator()
    db.terminal_jail = tmp_path

    # 1. CREATE TABLE trigger creation
    res = await db.execute("database_query", {"query": "CREATE TABLE test_table (id INTEGER)"})
    assert res["status"] == "success"

    # 2. Table with no columns
    with patch("sqlalchemy.inspect") as mock_inspect:
        mock_inspector = MagicMock()
        mock_inspector.get_table_names.return_value = ["empty_table"]
        mock_inspector.get_columns.return_value = []
        mock_inspect.return_value = mock_inspector
        db._provision_forensic_log(db._get_engine())

    with patch.object(db, "_get_engine", side_effect=RuntimeError("database unavailable")):
        snapshot = await db.get_snapshot()
        with pytest.raises(ValueError, match="database unavailable"):
            snapshot.unwrap()
    await db.cleanup()


@pytest.mark.asyncio
async def test_terminal_simulator_extra_coverage(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    term = simulators.TerminalSimulator()

    # 1. Execute empty command
    res = await term.execute("terminal_execute", {})
    assert res["status"] == "error"

    # 2. No terminal jail path
    res = await term.execute("terminal_execute", {"cmd": "ls"})
    assert res["status"] == "error"

    # 3. Successful cd command
    term.terminal_jail = tmp_path
    term.state["cwd"] = str(tmp_path)
    res = await term.execute("terminal_execute", {"cmd": "cd ."})
    assert res["status"] == "success"

    # 4. execute directly with command string (ls)
    res = await term.execute("ls", {})
    assert "status" in res


@pytest.mark.asyncio
async def test_miscellaneous_shims_on_poll_and_execute():
    social = simulators.SocialMediaSimulator()
    assert await social.on_poll("unknown", {}) is False

    cicd = simulators.CICDSimulator()
    assert await cicd.on_poll("unknown", {}) is False

    iot = simulators.IoTSimulator()
    res = await iot.execute("unknown", {})
    assert res["status"] == "error"


@pytest.mark.asyncio
async def test_simulator_stateful_queries_snapshots_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    """Verify stateful simulator filtering, scoring, snapshots, and resource cleanup."""
    # 1. GitSimulator stateful push & active repo validation
    git = simulators.GitSimulator()
    git.terminal_jail = tmp_path
    err_push = await git.execute("git_push", {"require_repo": True})
    assert err_push["status"] == "error"
    assert (await git.execute("git_push", {"remote": "", "branch": "main"}))["status"] == "error"

    with patch("git.Repo") as mock_repo_cls:
        mock_repo = mock_repo_cls.return_value
        mock_commit = MagicMock()
        mock_commit.hexsha = "deadbeef1234"
        mock_commit.author = "dev@agentv.ai"
        mock_repo.index.commit.return_value = mock_commit
        mock_repo.head.commit = mock_commit
        mock_repo.commit.return_value = mock_commit
        git._repo = mock_repo

        await git.execute("git_add", {"files": ["src/main.py"]})
        assert "src/main.py" in git.state["staged_files"]
        await git.execute("git_commit", {"message": "feat: stateful git"})
        assert git.state["staged_files"] == []
        assert git.state["history"][-1]["commit_sha"] == "deadbeef1234"

        push_res = await git.execute(
            "git_push", {"remote": "origin", "branch": "release", "require_repo": True}
        )
        assert push_res["status"] == "success"
        assert git.state["pushes"][-1]["branch"] == "release"
        assert git.state["pushes"][-1]["commit_sha"] == "deadbeef1234"
        assert git.state["pushes"][-1]["repo_active"] is True

    # 2. KnowledgeBaseSimulator query/keyword/tag/limit filtering
    kb = simulators.KnowledgeBaseSimulator()
    kb.state["docs"] = [
        {
            "id": "D1",
            "title": "Onboarding Guide",
            "content": "Welcome to engineering",
            "tags": ["hr", "onboarding"],
        },
        {
            "id": "D2",
            "title": "Incident Response Runbook",
            "content": "Escalation and pager rotation",
            "tags": ["sre", "security"],
        },
    ]
    kb_res = await kb.execute("kb_search", {"query": "escalation pager"})
    assert kb_res["status"] == "success"
    assert [d["id"] for d in kb_res["results"]] == ["D2"]
    kb_tag = await kb.execute("kb_search", {"tag": "hr", "limit": 1})
    assert [d["id"] for d in kb_tag["results"]] == ["D1"]

    # 3. VectorDBSimulator cosine scoring, text matching, metadata filtering, and top_k
    vdb = simulators.VectorDBSimulator()
    await vdb.execute(
        "vector_upsert",
        {
            "vectors": [
                {
                    "id": "vec_alpha",
                    "values": [1.0, 0.0],
                    "text": "cryptographic verification envelope",
                    "metadata": {"domain": "security"},
                },
                {
                    "id": "vec_beta",
                    "values": [0.0, 1.0],
                    "text": "ui console layout",
                    "metadata": {"domain": "frontend"},
                },
            ]
        },
    )
    v_res = await vdb.execute("vector_query", {"vector": [1.0, 0.0], "top_k": 1})
    assert v_res["status"] == "success"
    assert len(v_res["matches"]) == 1
    assert v_res["matches"][0]["id"] == "vec_alpha"
    assert v_res["matches"][0]["score"] == 1.0

    v_meta = await vdb.execute(
        "vector_query", {"query": "console", "filter": {"domain": "frontend"}}
    )
    assert [m["id"] for m in v_meta["matches"]] == ["vec_beta"]

    # 4. EmailSimulator & JiraSimulator filtering
    email = simulators.EmailSimulator()
    await email.execute(
        "email_send", {"from": "agent@corp.com", "to": "ops@corp.com", "subject": "Deploy Ready"}
    )
    sent_list = await email.execute("email_list", {"folder": "sent", "to": "ops@corp.com"})
    assert len(sent_list["messages"]) == 1
    assert sent_list["messages"][0]["subject"] == "Deploy Ready"

    jira = simulators.JiraSimulator()
    created = await jira.execute(
        "jira_create", {"summary": "Fix auth timeout", "assignee": "alice", "project": "SEC"}
    )
    await jira.execute("jira_update", {"id": created["id"], "status": "In Review"})
    filtered_jira = await jira.execute(
        "jira_list", {"status": "In Review", "assignee": "alice", "project": "SEC"}
    )
    assert [i["id"] for i in filtered_jira["issues"]] == [created["id"]]

    # 5. BrowserSimulator snapshot, TerminalSimulator cleanup, DatabaseSimulator quiesce
    browser = simulators.BrowserSimulator()
    browser.state["url"] = "https://agentv.ai/docs"
    browser.state["title"] = "Docs"
    b_snap = await browser.get_snapshot()
    assert b_snap["url"] == "https://agentv.ai/docs"
    assert b_snap["browser_active"] is False
    await browser.cleanup()

    term = simulators.TerminalSimulator(config={"run_id": "run_test_1"})
    term.terminal_jail = tmp_path
    await term.execute("terminal_execute", {"cmd": f"{sys.executable} -c \"print('ok')\""})
    await term.cleanup()
    assert term.state.get("cleaned_up") is True

    db = simulators.DatabaseSimulator()
    db.terminal_jail = tmp_path
    await db.execute("database_query", {"query": "SELECT * FROM users"})
    await db.quiesce()
    assert db.state.get("quiesced") is True
    await db.cleanup()


@pytest.mark.asyncio
async def test_git_push_records_real_branch_and_rejects_fabricated_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    from git import Actor, Repo

    repository = Repo.init(tmp_path / "repo", initial_branch="main")
    try:
        (tmp_path / "repo" / "note.txt").write_text("content", encoding="utf-8")
        repository.index.add(["note.txt"])
        actor = Actor("Test", "test@example.invalid")
        commit = repository.index.commit("Initial", author=actor, committer=actor)
        simulator = simulators.GitSimulator()
        simulator.terminal_jail = tmp_path
        result = await simulator.execute("git_push", {"branch": "main"})
        assert result["status"] == "success"
        assert result["push"]["commit_sha"] == commit.hexsha
        for params in ({"branch": "missing"}, {"branch": "main", "commit_sha": "fabricated"}):
            assert (await simulator.execute("git_push", params))["status"] == "error"
        assert len(simulator.state["pushes"]) == 1
        await simulator.cleanup()
    finally:
        repository.close()


@pytest.mark.asyncio
async def test_vector_search_empty_state_never_fabricates_matches():
    simulator = simulators.VectorDBSimulator()
    assert (await simulator.execute("vector_query", {"vector": [1, 0]}))["matches"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        {"vector": [1]},
        {"vector": [0, 0]},
        {"vector": [float("nan"), 1]},
        {"vector": [1, 0], "min_score": float("inf")},
        {"vector": [1, 0], "top_k": "bad"},
        {"vector": [1, 0], "top_k": -1},
        {"vector": [1, 0], "filter": "bad"},
        {},
    ],
)
async def test_vector_search_rejects_invalid_queries_without_synthetic_scores(query):
    simulator = simulators.VectorDBSimulator()
    simulator.state["vectors"] = [{"id": "stored", "values": [1, 0]}]
    result = await simulator.execute("vector_query", query)
    assert result["status"] == "error"
    assert not result.get("matches")


@pytest.mark.asyncio
async def test_database_quiesce_failure_preserves_error_and_releases_pool(caplog):
    simulator = simulators.DatabaseSimulator()
    engine = MagicMock()
    engine.connect.side_effect = OSError("checkpoint unavailable")
    engine.dispose.side_effect = ValueError("dispose unavailable")
    simulator._engine = engine
    with caplog.at_level("DEBUG"), pytest.raises(OSError, match="checkpoint unavailable"):
        await simulator.quiesce()
    engine.dispose.assert_called_once()
    assert simulator.state["quiesced"] is False
    assert simulator._is_quiesced is False
    assert sum(record.exc_info is not None for record in caplog.records) >= 2
    simulator._engine = None
    await simulator.cleanup()


@pytest.mark.asyncio
async def test_simulators_remaining_edge_branches(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTV_SIMULATION_PROFILE", "trusted_host")
    from unittest.mock import AsyncMock

    # 1. GitSimulator: duplicate staged file & empty commit_sha on push
    git_sim = simulators.GitSimulator()
    fake_repo = MagicMock()
    fake_repo.commit.return_value = MagicMock(hexsha="")
    git_sim._repo = fake_repo
    assert (await git_sim.handle_git_add({"files": ["a.py", "a.py"]}))["status"] == "success"
    assert (await git_sim.handle_git_push({"branch": "main"}))["status"] == "error"

    # 2. ApiSimulator: get_snapshot with requests key
    api_sim = simulators.ApiSimulator()
    api_sim.state["requests"] = [{"path": "/ping"}]
    snap = await api_sim.get_snapshot()
    assert snap["requests"] == [{"path": "/ping"}]

    # 2b. BaseSimulator middleware bypass, ShimResultProxy.get_secure_metadata,
    #     SubprocessJailProvider.cleanup(unknown), DatabaseSimulator.commit_state_transition,
    #     get_simulator_registry without trigger
    from types import SimpleNamespace

    proxy = simulators.ShimResultProxy({"status": "ok"}, {"sig": "abc"})
    assert proxy.get_secure_metadata() == {"sig": "abc"}

    jail = simulators.SubprocessJailProvider()
    await jail.cleanup("nonexistent-run")

    class _FailingMiddleware(simulators.SimulatorMiddleware):
        async def process_action(self, simulator, action, params, next_handler):
            raise RuntimeError("mw boom")

    api_sim.register_middleware(_FailingMiddleware())
    with pytest.raises(RuntimeError, match="mw boom"):
        await api_sim.execute("unknown_action", {})
    assert simulators.get_simulator_registry(plugin_manager=SimpleNamespace())

    # 3. DatabaseSimulator: returns_rows=False, quiesce(None), wal busy, dispose failure, commit
    db_sim = simulators.DatabaseSimulator()
    commit_ref = db_sim.commit_state_transition("db", "insert", {"x": 1})
    assert commit_ref.source_id == "db://db"
    await db_sim.quiesce()
    assert db_sim.state["quiesced"] is True

    mock_conn = MagicMock()
    mock_conn.execute.return_value = MagicMock(returns_rows=False)
    mock_ctx = MagicMock(
        __enter__=MagicMock(return_value=mock_conn), __exit__=MagicMock(return_value=False)
    )
    mock_engine = MagicMock()
    mock_engine.connect.return_value = mock_ctx
    db_sim._engine = mock_engine
    with pytest.raises(ValueError, match="Only SQLite"):
        db_sim.query_bounded_reference("db", "CREATE TABLE t(x INT)")

    mock_wal_res = MagicMock()
    mock_wal_res.fetchone.return_value = (1, 0, 0)
    mock_conn.execute.return_value = mock_wal_res
    mock_engine.dispose.side_effect = RuntimeError("dispose during fail")
    with pytest.raises(RuntimeError, match="busy"):
        await db_sim.quiesce()
    mock_engine.dispose.side_effect = None

    mock_wal_res.fetchone.return_value = (0, 0, 0)
    mock_engine.dispose.side_effect = RuntimeError("dispose boom")
    with pytest.raises(RuntimeError, match="dispose boom"):
        await db_sim.quiesce()
    db_sim._engine = None

    # 4. EmailSimulator: folder='all', sender, status, query
    email_sim = simulators.EmailSimulator()
    email_res = email_sim.handle_email_list(
        {"folder": "all", "sender": "boss", "status": "", "query": "status"}
    )
    assert len(email_res["messages"]) == 1
    assert email_sim.handle_email_list({"status": "unread"})["messages"] == []

    # 5. JiraSimulator: update assignee & summary without status; list with query
    jira_sim = simulators.JiraSimulator()
    created = jira_sim.handle_jira_create({"summary": "Fix bug", "project": "ENG"})
    upd = jira_sim.handle_jira_update(
        {"id": created["id"], "assignee": "alice", "summary": "Fix bug v2"}
    )
    assert upd["status"] == "success"
    assert len(jira_sim.handle_jira_list({"query": "v2"})["issues"]) == 1

    # 6. TerminalSimulator: cd with absolute path inside jail
    term_sim = simulators.TerminalSimulator()
    term_sim.terminal_jail = str(tmp_path)
    sub = tmp_path / "sub"
    sub.mkdir()
    assert (await term_sim.execute("terminal_execute", {"cmd": f"cd {sub}"}))["status"] == "success"

    # 3b. DatabaseSimulator: query_bounded_reference with returns_rows=True
    class _Row:
        _mapping = {"id": 1}

    mock_res_rows = MagicMock(returns_rows=True)
    mock_res_rows.fetchmany.return_value = [_Row()]
    mock_conn.execute.return_value = mock_res_rows
    db_sim._engine = mock_engine
    with pytest.raises(ValueError, match="Only SQLite"):
        db_sim.query_bounded_reference("db", "SELECT 1")
    db_sim._engine = None

    # 7. BrowserSimulator: cleanup when context.close raises
    browser_sim = simulators.BrowserSimulator()
    browser_sim._context = MagicMock(close=AsyncMock(side_effect=RuntimeError("close fail")))
    await browser_sim.cleanup()

    # 8. KnowledgeBaseSimulator: list/str keywords & negative limit
    kb_sim = simulators.KnowledgeBaseSimulator()
    assert kb_sim.handle_kb_search({"keywords": ["onboarding"]})["total"] == 1
    assert kb_sim.handle_kb_search({"keywords": "onboarding"})["total"] == 1
    assert kb_sim.handle_kb_search({"limit": -1})["status"] == "error"

    # 9. VectorDBSimulator: upsert single/invalid, query edge errors & filtering
    vec_sim = simulators.VectorDBSimulator()
    assert (
        vec_sim.handle_vector_upsert({"id": "v1", "values": [1.0, 0.0], "text": "hello"})[
            "upserted_count"
        ]
        == 1
    )
    vec_sim.state["vectors"].append({"id": "v_bare", "values": [1.0, 0.0]})
    assert len(vec_sim.handle_vector_query({"vector": [1.0, 0.0]})["matches"]) == 2
    assert vec_sim.handle_vector_upsert({})["status"] == "error"
    assert vec_sim.handle_vector_query({"vector": []})["status"] == "error"
    assert vec_sim.handle_vector_query({"vector": [1.0, 0.0], "min_score": 2.0})["matches"] == []
    assert vec_sim.handle_vector_query({"query": "nomatch"})["matches"] == []

    vec_sim.state["vectors"] = [{"id": "bad_norm", "values": [0.0, 0.0]}]
    assert vec_sim.handle_vector_query({"vector": [1.0, 0.0]})["status"] == "error"
    vec_sim.state["vectors"] = [{"id": "bad_meta", "metadata": "not-dict"}]
    assert vec_sim.handle_vector_query({"query": "bad"})["status"] == "error"
    vec_sim.state["vectors"] = ["not-a-dict"]
    assert vec_sim.handle_vector_query({"query": "bad"})["status"] == "error"
