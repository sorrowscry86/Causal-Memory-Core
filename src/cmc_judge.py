"""Liquid AI d1 causal judge.

One call per new event: the state holds the new event plus the shortlisted
earlier events (``e1..eN``); a Choice question picks the most direct cause
(or ``none``) with calibrated probabilities, and a Noul question gives an
independent "was it caused at all" probability for auditing.

Decision bands (configurable):
* ``P(best) >= D1_LINK_THRESHOLD`` (0.8)   -> link
* ``P(best) >= D1_REVIEW_THRESHOLD`` (0.5) -> queue for review, no link
* otherwise                                 -> no link

Calibrated on the CMC workflow set (d1.3-ultra: 9/12 true pairs linked,
no clear false links on 10 unrelated sets).

PDS: bounded timeout + retries (Prevention), counters and last error on
/health (Detection), and a circuit breaker that falls back to heuristic
linking, then closes itself after a cooldown (Self-Healing).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Optional, Sequence

import httpx

logger = logging.getLogger("cmc-judge")

DEFAULT_URL = "https://api.liquid.ai/decisions/v1/systemone"
MAX_TEXT = 2000  # chars per event fed to the judge


@dataclass
class Verdict:
    decision: str  # "link" | "review" | "none" | "error"
    cause_index: Optional[int] = None  # index into the candidates list
    probability: float = 0.0  # P(chosen cause)
    p_none: Optional[float] = None
    p_caused: Optional[float] = None  # independent Noul answer
    model: str = ""
    error: Optional[str] = None
    probabilities: dict = field(default_factory=dict)


class D1Judge:
    def __init__(
        self,
        api_key: str,
        model: Optional[str] = None,
        url: Optional[str] = None,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
        link_threshold: Optional[float] = None,
        review_threshold: Optional[float] = None,
        breaker_failures: int = 3,
        breaker_cooldown_s: float = 120.0,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        if not api_key:
            raise ValueError("LIQUID_API_KEY is required for the d1 judge")
        self._key = api_key
        self.model: str = model or os.getenv("D1_MODEL") or "d1.3-ultra"
        self.url: str = url or os.getenv("D1_URL") or DEFAULT_URL
        self.timeout = timeout if timeout is not None else float(os.getenv("D1_TIMEOUT_S", "6"))
        self.retries = retries if retries is not None else int(os.getenv("D1_RETRIES", "1"))
        self.link_threshold = (link_threshold if link_threshold is not None
                               else float(os.getenv("D1_LINK_THRESHOLD", "0.8")))
        self.review_threshold = (review_threshold if review_threshold is not None
                                 else float(os.getenv("D1_REVIEW_THRESHOLD", "0.5")))
        self.breaker_failures = breaker_failures
        self.breaker_cooldown_s = breaker_cooldown_s
        self._client = httpx.Client(timeout=self.timeout, transport=transport)
        self._lock = threading.Lock()
        self.calls = 0
        self.errors = 0
        self.input_tokens = 0
        self.consecutive_failures = 0
        self.open_until = 0.0
        self.last_error: Optional[str] = None
        self.last_latency_ms: Optional[int] = None

    # -------------------------------------------------------------- status
    @property
    def circuit_open(self) -> bool:
        return time.time() < self.open_until

    def status(self) -> dict:
        return {
            "model": self.model,
            "calls": self.calls,
            "errors": self.errors,
            "input_tokens": self.input_tokens,
            "last_error": self.last_error,
            "last_latency_ms": self.last_latency_ms,
            "circuit_open": self.circuit_open,
            "link_threshold": self.link_threshold,
            "review_threshold": self.review_threshold,
        }

    # ------------------------------------------------------------- request
    def _body(self, new_text: str, candidates: Sequence[str]) -> dict:
        earlier = {f"e{i + 1}": c[:MAX_TEXT] for i, c in enumerate(candidates)}
        criteria = dict(earlier)
        criteria["none"] = "None of the earlier events caused the new event"
        return {
            "model": self.model,
            "state": json.dumps({"new_event": new_text[:MAX_TEXT], "earlier_events": earlier}),
            "questions": {
                "caused": {
                    "type": "noul",
                    "instructions": (
                        "Was the new event directly caused by, or a direct consequence of, "
                        "one of the earlier events (same workflow, the earlier event led to it)?"
                    ),
                },
                "which": {
                    "type": "choice",
                    "instructions": "Which earlier event most directly caused the new event?",
                    "criteria": criteria,
                },
            },
        }

    def _post(self, body: dict) -> dict:
        last: Optional[str] = None
        for attempt in range(self.retries + 1):
            try:
                resp = self._client.post(
                    self.url, json=body,
                    headers={"Authorization": f"Bearer {self._key}"},
                )
                if resp.status_code == 200:
                    return resp.json()
                last = f"HTTP {resp.status_code}: {resp.text[:160]}"
                if resp.status_code < 500 and resp.status_code != 429:
                    break  # client error: retrying will not help
            except (httpx.HTTPError, ValueError) as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < self.retries:
                time.sleep(min(0.5 * 2 ** attempt, 2.0))
        raise RuntimeError(last or "unknown d1 error")

    def judge(self, new_text: str, candidates: Sequence[str]) -> Verdict:
        if not candidates:
            return Verdict("none", model=self.model)
        if self.circuit_open:
            return Verdict("error", model=self.model, error="circuit open (recent d1 failures)")
        started = time.monotonic()
        try:
            data = self._post(self._body(new_text, candidates))
            answers = data["answers"]
            probs = {k: float(v) for k, v in answers["which"]["probabilities"].items()}
            p_caused = float(answers["caused"]["noul"])
        except Exception as exc:
            with self._lock:
                self.calls += 1
                self.errors += 1
                self.consecutive_failures += 1
                self.last_error = str(exc)[:300]
                if self.consecutive_failures >= self.breaker_failures:
                    self.open_until = time.time() + self.breaker_cooldown_s
                    logger.error("d1 circuit opened for %.0fs after %d failures: %s",
                                 self.breaker_cooldown_s, self.consecutive_failures, exc)
            logger.warning("d1 judge failed, falling back to heuristic: %s", exc)
            return Verdict("error", model=self.model, error=str(exc)[:300])
        with self._lock:
            self.calls += 1
            self.consecutive_failures = 0
            self.last_error = None
            self.last_latency_ms = int((time.monotonic() - started) * 1000)
            self.input_tokens += int((data.get("usage") or {}).get("input_tokens", 0))
        ranked = sorted(((k, v) for k, v in probs.items() if k != "none"),
                        key=lambda kv: kv[1], reverse=True)
        p_none = probs.get("none")
        if not ranked:
            return Verdict("none", p_none=p_none, p_caused=p_caused, model=self.model,
                           probabilities=probs)
        key, p_best = ranked[0]
        try:
            index = int(key[1:]) - 1
        except ValueError:
            return Verdict("error", model=self.model, error=f"unexpected option {key!r}")
        if not 0 <= index < len(candidates):
            return Verdict("error", model=self.model, error=f"option out of range {key!r}")
        if p_best >= self.link_threshold:
            decision = "link"
        elif p_best >= self.review_threshold:
            decision = "review"
        else:
            decision = "none"
        return Verdict(decision, cause_index=index, probability=p_best, p_none=p_none,
                       p_caused=p_caused, model=self.model, probabilities=probs)


def relationship_text(model: str, probability: float) -> str:
    return f"direct consequence; {model} p={probability:.2f}"
