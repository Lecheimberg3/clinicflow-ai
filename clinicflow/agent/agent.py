"""The agent loop: send the conversation to Claude, run the tools it asks for,
repeat until Claude answers the patient.

One FrontDeskAgent = one conversation with one patient.

PHI: the transcript (self.messages) lives in memory only. Logs record the shape
of what happened (tool names, stop reasons, request IDs), never message text.
"""

import logging
import re
from datetime import datetime

import anthropic
from sqlalchemy.orm import Session

from clinicflow.agent.prompts import build_system_prompt
from clinicflow.agent.tools import TOOL_DEFINITIONS, ConversationState, ToolExecutor
from clinicflow.models import Clinic
from clinicflow.scheduling import clinic_now

logger = logging.getLogger(__name__)

MODEL = "claude-opus-5-5"
EFFORT = "medium"  # how hard Claude thinks: low | medium | high | xhigh | max
MAX_TOKENS = 16000  # includes Claude's (hidden) thinking, not just the reply
MAX_TOOL_ROUNDS = 10  # per patient message; stops runaway loops

# If Claude's safety filter declines a request by mistake, the API retries it on
# another Claude model automatically instead of failing.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class FrontDeskAgent:
    def __init__(
        self,
        session: Session,
        clinic_id: int,
        client: anthropic.Anthropic | None = None,
        now: datetime | None = None,
    ):
        self.client = client or anthropic.Anthropic()  # reads ANTHROPIC_API_KEY
        self.clinic = session.get(Clinic, clinic_id)
        self.state = ConversationState(clinic_id=clinic_id)
        self.tools = ToolExecutor(session, self.state, now=now)
        # Built once and frozen for the whole conversation.
        self.system = build_system_prompt(self.clinic, clinic_now(self.clinic, now))
        self.messages: list[dict] = []

    def reply(self, patient_text: str) -> str:
        """Handle one patient message and return the agent's answer."""
        self.messages.append({"role": "user", "content": patient_text})
        self.state.emergency_this_turn = False
        answer = self._answer()
        return _emergency_first(answer) if self.state.emergency_this_turn else answer

    def _answer(self) -> str:
        try:
            for _ in range(MAX_TOOL_ROUNDS):
                response = self._call_claude()
                logger.info(
                    "claude response stop_reason=%s request_id=%s",
                    response.stop_reason,
                    getattr(response, "_request_id", None),
                )

                if response.stop_reason == "refusal":
                    # Declined even after the fallback. Don't keep the turn.
                    return self._sorry("I'm not able to help with that here.")

                if response.stop_reason == "max_tokens":
                    # The answer was cut off; a cut-off tool call must never run.
                    return self._sorry("Sorry, something went wrong on my side.")

                # Keep Claude's full turn, unchanged (text, tool calls, and its
                # thinking blocks, which must be passed back as-is).
                self.messages.append({"role": "assistant", "content": response.content})

                if response.stop_reason == "tool_use":
                    self.messages.append({"role": "user", "content": self._run_tools(response)})
                    continue

                if response.stop_reason == "pause_turn":
                    continue  # Claude paused mid-turn; send it back to continue

                return _text_of(response) or self._sorry("Sorry, I didn't catch that.")

            logger.warning("tool round limit reached")
            return self._sorry("I'm having trouble completing that.")

        except anthropic.APIError as e:
            logger.error("claude api error type=%s", type(e).__name__)
            return self._sorry("Our assistant is temporarily unavailable.")

    # --- Internals ------------------------------------------------------------

    def _call_claude(self):
        return self.client.beta.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=self.system,
            tools=TOOL_DEFINITIONS,
            messages=self.messages,
            output_config={"effort": EFFORT},
            # Re-use the unchanged start of the conversation (tools + system
            # prompt + earlier turns) from cache: cheaper and faster.
            cache_control={"type": "ephemeral"},
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )

    def _run_tools(self, response) -> list[dict]:
        """Run every tool call in Claude's turn; return all results in ONE message."""
        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            content, is_error = self.tools.run(block.name, block.input)
            logger.info("tool=%s is_error=%s", block.name, is_error)  # no inputs: PHI
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": content,
                    "is_error": is_error,
                }
            )
        return results

    def _sorry(self, first_sentence: str) -> str:
        return (
            f"{first_sentence} Please call the clinic at {self.clinic.phone} and our "
            "staff will be happy to help. If this is an emergency, call 911."
        )


EMERGENCY_FIRST_LINE = "Please call 911 or go to the nearest emergency room now."


def _emergency_first(answer: str) -> str:
    """Backstop: after an emergency escalation, the reply must OPEN with 911.

    The prompt asks Claude for this; this code guarantees it.
    """
    first_sentence = re.split(r"(?<=[.!?])\s", answer.strip(), maxsplit=1)[0]
    if "911" in first_sentence:
        return answer
    return f"{EMERGENCY_FIRST_LINE}\n\n{answer}"


def _text_of(response) -> str:
    return "\n".join(b.text for b in response.content if b.type == "text").strip()
