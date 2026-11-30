"""Live proof of the Kaggle GPU model: latency, streaming and native tool calling.

Uses the real endpoint discovered from the kernel source (or KAGGLE_MODEL_URL/KEY overrides):

    KAGGLE_USERNAME / KAGGLE_KEY     to discover the endpoint from the kernel
    KAGGLE_MODEL_URL / KAGGLE_MODEL_KEY   optional overrides

Steps, each measured on this run:
1. discovery + health (latency of GET /models)
2. one non-streaming completion (wall clock, tokens)
3. one streaming completion (time to first token, chunk count, total)
4. a native tool call: a real ``tools`` schema, then the tool result fed back
5. with ``--computer``: the tool the model chooses is executed on the OpenHands sandbox
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from typing import Any, Dict, List

import httpx

from ..kaggle_endpoint import KaggleDirectEndpoint


def _say(step: str, **facts: Any) -> None:
    print(json.dumps({"step": step, **facts}, default=str), flush=True)


TOOLS = [{
    "type": "function",
    "function": {
        "name": "run_command",
        "description": "Run a shell command on the computer and return its output.",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string", "description": "the command to run"}},
            "required": ["command"],
        },
    },
}]


def _endpoint() -> KaggleDirectEndpoint:
    return KaggleDirectEndpoint(
        httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=20.0)),
        url=(os.environ.get("KAGGLE_MODEL_URL") or "").strip(),
        key=(os.environ.get("KAGGLE_MODEL_KEY") or "").strip(),
        model=(os.environ.get("KAGGLE_MODEL_ID") or "").strip(),
        username=(os.environ.get("KAGGLE_USERNAME") or "").strip(),
        kaggle_key=(os.environ.get("KAGGLE_KEY") or "").strip())


async def probe_chat(k: KaggleDirectEndpoint) -> Dict[str, Any]:
    """Non-streaming completion: the plain latency a chat request pays."""
    body = {"model": k.model, "messages": [{"role": "user", "content": "Reply with the single word: ready"}],
            "max_tokens": 256, "temperature": 0}
    started = time.monotonic()
    resp = await k.http.post(f"{k.url}/chat/completions", json=body, headers=k._headers(), timeout=300.0)
    elapsed = round(time.monotonic() - started, 2)
    data = resp.json() if resp.status_code < 400 else {}
    text = ""
    try:
        text = data["choices"][0]["message"]["content"] or ""
    except Exception:
        pass
    return {"http": resp.status_code, "seconds": elapsed, "reply": text.strip()[:80],
            "usage": data.get("usage"), "error": "" if resp.status_code < 400 else (resp.text or "")[:200]}
async def probe_stream(k: KaggleDirectEndpoint) -> Dict[str, Any]:
    body = {"model": k.model, "stream": True, "max_tokens": 64,
            "messages": [{"role": "user", "content": "Count from 1 to 10, one number per line."}]}
    started, first, chunks, text = time.monotonic(), None, 0, []
    async with k.http.stream("POST", f"{k.url}/chat/completions",
                             json=body, headers=k._headers()) as resp:
        status = resp.status_code
        async for line in resp.aiter_lines():
            if not line.startswith("data: "):
                continue
            payload = line[6:].strip()
            if not payload:
                continue
            try:
                ev = json.loads(payload)
            except ValueError:
                continue
            chunk = (ev.get("choices") or [{}])[0].get("delta") or {}
            delta = chunk.get("content") or ""
            chunks += 1
            if delta:
                if first is None:
                    first = time.monotonic() - started
                text.append(delta)
    return {"http": status, "ttft_s": round(first, 2) if first is not None else None,
            "chunks": chunks, "total_s": round(time.monotonic() - started, 2),
            "text": " ".join("".join(text).split())[:120]}


async def probe_tools(k: KaggleDirectEndpoint, run=None) -> Dict[str, Any]:
    """Native tool calling: the model must answer with tool_calls, not prose."""
    messages = [{"role": "user", "content":
                 "Run `uname -sr` on the computer with the run_command tool, then state the result."}]
    body = {"model": k.model, "messages": messages, "tools": TOOLS,
            "tool_choice": "auto", "temperature": 0, "max_tokens": 256}
    started = time.monotonic()
    resp = await k.http.post(f"{k.url}/chat/completions", json=body,
                             headers=k._headers(), timeout=300.0)
    data = resp.json() if resp.status_code < 400 else {}
    message = ((data.get("choices") or [{}])[0].get("message") or {})
    calls = message.get("tool_calls") or []
    out = {"http": resp.status_code, "seconds": round(time.monotonic() - started, 2),
           "tool_calls": len(calls)}
    if not calls:
        out["text_only"] = (message.get("content") or "")[:200]
        return out
    call = calls[0]
    out["name"] = call.get("function", {}).get("name")
    out["arguments"] = call.get("function", {}).get("arguments")
    args = json.loads(call.get("function", {}).get("arguments") or "{}")
    output = await run(args) if run else "(no computer attached)"
    out["executed"] = bool(run)
    out["output"] = str(output)[:160]
    messages = messages + [message, {"role": "tool", "tool_call_id": call.get("id") or "call_1",
                                     "content": str(output)}]
    resp2 = await k.http.post(f"{k.url}/chat/completions", json={**body, "messages": messages},
                              headers=k._headers(), timeout=300.0)
    final = ""
    if resp2.status_code < 400:
        final = ((resp2.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    out["followup_http"] = resp2.status_code
    out["final"] = " ".join(final.split())[:200]
    return out


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sandbox", default=os.environ.get("OPENHANDS_SANDBOX_ID", ""))
    args = ap.parse_args()
    k = _endpoint()
    try:
        found = await k.discover()
        _say("kaggle.discover", **{k2: found.get(k2) for k2 in ("ok", "url", "model", "domain", "key_set")})
        health = await k.health(force=True)
        _say("kaggle.health", **{k2: health.get(k2) for k2 in
                                 ("ok", "status", "latency_ms", "model_served", "error")})
        if not health.get("ok"):
            _say("kaggle.abort", reason="endpoint is not answering; nothing to measure")
            return 1
        _say("kaggle.chat", **await probe_chat(k))
        _say("kaggle.stream", **await probe_stream(k))
        runner = None
        computer = None
        if args.sandbox:
            from ..openhands_computer import OpenHandsComputer, SandboxAPI
            api = SandboxAPI(k.http, os.environ["OPENHANDS_API_KEY"])
            computer = OpenHandsComputer(k.http, api, sandbox_id=args.sandbox)
            await computer.ensure_running()
            async def runner(call_args: Dict[str, Any]) -> str:
                res = await computer._shell.exec(str(call_args.get("command") or "true"), timeout=120)
                return str(res.get("stdout") or res.get("output") or "")[:4000]
        _say("kaggle.tools", **await probe_tools(k, runner))
        return 0
    finally:
        await k.http.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
