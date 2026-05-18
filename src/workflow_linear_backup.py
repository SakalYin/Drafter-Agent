from __future__ import annotations

import csv
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional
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
    for i in range(start_loop_index, max_loops):
        loop_count = i + 1
        user_answers_context = "\n\n".join(artifacts["user_answers"]) if artifacts["user_answers"] else ""
        if progress:
            progress(f"[loop {loop_count}/{max_loops}] started")

        if progress:
            progress("[agent:lead(review)] checking draft")
        lead_feedback = _run_with_doc_tools(
            agent=lead_review,
            task_input=(
                "Review the current draft quality. Return:"
                " 1) key issues/questions,"
                " 2) missing requirements,"
                " 3) recommended structure."
                " End with a concise prioritized checklist for researcher."
            ),
            base_context=(
                f"DRAFT:\n{draft}\n\nSAMPLES:\n{sample_context}\n\n"
                f"PROPOSAL INPUT FILES:\n{proposal_input_context}"
                f"\n\nINPUT CONFLICT RESOLUTION:\n{input_resolution_context}"
                + (
                    "\n\nPREVIOUS USER VERIFICATION ANSWERS:\n"
                    f"{user_answers_context}\n\n"
                    "Do not re-open questions the user already answered or explicitly skipped."
                    if user_answers_context
                    else ""
                )
            ),
            tools=doc_tools,
            progress=progress,
        )
        artifacts["lead_reviews"].append(lead_feedback)
        _append_buffer(buffer_dir, proposal_id, loop_count, "lead_review", lead_feedback)
        _save_checkpoint(
            state_file=state_file,
            idea_text=idea_text,
            draft=draft,
            latest_research=latest_research,
            sample_context=sample_context,
            proposal_input_context=proposal_input_context,
            resume_loop_index=i,
            artifacts=artifacts,
            phase=f"loop_{loop_count}_lead_review",
        )

        _emit(progress, "[agent:lead(gate)] checking blocking assumptions")
        gate_output = _agent_run(
            agent=lead_review,
            task_input=(
                "Identify ONLY blocking assumptions that require direct user confirmation before reliable drafting. "
                "First apply the input conflict resolution brief; do not ask the user to resolve conflicts already settled there. "
                "Use previous user verification answers as authoritative context. "
                "Do not ask the same question again if it was answered, skipped, or marked unclear by the user. "
                "If a skipped item remains unresolved, carry it as an OPEN/USER-SKIPPED assumption instead of asking again. "
                "Return strictly:\n"
                "NEEDS_USER_INPUT: YES or NO\n"
                "QUESTIONS:\n"
                "- <question 1>\n"
                "- <question 2>\n"
                "If none, set NO and keep QUESTIONS empty."
            ),
            extra_context=(
                f"DRAFT:\n{draft}\n\nLEAD FEEDBACK:\n{lead_feedback}\n\nSAMPLES:\n{sample_context}"
                f"\n\nINPUT CONFLICT RESOLUTION:\n{input_resolution_context}"
                + (f"\n\nPREVIOUS USER VERIFICATION ANSWERS:\n{user_answers_context}" if user_answers_context else "")
            ),
            progress=progress,
            label="lead:verification-gate",
        )
        if _needs_user_input(gate_output):
            if progress:
                progress("[gate] user verification required")
            questions = _filter_previously_handled_questions(_extract_questions(gate_output), user_answers_context)
            if not questions and progress:
                progress("[gate] skipped repeated verification questions")
            if questions and verification_mode == "ask":
                if progress:
                    progress("[gate] prompting user now")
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
                    phase=f"loop_{loop_count}_user_answers",
                )
            elif questions and verification_mode == "export":
                if progress:
                    progress(f"[gate] exporting questions -> {questions_file}, pausing")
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
                        "phase": f"loop_{loop_count}_paused_for_verification",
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
                _save_checkpoint(
                    state_file=state_file,
                    idea_text=idea_text,
                    draft=draft,
                    latest_research=latest_research,
                    sample_context=sample_context,
                    proposal_input_context=proposal_input_context,
                    resume_loop_index=i,
                    artifacts=artifacts,
                    phase=f"loop_{loop_count}_web_research",
                )

        user_answers_context = "\n\n".join(artifacts["user_answers"][-2:]) if artifacts["user_answers"] else ""

        if progress:
            progress("[agent:researcher] resolving checklist")
        latest_research = _run_with_doc_tools(
            agent=researcher,
            task_input=(
                "Resolve lead's checklist. Produce answers, alternatives, and concrete recommendations."
                " Flag uncertain items as OPEN."
            ),
            base_context=(
                f"DRAFT:\n{draft}\n\nLEAD FEEDBACK:\n{lead_feedback}\n\nSAMPLES:\n{sample_context}"
                f"\n\nPROPOSAL INPUT FILES:\n{proposal_input_context}"
                f"\n\nINPUT CONFLICT RESOLUTION:\n{input_resolution_context}"
                + (f"\n\nUSER VERIFICATION ANSWERS:\n{user_answers_context}" if user_answers_context else "")
                + (f"\n\nWEB RESEARCH:\n{web_context}" if web_context else "")
            ),
            tools=doc_tools,
            progress=progress,
        )
        artifacts["research"].append(latest_research)
        _append_buffer(buffer_dir, proposal_id, loop_count, "research", latest_research)
        _save_checkpoint(
            state_file=state_file,
            idea_text=idea_text,
            draft=draft,
            latest_research=latest_research,
            sample_context=sample_context,
            proposal_input_context=proposal_input_context,
            resume_loop_index=i,
            artifacts=artifacts,
            phase=f"loop_{loop_count}_research",
        )

        if progress:
            progress("[agent:evaluator] checking completion")
        eval_result = _run_with_doc_tools(
            agent=evaluator,
            task_input=(
                "Evaluate if all key questions/issues are solved."
                " If solved, include 'CRITERIA_MET: YES'."
                " Otherwise include 'CRITERIA_MET: NO' and exact next actions for researcher."
            ),
            base_context=(
                f"LEAD FEEDBACK:\n{lead_feedback}\n\nRESEARCH:\n{latest_research}"
                f"\n\nINPUT CONFLICT RESOLUTION:\n{input_resolution_context}"
            ),
            tools=doc_tools,
            progress=progress,
        )
        artifacts["evaluations"].append(eval_result)
        _append_buffer(buffer_dir, proposal_id, loop_count, "evaluation", eval_result)
        _save_checkpoint(
            state_file=state_file,
            idea_text=idea_text,
            draft=draft,
            latest_research=latest_research,
            sample_context=sample_context,
            proposal_input_context=proposal_input_context,
            resume_loop_index=i,
            artifacts=artifacts,
            phase=f"loop_{loop_count}_evaluation",
        )

        if _is_criteria_met(eval_result):
            if progress:
                progress(f"[loop {loop_count}] criteria met")
            break

        if progress:
            progress("[agent:researcher] refinement pass")
        refinement = _run_with_doc_tools(
            agent=researcher,
            task_input="Address evaluator next actions precisely and close open items.",
            base_context=(
                f"EVALUATOR:\n{eval_result}\n\nPRIOR RESEARCH:\n{latest_research}"
                f"\n\nINPUT CONFLICT RESOLUTION:\n{input_resolution_context}"
            ),
            tools=doc_tools,
            progress=progress,
        )
        latest_research = f"{latest_research}\n\n---\n\nREFINEMENT\n{refinement}"
        artifacts["research"].append(refinement)
        _append_buffer(buffer_dir, proposal_id, loop_count, "research_refinement", refinement)
        _save_checkpoint(
            state_file=state_file,
            idea_text=idea_text,
            draft=draft,
            latest_research=latest_research,
            sample_context=sample_context,
            proposal_input_context=proposal_input_context,
            resume_loop_index=i,
            artifacts=artifacts,
            phase=f"loop_{loop_count}_research_refinement",
        )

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
