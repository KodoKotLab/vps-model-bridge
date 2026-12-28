"""Bind tool results to the transcript without freezing future turn settings."""
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal
import json
import re

from app.call_store import CallStore, Record, StoreError, digest
from app.codex_input import is_status_text
from app.errors import OpenAIError
from app.openai_models import Message


_ID = re.compile(r"call_[0-9a-f]{32}")
_MISMATCH = ("История не совпадает с журналом вызовов. Верните исходную последовательность "
             "сообщений или начните новый чат. Не повторяйте выполненные действия.")
_MISSING = ("В журнале нет подтверждения вызова. Для восстановления нужен завершённый ответ "
            "и новый вопрос. Проверьте уже выполненные действия и продолжите в новом чате.")
_DUPLICATE = ("Результат уже принят или отличается от сохранённого. Не запускайте инструмент "
              "повторно. Верните исходную историю и задайте новый вопрос.")
UNAVAILABLE = ("Журнал вызовов недоступен. Проверьте базу и свободное место на сервере. "
               "Сохраните результаты инструментов и не запускайте их повторно.")


class RecoveryRepeat(Exception):
    """A proposed call exactly matches an action whose result was lost."""


def action_id(name, raw_arguments):
    """Compare equivalent JSON numbers, without changing existing journal fingerprints."""
    def normalized(number):
        value = float(number)
        if not value:
            return 0
        if not value.is_integer():
            return value
        # Integral exponent notation can lose digits in binary floating point.
        # The input validators already reject non-finite numbers.
        exact = Decimal(number)
        return int(exact) if exact == exact.to_integral_value() else int(value)

    return digest(name, json.loads(raw_arguments, parse_float=normalized))


def reject(message=_MISMATCH, code="invalid_call_id"):
    raise OpenAIError(message, code=code, param="input")


def check_recovery(messages, missing):
    """Unverified steps may only precede an assistant answer and a later user request."""
    user_seen = waiting = answered = False
    for msg in messages:
        if msg.tool_calls:
            answered = False
            absent = sum(c.id in missing for c in msg.tool_calls)
            if absent:
                if not user_seen or not msg._history_final or absent != len(msg.tool_calls):
                    reject(_MISSING)
                waiting, answered = True, False
        elif msg.tool_call_id in missing and not msg._history_final:
            reject(_MISSING)
        elif msg.role == "assistant":
            answered = msg._history_final and bool((msg.content or "").strip())
        elif msg.role == "user" and msg._history_final and msg.content and (
            not isinstance(msg.content, str) or (msg.content.strip() and not is_status_text(msg.content))
        ):
            if waiting and not answered:
                # A later answer to a different question cannot close this gap.
                reject(_MISSING)
            user_seen = True
            if answered:
                waiting = False
    if waiting:
        reject(_MISSING)


def for_model(req, turn):
    """Bind the full original prefix, then remove unverified tool traffic from model input."""
    if not turn.recovered:
        return req
    messages = []
    for msg in req.messages:
        if msg.tool_calls and msg.tool_calls[0].id in turn.recovered:
            messages.append(Message(role="assistant", content=(
                f"[History restored as text. {len(msg.tool_calls)} historical tool call(s) "
                "and their results were omitted. Their outcomes are unverified.]")))
        elif msg.tool_call_id not in turn.recovered:
            messages.append(msg)
    return req.model_copy(update={"messages": messages})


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
                reject("После результатов нужен непустой вопрос пользователя.")
            if matched:
                return  # genuinely new user input after the original suffix
        elif matched:
            if msg.role == "assistant" and (msg.tool_calls or (msg.content or "").strip()):
                return
            # Additional status or instruction items alone are not a new turn.
            continue
        elif not msg._command_status:
            reject("После новых результатов допустим только вопрос пользователя или статус команды.")
        value = digest(value, msg.role, msg.content)
    if expected is not None:
        if value == expected:
            reject(_DUPLICATE, "duplicate_call_id")
        reject("После результатов пропало или изменилось уточнение. Верните исходную историю.")
    return value


@dataclass(frozen=True, eq=False)
class Turn:
    prefix: str
    definitions: dict[str, str]
    updates: dict[str, Record]
    history: tuple[str, ...]
    recovered: frozenset[str]
    omitted_actions: frozenset[str]
    archived: tuple[str, ...]


class CallLedger:
    """One event loop, one owner. Only fingerprints survive the request."""

    def __init__(self, limit=4096, *, path=None, archive_days=365, recover=False, require_journal=False):
        self.store = CallStore(path, archive_days, require_journal) if path is not None else None
        self.recover = recover
        self.calls = self.store.load(limit) if self.store else OrderedDict()
        self.claimed: dict[str, Turn] = {}
        # Concurrent streams can share history. Keep each turn's dependencies
        # until its last event is sent or the consumer disconnects.
        self._active: dict[Turn, tuple[str, ...]] = {}
        self.limit = limit

    def completed(self, key):
        record = self.calls.get(key)
        return record is not None and record.result is not None

    def historical(self, key):
        # Permit parsing retired names. Validate all records together in accept(),
        # after asynchronous attachment validation and before contacting the model.
        return self.completed(key) or (key not in self.calls and bool(_ID.fullmatch(key)))

    def _pinned_archive(self):
        return {key for turn in self._active for key in turn.archived}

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
        omitted = set()
        cold = [call.id for msg in req.messages for call in msg.tool_calls or ()
                if call.id not in self.calls]
        try:
            archive = self.store.lookup(cold, self._pinned_archive()) if self.store and cold else {}
        except StoreError:
            raise OpenAIError(UNAVAILABLE, code="ledger_unavailable", status_code=503) from None
        missing = frozenset(cold).difference(archive)
        if missing:
            if not self.recover:
                reject("На сервере отключено продолжение по тексту. Восстановите прежний журнал "
                       "или начните новый чат с перечнем выполненных действий.")
            if not all(_ID.fullmatch(k) for k in missing):
                reject("Формат вызова неизвестен. Проверьте, что чат создан через этот шлюз, "
                       "или начните новый чат.")
            check_recovery(req.messages, missing)
        for index, msg in enumerate(req.messages[leading:], start=leading):
            if msg.tool_calls:
                call_order = [c.id for c in msg.tool_calls]
                result_order = []
                batch = digest(sorted(call_order))
            for call in msg.tool_calls or ():
                if call.id in missing:
                    omitted.add(action_id(call.function.name, call.function.arguments))
                    continue
                if call.id in self.calls:
                    history.append(call.id)
                record = self.calls.get(call.id) or archive[call.id]
                signature = digest(prefix, call.function.name, json.loads(call.function.arguments))
                if call.id in self.claimed:
                    reject("Этот вызов уже обрабатывается. Дождитесь завершения текущего запроса.")
                if record.batch != batch or record.signature != signature:
                    reject()
                if record.result is None and record.context != definitions.get(call.function.name):
                    reject("Сначала завершите вызовы с прежней моделью, инструкциями и инструментами.")
            if msg.role == "tool" and msg.tool_call_id not in missing:
                key = msg.tool_call_id
                result_order.append(key)
                record = self.calls.get(key) or archive[key]
                signature = digest(msg.content)
                if record.result is not None:
                    if record.result != signature or key == req._tail_result:
                        reject(_DUPLICATE, "duplicate_call_id")
                    if record.followup and (index + 1 == len(req.messages)
                                            or req.messages[index + 1].role != "tool"):
                        followup(req.messages, index + 1, (call_order, result_order), record.followup)
                else:
                    updates[key] = record._replace(result=signature)
                    last_result = index
                    pending_order = (call_order, result_order)
            prefix = digest(prefix, msg.model_dump(exclude_none=True))

        if req._tail_result is not None and not req.tools:
            raise OpenAIError("Передайте прежний список инструментов.", code="missing_tools", param="tools")
        if updates:
            if digest(sorted(updates)) != next(iter(updates.values())).batch:
                reject("Передайте все результаты одной группы вызовов вместе и в исходном порядке.")
            extra = followup(req.messages, last_result + 1, pending_order)
            updates = {k: v._replace(followup=extra) for k, v in updates.items()}
        transaction = Turn(prefix, definitions, updates, tuple(history), missing, frozenset(omitted),
                           tuple(archive))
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
                if key in self.calls or key in issued or key in turn.recovered:
                    return False
                arguments = json.loads(item["arguments"])
                if turn.omitted_actions and action_id(wire, item["arguments"]) in turn.omitted_actions:
                    raise RecoveryRepeat()
                issued[key] = (digest(prefix, wire, arguments), turn.definitions[wire])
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
            # Prefer archiving completed groups to losing outstanding work.
            for keys in sorted(groups.values(), key=lambda keys: self.calls[keys[0]].result is None):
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
        if self.store and issued and self.store.lookup(list(issued), self._pinned_archive()):
            return False
        if self.store and (touched or turn.archived):
            self.store.commit(victims, touched, turn.archived, self._pinned_archive())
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
