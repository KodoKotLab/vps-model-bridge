"""Only the fields the text bridge understands cross the protocol boundary."""
import json
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, StrictBool, field_validator, model_validator

from app.errors import OpenAIError
from app.images import chat_parts


def require_text_format(body: dict, *, responses: bool) -> None:
    """Check the wire fields before either API discards unknown parameters."""
    text = body.get("text")
    if responses:
        if "response_format" in body:
            raise OpenAIError("Use text.format for Responses", code="unsupported_parameter",
                              param="response_format")
        if "text.format" in body:
            raise OpenAIError("Nest format inside the text object", code="unsupported_parameter",
                              param="text.format")
        if text is not None and not isinstance(text, dict):
            raise OpenAIError("Expected an object", param="text")
        value, param = (text or {}).get("format"), "text.format"
    else:
        if "text.format" in body or (isinstance(text, dict) and "format" in text):
            raise OpenAIError("Use response_format for Chat Completions", code="unsupported_parameter",
                              param="text.format")
        value, param = body.get("response_format"), "response_format"
    if value is not None and value != {"type": "text"}:
        raise OpenAIError("Only plain text output is supported", code="unsupported_parameter", param=param)


class Definition(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    description: str | None = None
    parameters: dict = Field(default_factory=lambda: {"type": "object", "properties": {}})

    @field_validator("parameters")
    @classmethod
    def object_schema(cls, schema):
        if schema.get("type", "object") != "object":
            raise ValueError("Expected object schema")
        return {"type": "object", **schema}


class Tool(BaseModel):
    type: Literal["function"] = "function"
    function: Definition


def serialize_arguments(value):
    """Validate nested keys and values before an ASCII escape can hide a lone surrogate."""
    if not isinstance(value, dict):
        raise ValueError("Expected object arguments")
    text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    text.encode("utf-8")
    return text


class Invocation(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    arguments: str

    @field_validator("arguments")
    @classmethod
    def object_args(cls, value):
        serialize_arguments(json.loads(value))
        return value


class Call(BaseModel):
    id: str = Field(min_length=1, max_length=256)
    type: Literal["function"] = "function"
    function: Invocation


class Message(BaseModel):
    role: Literal["user", "assistant", "system", "developer", "tool"]
    content: str | list[dict] | None = None
    tool_calls: list[Call] | None = None
    tool_call_id: str | None = None
    _command_status: bool = False
    # Transport metadata, deliberately outside persisted v1 transcript digests.
    _history_final: bool = True

    def is_instruction(self):
        return self.role in ("system", "developer") and not self._command_status

    @field_validator("content", mode="before")
    @classmethod
    def text_parts(cls, content):
        return chat_parts(content)

    @model_validator(mode="after")
    def check_role(self):
        if isinstance(self.content, list) and self.role not in ("user", "tool"):
            raise ValueError("Attachments require user input or a tool result")
        if self.tool_calls and self.role != "assistant":
            raise ValueError("Only assistants issue calls")
        if (self.role == "tool") != bool(self.tool_call_id):
            raise ValueError("Expected a matching tool_call_id")
        if self.content is None and not self.tool_calls:
            raise ValueError("Empty message")
        return self


class ChatCompletionRequest(BaseModel):
    model: str | None = None
    messages: list[Message] = Field(min_length=1)
    tools: list[Tool] | None = None
    tool_choice: Literal["auto", "none"] | None = None
    stream: StrictBool = False
    effort: str | None = Field(default=None, validation_alias=AliasChoices("effort", "reasoning_effort"))
    include_usage: bool = False
    # True only for a trusted conversion of top-level Responses instructions.
    _has_instructions: bool = False
    # Set by the Responses parser only. A raw Chat field cannot set this.
    _tail_result: str | None = None

    @model_validator(mode="after")
    def check_history(self):
        names = [entry.function.name for entry in self.tools or ()]
        if len(set(names)) != len(names):
            raise ValueError("Duplicate tool")
        pending, used = set(), set()
        for row in self.messages:
            if row.role == "tool":
                if row.tool_call_id not in pending:
                    raise ValueError("Unmatched result")
                pending.remove(row.tool_call_id)
            elif pending:
                raise ValueError("Missing tool result")
            for call in row.tool_calls or ():
                if call.id in used:
                    raise ValueError("Reused tool identifier")
                used.add(call.id)
                pending.add(call.id)
        if pending or not any(m.role == "user" and (isinstance(m.content, list) or m.content.strip())
                              for m in self.messages):
            raise ValueError("Full history with a user message is required")
        return self
