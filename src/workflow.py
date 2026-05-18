from __future__ import annotations

import csv
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional
from xml.etree import ElementTree
from zipfile import ZipFile

from .agent import Agent
from .doc_tools import DocumentTools, format_tool_result, parse_tool_command
from .web_tools import TavilyClient, extract_web_queries, format_web_results


@dataclass
class WorkflowResult:
    final_document: str
    loop_count: int
    artifacts: Dict[str, List[str]]
    paused: bool = False
    pause_reason: str = ""


# ... existing helpers kept unchanged ...

def _read_pdf_text(path: str, max_chars: int = 24000) -> str:
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception:
        return "PDF sample could not be read because pypdf is not installed."

    reader = PdfReader(path)
    pages: List[str] = []
    total = 0
    for idx, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if not text:
            continue
        block = f"## Page {idx}\n{text}"
        pages.append(block)
        total += len(block)
        if total >= max_chars:
            break
    return "\n\n".join(pages).strip()


def _read_sample_file(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        return _read_pdf_text(path)
    if ext in {".txt", ".md", ".json"}:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def _read_sample_docs(sample_dir: str) -> str:
    if not os.path.isdir(sample_dir):
        return "No sample documents provided."

    files = [
        os.path.join(sample_dir, p)
        for p in os.listdir(sample_dir)
        if os.path.isfile(os.path.join(sample_dir, p))
    ]
    if not files:
        return "No sample documents provided."

    chunks: List[str] = []
    for path in files:
        try:
            content = _read_sample_file(path)
            if content:
                chunks.append(f"# SAMPLE FORMAT EXAMPLE: {os.path.basename(path)}\n{content}")
        except Exception:
            continue

    return "\n\n".join(chunks) if chunks else "No sample documents provided."


def _read_xlsx_fallback(path: str, max_rows: int = 100) -> str:
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    rows: List[str] = []
    with ZipFile(path) as zf:
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ElementTree.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("x:si", ns):
                text_parts = [t.text or "" for t in si.findall(".//x:t", ns)]
                shared_strings.append("".join(text_parts))

        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in zf.namelist():
            return "Unsupported xlsx shape (missing sheet1.xml)."
        root = ElementTree.fromstring(zf.read(sheet_name))
        for row in root.findall(".//x:sheetData/x:row", ns):
            values: List[str] = []
            for cell in row.findall("x:c", ns):
                ctype = cell.attrib.get("t")
                v = cell.find("x:v", ns)
                raw = v.text if v is not None and v.text is not None else ""
                if ctype == "s" and raw.isdigit():
                    idx = int(raw)
                    raw = shared_strings[idx] if 0 <= idx < len(shared_strings) else raw
                values.append(raw)
            if values:
                rows.append(" | ".join(values))
            if len(rows) >= max_rows:
                break
    return "\n".join(rows).strip()


def _read_input_file(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in {".txt", ".md", ".json"}:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    if ext == ".csv":
        rows: List[str] = []
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            for i, row in enumerate(reader):
                rows.append(" | ".join(str(x) for x in row))
                if i >= 99:
                    break
        return "\n".join(rows).strip()
    if ext == ".xlsx":
        try:
            import openpyxl  # type: ignore

            wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            ws = wb[wb.sheetnames[0]]
            rows: List[str] = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                rows.append(" | ".join("" if v is None else str(v) for v in row))
                if i >= 99:
                    break
            return "\n".join(rows).strip()
        except Exception:
            return _read_xlsx_fallback(path)
    return ""


def _read_proposal_inputs(input_dir: str, proposal_id: str, include_files: Optional[List[str]] = None) -> str:
    proposal_path = os.path.join(input_dir, proposal_id)
    if not os.path.isdir(proposal_path):
        return f"No proposal input files found at {proposal_path}"

    files = [
        os.path.join(proposal_path, p)
        for p in os.listdir(proposal_path)
        if os.path.isfile(os.path.join(proposal_path, p))
    ]
    if not files:
        return f"No proposal input files found at {proposal_path}"

    allow = set(include_files) if include_files is not None else None
    chunks: List[str] = []
    for path in sorted(files):
        try:
            rel = os.path.relpath(path, proposal_path).replace("\\", "/")
            if allow is not None and rel not in allow:
                continue
            content = _read_input_file(path)
            if not content:
                continue
            chunks.append(f"# INPUT: {os.path.basename(path)}\n{content}")
        except Exception:
            continue
    return "\n\n".join(chunks) if chunks else f"No readable input files found at {proposal_path}"


def _is_criteria_met(evaluator_text: str) -> bool:
    signal = evaluator_text.lower()
    return "criteria_met: yes" in signal or "approved" in signal


def _extract_questions(text: str) -> List[str]:
    questions: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("-") or line.startswith("*"):
            q = line[1:].strip()
            if q:
                questions.append(q)
    return questions


def _needs_user_input(text: str) -> bool:
    s = text.lower()
    return "needs_user_input: yes" in s


def _emit(progress: Optional[Callable[[str], None]], message: str) -> None:
    if progress:
        progress(message)


def _short(text: str, limit: int = 140) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3] + "..."


def _progress_description(agent: Agent, label: str, task_input: str) -> str:
    try:
        description = agent.client.generate(
            system_prompt=(
                "Write one short first-person progress update for a UI while an AI agent works. "
                "Be specific, plain, and under 90 characters. Do not mention implementation details."
            ),
            user_prompt=f"Agent: {agent.name}\nStep: {label}\nTask:\n{_short(task_input, 700)}",
        )
    except Exception:
        return ""
    return _short(description.replace("|", " "), 90).strip('" ')


def _format_elapsed(started_at: float) -> str:
    elapsed = time.perf_counter() - started_at
    if elapsed < 60:
        return f"{elapsed:.1f}s"
    minutes = int(elapsed // 60)
    seconds = int(elapsed % 60)
    return f"{minutes}m {seconds}s"


def _agent_run(
    agent: Agent,
    task_input: str,
    extra_context: str,
    progress: Optional[Callable[[str], None]],
    label: str,
) -> str:
    _emit(progress, f"SPIN_START|{label}")
    description = _progress_description(agent, label, task_input) if progress else ""
    if description:
        _emit(progress, f"SPIN_NOTE|{label}|{description}")
    started_at = time.perf_counter()
    output = agent.run(task_input=task_input, extra_context=extra_context)
    _emit(progress, f"SPIN_END|{label}|{_format_elapsed(started_at)}|{_short(output)}")
    return output


def _run_with_doc_tools(
    agent: Agent,
    task_input: str,
    base_context: str,
    tools: DocumentTools,
    max_tool_steps: int = 2,
    progress: Optional[Callable[[str], None]] = None,
) -> str:
    tool_guide = (
        "You can request document tools before final answer.\n"
        "If needed, reply ONLY with lines in this format:\n"
        "TOOL: list_files | search | read_chunk\n"
        "QUERY: <text> (for search)\n"
        "FILE: <filename> (for read_chunk)\n"
        "CHUNK_ID: <integer> (for read_chunk)\n"
        "Otherwise provide your normal final answer directly."
    )

    context = f"{base_context}\n\n{tool_guide}"
    for _ in range(max_tool_steps):
        output = _agent_run(
            agent=agent,
            task_input=task_input,
            extra_context=context,
            progress=progress,
            label=f"{agent.name}:thinking",
        )
        cmd = parse_tool_command(output)
        tool_name = cmd.get("TOOL", "").lower()
        if tool_name not in {"list_files", "search", "read_chunk"}:
            return output
        if progress:
            progress(f"[tool] {agent.name} -> {tool_name}")

        if tool_name == "list_files":
            files = tools.list_files()
            result = "\n".join(f"- {f}" for f in files) if files else "No files found."
        elif tool_name == "search":
            query = cmd.get("QUERY", "")
            matches = tools.search(query=query, limit=8)
            if not matches:
                result = "No matching chunks."
            else:
                result_lines = [
                    f"- file={file_name} chunk_id={chunk_id} preview={preview}"
                    for file_name, chunk_id, preview in matches
                ]
                result = "\n".join(result_lines)
        else:
            file_name = cmd.get("FILE", "")
            chunk_id_raw = cmd.get("CHUNK_ID", "0")
            try:
                chunk_id = int(chunk_id_raw)
            except ValueError:
                chunk_id = 0
            chunk_text = tools.read_chunk(file_name=file_name, chunk_id=chunk_id)
            result = chunk_text if chunk_text else "Chunk not found."

        context = f"{context}\n\n{format_tool_result(result)}"

    return _agent_run(
        agent=agent,
        task_input=task_input,
        extra_context=context,
        progress=progress,
        label=f"{agent.name}:finalize",
    )


def _qa_followup_check(lead_review: Agent, question: str, answer: str, qa_history: str = "") -> str:
    return lead_review.run(
        task_input=(
            "Assess whether a follow-up is genuinely required for this requirement question.\n"
            "Use the QA history to avoid repeating anything already asked or answered.\n"
            "If the user has answered the business intent, return NO even if wording is imperfect.\n"
            "If the user says they do not understand, asks to skip, or complains about repetition, return NO.\n"
            "Only ask YES when one specific missing fact blocks drafting and is not already covered.\n"
            "Do not rephrase the same question. Do not ask for broader scope if the user answered the narrow point.\n"
            "Return strictly:\n"
            "NEED_FOLLOWUP: YES or NO\n"
            "FOLLOWUP_QUESTION: <question if needed, else empty>"
        ),
        extra_context=f"QA HISTORY:\n{qa_history or '[none]'}\n\nCURRENT QUESTION:\n{question}\n\nCURRENT ANSWER:\n{answer}",
    )


def _parse_followup_gate(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {"need_followup": "no", "followup_question": ""}
    for raw in text.splitlines():
        line = raw.strip()
        low = line.lower()
        if low.startswith("need_followup:"):
            out["need_followup"] = line.split(":", 1)[1].strip().lower()
        elif low.startswith("followup_question:"):
            out["followup_question"] = line.split(":", 1)[1].strip()
    return out


def _answer_closes_followups(answer: str) -> bool:
    normalized = " ".join(answer.lower().split())
    stop_phrases = {
        "skip",
        "[skipped]",
        "skip this",
        "skip this part",
        "i don't understand",
        "i dont understand",
        "not sure",
        "unknown",
        "n/a",
        "na",
    }
    if normalized in stop_phrases:
        return True
    return any(
        phrase in normalized
        for phrase in (
            "stop asking",
            "same question",
            "already answered",
            "as above",
            "as mentioned",
        )
    )


def _looks_repetitive(question: str, history: str) -> bool:
    if not history.strip():
        return False
    stopwords = {
        "a",
        "an",
        "and",
        "are",
        "as",
        "be",
        "by",
        "does",
        "for",
        "if",
        "in",
        "is",
        "it",
        "of",
        "or",
        "the",
        "this",
        "to",
        "what",
        "when",
        "where",
        "which",
        "who",
    }
    q_words = {w for w in re.findall(r"[a-z0-9]+", question.lower()) if len(w) > 2 and w not in stopwords}
    if not q_words:
        return False
    history_words = {w for w in re.findall(r"[a-z0-9]+", history.lower()) if len(w) > 2 and w not in stopwords}
    overlap = len(q_words & history_words) / max(len(q_words), 1)
    return overlap >= 0.72


def _filter_previously_handled_questions(questions: List[str], qa_history: str) -> List[str]:
    if not qa_history.strip():
        return questions
    return [q for q in questions if not _looks_repetitive(q, qa_history)]


def _collect_answers_interactive(
    questions: List[str],
    lead_review: Agent,
    max_followups: int = 2,
    input_func: Callable[[str], str] = input,
) -> str:
    answers: List[str] = []
    print("\nUser verification needed. Please answer briefly; leave blank to skip a question.\n")
    for i, q in enumerate(questions, start=1):
        ans = input_func(f"Q{i}: {q}\nA{i}: ").strip()
        final_ans = ans if ans else "[SKIPPED]"
        qa_block_lines = [f"Q{i}: {q}", f"A{i}: {final_ans}"]

        if ans and not _answer_closes_followups(ans):
            current_question = q
            current_answer = ans
            for f_idx in range(1, max_followups + 1):
                qa_history = "\n\n".join(answers + ["\n".join(qa_block_lines)])
                gate = _qa_followup_check(lead_review, current_question, current_answer, qa_history=qa_history)
                parsed = _parse_followup_gate(gate)
                need = parsed.get("need_followup", "no")
                follow_q = parsed.get("followup_question", "").strip()
                if need != "yes" or not follow_q:
                    break
                if _looks_repetitive(follow_q, qa_history):
                    qa_block_lines.append(f"Q{i}.{f_idx}: [SKIPPED repetitive follow-up]")
                    break

                follow_ans = input_func(f"Q{i}.{f_idx}: {follow_q}\nA{i}.{f_idx}: ").strip()
                qa_block_lines.append(f"Q{i}.{f_idx}: {follow_q}")
                qa_block_lines.append(f"A{i}.{f_idx}: {follow_ans if follow_ans else '[SKIPPED]'}")
                if not follow_ans or _answer_closes_followups(follow_ans):
                    break
                current_question = follow_q
                current_answer = follow_ans

        answers.append("\n".join(qa_block_lines))
    return "\n\n".join(answers)


def _write_questions_file(questions_file: str, questions: List[str]) -> None:
    os.makedirs(os.path.dirname(questions_file) or ".", exist_ok=True)
    lines: List[str] = ["# User Verification Questions", "", "Fill answers below each question.", ""]
    for i, q in enumerate(questions, start=1):
        lines.append(f"## Q{i}")
        lines.append(q)
        lines.append("")
        lines.append("Answer:")
        lines.append("")
    with open(questions_file, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).strip() + "\n")


def _write_state_file(state_file: str, state: Dict[str, object]) -> None:
    os.makedirs(os.path.dirname(state_file) or ".", exist_ok=True)
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=True, indent=2)


def _load_state_file(state_file: str) -> Dict[str, object]:
    with open(state_file, "r", encoding="utf-8") as f:
        return json.load(f)


def _read_qa_file(qa_file: str) -> str:
    with open(qa_file, "r", encoding="utf-8") as f:
        return f.read().strip()


def _build_input_resolution_context(
    lead_review: Agent,
    idea_text: str,
    proposal_input_context: str,
    progress: Optional[Callable[[str], None]],
) -> str:
    return _agent_run(
        agent=lead_review,
        task_input=(
            "Analyze the provided proposal input files before drafting. Resolve conflicts internally where possible. "
            "Prefer newer/additional requirements over older draft content when recency or wording indicates precedence. "
            "Do not ask the user to resolve a conflict unless no reasonable precedence can be inferred. "
            "Return a concise conflict-resolution brief with:\n"
            "1) Precedence rules applied\n"
            "2) Resolved conflicts and chosen interpretation\n"
            "3) User-skipped or unresolved items to carry as OPEN assumptions, not repeated questions"
        ),
        extra_context=f"IDEA:\n{idea_text}\n\nPROPOSAL INPUT FILES:\n{proposal_input_context}",
        progress=progress,
        label="lead:input-conflict-resolution",
    )


def _append_buffer(buffer_root: str, proposal_id: str, loop_idx: int, stage: str, content: str) -> None:
    if not content.strip():
        return
    target_dir = os.path.join(buffer_root, proposal_id, f"loop_{loop_idx:02d}")
    os.makedirs(target_dir, exist_ok=True)
    file_path = os.path.join(target_dir, f"{stage}.md")
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(content.strip() + "\n")


def _slug_stage(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip().lower()).strip("_")
    return slug[:48] or "task"


def _save_checkpoint(
    state_file: str,
    idea_text: str,
    draft: str,
    latest_research: str,
    sample_context: str,
    proposal_input_context: str,
    resume_loop_index: int,
    artifacts: Dict[str, List[str]],
    phase: str,
) -> None:
    _write_state_file(
        state_file,
        {
            "idea_text": idea_text,
            "draft": draft,
            "latest_research": latest_research,
            "sample_context": sample_context,
            "proposal_input_context": proposal_input_context,
            "resume_loop_index": resume_loop_index,
            "artifacts": artifacts,
            "phase": phase,
        },
    )


def _build_web_research_context(
    researcher: Agent,
    lead_feedback: str,
    draft: str,
    tavily: TavilyClient,
    progress: Optional[Callable[[str], None]],
) -> str:
    if not tavily.enabled():
        return ""

    _emit(progress, "SPIN_START|researcher:web-query-planning")
    query_started_at = time.perf_counter()
    query_plan = researcher.run(
        task_input=(
            "If web lookup is needed, output up to 3 lines in this exact format:\n"
            "WEB_QUERY: <query>\n"
            "If no web lookup is needed, output: WEB_QUERY:"
        ),
        extra_context=f"DRAFT:\n{draft}\n\nLEAD FEEDBACK:\n{lead_feedback}",
    )
    _emit(progress, f"SPIN_END|researcher:web-query-planning|{_format_elapsed(query_started_at)}|{_short(query_plan)}")

    queries = extract_web_queries(query_plan)[:3]
    if not queries:
        return ""

    blocks: List[str] = []
    for q in queries:
        _emit(progress, f"SPIN_START|tavily:search {q[:48]}")
        search_started_at = time.perf_counter()
        try:
            results = tavily.search(query=q, max_results=5)
            block = format_web_results(q, results)
        except Exception as exc:
            block = f"WEB_RESULTS for '{q}': error={exc}"
        _emit(progress, f"SPIN_END|tavily:search {q[:48]}|{_format_elapsed(search_started_at)}|{_short(block)}")
        blocks.append(block)

    return "\n\n".join(blocks)


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates = [fenced.group(1)] if fenced else []
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidates.append(text[start : end + 1])
    for raw in candidates:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except Exception:
            continue
    return None


def _build_orchestration_plan(
    lead_review: Agent,
    draft: str,
    latest_research: str,
    artifacts: Dict[str, List[str]],
    proposal_input_context: str,
    sample_context: str,
    input_resolution_context: str,
    user_answers_context: str,
    progress: Optional[Callable[[str], None]],
    round_index: int,
) -> Optional[Dict[str, Any]]:
    task_input = (
        "You are the lead orchestrator. Decide what work is needed next and assign tasks only to necessary agents.\n"
        "Available agents: drafter, researcher, evaluator, summarizer, lead_final.\n"
        "Return ONLY valid JSON with this shape:\n"
        "{\n"
        '  "decision": "assign" | "ask_user" | "finalize",\n'
        '  "reason": "brief reason",\n'
        '  "questions": ["only truly blocking user questions"],\n'
        '  "tasks": [\n'
        '    {"agent": "researcher", "title": "short title", "task": "specific task"}\n'
        "  ]\n"
        "}\n"
        "Rules:\n"
        "- Do not assign every agent by default. Assign only what is currently needed.\n"
        "- Use input conflict resolution and previous QA as authoritative. Do not re-ask settled or skipped items.\n"
        "- Use ask_user only when a human decision is strictly blocking.\n"
        "- Use finalize when the draft has enough resolved content for final proposal generation.\n"
        "- Prefer targeted tasks over broad reviews."
    )
    context = (
        f"ROUND: {round_index}\n\n"
        f"DRAFT:\n{draft}\n\n"
        f"LATEST RESEARCH:\n{latest_research or 'None'}\n\n"
        f"INPUT CONFLICT RESOLUTION:\n{input_resolution_context}\n\n"
        f"USER VERIFICATION ANSWERS:\n{user_answers_context or 'None'}\n\n"
        f"PROPOSAL INPUT FILES:\n{proposal_input_context}\n\n"
        f"SAMPLE FORMAT EXAMPLES:\n{sample_context}\n\n"
        f"RECENT LEAD REVIEWS:\n{artifacts.get('lead_reviews', [])[-2:]}\n\n"
        f"RECENT EVALUATIONS:\n{artifacts.get('evaluations', [])[-2:]}"
    )
    raw = _agent_run(
        agent=lead_review,
        task_input=task_input,
        extra_context=context,
        progress=progress,
        label="lead:orchestration-plan",
    )
    plan = _extract_json_object(raw)
    if plan is None and progress:
        progress("[orchestrator] invalid lead JSON plan; using fallback task")
    return plan


def _normalize_orchestration_plan(plan: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not plan:
        return {
            "decision": "assign",
            "reason": "Fallback: lead plan was not valid JSON.",
            "questions": [],
            "tasks": [
                {
                    "agent": "researcher",
                    "title": "Resolve remaining requirements gaps",
                    "task": "Resolve the highest-priority requirements gaps and conflicts using available context. Mark only truly unresolved items as OPEN.",
                }
            ],
        }
    decision = str(plan.get("decision", "assign")).strip().lower()
    if decision not in {"assign", "ask_user", "finalize"}:
        decision = "assign"
    questions_raw = plan.get("questions", [])
    questions = [str(q).strip() for q in questions_raw if str(q).strip()] if isinstance(questions_raw, list) else []
    tasks_raw = plan.get("tasks", [])
    tasks: List[Dict[str, str]] = []
    if isinstance(tasks_raw, list):
        for item in tasks_raw[:6]:
            if not isinstance(item, dict):
                continue
            agent = str(item.get("agent", "")).strip().lower()
            if agent not in {"drafter", "researcher", "evaluator", "summarizer", "lead_final"}:
                continue
            task = str(item.get("task", "")).strip()
            if not task:
                continue
            tasks.append(
                {
                    "agent": agent,
                    "title": str(item.get("title", agent)).strip() or agent,
                    "task": task,
                }
            )
    if decision == "assign" and not tasks:
        tasks.append(
            {
                "agent": "researcher",
                "title": "Resolve remaining gaps",
                "task": "Resolve any remaining concrete gaps using available context. Mark only truly unresolved items as OPEN.",
            }
        )
    return {
        "decision": decision,
        "reason": str(plan.get("reason", "")).strip(),
        "questions": questions,
        "tasks": tasks,
    }


def _dispatch_orchestrated_task(
    task: Dict[str, str],
    agents: Dict[str, Agent],
    doc_tools: DocumentTools,
    context: str,
    progress: Optional[Callable[[str], None]],
) -> str:
    agent_name = task["agent"]
    label = f"{agent_name}:{task['title'][:42]}"
    agent = agents[agent_name]
    if agent_name in {"researcher", "evaluator", "summarizer", "lead_final"}:
        return _run_with_doc_tools(
            agent=agent,
            task_input=task["task"],
            base_context=context,
            tools=doc_tools,
            progress=progress,
        )
    return _agent_run(
        agent=agent,
        task_input=task["task"],
        extra_context=context,
        progress=progress,
        label=label,
    )


def run_workflow(
    idea_text: str,
    drafter: Agent,
    lead_review: Agent,
    researcher: Agent,
    evaluator: Agent,
    summarizer: Agent,
    lead_final: Agent,
    sample_dir: str,
    input_dir: str = "input",
    proposal_id: str = "default",
    include_input_files: Optional[List[str]] = None,
    max_loops: int = 3,
    verification_mode: str = "ask",
    questions_file: str = "output/user_verification_questions.md",
    state_file: str = "output/workflow_state.json",
    resume_state_file: str = "",
    qa_file: str = "",
    buffer_dir: str = "buffer",
    enable_web_search: bool = False,
    tavily_api_key: str = "",
    tavily_base_url: str = "https://api.tavily.com",
    progress: Optional[Callable[[str], None]] = None,
    input_func: Callable[[str], str] = input,
) -> WorkflowResult:
    sample_context = _read_sample_docs(sample_dir)
    proposal_input_dir = os.path.join(input_dir, proposal_id)
    proposal_buffer_dir = os.path.join(buffer_dir, proposal_id)
    os.makedirs(proposal_buffer_dir, exist_ok=True)
    doc_tools = DocumentTools([proposal_input_dir, proposal_buffer_dir])
    proposal_input_context = _read_proposal_inputs(input_dir, proposal_id, include_files=include_input_files)
    tavily = TavilyClient(api_key=tavily_api_key, base_url=tavily_base_url) if enable_web_search else TavilyClient(api_key="")
    if progress:
        progress(f"[init] proposal_id={proposal_id}, input_dir={proposal_input_dir}")
        progress(f"[init] buffer_dir={proposal_buffer_dir}")
        if enable_web_search:
            progress("[init] web search enabled (Tavily)")

    artifacts: Dict[str, List[str]] = {
        "drafts": [],
        "lead_reviews": [],
        "research": [],
        "evaluations": [],
        "summaries": [],
        "user_answers": [],
        "web_research": [],
        "input_resolutions": [],
    }

    draft = ""
    latest_research = ""
    start_loop_index = 0

    if resume_state_file:
        if progress:
            progress(f"[resume] loading state {resume_state_file}")
        state = _load_state_file(resume_state_file)
        idea_text = str(state.get("idea_text", idea_text))
        draft = str(state.get("draft", ""))
        latest_research = str(state.get("latest_research", ""))
        sample_context = str(state.get("sample_context", sample_context))
        proposal_input_context = str(state.get("proposal_input_context", proposal_input_context))
        start_loop_index = int(state.get("resume_loop_index", 0))
        prev_artifacts = state.get("artifacts", {})
        if isinstance(prev_artifacts, dict):
            for k in artifacts:
                v = prev_artifacts.get(k, [])
                if isinstance(v, list):
                    artifacts[k] = [str(x) for x in v]
        if qa_file:
            answers_text = _read_qa_file(qa_file)
            if answers_text:
                artifacts["user_answers"].append(answers_text)
        _save_checkpoint(
            state_file=state_file,
            idea_text=idea_text,
            draft=draft,
            latest_research=latest_research,
            sample_context=sample_context,
            proposal_input_context=proposal_input_context,
            resume_loop_index=start_loop_index,
            artifacts=artifacts,
            phase="resumed",
        )

    input_resolution_context = "\n\n".join(artifacts["input_resolutions"][-1:]) if artifacts["input_resolutions"] else ""
    if not input_resolution_context:
        if progress:
            progress("[agent:lead] resolving input conflicts")
        input_resolution_context = _build_input_resolution_context(
            lead_review=lead_review,
            idea_text=idea_text,
            proposal_input_context=proposal_input_context,
            progress=progress,
        )
        artifacts["input_resolutions"].append(input_resolution_context)
        _append_buffer(buffer_dir, proposal_id, 0, "input_conflict_resolution", input_resolution_context)
        _save_checkpoint(
            state_file=state_file,
            idea_text=idea_text,
            draft=draft,
            latest_research=latest_research,
            sample_context=sample_context,
            proposal_input_context=proposal_input_context,
            resume_loop_index=start_loop_index,
            artifacts=artifacts,
            phase="input_conflicts_resolved",
        )

    if not draft:
        if progress:
            progress("[agent:drafter] creating initial draft")
        draft = _agent_run(
            agent=drafter,
            task_input=(
                "Organize this messy idea into a clear requirements draft with goals, scope, constraints,"
                " assumptions, risks, dependencies, and deliverables.\n\n"
                f"IDEA:\n{idea_text}\n\n"
                f"PROPOSAL INPUT FILES:\n{proposal_input_context}\n\n"
                f"INPUT CONFLICT RESOLUTION:\n{input_resolution_context}"
            ),
            extra_context="",
            progress=progress,
            label="drafter:initial-draft",
        )
        artifacts["drafts"].append(draft)
        _append_buffer(buffer_dir, proposal_id, 0, "draft", draft)
        _save_checkpoint(
            state_file=state_file,
            idea_text=idea_text,
            draft=draft,
            latest_research=latest_research,
            sample_context=sample_context,
            proposal_input_context=proposal_input_context,
            resume_loop_index=0,
            artifacts=artifacts,
            phase="draft_ready",
        )

    loop_count = 0
    task_agents = {
        "drafter": drafter,
        "researcher": researcher,
        "evaluator": evaluator,
        "summarizer": summarizer,
        "lead_final": lead_final,
    }
    for i in range(start_loop_index, max_loops):
        loop_count = i + 1
        user_answers_context = "\n\n".join(artifacts["user_answers"]) if artifacts["user_answers"] else ""
        if progress:
            progress(f"[orchestrator round {loop_count}/{max_loops}] planning")

        plan = _normalize_orchestration_plan(
            _build_orchestration_plan(
                lead_review=lead_review,
                draft=draft,
                latest_research=latest_research,
                artifacts=artifacts,
                proposal_input_context=proposal_input_context,
                sample_context=sample_context,
                input_resolution_context=input_resolution_context,
                user_answers_context=user_answers_context,
                progress=progress,
                round_index=loop_count,
            )
        )
        lead_feedback = json.dumps(plan, ensure_ascii=True, indent=2)
        artifacts["lead_reviews"].append(lead_feedback)
        _append_buffer(buffer_dir, proposal_id, loop_count, "lead_plan", lead_feedback)
        _save_checkpoint(
            state_file=state_file,
            idea_text=idea_text,
            draft=draft,
            latest_research=latest_research,
            sample_context=sample_context,
            proposal_input_context=proposal_input_context,
            resume_loop_index=i,
            artifacts=artifacts,
            phase=f"round_{loop_count}_lead_plan",
        )

        decision = plan["decision"]
        if decision == "ask_user":
            questions = _filter_previously_handled_questions(plan["questions"], user_answers_context)
            if not questions:
                if progress:
                    progress("[orchestrator] skipped repeated user questions")
                continue
            if verification_mode == "ask":
                if progress:
                    progress("[orchestrator] prompting user now")
                answers_text = _collect_answers_interactive(questions, lead_review=lead_review, input_func=input_func)
                artifacts["user_answers"].append(answers_text)
                _append_buffer(buffer_dir, proposal_id, loop_count, "user_answers", answers_text)
                _save_checkpoint(
                    state_file=state_file,
                    idea_text=idea_text,
                    draft=draft,
                    latest_research=latest_research,
                    sample_context=sample_context,
                    proposal_input_context=proposal_input_context,
                    resume_loop_index=i,
                    artifacts=artifacts,
                    phase=f"round_{loop_count}_user_answers",
                )
                continue
            if verification_mode == "export":
                if progress:
                    progress(f"[orchestrator] exporting questions -> {questions_file}, pausing")
                _write_questions_file(questions_file, questions)
                _write_state_file(
                    state_file,
                    {
                        "idea_text": idea_text,
                        "draft": draft,
                        "latest_research": latest_research,
                        "sample_context": sample_context,
                        "proposal_input_context": proposal_input_context,
                        "resume_loop_index": i,
                        "artifacts": artifacts,
                        "phase": f"round_{loop_count}_paused_for_verification",
                    },
                )
                return WorkflowResult(
                    final_document="",
                    loop_count=loop_count,
                    artifacts=artifacts,
                    paused=True,
                    pause_reason=(
                        f"Paused for user verification. Questions exported to {questions_file}. "
                        f"Resume with --resume-state {state_file} --qa-file <answered_file>."
                    ),
                )
            if progress:
                progress("[orchestrator] verification skipped by mode")
            continue

        if decision == "finalize":
            if progress:
                progress("[orchestrator] lead requested finalization")
            break

        web_context = ""
        if enable_web_search and tavily.enabled():
            web_context = _build_web_research_context(
                researcher=researcher,
                lead_feedback=lead_feedback,
                draft=draft,
                tavily=tavily,
                progress=progress,
            )
            if web_context:
                artifacts["web_research"].append(web_context)
                _append_buffer(buffer_dir, proposal_id, loop_count, "web_research", web_context)

        round_outputs: List[str] = []
        for task_idx, task in enumerate(plan["tasks"], start=1):
            if progress:
                progress(f"[dispatch] {task['agent']} -> {task['title']}")
            task_context = (
                f"DRAFT:\n{draft}\n\n"
                f"LATEST RESEARCH:\n{latest_research or 'None'}\n\n"
                f"LEAD PLAN:\n{lead_feedback}\n\n"
                f"INPUT CONFLICT RESOLUTION:\n{input_resolution_context}\n\n"
                f"USER VERIFICATION ANSWERS:\n{user_answers_context or 'None'}\n\n"
                f"PROPOSAL INPUT FILES:\n{proposal_input_context}\n\n"
                f"SAMPLE FORMAT EXAMPLES:\n{sample_context}"
                + (f"\n\nWEB RESEARCH:\n{web_context}" if web_context else "")
            )
            output = _dispatch_orchestrated_task(
                task=task,
                agents=task_agents,
                doc_tools=doc_tools,
                context=task_context,
                progress=progress,
            )
            stage = f"{task_idx:02d}_{task['agent']}_{_slug_stage(task['title'])}"
            _append_buffer(buffer_dir, proposal_id, loop_count, stage, output)
            round_outputs.append(f"## {task['agent']}: {task['title']}\n{output}")
            if task["agent"] == "drafter":
                draft = output
                artifacts["drafts"].append(output)
            elif task["agent"] == "researcher":
                latest_research = f"{latest_research}\n\n---\n\n{output}".strip() if latest_research else output
                artifacts["research"].append(output)
            elif task["agent"] == "evaluator":
                artifacts["evaluations"].append(output)
            elif task["agent"] == "summarizer":
                artifacts["summaries"].append(output)
                latest_research = f"{latest_research}\n\n---\n\nSUMMARY\n{output}".strip() if latest_research else output
            elif task["agent"] == "lead_final":
                artifacts["summaries"].append(output)

        if round_outputs:
            _append_buffer(buffer_dir, proposal_id, loop_count, "round_outputs", "\n\n".join(round_outputs))
        _save_checkpoint(
            state_file=state_file,
            idea_text=idea_text,
            draft=draft,
            latest_research=latest_research,
            sample_context=sample_context,
            proposal_input_context=proposal_input_context,
            resume_loop_index=i,
            artifacts=artifacts,
            phase=f"round_{loop_count}_tasks_done",
        )

        if artifacts["evaluations"] and _is_criteria_met(artifacts["evaluations"][-1]):
            if progress:
                progress(f"[round {loop_count}] evaluator criteria met")
            break

    if progress:
        progress("[agent:summarizer] composing merged summary")
    merged_summary = _run_with_doc_tools(
        agent=summarizer,
        task_input=(
            "Summarize full work into one coherent proposal base document with:"
            " Executive Summary, Objectives, Scope, Requirements, Constraints, Risks, and Next Steps."
        ),
        base_context=(
            f"DRAFT:\n{draft}\n\n"
            f"LAST LEAD REVIEW:\n{artifacts['lead_reviews'][-1] if artifacts['lead_reviews'] else ''}\n\n"
            f"LATEST RESEARCH:\n{latest_research}\n\n"
            f"LAST EVALUATION:\n{artifacts['evaluations'][-1] if artifacts['evaluations'] else ''}\n\n"
            f"USER VERIFICATION:\n{' '.join(artifacts['user_answers']) if artifacts['user_answers'] else 'None'}\n\n"
            f"INPUT CONFLICT RESOLUTION:\n{input_resolution_context}\n\n"
            f"WEB RESEARCH:\n{artifacts['web_research'][-1] if artifacts['web_research'] else 'None'}\n\n"
            f"PROPOSAL INPUT FILES:\n{proposal_input_context}"
        ),
        tools=doc_tools,
        progress=progress,
    )
    artifacts["summaries"].append(merged_summary)
    _append_buffer(buffer_dir, proposal_id, loop_count if loop_count > 0 else 1, "summary", merged_summary)
    _save_checkpoint(
        state_file=state_file,
        idea_text=idea_text,
        draft=draft,
        latest_research=latest_research,
        sample_context=sample_context,
        proposal_input_context=proposal_input_context,
        resume_loop_index=max(loop_count - 1, 0),
        artifacts=artifacts,
        phase="summary_ready",
    )

    if progress:
        progress("[agent:lead(final)] formatting final document")
    final_document = _run_with_doc_tools(
        agent=lead_final,
        task_input=(
            "Restructure into final project requirements format suitable for stakeholders."
            " Keep clear headings, actionability, and unresolved questions section if needed."
        ),
        base_context=(
            f"SUMMARY BASE:\n{merged_summary}\n\nSAMPLES:\n{sample_context}\n\n"
            f"INPUT CONFLICT RESOLUTION:\n{input_resolution_context}\n\n"
            f"PROPOSAL INPUT FILES:\n{proposal_input_context}"
        ),
        tools=doc_tools,
        progress=progress,
    )
    _append_buffer(buffer_dir, proposal_id, loop_count if loop_count > 0 else 1, "final_document", final_document)
    _save_checkpoint(
        state_file=state_file,
        idea_text=idea_text,
        draft=draft,
        latest_research=latest_research,
        sample_context=sample_context,
        proposal_input_context=proposal_input_context,
        resume_loop_index=max(loop_count - 1, 0),
        artifacts=artifacts,
        phase="completed",
    )

    return WorkflowResult(final_document=final_document, loop_count=loop_count, artifacts=artifacts)
