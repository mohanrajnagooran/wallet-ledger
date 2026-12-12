"""One small LLM interface, three implementations.

  LLM_PROVIDER=mock       (default) deterministic, offline, no API key
  LLM_PROVIDER=anthropic  ANTHROPIC_API_KEY, LLM_MODEL
  LLM_PROVIDER=openai     OPENAI_API_KEY, LLM_MODEL, OPENAI_BASE_URL (any OpenAI-compatible API)

The LLM never touches the database and never writes SQL. It only turns text
into a small JSON object that our code validates.
"""
import json
import os
import re
from datetime import date, timedelta
from typing import Protocol

import httpx

TASK_STATEMENT_QA = "statement_qa"
TASK_EXPLAIN_FLAG = "explain_flag"


class LLMClient(Protocol):
    def complete(self, *, task: str, system: str, user: str) -> str:
        """Return the model's raw text. Callers must treat it as untrusted."""


def get_llm() -> LLMClient:
    provider = os.environ.get("LLM_PROVIDER", "mock")
    if provider == "anthropic":
        return AnthropicLLM()
    if provider == "openai":
        return OpenAICompatibleLLM()
    return MockLLM()


# ---------------------------------------------------------------------------
# real providers
# ---------------------------------------------------------------------------
class AnthropicLLM:
    def __init__(self):
        self.key = os.environ["ANTHROPIC_API_KEY"]
        self.model = os.environ.get("LLM_MODEL", "claude-haiku-5-5")

    def complete(self, *, task, system, user):
        r = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": self.key, "anthropic-version": "2023-06-01"},
            json={"model": self.model, "max_tokens": 400, "temperature": 0, "system": system,
                  "messages": [{"role": "user", "content": user}]},
            timeout=30,
        )
        r.raise_for_status()
        return "".join(b.get("text", "") for b in r.json()["content"])


class OpenAICompatibleLLM:
    def __init__(self):
        self.key = os.environ["OPENAI_API_KEY"]
        self.model = os.environ.get("LLM_MODEL", "gpt-4o-mini")
        self.base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")

    def complete(self, *, task, system, user):
        r = httpx.post(
            f"{self.base}/chat/completions",
            headers={"Authorization": f"Bearer {self.key}"},
            json={"model": self.model, "temperature": 0, "max_tokens": 400,
                  "response_format": {"type": "json_object"},
                  "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
            timeout=30,
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]


# ---------------------------------------------------------------------------
# test doubles
# ---------------------------------------------------------------------------
class FixedLLM:
    """Returns fixed JSON. `responses` is either one string for every call, or
    a dict keyed by the user message. Records every prompt it was sent."""

    def __init__(self, responses):
        self.responses = responses
        self.calls: list[dict] = []

    def complete(self, *, task, system, user):
        self.calls.append({"task": task, "system": system, "user": user})
        if isinstance(self.responses, dict):
            return self.responses[_question_of(user)]
        return self.responses


def _question_of(user_msg: str) -> str:
    m = re.search(r"<question>\n?(.*?)\n?</question>", user_msg, re.S)
    return m.group(1).strip() if m else user_msg


class MockLLM:
    """Deterministic stand-in so the demo works offline. It parses simple
    English with regexes; it is not meant to be clever."""

    def complete(self, *, task, system, user):
        if task == TASK_EXPLAIN_FLAG:
            return self._explain(user)
        return json.dumps(parse_question(_question_of(user), _today_of(user)))

    @staticmethod
    def _explain(user):
        m = re.search(r"<data>\n?(.*?)\n?</data>", user, re.S)
        data = json.loads(m.group(1)) if m else {}
        rule = data.get("rule", {}).get("code", "unknown")
        label = {"velocity": "review", "amount_spike": "review", "new_payee_large": "likely_ok"}.get(rule, "review")
        return json.dumps({
            "explanation": f"The {rule} rule fired on transfer {data.get('transfer', {}).get('id')}. "
                           f"Compared with the wallet's recent transfers this needs a {label.replace('_', ' ')} decision.",
            "label": label,
        })


def _today_of(user_msg: str) -> date:
    m = re.search(r"Today is (\d{4}-\d{2}-\d{2})", user_msg)
    return date.fromisoformat(m.group(1)) if m else date.today()


MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], start=1)}


def _month_range(y, m):
    start = date(y, m, 1)
    end = date(y + (m == 12), (m % 12) + 1, 1) - timedelta(days=1)
    return start, end


def _date_range(q: str, today: date):
    if m := re.search(r"between (\d{4}-\d{2}-\d{2}) and (\d{4}-\d{2}-\d{2})", q):
        return date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))
    if m := re.search(r"from (\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})", q):
        return date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))
    if "last month" in q:
        first = today.replace(day=1) - timedelta(days=1)
        return _month_range(first.year, first.month)
    if "this month" in q:
        return today.replace(day=1), today
    if "last week" in q:
        start = today - timedelta(days=today.weekday() + 7)
        return start, start + timedelta(days=6)
    if "this week" in q:
        return today - timedelta(days=today.weekday()), today
    if "yesterday" in q:
        return today - timedelta(days=1), today - timedelta(days=1)
    if "today" in q:
        return today, today
    if m := re.search(r"last (\d+) days", q):
        return today - timedelta(days=int(m.group(1)) - 1), today
    if "this year" in q:
        return date(today.year, 1, 1), today
    if "last year" in q:
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if m := re.search(r"\b(" + "|".join(MONTHS) + r")\b(?:\s+(\d{4}))?", q):
        month = MONTHS[m.group(1)]
        year = int(m.group(2)) if m.group(2) else (today.year if month <= today.month else today.year - 1)
        return _month_range(year, month)
    return today - timedelta(days=29), today


STOP = r"(?:last|this|in|between|from|on|during|today|yesterday|over|since|so|for)"


def _person(q: str, *preps):
    pat = r"\b(?:%s)\s+([a-z][a-z'\-]*(?:\s+(?!%s\b)[a-z][a-z'\-]*)?)" % ("|".join(preps), STOP)
    m = re.search(pat, q)
    if not m:
        return None
    name = m.group(1).strip()
    if name in {"me", "my", "i", "anyone", "everyone", "people", "the", "a"}:
        return None
    return " ".join(w.capitalize() for w in name.split())


def parse_question(question: str, today: date) -> dict:
    q = question.lower().strip()
    if not re.search(r"\b(send|sent|pay|paid|transfer|transferred|receive|received|get|got|largest|biggest|"
                     r"how many|count|number of)\b", q):
        return {"type": None}
    start, end = _date_range(q, today)
    base = {"from": start.isoformat(), "to": end.isoformat()}
    if re.search(r"\b(largest|biggest|highest)\b", q):
        direction = "sent" if re.search(r"\b(sent|send|paid|pay)\b", q) else \
            "received" if re.search(r"\b(received|receive|got|get)\b", q) else "any"
        return {"type": 3, "direction": direction, "counterparty": None, **base}
    if re.search(r"\b(how many|count|number of)\b", q):
        return {"type": 4, "counterparty": _person(q, "with", "to", "from"), **base}
    if re.search(r"\b(receive|received|got|get)\b", q):
        return {"type": 2, "counterparty": _person(q, "from"), **base}
    who = _person(q, "to")
    if who:
        return {"type": 1, "counterparty": who, **base}
    return {"type": None}
