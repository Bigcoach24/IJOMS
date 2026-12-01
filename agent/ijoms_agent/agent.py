"""The ADK agent: one per turn, bound to one business's tools and instruction.

Built fresh for every turn (cheap: no network) so the tools are closures over THIS business and
THIS turn's order draft. The model can never pick a business, and no state leaks between sessions.

The model name comes from config (``MODEL_NAME``, default ``gemini-3.5-flash``); tests pass a
``BaseLlm`` instance instead (``ijoms_agent.testing.fake_llm.FakeLlm``).
"""

from __future__ import annotations

from typing import Any, Callable, Literal, Optional, Union

from google.adk.agents.llm_agent import Agent
from google.adk.models.base_llm import BaseLlm
from google.genai import types
from pydantic import BaseModel, Field

from .models import Business, HandoverReason, Policies, Stage
from .prompts import build_instruction

AGENT_NAME = "ijoms_sales_assistant"


class ProfileUpdates(BaseModel):
    skin_type: Optional[str] = Field(
        default=None, description="oily, dry, combination, normal or sensitive, only if the customer said so."
    )
    concerns: list[str] = Field(default_factory=list, description="Short phrases in plain words, e.g. 'dull look'.")
    budget_ngn: Optional[int] = Field(default=None, description="Whole naira, only if the customer gave a budget.")
    products_in_use: list[str] = Field(default_factory=list, description="Products the customer says they use.")


class AgentReply(BaseModel):
    """What the model returns. Code checks every field before anything reaches the customer."""

    reply: str = Field(description="Plain text for the customer, 70 words at most, no prices or contact details.")
    pick_skus: list[str] = Field(
        default_factory=list, description="Up to 3 SKUs returned by a tool in this turn, best first."
    )
    quick_replies: list[str] = Field(default_factory=list, description="Up to 4 short suggested replies.")
    intent_stage: Stage = Field(default="enquiry", description="enquiry, intended_purchase or order_confirmed_simulated.")
    needs_human: bool = Field(default=False, description="True when a person should take over.")
    handoff_reason: Optional[HandoverReason] = Field(default=None, description="Null unless needs_human.")
    handoff_summary: Optional[str] = Field(
        default=None, description="Only when needs_human: one or two sentences for the team. No secrets."
    )
    profile_updates: ProfileUpdates = Field(default_factory=ProfileUpdates)
    language: Literal["en", "pcm", "other"] = Field(default="en")
    order_action: Literal["none", "updated", "confirmed", "cancel"] = Field(default="none")


def build_agent(
    business: Business,
    policies: Policies,
    tools: list[Callable[..., Any]],
    model: Union[str, BaseLlm],
    max_output_tokens: int,
    thinking_level: str = "default",
    *,
    mode: str = "demo",
) -> Agent:
    instruction_text = build_instruction(business, policies, mode=mode)
    thinking = None
    if thinking_level and thinking_level != "default":
        # Gemini 3: a coarse level instead of a token budget. The model's own default thinks for
        # 1,000+ tokens per call, which made a turn ~13 s; see README "THINKING_LEVEL".
        thinking = types.ThinkingConfig(thinking_level=types.ThinkingLevel(thinking_level.upper()))

    def _instruction(_ctx: Any) -> str:
        # A function, not a string: ADK substitutes placeholders in a string instruction.
        return instruction_text

    return Agent(
        model=model,
        name=AGENT_NAME,
        description=f"Skincare sales assistant for {business.brand_name} (simulated orders only).",
        instruction=_instruction,
        tools=list(tools),
        # ADK lets tools run during the loop and enforces this schema on the final answer
        # (via its set_model_response tool when the model cannot do both natively).
        output_schema=AgentReply,
        generate_content_config=types.GenerateContentConfig(
            temperature=0.2,
            max_output_tokens=max_output_tokens,
            thinking_config=thinking,
        ),
        disallow_transfer_to_parent=True,
        disallow_transfer_to_peers=True,
    )
