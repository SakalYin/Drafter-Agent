import argparse
import os
import sys
import threading
import time

from .agent import Agent
from .config import load_agent_prompts
from .llm import build_client
from .settings import load_settings
from .workflow import run_workflow


def _read_idea_from_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read().strip()


def _build_progress_reporter(enabled: bool):
    step = {"n": 0}
    spinner = {"thread": None, "stop": None}
    frames = ["◐", "◓", "◑", "◒"]

    def _stop_spinner() -> None:
        stop_event = spinner["stop"]
        thread = spinner["thread"]
        if stop_event is not None:
            stop_event.set()
        if thread is not None:
            thread.join(timeout=1.0)
        spinner["thread"] = None
        spinner["stop"] = None

    def _start_spinner(label: str) -> None:
        _stop_spinner()
        stop_event = threading.Event()
        spinner["stop"] = stop_event

        def run() -> None:
            i = 0
            while not stop_event.is_set():
                frame = frames[i % len(frames)]
                sys.stdout.write(f"\r{frame} {label} ...")
                sys.stdout.flush()
                i += 1
                time.sleep(0.12)

        t = threading.Thread(target=run, daemon=True)
        spinner["thread"] = t
        t.start()

    def report(message: str) -> None:
        if not enabled:
            return

        if message.startswith("SPIN_START|"):
            parts = message.split("|", 1)
            label = parts[1] if len(parts) > 1 else "task"
            _start_spinner(label)
            return

        if message.startswith("SPIN_NOTE|"):
            parts = message.split("|", 2)
            label = parts[1] if len(parts) > 1 else "task"
            description = parts[2] if len(parts) > 2 else ""
            _start_spinner(description or label)
            return

        if message.startswith("SPIN_END|"):
            parts = message.split("|", 2)
            label = parts[1] if len(parts) > 1 else "task"
            summary = parts[2] if len(parts) > 2 else ""
            _stop_spinner()
            sys.stdout.write("\r")
            print(f"✓ {label}")
            if summary:
                print(f"   ↳ {summary}")
            return

        _stop_spinner()
        step["n"] += 1
        print(f"[{step['n']:02d}] {message}")

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Multi-expertise proposal drafter")
    parser.add_argument("--idea", type=str, default="", help="Raw idea text")
    parser.add_argument("--idea-file", type=str, default="", help="Path to idea text file")
    parser.add_argument("--config", type=str, default="src/config/agents.json", help="Agent prompts config")
    parser.add_argument("--sample-dir", type=str, default="samples", help="Sample docs folder")
    parser.add_argument("--input-dir", type=str, default="input", help="Proposal input root folder")
    parser.add_argument("--buffer-dir", type=str, default="buffer", help="Persistent intermediate artifacts folder")
    parser.add_argument("--proposal-id", type=str, default="default", help="Proposal folder name under input dir")
    parser.add_argument("--output", type=str, default="output/final_proposal.md", help="Output markdown file")
    parser.add_argument("--max-loops", type=int, default=3, help="Max autonomous loops")
    parser.add_argument(
        "--verification-mode",
        type=str,
        default="ask",
        choices=["ask", "skip", "export"],
        help="When blocking assumptions are detected: ask now, skip, or export and pause",
    )
    parser.add_argument(
        "--questions-file",
        type=str,
        default="output/user_verification_questions.md",
        help="Where to export user verification questions",
    )
    parser.add_argument(
        "--state-file",
        type=str,
        default="output/workflow_state.json",
        help="Where to save pause state for later resume",
    )
    parser.add_argument("--resume-state", type=str, default="", help="Resume from previously saved workflow state")
    parser.add_argument("--qa-file", type=str, default="", help="Answered verification questions file for resume")
    parser.add_argument("--quiet", action="store_true", help="Disable interactive progress logs")
    args = parser.parse_args()

    if not args.resume_state and not args.idea and not args.idea_file:
        raise ValueError("Provide --idea or --idea-file, or use --resume-state")

    idea_text = ""
    if args.idea:
        idea_text = args.idea.strip()
    elif args.idea_file:
        idea_text = _read_idea_from_file(args.idea_file)

    settings = load_settings()
    prompts = load_agent_prompts(args.config)
    client = build_client(settings)

    drafter = Agent("drafter", prompts, client, mode="default")
    lead_review = Agent("lead", prompts, client, mode="review")
    researcher = Agent("researcher", prompts, client, mode="default")
    evaluator = Agent("evaluator", prompts, client, mode="default")
    summarizer = Agent("summarizer", prompts, client, mode="default")
    lead_final = Agent("lead", prompts, client, mode="final")

    progress = _build_progress_reporter(enabled=not args.quiet)
    progress("[start] workflow execution")

    result = run_workflow(
        idea_text=idea_text,
        drafter=drafter,
        lead_review=lead_review,
        researcher=researcher,
        evaluator=evaluator,
        summarizer=summarizer,
        lead_final=lead_final,
        sample_dir=args.sample_dir,
        input_dir=args.input_dir,
        proposal_id=args.proposal_id,
        max_loops=args.max_loops,
        verification_mode=args.verification_mode,
        questions_file=args.questions_file,
        state_file=args.state_file,
        resume_state_file=args.resume_state,
        qa_file=args.qa_file,
        buffer_dir=args.buffer_dir,
        enable_web_search=settings.enable_web_search,
        tavily_api_key=settings.tavily_api_key,
        tavily_base_url=settings.tavily_base_url,
        progress=progress,
    )

    if result.paused:
        progress("[paused] workflow paused for user input")
        print(result.pause_reason)
        return

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(result.final_document)

    progress(f"[done] saved output to {args.output}")
    print(f"Done. loops={result.loop_count}, output={args.output}")


if __name__ == "__main__":
    main()
