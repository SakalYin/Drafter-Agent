from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .agent import Agent
from .config import load_agent_prompts
from .llm import build_client
from .settings import load_settings
from .workflow import run_workflow

BASE_DIR = Path(__file__).resolve().parent.parent
PROJECTS_DIR = BASE_DIR / "projects"
SAMPLE_DIR = BASE_DIR / "samples"
CONFIG_PATH = BASE_DIR / "src" / "config" / "agents.json"

for p in [PROJECTS_DIR, SAMPLE_DIR]:
    p.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Drafter Agent UI")
templates = Jinja2Templates(directory=str(BASE_DIR / "src" / "templates"))
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "src" / "static")), name="static")


@dataclass
class JobState:
    status: str = "idle"
    logs: List[str] = field(default_factory=list)
    started_at: float = 0.0
    ended_at: float = 0.0
    waiting_started_at: float = 0.0
    waiting_elapsed: float = 0.0
    output_path: str = ""
    state_path: str = ""
    error: str = ""
    control: str = "run"
    awaiting_input: bool = False
    pending_prompt: str = ""
    replies: List[str] = field(default_factory=list)


JOBS: Dict[str, JobState] = {}
JOBS_LOCK = threading.Lock()
JOB_CONDITIONS: Dict[str, threading.Condition] = {}


class PauseRequested(Exception):
    pass


class StopRequested(Exception):
    pass


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip())
    slug = slug.strip("_")
    return slug or "project"


def _project_paths(project_id: str) -> Dict[str, Path]:
    pid = _slugify(project_id)
    project_dir = PROJECTS_DIR / pid
    return {
        "id": Path(pid),
        "project_dir": project_dir,
        "input": project_dir / "input",
        "buffer": project_dir / "buffer",
        "output_dir": project_dir / "output",
        "output_file": project_dir / "output" / "final_proposal.md",
        "state_file": project_dir / "output" / "workflow_state.json",
        "refs_file": project_dir / "output" / "reference_selection.json",
    }


def _list_projects() -> List[str]:
    projects = []
    if PROJECTS_DIR.exists():
        for p in PROJECTS_DIR.iterdir():
            if p.is_dir():
                projects.append(p.name)
    return sorted(projects)


def _list_files(dir_path: Path) -> List[str]:
    if not dir_path.exists():
        return []
    out: List[str] = []
    for root, _, files in os.walk(dir_path):
        for name in files:
            full = Path(root) / name
            out.append(str(full.relative_to(dir_path)).replace("\\", "/"))
    return sorted(out)


def _read_state_summary(state_file: Path) -> Dict[str, str]:
    if not state_file.exists():
        return {"phase": "none", "resume_loop_index": "0"}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return {
            "phase": str(data.get("phase", "unknown")),
            "resume_loop_index": str(data.get("resume_loop_index", "0")),
        }
    except Exception:
        return {"phase": "corrupt", "resume_loop_index": "0"}


def _buffer_summary(buffer_dir: Path) -> List[str]:
    if not buffer_dir.exists():
        return []
    lines: List[str] = []
    for loop_dir in sorted([p for p in buffer_dir.iterdir() if p.is_dir()]):
        files = sorted([f.name for f in loop_dir.iterdir() if f.is_file()])
        if files:
            lines.append(f"{loop_dir.name}: {', '.join(files)}")
    return lines[-8:]


def _load_selected_refs(refs_file: Path, input_files: List[str]) -> Dict[str, bool]:
    selected = {f: True for f in input_files}
    if not refs_file.exists():
        return selected
    try:
        data = json.loads(refs_file.read_text(encoding="utf-8"))
        include = set(data.get("include", []))
        for f in input_files:
            selected[f] = f in include
        return selected
    except Exception:
        return selected


def _save_selected_refs(refs_file: Path, selected: Dict[str, bool]) -> None:
    refs_file.parent.mkdir(parents=True, exist_ok=True)
    include = sorted([k for k, v in selected.items() if v])
    refs_file.write_text(json.dumps({"include": include}, indent=2), encoding="utf-8")


def _clear_project_buffer(buffer_dir: Path) -> None:
    root = PROJECTS_DIR.resolve()
    target = buffer_dir.resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise RuntimeError(f"Refusing to clear buffer outside workspace: {target}")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)


def _safe_rmtree(root: Path, target: Path) -> None:
    root_resolved = root.resolve()
    target_resolved = target.resolve()
    try:
        target_resolved.relative_to(root_resolved)
    except ValueError:
        raise RuntimeError(f"Refusing to delete outside workspace: {target_resolved}")
    if target_resolved.exists():
        shutil.rmtree(target_resolved)


def _safe_unlink(root: Path, target: Path) -> None:
    root_resolved = root.resolve()
    target_resolved = target.resolve()
    try:
        target_resolved.relative_to(root_resolved)
    except ValueError:
        raise RuntimeError(f"Refusing to delete outside workspace: {target_resolved}")
    if target_resolved.is_file():
        target_resolved.unlink()


def _build_agents():
    settings = load_settings()
    prompts = load_agent_prompts(str(CONFIG_PATH))
    client = build_client(settings)

    return {
        "settings": settings,
        "drafter": Agent("drafter", prompts, client, mode="default"),
        "lead_review": Agent("lead", prompts, client, mode="review"),
        "researcher": Agent("researcher", prompts, client, mode="default"),
        "evaluator": Agent("evaluator", prompts, client, mode="default"),
        "summarizer": Agent("summarizer", prompts, client, mode="default"),
        "lead_final": Agent("lead", prompts, client, mode="final"),
    }


def _set_job(project_id: str, job: JobState) -> None:
    with JOBS_LOCK:
        JOBS[project_id] = job
        if project_id not in JOB_CONDITIONS:
            JOB_CONDITIONS[project_id] = threading.Condition()


def _get_job(project_id: str) -> JobState:
    with JOBS_LOCK:
        return JOBS.get(project_id, JobState())


def _append_log(project_id: str, message: str) -> None:
    with JOBS_LOCK:
        job = JOBS.setdefault(project_id, JobState())
        job.logs.append(message)
        if len(job.logs) > 400:
            job.logs = job.logs[-400:]


def _get_condition(project_id: str) -> threading.Condition:
    with JOBS_LOCK:
        if project_id not in JOB_CONDITIONS:
            JOB_CONDITIONS[project_id] = threading.Condition()
        return JOB_CONDITIONS[project_id]


def _web_input(project_id: str, prompt: str) -> str:
    cond = _get_condition(project_id)
    with cond:
        with JOBS_LOCK:
            job = JOBS.setdefault(project_id, JobState())
            job.awaiting_input = True
            job.pending_prompt = prompt
            job.status = "waiting_input"
            job.waiting_started_at = time.time()
            job.logs.append(f"[qa] awaiting user input: {prompt}")
        while True:
            with JOBS_LOCK:
                job = JOBS.setdefault(project_id, JobState())
                if job.control == "stop":
                    raise StopRequested("Stopped by user during QA")
                if job.replies:
                    reply = job.replies.pop(0)
                    if job.waiting_started_at:
                        job.waiting_elapsed += time.time() - job.waiting_started_at
                        job.waiting_started_at = 0.0
                    job.awaiting_input = False
                    job.pending_prompt = ""
                    job.status = "running"
                    job.logs.append(f"[qa] user answered: {reply}")
                    return reply
            cond.wait(timeout=0.5)


def _run_project_workflow(
    project_id: str,
    idea_text: str,
    resume: bool,
    verification_mode: str,
    include_input_files: Optional[List[str]] = None,
) -> None:
    paths = _project_paths(project_id)
    for k in ["input", "buffer", "output_dir"]:
        paths[k].mkdir(parents=True, exist_ok=True)

    job = JobState(status="running", logs=[], started_at=time.time(), control="run")
    job.output_path = str(paths["output_file"])
    job.state_path = str(paths["state_file"])
    _set_job(project_id, job)

    def progress(msg: str) -> None:
        with JOBS_LOCK:
            ctrl = JOBS.get(project_id, JobState()).control
        if ctrl == "pause":
            raise PauseRequested("Paused by user")
        if ctrl == "stop":
            raise StopRequested("Stopped by user")
        _append_log(project_id, msg)

    try:
        built = _build_agents()
        settings = built["settings"]

        result = run_workflow(
            idea_text=idea_text,
            drafter=built["drafter"],
            lead_review=built["lead_review"],
            researcher=built["researcher"],
            evaluator=built["evaluator"],
            summarizer=built["summarizer"],
            lead_final=built["lead_final"],
            sample_dir=str(SAMPLE_DIR),
            input_dir=str(paths["input"]),
            proposal_id="",
            include_input_files=include_input_files,
            max_loops=3,
            verification_mode=verification_mode,
            questions_file=str(paths["output_dir"] / "user_verification_questions.md"),
            state_file=str(paths["state_file"]),
            resume_state_file=str(paths["state_file"]) if resume and paths["state_file"].exists() else "",
            qa_file="",
            buffer_dir=str(paths["buffer"]),
            enable_web_search=settings.enable_web_search,
            tavily_api_key=settings.tavily_api_key,
            tavily_base_url=settings.tavily_base_url,
            progress=progress,
            input_func=lambda prompt: _web_input(project_id, prompt),
        )

        if result.paused:
            with JOBS_LOCK:
                j = JOBS[project_id]
                j.status = "paused"
                j.ended_at = time.time()
                j.logs.append(result.pause_reason)
            return

        paths["output_file"].write_text(result.final_document, encoding="utf-8")
        with JOBS_LOCK:
            j = JOBS[project_id]
            j.status = "completed"
            j.ended_at = time.time()
            j.logs.append(f"Completed in {result.loop_count} loops")
    except PauseRequested as exc:
        with JOBS_LOCK:
            j = JOBS[project_id]
            j.status = "paused"
            j.ended_at = time.time()
            j.logs.append(str(exc))
    except StopRequested as exc:
        with JOBS_LOCK:
            j = JOBS[project_id]
            j.status = "stopped"
            j.ended_at = time.time()
            j.logs.append(str(exc))
    except Exception as exc:
        with JOBS_LOCK:
            j = JOBS[project_id]
            j.status = "error"
            j.ended_at = time.time()
            j.error = str(exc)
            j.logs.append(f"ERROR: {exc}")


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    projects = _list_projects()
    if projects:
        return RedirectResponse(url=f"/projects/{projects[0]}", status_code=303)
    default = "default"
    p = _project_paths(default)
    for k in ["input", "buffer", "output_dir"]:
        p[k].mkdir(parents=True, exist_ok=True)
    return RedirectResponse(url=f"/projects/{default}", status_code=303)


@app.post("/projects")
def create_project(project_id: str = Form(...)):
    pid = _slugify(project_id)
    paths = _project_paths(pid)
    for k in ["input", "buffer", "output_dir"]:
        paths[k].mkdir(parents=True, exist_ok=True)
    return RedirectResponse(url=f"/projects/{pid}", status_code=303)


@app.post("/projects/{project_id}/delete")
def delete_project(project_id: str):
    pid = _slugify(project_id)
    job = _get_job(pid)
    if job.status in {"running", "waiting_input"}:
        raise HTTPException(status_code=409, detail="Cannot delete a running project")

    paths = _project_paths(pid)
    _safe_rmtree(PROJECTS_DIR, paths["project_dir"])
    with JOBS_LOCK:
        JOBS.pop(pid, None)
        JOB_CONDITIONS.pop(pid, None)

    projects = _list_projects()
    if projects:
        return RedirectResponse(url=f"/projects/{projects[0]}", status_code=303)
    return RedirectResponse(url="/", status_code=303)


@app.get("/projects/{project_id}", response_class=HTMLResponse)
def project_page(request: Request, project_id: str):
    pid = _slugify(project_id)
    paths = _project_paths(pid)
    if not paths["input"].exists():
        raise HTTPException(status_code=404, detail="Project not found")

    job = _get_job(pid)
    input_files = _list_files(paths["input"])
    selected_refs = _load_selected_refs(paths["refs_file"], input_files)
    context = {
        "request": request,
        "project_id": pid,
        "projects": _list_projects(),
        "input_files": input_files,
        "selected_refs": selected_refs,
        "buffer_files": _list_files(paths["buffer"]),
        "sample_files": _list_files(SAMPLE_DIR),
        "buffer_summary": _buffer_summary(paths["buffer"]),
        "state": _read_state_summary(paths["state_file"]),
        "job": job,
        "output_exists": paths["output_file"].exists(),
    }
    return templates.TemplateResponse(request, "project.html", context)


@app.post("/projects/{project_id}/upload")
async def upload_files(project_id: str, files: List[UploadFile] = File(...)):
    pid = _slugify(project_id)
    paths = _project_paths(pid)
    paths["input"].mkdir(parents=True, exist_ok=True)
    for up in files:
        if not up.filename:
            continue
        target = paths["input"] / Path(up.filename).name
        content = await up.read()
        target.write_bytes(content)
    input_files = _list_files(paths["input"])
    selected = _load_selected_refs(paths["refs_file"], input_files)
    for f in input_files:
        if f not in selected:
            selected[f] = True
    _save_selected_refs(paths["refs_file"], selected)
    return RedirectResponse(url=f"/projects/{pid}", status_code=303)


@app.post("/projects/{project_id}/samples/upload")
async def upload_sample_files(project_id: str, files: List[UploadFile] = File(...)):
    pid = _slugify(project_id)
    SAMPLE_DIR.mkdir(parents=True, exist_ok=True)
    for up in files:
        if not up.filename:
            continue
        target = SAMPLE_DIR / Path(up.filename).name
        content = await up.read()
        target.write_bytes(content)
    return RedirectResponse(url=f"/projects/{pid}", status_code=303)


@app.post("/projects/{project_id}/samples/delete")
def delete_sample_file(project_id: str, sample_file: str = Form(...)):
    pid = _slugify(project_id)
    _safe_unlink(SAMPLE_DIR, SAMPLE_DIR / sample_file)
    return RedirectResponse(url=f"/projects/{pid}", status_code=303)


@app.post("/projects/{project_id}/refs")
def update_refs(project_id: str, include_files: Optional[List[str]] = Form(None)):
    pid = _slugify(project_id)
    paths = _project_paths(pid)
    input_files = _list_files(paths["input"])
    include_set = set(include_files or [])
    selected = {f: (f in include_set) for f in input_files}
    _save_selected_refs(paths["refs_file"], selected)
    return RedirectResponse(url=f"/projects/{pid}", status_code=303)


@app.post("/projects/{project_id}/run")
def run_project(
    project_id: str,
    idea_text: str = Form(""),
    run_mode: str = Form("new"),
    verification_mode: str = Form("skip"),
    include_files: Optional[List[str]] = Form(None),
):
    pid = _slugify(project_id)
    job = _get_job(pid)
    if job.status in {"running", "waiting_input"}:
        raise HTTPException(status_code=409, detail="Project already running")
    _append_log(pid, f"User requested run_mode={run_mode}, verification_mode={verification_mode}")

    resume = run_mode == "continue"
    paths = _project_paths(pid)
    if not resume:
        _clear_project_buffer(paths["buffer"])
    input_files = _list_files(paths["input"])
    include_set = set(include_files or [])
    selected = {f: (f in include_set) for f in input_files}
    _save_selected_refs(paths["refs_file"], selected)
    selected_files = [f for f in input_files if f in include_set]
    thread = threading.Thread(
        target=_run_project_workflow,
        args=(pid, idea_text.strip(), resume, verification_mode, selected_files),
        daemon=True,
    )
    thread.start()
    return RedirectResponse(url=f"/projects/{pid}", status_code=303)


@app.post("/projects/{project_id}/pause")
def pause_project(project_id: str):
    pid = _slugify(project_id)
    with JOBS_LOCK:
        job = JOBS.setdefault(pid, JobState())
        if job.status != "running":
            return RedirectResponse(url=f"/projects/{pid}", status_code=303)
        job.control = "pause"
        job.logs.append("Pause requested by user")
        if pid in JOB_CONDITIONS:
            with JOB_CONDITIONS[pid]:
                JOB_CONDITIONS[pid].notify_all()
    return RedirectResponse(url=f"/projects/{pid}", status_code=303)


@app.post("/projects/{project_id}/stop")
def stop_project(project_id: str):
    pid = _slugify(project_id)
    with JOBS_LOCK:
        job = JOBS.setdefault(pid, JobState())
        if job.status not in {"running", "waiting_input"}:
            return RedirectResponse(url=f"/projects/{pid}", status_code=303)
        job.control = "stop"
        job.logs.append("Stop requested by user")
        if pid in JOB_CONDITIONS:
            with JOB_CONDITIONS[pid]:
                JOB_CONDITIONS[pid].notify_all()
    return RedirectResponse(url=f"/projects/{pid}", status_code=303)


@app.post("/projects/{project_id}/answer")
def answer_project(project_id: str, answer_text: str = Form(...)):
    pid = _slugify(project_id)
    cond = _get_condition(pid)
    with cond:
        with JOBS_LOCK:
            job = JOBS.setdefault(pid, JobState())
            job.replies.append(answer_text.strip())
        cond.notify_all()
    return RedirectResponse(url=f"/projects/{pid}", status_code=303)


@app.get("/projects/{project_id}/status")
def project_status(project_id: str):
    pid = _slugify(project_id)
    job = _get_job(pid)
    now = time.time()
    active_wait = (now - job.waiting_started_at) if job.waiting_started_at else 0.0
    end_time = job.ended_at or now
    elapsed_active = max(0.0, end_time - job.started_at - job.waiting_elapsed - active_wait) if job.started_at else 0.0
    return {
        "status": job.status,
        "control": job.control,
        "awaiting_input": job.awaiting_input,
        "pending_prompt": job.pending_prompt,
        "logs": job.logs[-120:],
        "started_at": job.started_at,
        "ended_at": job.ended_at,
        "waiting_started_at": job.waiting_started_at,
        "waiting_elapsed": job.waiting_elapsed,
        "elapsed_active": elapsed_active,
        "error": job.error,
        "output_path": job.output_path,
        "state_path": job.state_path,
    }


@app.get("/projects/{project_id}/output")
def project_output(project_id: str):
    pid = _slugify(project_id)
    paths = _project_paths(pid)
    if not paths["output_file"].exists():
        return {"content": ""}
    return {"content": paths["output_file"].read_text(encoding="utf-8")}


@app.get("/projects/{project_id}/buffer-file")
def project_buffer_file(project_id: str, path: str = Query(...)):
    pid = _slugify(project_id)
    paths = _project_paths(pid)
    root = paths["buffer"].resolve()
    target = (root / path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid file path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Progress file not found")
    return {"name": path, "content": target.read_text(encoding="utf-8", errors="replace")}


def main() -> None:
    import uvicorn

    uvicorn.run("src.webapp:app", host="127.0.0.1", port=8000, reload=False)


if __name__ == "__main__":
    main()
