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


@dataclass(frozen=True, eq=False)
class Turn:
    prefix: str
    definitions: dict[str, str]
    updates: dict[str, Record]
    history: tuple[str, ...]


class CallLedger:
    """One event loop, one owner. Only fingerprints survive the request."""

    def __init__(self, limit=4096):
        self.calls: OrderedDict[str, Record] = OrderedDict()
        self.claimed: dict[str, Turn] = {}
        # Concurrent streams can share history. Keep each turn's dependencies
        # until its last event is sent or the consumer disconnects.
        self._active: dict[Turn, tuple[str, ...]] = {}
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
        history = []
        for index, msg in enumerate(req.messages[leading:], start=leading):
            batch = frozenset(c.id for c in msg.tool_calls or ())
            for call in msg.tool_calls or ():
                history.append(call.id)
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
        transaction = Turn(prefix, definitions, updates, tuple(history))
        self._active[transaction] = transaction.history
        self.claimed.update(dict.fromkeys(updates, transaction))
        return transaction

    def finish(self, turn, output, names) -> bool:
        """Commit atomically only if the next request can replay the transcript."""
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
                    return False
                issued[key] = (digest(prefix, wire, json.loads(item["arguments"])), turn.definitions[wire])
        # Plan eviction before consuming results. A failed turn can be retried.
        if turn not in self._active or any(key not in self.calls for key in turn.history):
            return False
        excess = len(self.calls) + len(issued) - self.limit
        victims = []
        if excess > 0:
            protected = {key for history in self._active.values() for key in history}
            for key in self.calls:
                if key not in protected:
                    victims.append(key)
                    if len(victims) == excess:
                        break
            if len(victims) < excess:
                return False

        for key in victims:
            del self.calls[key]
        self.calls.update(turn.updates)
        for key in turn.history:
            self.calls.move_to_end(key)
        batch = frozenset(issued)
        for key, (signature, definition) in issued.items():
            self.calls[key] = Record(signature, batch, definition)
        self._active[turn] = turn.history + tuple(issued)
        self._unclaim(turn)
        return True

    def release(self, turn):
        self._active.pop(turn, None)
        self._unclaim(turn)

    def _unclaim(self, turn):
        for key in turn.updates:
            if self.claimed.get(key) is turn:
                del self.claimed[key]
