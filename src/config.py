import json
import os
from dataclasses import dataclass
from typing import Any, Dict


@dataclass
class AgentPrompts:
    prompts: Dict[str, Dict[str, str]]

    def get(self, agent_name: str, mode: str = "default") -> str:
        agent = self.prompts.get(agent_name, {})
        if mode in agent:
            return agent[mode]
        return agent.get("default", "You are a helpful assistant.")


def load_agent_prompts(path: str) -> AgentPrompts:
    if not os.path.exists(path):
        raise FileNotFoundError(f"Agent config not found: {path}")

    with open(path, "r", encoding="utf-8-sig") as f:
        data: Dict[str, Any] = json.load(f)

    prompts = data.get("agents", {})
    if not isinstance(prompts, dict):
        raise ValueError("Invalid config format: 'agents' must be an object")

    return AgentPrompts(prompts=prompts)
