from dataclasses import dataclass
from typing import Optional

from .config import AgentPrompts
from .llm import LLMClient


@dataclass
class Agent:
    name: str
    prompts: AgentPrompts
    client: LLMClient
    mode: str = "default"

    def run(self, task_input: str, extra_context: Optional[str] = None) -> str:
        system_prompt = self.prompts.get(self.name, self.mode)
        if extra_context:
            user_prompt = f"Context:\n{extra_context}\n\nTask:\n{task_input}"
        else:
            user_prompt = task_input
        return self.client.generate(system_prompt=system_prompt, user_prompt=user_prompt)
