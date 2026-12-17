"""Provider-agnostic AI layer. Everything else talks to `Brain`, never to a vendor.
Swap providers or models per role with environment variables (see README); no other code changes."""
import json
import re
import time
from dataclasses import dataclass

ROLES = ("transcribe", "scout", "judge", "hook")


class LLMError(Exception):
    """kind: not_configured | rate_limit | quota | budget | unavailable | bad_request | blocked
    | video_unavailable | parse | no_speech"""
    def __init__(self, message, kind="unavailable", retry_after=None):
        super().__init__(message)
        self.kind, self.retry_after = kind, retry_after


@dataclass
class LLMResult:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0


GEMINI_PAID_PRICES = {"gemini-3.5-flash-lite": (0.30, 2.50)}          # USD per million tokens (input, output)
ANTHROPIC_PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.00, 10.00)}
UNKNOWN_PRICE = (1.00, 5.00)                                          # pessimistic guess for unlisted models


def classify_http(status, body, headers=None) -> LLMError:
    from selfcheck import redact
    low = (body or "")[:800].lower()
    snippet = redact((body or "")[:200].replace("\n", " "))
    retry_after = None
    try:
        retry_after = float((headers or {}).get("retry-after"))
    except (TypeError, ValueError):
        pass
    if status == 429:
        if any(w in low for w in ("per day", "daily", "billing", "quota exceeded", "exceeded your current quota")):
            return LLMError("The AI's daily free quota is used up. Try again tomorrow, or raise the limit.", "quota")
        return LLMError("The AI is rate-limiting requests.", "rate_limit", retry_after)
    if status == 401 or (status == 400 and "api key" in low and ("not valid" in low or "invalid" in low)):
        return LLMError("The AI key was rejected. Check the API key in your server settings.", "not_configured")
    if status in (400, 403) and any(w in low for w in ("private", "unlisted", "not accessible", "unable to access", "youtube")):
        return LLMError("The AI can't open this video. It must be a public YouTube video.", "video_unavailable")
    if status == 403:
        return LLMError(f"The AI refused access (403): {snippet}", "not_configured")
    if status == 404:
        return LLMError("The AI model name wasn't found. Check the model setting.", "bad_request")
    if status >= 500 or status == 529:
        return LLMError("The AI service is temporarily unavailable.", "unavailable")
    return LLMError(f"The AI rejected the request ({status}): {snippet}", "bad_request")


def parse_json(text: str):
    t = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", (text or "").strip(), flags=re.S)
    try:
        return json.loads(t)
    except ValueError:
        pass
    dec = json.JSONDecoder()
    for i, ch in enumerate(t):
        if ch in "{[":
            try:
                return dec.raw_decode(t[i:])[0]
            except ValueError:
                continue
    raise LLMError("The AI didn't return valid JSON.", "parse")


class BaseLLM:
    provider = "base"

    def __init__(self, model, api_key, tier="free", http=None, sleep=time.sleep, tries=4):
        self.model, self.api_key, self.tier, self._http, self.sleep, self.tries = model, api_key, tier, http, sleep, tries

    @property
    def http(self):
        if self._http is None:
            import httpx
            self._http = httpx
        return self._http

    @property
    def is_paid(self):
        return self.tier == "paid"

    def prices(self):
        return UNKNOWN_PRICE

    def cost(self, tokens_in, tokens_out) -> float:
        if not self.is_paid:
            return 0.0
        pin, pout = self.prices()
        return round((tokens_in * pin + tokens_out * pout) / 1e6, 6)

    def label(self):
        return f"{self.provider}:{self.model} ({'paid' if self.is_paid else 'free'})"

    def generate(self, system, prompt, **kw) -> LLMResult:
        for attempt in range(self.tries):
            try:
                return self._once(system, prompt, **kw)
            except LLMError as exc:
                if exc.kind not in ("rate_limit", "unavailable") or attempt == self.tries - 1:
                    raise
                self.sleep(exc.retry_after or min(30, 2 * 2 ** attempt))

    def _post(self, url, body, headers, timeout):
        try:
            r = self.http.post(url, json=body, headers=headers, timeout=timeout)
        except Exception as exc:  # network failure; never include the URL or headers in the message
            raise LLMError(f"Couldn't reach the {self.provider} AI service ({type(exc).__name__}).", "unavailable")
        if r.status_code != 200:
            raise classify_http(r.status_code, r.text, dict(getattr(r, "headers", {}) or {}))
        try:
            return r.json()
        except ValueError:
            raise LLMError("The AI service sent an unreadable response.", "unavailable")

    def _once(self, system, prompt, **kw) -> LLMResult:
        raise NotImplementedError


class GeminiLLM(BaseLLM):
    provider = "gemini"

    def prices(self):
        return GEMINI_PAID_PRICES.get(self.model, UNKNOWN_PRICE)

    def _once(self, system, prompt, *, json_mode=True, video_url=None, start=None, end=None, max_tokens=8192, timeout=240):
        parts = []
        if video_url:
            part = {"fileData": {"fileUri": video_url}}
            vm = {}
            if start is not None:
                vm["startOffset"] = f"{int(start)}s"
            if end is not None:
                vm["endOffset"] = f"{int(end)}s"
            if vm:
                part["videoMetadata"] = vm
            parts.append(part)
        parts.append({"text": prompt})  # text goes after the video, as Google recommends
        gen = {"temperature": 0.2, "maxOutputTokens": max_tokens}
        if json_mode:
            gen["responseMimeType"] = "application/json"
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": parts}], "generationConfig": gen}
        data = self._post(f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent",
                          body, {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}, timeout)
        block = (data.get("promptFeedback") or {}).get("blockReason")
        if block:
            raise LLMError(f"Google's safety filter blocked this request ({block}).", "blocked")
        cands = data.get("candidates") or []
        if not cands:
            raise LLMError("The AI returned no answer.", "unavailable")
        cand = cands[0]
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts") or [] if not p.get("thought"))
        if not text.strip():
            if cand.get("finishReason") in ("SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
                raise LLMError("Google's safety filter blocked the answer.", "blocked")
            raise LLMError("The AI returned an empty answer.", "unavailable")
        um = data.get("usageMetadata") or {}
        return LLMResult(text, int(um.get("promptTokenCount", 0)),
                         int(um.get("candidatesTokenCount", 0)) + int(um.get("thoughtsTokenCount", 0)))


class AnthropicLLM(BaseLLM):
    provider = "anthropic"

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.tier = "paid"  # the Claude API is always billed

    def prices(self):
        return ANTHROPIC_PRICES.get(self.model, UNKNOWN_PRICE)

    def _once(self, system, prompt, *, json_mode=True, video_url=None, start=None, end=None, max_tokens=4096, timeout=120):
        if video_url:
            raise LLMError("This AI provider can't watch videos. Use Gemini for the transcribe role.", "bad_request")
        if json_mode:
            prompt += "\n\nReply with ONLY valid JSON, no other text."
        body = {"model": self.model, "max_tokens": max_tokens, "system": system,
                "messages": [{"role": "user", "content": prompt}]}
        data = self._post("https://api.anthropic.com/v1/messages", body,
                          {"x-api-key": self.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}, timeout)
        text = "".join(b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text")
        if not text.strip():
            raise LLMError("The AI returned an empty answer.", "unavailable")
        u = data.get("usage") or {}
        return LLMResult(text, int(u.get("input_tokens", 0)), int(u.get("output_tokens", 0)))


def make_llm(spec, env, http=None):
    """spec 'gemini:model' or 'anthropic:model'. Returns None if the needed key is missing."""
    provider, _, model = (spec or "").partition(":")
    provider = provider.strip().lower()
    if provider == "gemini" and env.get("GEMINI_API_KEY"):
        return GeminiLLM(model or env.get("GEMINI_MODEL") or "gemini-3.5-flash-lite", env["GEMINI_API_KEY"],
                         tier=(env.get("GEMINI_TIER") or "free").lower(), http=http)
    if provider == "anthropic" and env.get("ANTHROPIC_API_KEY"):
        return AnthropicLLM(model or env.get("ANTHROPIC_MODEL") or "claude-haiku-5-5", env["ANTHROPIC_API_KEY"], http=http)
    return None


def build_roles(env, http=None) -> dict:
    """role -> LLM. Defaults: everything on Gemini (free tier). Override one role with e.g.
    AGENT_JUDGE=anthropic:claude-sonnet-5-5. Transcription needs a video-capable provider (Gemini)."""
    default = (env.get("LLM_PROVIDER") or ("gemini" if env.get("GEMINI_API_KEY") else "")).lower()
    roles = {}
    for role in ROLES:
        spec = env.get(f"AGENT_{role.upper()}") or (default if role != "transcribe" else "gemini")
        llm = make_llm(spec if ":" in spec else f"{spec}:", env, http)
        if llm and not (role == "transcribe" and llm.provider != "gemini"):
            roles[role] = llm
    return roles


class Meter:
    """Counts tokens and money per job, and enforces the monthly budget (default $0 = no paid calls at all)."""
    def __init__(self, db, user_id, job_id, budget_usd=0.0, clock=None):
        self.db, self.user_id, self.job_id, self.budget = db, user_id, job_id, float(budget_usd or 0)
        self.calls = self.tokens_in = self.tokens_out = 0
        self.cost = 0.0
        self.clock = clock

    def month_spend(self) -> float:
        from db import now_iso
        prefix = now_iso()[:7]
        rows = self.db.select("llm_usage", cols="cost_usd,created_at")
        return sum(float(r.get("cost_usd") or 0) for r in rows if str(r.get("created_at", "")).startswith(prefix))

    def check(self, llm):
        if llm.is_paid and self.month_spend() >= self.budget:
            raise LLMError(f"Monthly AI budget (${self.budget:.2f}) reached, so the paid AI wasn't called. "
                           "Raise LLM_MONTHLY_BUDGET_USD to allow it.", "budget")

    def record(self, role, llm, res):
        cost = llm.cost(res.tokens_in, res.tokens_out)
        self.calls += 1
        self.tokens_in += res.tokens_in
        self.tokens_out += res.tokens_out
        self.cost += cost
        self.db.insert("llm_usage", {"user_id": self.user_id, "job_id": self.job_id, "role": role,
                                     "provider": llm.provider, "model": llm.model, "tokens_in": res.tokens_in,
                                     "tokens_out": res.tokens_out, "cost_usd": cost})

    def summary(self):
        return {"calls": self.calls, "tokens_in": self.tokens_in, "tokens_out": self.tokens_out,
                "cost_usd": round(self.cost, 6)}


class Brain:
    def __init__(self, roles, meter, beat=None):
        self.roles, self.meter, self.beat = roles, meter, beat  # beat(): tells the job runner this job is still alive

    def has(self, *roles):
        return all(r in self.roles for r in roles)

    def ask(self, role, system, prompt, **kw) -> LLMResult:
        llm = self.roles.get(role)
        if not llm:
            raise LLMError(f"No AI is configured for the '{role}' role.", "not_configured")
        self.meter.check(llm)
        if self.beat:
            self.beat()
        res = llm.generate(system, prompt, **kw)
        self.meter.record(role, llm, res)
        if self.beat:
            self.beat()
        return res

    def ask_json(self, role, system, prompt, **kw):
        res = self.ask(role, system, prompt, **kw)
        try:
            return parse_json(res.text)
        except LLMError:
            res = self.ask(role, system, prompt + "\n\nYour previous answer was not valid JSON. "
                           "Reply with ONLY the JSON object, nothing else.", **kw)
            return parse_json(res.text)
