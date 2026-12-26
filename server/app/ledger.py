"""Bind tool results to the transcript without freezing future turn settings."""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json

from app.errors import OpenAIError


def digest(*values):
    data = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def reject(message="Unknown or mismatched call", code="invalid_call_id"):
    raise OpenAIError(message, code=code, param="input")


@dataclass(frozen=True)
class Record:
    signature: str
    batch: frozenset[str]
    context: str
    result: str | None = None


@dataclass(frozen=True)
class Turn:
    prefix: str
    definitions: dict[str, str]
    updates: dict[str, Record]


class CallLedger:
    """One event loop, one owner. Only fingerprints survive the request."""

    def __init__(self, limit=4096):
        self.calls: OrderedDict[str, Record] = OrderedDict()
        self.claimed: dict[str, Turn] = {}
        self.limit = limit

    def completed(self, key):
        record = self.calls.get(key)
        return record is not None and record.result is not None

    def accept(self, req):
        # Only the explicit top-level instructions are per-turn settings.
        # All actual messages, including system/developer input items, stay bound.
        leading = int(req._has_instructions)
        instructions = req.messages[0].content if leading else None
        definitions = {
            entry.function.name: digest(req.model, instructions, entry.function.model_dump(exclude_none=True))
            for entry in req.tools or ()
        }
        prefix = digest("responses-history-v1")
        updates = {}
        for index, msg in enumerate(req.messages[leading:], start=leading):
            batch = frozenset(c.id for c in msg.tool_calls or ())
            for call in msg.tool_calls or ():
                record = self.calls.get(call.id)
                signature = digest(prefix, call.function.name, json.loads(call.function.arguments))
                if (record is None or call.id in self.claimed or record.batch != batch
                        or record.signature != signature):
                    reject()
                if record.result is None and record.context != definitions.get(call.function.name):
                    reject("Finish pending tools before changing the model, instructions or function")
            if msg.role == "tool":
                key = msg.tool_call_id
                record = self.calls[key]  # The parser already paired all calls and results.
                signature = digest(msg.content)
                if record.result is not None:
                    if record.result != signature or index == len(req.messages) - 1:
                        reject("Tool result already submitted", "duplicate_call_id")
                else:
                    updates[key] = Record(record.signature, record.batch, record.context, signature)
            prefix = digest(prefix, msg.model_dump(exclude_none=True))

        if req.messages[-1].role == "tool" and not req.tools:
            raise OpenAIError("Repeat tool declarations", code="missing_tools", param="tools")
        if updates and (req.messages[-1].role != "tool" or set(updates) != next(iter(updates.values())).batch):
            reject("Expected one complete pending batch")
        transaction = Turn(prefix, definitions, updates)
        self.claimed.update(dict.fromkeys(updates, transaction))
        return transaction

    def finish(self, turn, output, names):
        prefix = turn.prefix
        aliases = {original: wire for wire, original in names.items()}
        issued = {}
        for item in output:
            if item["type"] == "message":
                value = "".join(p["text"] for p in item["content"])
                prefix = digest(prefix, {"role": "assistant", "content": value})
            if item["type"] == "function_call":
                key = item["call_id"]
                wire = aliases[(item.get("namespace"), item["name"])]
                if key in self.calls or key in issued:
                    reject()
                issued[key] = (digest(prefix, wire, json.loads(item["arguments"])), turn.definitions[wire])
        batch = frozenset(issued)
        if len(issued) > self.limit:
            reject("Too many tool calls")
        self.calls.update(turn.updates)
        for key, (signature, definition) in issued.items():
            self.calls[key] = Record(signature, batch, definition)
        while len(self.calls) > self.limit:
            self.calls.popitem(last=False)

    def release(self, turn):
        for key in turn.updates:
            if self.claimed.get(key) is turn:
                del self.claimed[key]
