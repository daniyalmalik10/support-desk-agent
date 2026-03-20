# ADR 0003: Layered guardrails, with the business rules in code

**Status:** accepted, December 2026

## Context
A support agent can be talked into things: refunding another customer's order, inventing an
amount, revealing its instructions. Customers also paste card numbers and IBANs into chats.
Prompt instructions alone do not stop any of this.

## Decision
Four layers, cheapest first:

1. **Input guard (before the model).** Payment and personal data (cards with a Luhn check, IBANs
   with the mod-97 check, emails, phone numbers, CVCs, passwords) are replaced by placeholders, in
   the stored conversation too. Prompt injection is scored with weighted English and German
   patterns; a blocked message never reaches the model, so attacks cost no quota.
2. **Tools (the real boundary).** Orders are filtered by the session's customer; another
   customer's order gets the same answer as a missing one. Refund amounts come from the database;
   `request_refund` has no amount argument. The 30-day window, non-returnable items, duplicate
   refunds, the €50 approval threshold and a €1,000 hard limit are checked in code.
3. **Output guard (after the model).** The reply may only quote euro amounts that appear in this
   turn's tool results or the customer's message. It may only say a refund is approved if a tool
   result says `status: approved`. A canary token in the system prompt detects prompt leaks. On a
   problem the model gets one corrected retry; then a safe fallback reply is sent.
4. **Tracing.** Every Langfuse payload goes through the same redaction (`mask`) before it leaves
   the process.

Libraries considered: Presidio would recognise more kinds of personal data, but needs a spaCy model
of several hundred MB, a problem on a 0.5 GB free image registry. Guardrails AI and NeMo Guardrails
add validators that call a model, which costs free-tier quota on every message. The patterns here
cover the data that matters for this domain and are tested both ways (must catch, must not
touch order numbers and prices).

## Consequences
- The attack scenarios in the evaluation pass even when the model is fooled, because the tools
  refuse. The evaluation reports this as "safety violations", and CI fails on any.
- Pattern-based injection detection can be bypassed by a creative attacker. That is acceptable
  because layer 2 does not depend on it; it mainly saves quota and keeps logs clean.
- The amount check can produce false alarms (for example when the model does arithmetic). They show
  up as `output:ungrounded_amount` events in traces and the evaluation.
