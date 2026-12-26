"""Models per agent: the Claude seat (default) or a local model, `local:<endpoint>/<model>`.

Endpoints are listed in the project's integrations.yaml (outside the repos, see integrations/config.py):

    <project id>:
      models:
        endpoints:
          box: {url: "http://10.0.0.5:8080", token_env: "MOSHPIT_BOX_TOKEN", context: 65536, max_output: 8192}

The token is read from the env var named in `token_env`. It is never stored in the database and never
put in a prompt or a log.
"""

import json
import logging
import os
import re
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping

from moshpit.integrations import config
from moshpit.privacy import FORGE_ENV_PREFIX

log = logging.getLogger("moshpit.models")

PREFIX = "local:"
OVERHEAD = 16_000  # Claude Code's own prompt and tools use this much of the context window
# Measured peak context per role, in tokens (docs/m5/context-use.md: peak as a share of the window). The study names
# four peaks (0.22 to 0.24); the other roles averaged 0.09 to 0.22, so 0.22 is used as their upper bound. The
# designer has no data. The study gives no better rule (no per-role peaks beyond those four), so the bound is kept.
ROLE_PEAK = {"docs-writer": 96_000, "planner": 92_000, "architect": 88_000, "backend-dev": 88_000,
             "reviewer": 88_000, "frontend-dev": 88_000, "qa": 88_000, "agentic-engineer": 88_000, "advisor": 88_000,
             "test-agent": 88_000, "po-agent": 88_000}


@dataclass(frozen=True)
class Endpoint:
    name: str
    url: str
    token_env: str | None = None
    context: int = 65_536
    max_output: int = 8_192
    problem: str | None = None  # a wrong setting: this endpoint refuses its agents, the others work


def parse(model: str | None) -> tuple[str, str] | None:
    """(endpoint, model) of a `local:<endpoint>/<model>` setting. None for anything else (the seat)."""
    if not model or not model.startswith(PREFIX):
        return None
    name, _, rest = model[len(PREFIX):].partition("/")
    return (name, rest) if name and rest else None


def _number(e: dict, field: str, default: int, endpoint: str) -> int:
    """One endpoint's `field`: a whole number above 0, or `default` when it is not set. Anything else is a ConfigError
    naming the endpoint and the field, never the file path or the value: the text reaches API replies and the run log."""
    value = e.get(field)
    if value is None:
        return default
    try:
        number = int(value)
        if isinstance(value, bool) or number <= 0 or (isinstance(value, float) and number != value):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise config.ConfigError(f"endpoint '{endpoint}': {field} must be a whole number above 0") from None
    return number


def endpoints(data_dir: Path | str | None, project_id: str) -> dict[str, Endpoint]:
    block = (config.section(data_dir, project_id, "models") or {}).get("endpoints")
    out = {}
    for name, e in (block.items() if isinstance(block, dict) else ()):
        if isinstance(e, dict) and e.get("url"):
            if str(e.get("token_env") or "").startswith(FORGE_ENV_PREFIX):  # that value goes to the endpoint's URL
                log.warning("endpoint '%s': token_env may not name a %s* variable; endpoint ignored", name, FORGE_ENV_PREFIX)
                continue
            ep = Endpoint(str(name), str(e["url"]).rstrip("/"), e.get("token_env"))
            try:
                ep = replace(ep, context=_number(e, "context", ep.context, ep.name),
                             max_output=_number(e, "max_output", ep.max_output, ep.name))
            except config.ConfigError as err:
                ep = replace(ep, problem=err.message)
            out[ep.name] = ep
    return out


def fit_error(role_id: str, ep: Endpoint) -> str | None:
    """A role whose measured peak context does not fit the endpoint (minus the Claude Code overhead) is refused."""
    peak = ROLE_PEAK.get(role_id)
    room = ep.context - OVERHEAD
    if peak is not None and peak > room:
        return (f"role '{role_id}' needs about {peak} tokens of context, but endpoint '{ep.name}' has {ep.context} "
                f"({room} after {OVERHEAD} for Claude Code)")
    return None


def check(model: str | None, role_id: str, eps: Mapping[str, Endpoint]) -> str | None:
    """None when the setting is the seat or a local model that exists and fits; else the error text."""
    loc = parse(model)
    if loc is None:
        return f"'{model}' is not a valid local model; use local:<endpoint>/<model>" if (model or "").startswith(PREFIX) else None
    ep = eps.get(loc[0])
    if ep is None:
        return f"unknown model endpoint '{loc[0]}'"
    return ep.problem or fit_error(role_id, ep)


def local_env(ep: Endpoint, model: str, environ: Mapping[str, str] | None = None) -> tuple[dict[str, str], str | None]:
    """The env a local agent gets on top of the clean env, and a warning (or None).

    ANTHROPIC_AUTH_TOKEN is always set: without it Claude Code would send the seat login to the box."""
    environ = os.environ if environ is None else environ
    forbidden = (ep.token_env or "").startswith(FORGE_ENV_PREFIX)  # never a forge token into an agent's env
    token = environ.get(ep.token_env) if ep.token_env and not forbidden else None
    warning = None
    if not token:
        token = "none"
        if ep.token_env:
            warning = f"endpoint '{ep.name}': env var {ep.token_env} is not set; sending no token"
    env = {
        "ANTHROPIC_BASE_URL": ep.url, "ANTHROPIC_AUTH_TOKEN": token, "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model, "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        "CLAUDE_CODE_DISABLE_THINKING": "1", "DISABLE_PROMPT_CACHING": "1",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(ep.max_output),
    }
    return env, warning


# key_env must carry one of these prefixes, so a config line cannot name HOME, a cloud secret or the seat token.
KEY_ENV_PREFIX = "MOSHPIT_PRODUCT_"
ENV_NAME = re.compile(r"^" + KEY_ENV_PREFIX + r"[A-Z0-9_]+$")


class Secret(str):
    """A str whose repr is hidden, so a dataclass or dict repr and a log line built with %r never show it."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "Secret('***')"


def auth(data_dir: Path | str | None, project_id: str, environ: Mapping[str, str] | None = None) -> tuple[str, dict[str, str]]:
    """How the project's product runtime calls authenticate, from `auth` in integrations.yaml:

        <project id>:
          auth: {mode: api_key, key_env: MOSHPIT_PRODUCT_KEY}

    Returns (mode, extra env). Only a missing `auth` section means "seat" and no extra env; any other value
    that is not a mapping with a valid `mode` fails closed. For "api_key" the key is read from the env var named
    in `key_env` (only a name starting with MOSHPIT_PRODUCT_; every other name, such as MOSHPIT_MCP_TOKEN or ANTHROPIC_API_KEY, is refused) at call time; it is never stored, the returned
    value has a hidden repr, and an error names only the field or the var name, never a value.
    Raises ConfigError for a bad section, an unknown mode, a bad or missing `key_env`, or a var that is unset or blank."""
    environ = os.environ if environ is None else environ
    proj = config.project_strict(data_dir, project_id)  # a file of the wrong shape fails closed, a missing one is the seat
    if proj is None or "auth" not in proj:
        return "seat", {}
    sec = proj["auth"]
    where = f"{config.FILE}: {project_id}.auth"
    if not isinstance(sec, dict):
        raise config.ConfigError(f"{where} must be a mapping with a `mode`, such as {{mode: seat}}")
    mode = sec.get("mode")
    if mode == "seat":
        return "seat", {}
    if mode != "api_key":
        raise config.ConfigError(f"{where}: mode must be 'seat' or 'api_key'")
    name = sec.get("key_env")
    if not isinstance(name, str) or not ENV_NAME.match(name):
        raise config.ConfigError(f"{where}: key_env must be the name of an environment variable that starts with "
                                 f"{KEY_ENV_PREFIX}, such as {KEY_ENV_PREFIX}KEY")
    key = environ.get(name)
    if not key or not key.strip():
        raise config.ConfigError(f"{where}: environment variable {name} is not set or is blank")
    return "api_key", {"ANTHROPIC_API_KEY": Secret(key)}


def health_ok(url: str, timeout_s: float = 2.0) -> bool:
    """GET <url>/health (llama-server). Any answer below 400 within the timeout is up."""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=timeout_s) as r:
            return r.status < 400
    except Exception:
        return False


HealthCheck = Callable[[str], bool]


def local_call_usage(body: str | bytes) -> dict | None:
    """Usage of one llama.cpp /v1/messages response body: SSE text (stream) or one JSON message.

    None for an error body, a body without usage, text that does not parse, or a field that is not a number."""
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="replace")
    text = body.strip()
    events: list[dict] = []
    try:
        whole = json.loads(text)
        events = [whole] if isinstance(whole, dict) else []
    except ValueError:
        for line in text.splitlines():
            if line.startswith("data:"):
                try:
                    e = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if isinstance(e, dict):
                    events.append(e)
    usage: dict = {}
    timings = None
    for e in events:
        if e.get("type") == "error":
            return None
        u = (e.get("message") or {}).get("usage") if e.get("type") == "message_start" else e.get("usage")
        if isinstance(u, dict):
            usage.update({k: v for k, v in u.items() if v is not None})
        if isinstance(e.get("timings"), dict):
            timings = e["timings"]
    if "input_tokens" not in usage and "output_tokens" not in usage:
        return None
    t = timings or {}
    tps = t.get("predicted_per_second")
    try:
        tin = int(usage.get("input_tokens") or 0)
        cread = int(usage.get("cache_read_input_tokens") or 0)
        cwrite = int(usage.get("cache_creation_input_tokens") or 0)
        return {"tokens_in": tin, "cache_read": cread, "tokens_out": int(usage.get("output_tokens") or 0),
                "context": tin + cread + cwrite,
                "tok_s": round(float(tps), 2) if tps is not None else None,
                "predicted_n": t.get("predicted_n"), "predicted_ms": t.get("predicted_ms")}
    except (TypeError, ValueError):
        return None  # a usage or timing field is not a number
