import base64
import json
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path


IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp"}


def model_request(payload, previous_calls):
    """Translate message parts and the regular function tools exposed by Codex."""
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
    if payload.get("max_output_tokens"):
        request["generationConfig"] = {"maxOutputTokens": payload["max_output_tokens"]}
    return request, visible_tools


def provider_events(request, model_ref, open_code, env):
    """Read each real provider event as the OpenCode plugin receives it."""
    with tempfile.TemporaryDirectory(prefix="codex-gemini-stream-") as folder:
        root_path = Path(folder)
        request_file = root_path / "request.json"
        event_file = root_path / "events.jsonl"
        request_file.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
        event_file.touch()
        local_env = {**env, "CODEX_GEMINI_REQUEST_FILE": str(request_file), "CODEX_GEMINI_EVENT_FILE": str(event_file)}
        process = subprocess.Popen(
            [str(open_code), "--standalone", "run", "--archived", "--format", "json", "--agent", "codex-bridge",
             "--model", model_ref, "--title", "Codex Gemini bridge", "Handle the caller's model request."],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=local_env, cwd=root_path,
        )
        deadline = time.monotonic() + 150
        try:
            with event_file.open("rb") as events:
                while time.monotonic() < deadline:
                    position = events.tell()
                    line = events.readline()
                    if not line.endswith(b"\n"):
                        events.seek(position)
                        if process.poll() is not None:
                            raise RuntimeError("OpenCode exited before the Gemini stream completed.")
                        time.sleep(0.02)
                        continue
                    event = json.loads(line)
                    if event.get("end"):
                        return
                    if event.get("interrupted"):
                        raise RuntimeError("AgentRouter interrupted the Gemini stream.")
                    if "httpStatus" in event:
                        status = event["httpStatus"]
                        detail = event.get("message")
                        raise RuntimeError(f"AgentRouter returned HTTP {status}" + (f". {detail}" if detail else "."))
                    if "chunk" in event:
                        yield event["chunk"]
            raise RuntimeError("The Gemini request timed out.")
        finally:
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait()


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
