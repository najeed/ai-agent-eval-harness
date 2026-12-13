---
title: Framework Integration Guide
description: Connect LangGraph, AutoGen, CrewAI, and other agent frameworks to AgentV.
---

AgentV is framework-agnostic. You can evaluate agents built with any library (LangChain, AutoGen, CrewAI, etc.) using either **Native Adapters** or **Manual API Wrapping**.

## 🔌 Native Ecosystem Adapters

For the highest level of integration, use native adapters. These typically require a [Plugin](/extender/plugins/) and allow the harness to communicate directly with the framework's internal message bus.

### Available adapter paths
- **`langgraph://`**: LangGraph adapter; use the reviewed version selected by its repository extra.
- **`crewai://`**: Native adapter implementation retained; the current SDK installation is unqualified as described below.
- **`ag2://`**: Support for AG2 (formerly AutoGen) agents.
- **`langchain://`**: Direct LangChain chain/runnable protocol execution.

:::tip
**Modular Framework Extras & Lazy Imports**: AgentV uses execution-time lazy dynamic imports for all framework adapters. The core engine installs zero heavy framework dependencies by default. To enable a specific framework, install its corresponding extra:
```bash
pip install -e ".[framework-langchain]"
pip install -e ".[framework-langgraph]"
pip install -e ".[framework-ag2]"

# Or install the populated framework extras together:
pip install -e ".[frameworks]"
```
:::

The empty `framework-crewai` extra has been withdrawn from package metadata and
from `frameworks`; the native adapter code remains available. CrewAI 1.15.52
cannot resolve with the current Core HTTPX/Pydantic pins and does not support
Python 3.14. Do not treat pip's success after an unknown-extra warning as SDK
installation. See [Runtime dependency extras](/builder/runtime-dependencies/) for
the explicit unsupported boundary, dataset/embedding separation and the retained
`nlp` union. Reintroducing a native CrewAI extra requires compatible resolution
and installed integration evidence, not weaker Runtime pins or an empty list.

**Usage:**
```bash
agentv run --scenario scenarios/retail.json --protocol langgraph --agent my_module.graph:app
```

### ⚙️ Behavioral Configuration Mesh
As of v1.5.0, native adapters can be granularly configured via the **Industrial Config Mesh** (e.g., `.aes/config/adapters.d/`). This allows you to define behavioral parameters (like Docker usage or custom timeouts) that are mathematically bound to the evaluation environment.

**Example: Disabling Docker for AG2**
Create `.aes/config/adapters.d/ag2_policy.json`:
```json
{
  "adapters": {
    "settings": {
      "frameworks": {
        "ag2": {
          "use_docker": false
        }
      }
    }
  }
}
```

This configuration ensures that all `ag2://` evaluations in this environment default to non-Docker execution unless overridden by an environment variable.

---

## 🛠️ Manual API Wrapping (HTTP/REST)

If a native adapter is not available, you can wrap your agent in a simple REST API that follows the [Agent API Contract](/extender/api-reference/).

### 🟢 LangGraph Example
```python
from fastapi import FastAPI
from langgraph.graph import MessagesState, StateGraph

app = FastAPI()

builder = StateGraph(MessagesState)


def agent_node(state: MessagesState) -> dict:
  return {
      "messages": [
          {"role": "assistant", "content": "Analysis complete: Approved"}
      ]
  }


builder.add_node("agent", agent_node)
builder.set_entry_point("agent")
graph = builder.compile()


@app.post("/execute_task")
async def execute(request: dict):
  input_text = request.get("task_description", "")
  result = graph.invoke(
      {"messages": [{"role": "user", "content": input_text}]}
  )
  messages = result.get("messages", [])
  last_msg = messages[-1].content if messages else ""
  return {"content": last_msg}
```

### 🟠 AG2 (AutoGen) Example
```python
from autogen import AssistantAgent, UserProxyAgent
from fastapi import FastAPI

app = FastAPI()

assistant = AssistantAgent("assistant", llm_config={"model": "gpt-5.6"})
user_proxy = UserProxyAgent("user_proxy", code_execution_config=False)


@app.post("/execute_task")
async def execute(request: dict):
  input_text = request.get("task_description", "")
  user_proxy.initiate_chat(assistant, message=input_text, max_turns=1)
  last_msg = user_proxy.last_message()
  return {"content": last_msg.get("content", "") if last_msg else ""}
```

### 🔵 CrewAI Example
```python
from crewai import Agent, Crew, Process, Task
from fastapi import FastAPI

app = FastAPI()

analyst = Agent(
    role="Financial Analyst",
    goal="Evaluate loan risks against regulatory bounds",
    backstory="Industrial financial risk evaluator",
)


@app.post("/execute_task")
async def execute(request: dict):
  input_text = request.get("task_description", "")
  task = Task(
      description=input_text,
      agent=analyst,
      expected_output="Risk assessment recommendation",
  )
  crew = Crew(
      agents=[analyst], tasks=[task], process=Process.sequential, verbose=False
  )
  result = crew.kickoff()
  return {"content": str(result)}
```

---

## 🚀 Registering Your Agent

Once your agent is running (manually or via a native scheme), register it with the evaluation engine:

```bash
agentv evaluate \
  --path scenarios/retail/ \
  --run-id <id> \
  --agent http://localhost:8000/execute_task \
  --agent-name "Retail-Orchestrator-V1"
```

## 📊 Generating Results
After the run completes, generate a [Verified Report](/evaluator/cli/#report) to analyze the results:
```bash
agentv report --run-id <id> --share
```
