"""Bind tool results to the transcript without freezing future turn settings."""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json

from app.call_store import CallStore, Record
from app.codex_input import is_status_text
from app.errors import OpenAIError


def digest(*values):
    data = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def reject(message="Unknown or mismatched call", code="invalid_call_id"):
    raise OpenAIError(message, code=code, param="input")


def followup(messages, start, order, expected=None):
    """Bind the complete ordered suffix accepted with the tool results."""
    value = digest("responses-suffix-v1", order)
    for i in range(start, len(messages)):
        msg = messages[i]
        matched = expected is not None and value == expected
        if msg.role == "user":
            if isinstance(msg.content, str) and (
                not msg.content.strip() or is_status_text(msg.content)
            ):
                reject("Expected a user clarification")
            if matched:
                return  # genuinely new user input after the original suffix
        elif matched:
            if msg.role == "assistant" and (msg.tool_calls or (msg.content or "").strip()):
                return
            # Additional status or instruction items alone are not a new turn.
            continue
        elif not msg._command_status:
            reject("Only user input may follow pending tool results")
        value = digest(value, msg.role, msg.content)
    if expected is not None:
        if value == expected:
            reject("Tool result already submitted", "duplicate_call_id")
        reject("Missing or changed input after tool results")
    return value


@dataclass(frozen=True, eq=False)
class Turn:
    prefix: str
    definitions: dict[str, str]
    updates: dict[str, Record]
    history: tuple[str, ...]


class CallLedger:
    """One event loop, one owner. Only fingerprints survive the request."""

    def __init__(self, limit=4096, *, path=None):
        self.store = CallStore(path) if path is not None else None
        self.calls = self.store.load(limit) if self.store else OrderedDict()
        groups = {}
        for key, record in self.calls.items():
            groups.setdefault(record.batch, []).append(key)
        for group, keys in groups.items():
            if (group != digest(sorted(keys))
                    or len({self.calls[k].followup for k in keys}) != 1):
                raise ValueError("Incomplete batch in Responses journal.")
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
            if msg.tool_calls:
                call_order = [c.id for c in msg.tool_calls]
                result_order = []
                batch = digest(sorted(call_order))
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
                result_order.append(key)
                record = self.calls[key]  # The parser already paired all calls and results.
                signature = digest(msg.content)
                if record.result is not None:
                    if record.result != signature or key == req._tail_result:
                        reject("Tool result already submitted", "duplicate_call_id")
                    if record.followup and (index + 1 == len(req.messages)
                                            or req.messages[index + 1].role != "tool"):
                        followup(req.messages, index + 1, (call_order, result_order), record.followup)
                else:
                    updates[key] = record._replace(result=signature)
                    last_result = index
                    pending_order = (call_order, result_order)
            prefix = digest(prefix, msg.model_dump(exclude_none=True))

        if req._tail_result is not None and not req.tools:
            raise OpenAIError("Repeat tool declarations", code="missing_tools", param="tools")
        if updates:
            if digest(sorted(updates)) != next(iter(updates.values())).batch:
                reject("Expected one complete pending batch")
            extra = followup(req.messages, last_result + 1, pending_order)
            updates = {k: v._replace(followup=extra) for k, v in updates.items()}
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
            # Evict whole batches. Leftover members could never be replayed.
            groups = {}
            for key, record in self.calls.items():
                groups.setdefault(record.batch, []).append(key)
            for keys in groups.values():
                if protected.isdisjoint(keys):
                    victims.extend(keys)
                    if len(victims) >= excess:
                        break
            if len(victims) < excess:
                return False

        touched = {key: turn.updates.get(key, self.calls[key]) for key in turn.history}
        batch = digest(sorted(issued))
        for key, (signature, definition) in issued.items():
            touched[key] = Record(signature, batch, definition)
        if self.store and touched:
            self.store.commit(victims, touched)
        for key in victims:
            del self.calls[key]
        for key, record in touched.items():
            self.calls[key] = record
            self.calls.move_to_end(key)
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
