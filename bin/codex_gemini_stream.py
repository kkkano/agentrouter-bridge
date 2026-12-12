import base64
import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp"}
MODELS = ("gemini-4-neon", "gemini-4-carbon")
BASE_URL = "https://agentrouter.org/v1beta"
USER_AGENT = "opencode/1.0.0"
REQUEST_TIMEOUT = 150
MAX_STORED_CALLS = 5000
RETRY_STATUSES = {429, 502, 503, 504}
MAX_RETRIES = 3


def default_store_path():
    root = os.environ.get("LOCALAPPDATA")
    base = Path(root) if root else Path.home() / ".cache"
    return base / "agentrouter-bridge" / "calls.sqlite3"


class CallStore:
    """Persist original Gemini functionCall parts (with thought signatures) across restarts."""

    def __init__(self, path=None):
        self.path = Path(path) if path else default_store_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS tool_calls ("
            "call_id TEXT PRIMARY KEY, "
            "part_json TEXT NOT NULL, "
            "created_at REAL NOT NULL)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tool_calls_created_at "
            "ON tool_calls(created_at DESC)"
        )
        self._conn.commit()
        self._writes = 0

    def get(self, call_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT part_json FROM tool_calls WHERE call_id = ?", (call_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def __setitem__(self, call_id, part):
        encoded = json.dumps(part, ensure_ascii=False, separators=(",", ":"))
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO tool_calls (call_id, part_json, created_at) VALUES (?, ?, ?)",
                (call_id, encoded, now),
            )
            self._writes += 1
            if self._writes % 100 == 0:
                self._conn.execute(
                    "DELETE FROM tool_calls WHERE call_id NOT IN ("
                    "SELECT call_id FROM tool_calls ORDER BY created_at DESC LIMIT ?)",
                    (MAX_STORED_CALLS,),
                )
            self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()


def resolve_model(payload):
    model = payload.get("model")
    if model not in MODELS:
        raise ValueError(f"Unknown model. Available: {', '.join(MODELS)}.")
    effort = (payload.get("reasoning") or {}).get("effort")
    effort = {"minimal": "low", "max": "xhigh"}.get(effort, effort)
    if model == "gemini-4-carbon":
        if effort == "xhigh" or effort is None:
            effort = "high"
    if effort not in ("low", "medium", "high", "xhigh"):
        effort = None
    return model, effort


def model_request(payload, previous_calls):
    """Translate message parts and the regular function tools exposed by Codex."""
    model, effort = resolve_model(payload)
    system = []
    contents = []
    image_types = {f"data:{mime};base64": mime for mime in IMAGE_TYPES}

    if payload.get("instructions"):
        system.append({"text": payload["instructions"]})

    def append(role, parts):
        if not parts:
            return
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    source = payload.get("input", [])
    if isinstance(source, str):
        source = [{"role": "user", "content": source}]
    for item in source:
        kind = item.get("type", "message")
        if kind == "reasoning":
            continue
        if kind in {"function_call", "custom_tool_call"}:
            call = previous_calls.get(item["call_id"])
            if call is None:
                raise ValueError("A previous tool call is missing from this bridge session. Start a new Codex conversation.")
            append("model", [call])
            continue
        if kind in {"function_call_output", "custom_tool_call_output"}:
            call = previous_calls.get(item["call_id"])
            if call is None:
                raise ValueError("A previous tool result is missing its original Gemini call.")
            function = call["functionCall"]
            output = item.get("output", "")
            response = {"name": function["name"], "response": {"output": output}}
            if function.get("id"):
                response["id"] = function["id"]
            append("user", [{"functionResponse": response}])
            continue
        if kind != "message":
            raise ValueError(f"Unsupported Codex input item: {kind}.")
        role = item.get("role", "user")
        data = item.get("content", [])
        if isinstance(data, str):
            data = [{"type": "input_text", "text": data}]
        parts = []
        for part in data:
            part_type = part.get("type")
            if part_type in ("input_text", "output_text"):
                if part["text"]:
                    parts.append({"text": part["text"]})
            elif part_type == "input_image":
                url = part.get("image_url")
                media, separator, image = url.partition(",") if isinstance(url, str) else ("", "", "")
                if not separator or not image or media not in image_types:
                    raise ValueError("Attach an inline PNG, JPEG, or WebP image.")
                base64.b64decode(image, validate=True)
                parts.append({"inlineData": {"mimeType": image_types[media], "data": image}})
            else:
                raise ValueError(f"Unsupported content type: {part_type}.")
        if role in {"system", "developer"}:
            system.extend(parts)
        else:
            append("model" if role == "assistant" else "user", parts)

    declarations = {}
    visible_tools = {}
    for tool in payload.get("tools", []):
        kind = tool.get("type")
        if kind not in {"function", "custom"}:
            continue
        name = tool["name"]
        if name in visible_tools:
            raise ValueError(f"Duplicate tool name: {name}.")
        schema = tool.get("parameters") if kind == "function" else {
            "type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"],
        }
        declarations[name] = {
            "name": name, "description": tool.get("description") or name,
            "parametersJsonSchema": schema or {"type": "object", "properties": {}},
        }
        visible_tools[name] = kind

    request = {"contents": contents}
    if system:
        request["systemInstruction"] = {"parts": system}
    if declarations:
        request["tools"] = [{"functionDeclarations": list(declarations.values())}]
        choice = payload.get("tool_choice", "auto")
        choices = {"auto": "AUTO", "none": "NONE", "required": "ANY"}
        function_choice = {"mode": choices.get(choice, "AUTO")} if isinstance(choice, str) else {"mode": "ANY"}
        if isinstance(choice, dict) and choice.get("name") in declarations:
            function_choice["allowedFunctionNames"] = [choice["name"]]
        request["toolConfig"] = {"functionCallingConfig": function_choice}
    generation_config = {}
    if effort:
        generation_config["thinkingConfig"] = {
            "thinkingLevel": effort.upper(),
            "includeThoughts": False,
        }
    if payload.get("max_output_tokens"):
        generation_config["maxOutputTokens"] = payload["max_output_tokens"]
    if generation_config:
        request["generationConfig"] = generation_config
    return model, request, visible_tools


def redact(text, secret):
    return text.replace(secret, "[redacted]") if secret else text


def retry_delay(error, attempt):
    header = error.headers.get("Retry-After") if error.headers else None
    if header:
        try:
            return max(0.5, min(float(header), 15.0))
        except ValueError:
            pass
    return float(2 ** attempt)


def provider_events(model, request, api_key):
    """Stream Gemini SSE chunks directly from AgentRouter."""
    encoded_model = urllib.parse.quote(model, safe="")
    url = f"{BASE_URL}/models/{encoded_model}:streamGenerateContent?alt=sse"
    body = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": USER_AGENT,
        "x-goog-api-key": api_key,
    }
    response = None
    for attempt in range(MAX_RETRIES + 1):
        http_request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            response = urllib.request.urlopen(http_request, timeout=REQUEST_TIMEOUT)
            break
        except urllib.error.HTTPError as error:
            raw = error.read(8192).decode("utf-8", errors="replace")
            error.close()
            if error.code in RETRY_STATUSES and attempt < MAX_RETRIES:
                time.sleep(retry_delay(error, attempt))
                continue
            detail = None
            try:
                parsed = json.loads(raw)
                detail = (parsed.get("error") or {}).get("message") or parsed.get("message")
            except ValueError:
                detail = raw.strip() or None
            if isinstance(detail, str):
                detail = redact(detail, api_key)[:500]
            raise RuntimeError(
                f"AgentRouter returned HTTP {error.code}" + (f". {detail}" if detail else ".")
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            reason = str(getattr(error, "reason", error))
            raise RuntimeError(f"AgentRouter request failed: {redact(reason, api_key)[:500]}") from None

    try:
        if response.headers.get_content_type() == "application/json":
            yield json.loads(response.read().decode("utf-8", errors="replace"))
            return
        data_lines = []
        while True:
            raw_line = response.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                if data_lines:
                    payload = "\n".join(data_lines)
                    data_lines.clear()
                    if payload != "[DONE]":
                        yield json.loads(payload)
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            payload = "\n".join(data_lines)
            if payload != "[DONE]":
                yield json.loads(payload)
    except (TimeoutError, OSError, ValueError) as error:
        raise RuntimeError(f"AgentRouter stream interrupted: {redact(str(error), api_key)[:500]}") from None
    finally:
        response.close()


class Response:
    def __init__(self, model, emit, previous_calls, tools):
        self.id = f"resp_{secrets.token_hex(12)}"
        self.model = model
        self.created = int(time.time())
        self.emit = emit
        self.calls = previous_calls
        self.tools = tools
        self.output = []
        self.message = None
        self.tokens = None
        self.finish_reason = None

    def snapshot(self, status, error=None):
        usage = None
        if self.tokens is not None:
            usage = {
                "input_tokens": self.tokens.get("promptTokenCount", 0),
                "input_tokens_details": {"cached_tokens": self.tokens.get("cachedContentTokenCount", 0)},
                "output_tokens": self.tokens.get("candidatesTokenCount", 0) + self.tokens.get("thoughtsTokenCount", 0),
                "output_tokens_details": {"reasoning_tokens": self.tokens.get("thoughtsTokenCount", 0)},
                "total_tokens": self.tokens.get("totalTokenCount", 0),
            }
        return {
            "id": self.id, "object": "response", "model": self.model, "created_at": self.created, "status": status,
            "output": self.output, "usage": usage, "error": error,
            "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
        }

    def end_message(self):
        if self.message is None:
            return
        index, item = self.message
        part = item["content"][0]
        ref = {"item_id": item["id"], "output_index": index, "content_index": 0}
        self.emit("response.output_text.done", {**ref, "text": part["text"]})
        self.emit("response.content_part.done", {**ref, "part": part})
        item["status"] = "completed"
        self.emit("response.output_item.done", {"output_index": index, "item": item})
        self.message = None

    def add_text(self, text):
        if self.message is None:
            index = len(self.output)
            item = {"type": "message", "id": f"msg_{secrets.token_hex(12)}", "role": "assistant",
                    "status": "in_progress", "content": []}
            self.output.append(item)
            self.message = (index, item)
            self.emit("response.output_item.added", {"output_index": index, "item": item})
            part = {"type": "output_text", "text": "", "annotations": []}
            item["content"].append(part)
            self.emit("response.content_part.added", {"item_id": item["id"], "output_index": index,
                                                      "content_index": 0, "part": part})
        index, item = self.message
        item["content"][0]["text"] += text
        self.emit("response.output_text.delta", {"item_id": item["id"], "output_index": index,
                                                 "content_index": 0, "delta": text})

    def add_call(self, part):
        self.end_message()
        call = part["functionCall"]
        name = call["name"]
        if name not in self.tools:
            raise RuntimeError(f"Gemini returned an unknown tool: {name}.")
        call_id = f"call_{secrets.token_hex(12)}"
        self.calls[call_id] = part
        index = len(self.output)
        kind = self.tools[name]
        custom = kind == "custom"
        event_name = "custom_tool_call_input" if custom else "function_call_arguments"
        field = "input" if custom else "arguments"
        value = call.get("args") or {}
        arguments = value.get("input", "") if custom else json.dumps(value, ensure_ascii=False)
        item = {"type": "custom_tool_call" if custom else "function_call", "name": name,
                "id": f"fc_{secrets.token_hex(12)}", "call_id": call_id, field: "", "status": "in_progress"}
        self.output.append(item)
        ref = {"item_id": item["id"], "output_index": index}
        self.emit("response.output_item.added", {"output_index": index, "item": item})
        self.emit(f"response.{event_name}.delta", {**ref, "delta": arguments})
        self.emit(f"response.{event_name}.done", {**ref, field: arguments})
        item[field] = arguments
        item["status"] = "completed"
        self.emit("response.output_item.done", {"output_index": index, "item": item})

    def push(self, chunk):
        if chunk.get("error"):
            raise RuntimeError(chunk["error"].get("message") or "AgentRouter returned a Gemini stream error.")
        if chunk.get("usageMetadata"):
            self.tokens = chunk["usageMetadata"]
        for candidate in chunk.get("candidates", []):
            if candidate.get("index", 0) != 0:
                continue
            if candidate.get("finishReason"):
                self.finish_reason = candidate["finishReason"]
            for part in (candidate.get("content") or {}).get("parts", []):
                if part.get("functionCall"):
                    self.add_call(part)
                elif part.get("text") and not part.get("thought"):
                    self.add_text(part["text"])

    def finish(self):
        self.end_message()
        if not self.output:
            raise RuntimeError(f"Gemini returned no reply. Finish reason: {self.finish_reason or 'unknown'}.")
        return self.snapshot("incomplete" if self.finish_reason == "MAX_TOKENS" else "completed")
