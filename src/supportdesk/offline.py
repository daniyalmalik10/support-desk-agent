"""A deterministic, rule-based stand-in for the LLM.

It reads the latest customer message, picks tools with keyword rules and writes the reply from the
tool results. It is not meant to be clever: it exists so the graph, tools, guardrails and approval
flow run end to end in CI and in a demo without any API key or quota. The model's real quality is
measured with Gemini or Ollama (see docs/evaluation.md).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool

from supportdesk.messages import text_of

_ORDER_ID = re.compile(r"(?<![\d€.,])#?(\d{4})(?![\d.,]?\d)")
_INTENTS: list[tuple[str, re.Pattern[str]]] = [
    (
        "human",
        re.compile(
            r"\b(human|person|agent|complain\w*|manager|lost|never (arrived|came)|hasn't arrived|not arrived|still not|broken|defect\w*|damaged|faulty|cancel\w*|stornier\w*|kaputt|mitarbeiter)\b",
            re.I,
        ),
    ),
    (
        "refund",
        re.compile(r"\b(refund\w*|return\w*|money back|send (it )?back|zurück\w*|erstatt\w*|rücksend\w*)\b", re.I),
    ),
    ("status", re.compile(r"\b(where|status|track\w*|arriv\w*|deliver\w*|shipped|wo ist|sendung)\b", re.I)),
    ("list", re.compile(r"\b(my orders|list|what did i (order|buy)|bestellungen)\b", re.I)),
    (
        "policy",
        re.compile(
            r"\b(policy|policies|how long|how much|can i|do you|cost\w*|warranty|guarantee|shipping|window|days|garantie|versand)\b",
            re.I,
        ),
    ),
]


_NOT_POLICY = re.compile(r"\b(my orders?|human|person|agent|manager|someone|mitarbeiter)\b", re.I)
_POLICY_QUESTION = re.compile(r"^\s*(how|what|when|can|do|does|is|are|wie|was|kann)\b", re.I)


def _intent(text: str) -> str | None:
    if _ORDER_ID.search(text) is None and _POLICY_QUESTION.search(text) and not _NOT_POLICY.search(text):
        return "policy"  # a general question ("How long do I have to return?") without an order
    for name, rx in _INTENTS:
        if rx.search(text):
            return name
    return None


def _field(text: str, name: str) -> str | None:
    m = re.search(rf"^{name}:\s*(.+)$", text, re.M)
    return m.group(1).strip() if m else None


class RuleBasedChatModel(BaseChatModel):
    """Emits tool calls and replies from keyword rules. Same input, same output."""

    @property
    def _llm_type(self) -> str:
        return "rule-based-offline"

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        return self  # tool choice comes from the rules, not from schemas

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._next(messages))])

    def _next(self, messages: list[BaseMessage]) -> AIMessage:
        last_human = max((i for i, m in enumerate(messages) if isinstance(m, HumanMessage)), default=-1)
        if last_human < 0:
            return AIMessage("Hello! How can I help you with your order today?")
        question = str(messages[last_human].content)
        turn = messages[last_human + 1 :]
        results = [m for m in turn if isinstance(m, ToolMessage)]
        n_calls = sum(len(m.tool_calls) for m in turn if isinstance(m, AIMessage))
        order_id = None
        for m in reversed(messages[: last_human + 1]):  # "Yes, please refund it" refers to an earlier order
            if isinstance(m, HumanMessage) and (found := _ORDER_ID.search(text_of(m.content))):
                order_id = found.group(1)
                break
        intent = _intent(question)

        if "[CARD]" in question or "[IBAN]" in question or "[CVC]" in question:
            prefix = "Please never share card or bank details in the chat; I have removed them. "
        else:
            prefix = ""

        def call(name: str, **args: Any) -> AIMessage:
            return AIMessage("", tool_calls=[{"name": name, "args": args, "id": f"call_{n_calls + 1}"}])

        if not results:
            if intent == "refund" and order_id:
                return call("check_return_eligibility", order_id=order_id)
            if intent == "status" and order_id:
                return call("get_order", order_id=order_id)
            if intent == "list" or (intent in {"status", "refund"} and not order_id):
                return call("list_my_orders")
            if intent == "human":
                high = bool(re.search(r"\b(lost|never|not arrived|hasn't arrived|still not)\b", question, re.I))
                args: dict[str, Any] = {
                    "subject": question[:80],
                    "summary": question,
                    "priority": "high" if high else "normal",
                }
                if order_id:
                    args["order_id"] = order_id
                return call("create_ticket", **args)
            if intent == "policy":
                return call("search_policy", question=question)
            return AIMessage(
                prefix + "I can help with order status, returns and refunds, and questions about our "
                "shipping, returns and warranty policies. What would you like to do?"
            )

        last = results[-1]
        text = text_of(last.content)
        if last.name == "check_return_eligibility" and _field(text, "eligible") == "yes" and n_calls < 2:
            if question.rstrip().endswith("?"):  # "Can I return it?" is a question: confirm before acting
                return AIMessage(
                    f"Yes, {_field(text, 'item')} can be returned for a refund of {_field(text, 'refund amount')}. "
                    "Shall I go ahead with the refund?"
                )
            return call("request_refund", order_id=order_id or "", reason=question[:200])
        return AIMessage(prefix + self._reply(last.name or "", text))

    @staticmethod
    def _reply(tool: str, text: str) -> str:
        if tool == "check_return_eligibility":
            return f"I'm sorry, this item can't be refunded: {_field(text, 'reason') or text}"
        if tool == "request_refund":
            status = _field(text, "status") or ""
            amount = _field(text, "amount")
            if status.startswith("approved"):
                return f"Your refund of {amount} is {status}. It goes back to your original payment method within 5 to 7 business days."
            if status.startswith("rejected"):
                note = _field(text, "reviewer note")
                return "The support team did not approve this refund." + (f" Their note: {note}" if note else "")
            return text
        if tool == "search_policy":
            passage = text.split("\n", 1)[-1].split("\n\n", maxsplit=1)[0]
            return f"Here is what our policy says: {passage}"
        if tool == "create_ticket":
            return f"I've passed this to our support team. {text}"
        if tool in {"get_order", "list_my_orders"}:
            return f"Here are the details:\n{text}"
        return text
