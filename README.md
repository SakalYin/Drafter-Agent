# Multi-Expertise Proposal Drafter

Now includes a local web interface to manage projects, files, progress, and workflow runs.

## Web UI Features
- Create/select projects
- Delete sessions
- Upload/view project input files
- Select which input files are included in a run
- Upload/delete sample proposal format files
- Start new run or continue from checkpoint
- Stop a running workflow safely
- Live agent logs with minimal CLI-style feed
- Progress buffer files viewable in the output panel
- View final output in-browser

## Architecture

The workflow is lead-orchestrated. The lead agent decides what is needed next, assigns targeted tasks to smaller agents, asks user verification only when needed, or finalizes when enough information is available.

```mermaid
flowchart TD
  UI["Web UI / FastAPI"] --> RUN["Run Request"]
  RUN --> WF["run_workflow"]

  WF --> SAMPLE["Read Sample Formats"]
  WF --> INPUT["Read Selected Input Files"]
  WF --> CONFLICT["Lead: Input Conflict Resolution"]
  WF --> DRAFT["Drafter: Initial Draft"]

  DRAFT --> LOOP["Lead-Orchestrated Rounds"]
  LOOP --> PLAN["Lead: JSON Plan"]
  PLAN --> DECISION{"decision"}

  DECISION -->|"assign"| DISPATCH["Task Dispatcher"]
  DECISION -->|"ask_user"| QA["User Verification"]
  DECISION -->|"finalize"| FINAL["Final Proposal"]

  DISPATCH --> DRAFTER["Drafter"]
  DISPATCH --> RESEARCHER["Researcher"]
  DISPATCH --> EVALUATOR["Evaluator"]
  DISPATCH --> SUMMARIZER["Summarizer"]
  DISPATCH --> LEADFINAL["Lead Final"]

  DRAFTER --> STATE["Artifacts / Buffer / State"]
  RESEARCHER --> STATE
  EVALUATOR --> STATE
  SUMMARIZER --> STATE
  LEADFINAL --> STATE
  QA --> STATE

  STATE --> LOOP
  FINAL --> OUTPUT["projects/<project>/output/final_proposal.md"]
```

### Lead Plan Shape

The lead returns strict JSON:

```json
{
  "decision": "assign",
  "reason": "Resolve remaining stock-out flow details.",
  "questions": [],
  "tasks": [
    {
      "agent": "researcher",
      "title": "Resolve stock-out counting flow",
      "task": "Clarify the stock-out counting and operator verification flow using the available inputs."
    }
  ]
}
```

Supported decisions:
- `assign` -> dispatcher runs only the requested agents.
- `ask_user` -> the normal composer becomes the answer box.
- `finalize` -> workflow proceeds to final proposal generation.

The planner receives prior QA answers and skipped questions, so it should not re-ask settled or skipped items.

## Run Web UI
1. Install deps:
   ```powershell
   pip install -r requirements.txt
   ```
2. Configure `.env` as needed.
3. Start server:
   ```powershell
   python -m src.webapp
   ```
4. Open:
   - [http://127.0.0.1:8000](http://127.0.0.1:8000)

## Existing CLI Still Works
```powershell
python -m src.main --idea-file .\idea.txt --proposal-id default
```

## Storage Layout
- `projects/<project_id>/input/` -> uploaded source files
- `projects/<project_id>/buffer/loop_xx/` -> intermediate stage artifacts
- `projects/<project_id>/output/final_proposal.md` -> final output
- `projects/<project_id>/output/workflow_state.json` -> checkpoint state
- `samples/` -> proposal format examples used as style/structure references
- `src/workflow_linear_backup.py` -> backup of the previous linear workflow

## Notes
- Resume mode in UI uses project checkpoint state file.
- Buffer files are indexed for dynamic agent read/search.
- Start New clears the project buffer/progress files before running.
- Keep API keys in `.env` only.
