"""Run a LangGraph `StateGraph` as a resumable `Runner`.

Decisions are made from the persisted LangGraph state only, so a restarted process continues
exactly where the last one stopped. See `GraphRunner.advance` for the rules.

LangGraph facts this module depends on (checked against langgraph 1.2.24; tests pin them):

- `Command(resume={interrupt_id: value})` stores nothing by itself. A task's answers are saved
  as one `RESUME` list when the task commits (it pauses again, fails or finishes).
- The `INTERRUPT` write has a fixed slot per task, so after a node answers its first question
  and then fails, the snapshot still shows the first question as pending even though its answer
  is stored in the task's `RESUME` list. Resuming that stale id again would append the same
  answer a second time, and the node's NEXT `interrupt()` would receive it. `_read` therefore
  compares each pending interrupt's index with the number of stored answers.
- The id of a task's n-th question is a hash of the task's namespace and n.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import StateGraph
from langgraph.types import Command, StateSnapshot, _interrupt_id, interrupt
from pydantic_core import to_jsonable_python

from .contracts import (
    JSON,
    Completed,
    ElicitAnswer,
    GraphVersionHold,
    NeedsInput,
    Outcome,
    canonical_json,
    digest,
)
from .elicitation import FormRequest, UrlRequest, parse_answer, parse_request

# Marks an interrupt as one of this kit's questions. Anything else cannot become an MCP question.
_MARKER = "mcp_extensions_kit/elicit"
_PAYLOAD_VERSION = 1
# How many times one `ask_user` call may ask because its question changed. A question that changes
# on every run would otherwise be asked forever.
_MAX_TIMES_ASKED = 10
# LangGraph's name for the writes that hold a task's answers, and its id for graph-level writes.
_RESUME = "__resume__"
_NULL_TASK_ID = "00000000-0000-0000-0000-000000000000"


class UnsupportedInterrupt(RuntimeError):
    """The graph paused in a way the kit cannot turn into MCP questions.

    The message is fixed text: it never contains the interrupt payload.
    """


def ask_user(request: FormRequest | UrlRequest) -> ElicitAnswer:
    """Ask the user a question from inside a graph node.

    The node runs again from its start after every answer, so like LangGraph's `interrupt()`
    this must be called in the same order each time the node runs, and the code before it must
    be safe to repeat.

    An answer is used only for the exact question the user saw. If the question is different
    when the node runs again, it is asked again, and so are any later questions in the node whose
    answers came before the new one. A question that keeps changing raises RuntimeError, so build
    questions from saved state: do not put the time, a random value or a new model reply in them.
    """
    wire = request.to_wire()
    question = digest(wire)
    asked = 1
    while asked <= _MAX_TIMES_ASKED:
        stored = interrupt({_MARKER: _PAYLOAD_VERSION, "request": wire, "asked": asked})
        if isinstance(stored, dict) and stored.get("question") == question:
            # The caller validated the answer already. Checking again keeps a bad value out.
            return parse_answer(wire, stored.get("answer"))
        # Anything else, including an answer saved without its question, is skipped. The next
        # interrupt() returns the next stored answer, or pauses to ask if there is none. Answers to
        # later questions are skipped too. They were asked once, so however many there are, they
        # do not bring this question closer to the limit. Only asking it again does.
        before = stored.get("asked") if isinstance(stored, dict) else None
        asked = max(asked, (before if type(before) is int else 1) + 1)
    raise RuntimeError("The question changed too many times")


@dataclass(frozen=True, slots=True)
class _Question:
    id: str
    request: JSON
    # True when the task already stored an answer for this question. The snapshot still lists it
    # as pending only because of the fixed INTERRUPT slot.
    answered: bool
    asked: int = 1  # how many times `ask_user` had asked when it paused here


@dataclass(slots=True)
class _View:
    exists: bool = False
    finished: bool = False
    values: Any = None
    questions: list[_Question] = field(default_factory=list)


@dataclass(slots=True)
class _Lock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


def _check_graph_version(version: str | None) -> None:
    if version is not None and (not isinstance(version, str) or not version.strip()):
        raise ValueError("graph_version must be non-empty text")
    if version is not None:
        try:
            str.encode(version, "utf-8")
        except UnicodeEncodeError:
            raise ValueError("graph_version must be Unicode scalar text") from None


class GraphRunner:
    """A `Runner` backed by a LangGraph `StateGraph` and a checkpointer.

    The builder is compiled once here, with the given checkpointer and without static
    breakpoints. `name` and `run_id` together choose the LangGraph thread, so two graphs that
    share a checkpointer never share state.

    `to_input` turns a copy of the tool arguments into the graph input. `to_result` turns the
    final output (what `ainvoke` returns) into a CallToolResult dict with a `content` list. The
    default makes JSON text plus `structuredContent`.
    """

    def __init__(
        self,
        builder: StateGraph,
        checkpointer: BaseCheckpointSaver,
        *,
        name: str,
        graph_version: str | None = None,
        to_input: Callable[[JSON], Any] = dict,
        to_result: Callable[[Any], JSON] | None = None,
    ) -> None:
        _check_graph_version(graph_version)
        self.graph_version = graph_version
        self._graph = builder.compile(checkpointer=checkpointer)
        self._checkpointer = checkpointer
        self._name = name
        self._to_input = to_input
        self._to_result = to_result
        self._locks: dict[str, _Lock] = {}

    # --- Public API ---------------------------------------------------------------------

    async def advance(self, run_id: str, arguments: JSON, answers: Mapping[str, JSON]) -> Outcome:
        """Start the run, or continue it from its last durable point, until it pauses or finishes.

        The next step is chosen from the persisted state alone:

        - no checkpoint: start with `to_input(copy of arguments)`;
        - a question is pending and every pending question has an answer: resume with exactly
          the pending ids, so an answer is never given to a question it was not meant for;
        - a question is pending and one has no answer: return NeedsInput with every pending
          question, answered ones included, and run nothing;
        - unfinished with no pending question (the process died mid-run): continue;
        - finished: rebuild the result from the saved output without running any nodes.

        One exception to "run nothing": if a node already stored its answer but then failed,
        the persisted state cannot show its next question until the node runs again. The node
        is continued first (it only repeats work after its last durable point) so that the
        returned NeedsInput holds the real pending questions.

        Answers are checked against their questions before anything runs: a bad answer raises
        MCPError(-32602). Answers for keys that are not pending are ignored.

        An exception from a node propagates and leaves the run resumable. The caller decides
        whether to call `advance` again, which retries the failed node. CancelledError also
        propagates, and the run can be continued later. Two concurrent calls for one run in this
        process are serialised by a lock that exists only while the run is in use, so the same
        runner may be used from different event loops one after another. Protection across
        processes is the caller's job (leases).

        Raises UnsupportedInterrupt if any pending interrupt is not an `ask_user` question
        (including questions asked inside subgraphs) or the graph paused without a question.
        """
        return await self._advance(run_id, arguments, answers, managed=False)

    async def _advance(self, run_id, arguments, answers, *, managed: bool) -> Outcome:
        thread_id = self._thread_id(run_id)
        async with self._exclusive(thread_id):
            config = self._config(thread_id)
            if not managed and self.graph_version is not None:
                # JSON quoting preserves literal NULs through saver metadata serialization.
                config["metadata"] = {"kit_graph_registration": json.dumps({"version": self.graph_version})}
            view = await self._read(config, managed=managed)
            run = self._plan(view, answers)
            if run is None:
                return self._outcome(view)
            if run == "start":
                # Deep copy so a to_input that keeps or edits its argument cannot change the caller's.
                graph_input: Any = self._to_input(copy.deepcopy(arguments))
            elif run == "continue":
                graph_input = None
            else:
                graph_input = Command(resume=run)
            # "sync" saves each step before the next one starts. The return value is ignored: the
            # persisted state is the only source of truth, whether this call or an earlier one
            # got the graph here.
            await self._graph.ainvoke(graph_input, config, durability="sync")
            view = await self._read(config, managed=managed)
            if any(q.answered or q.id in answers for q in view.questions):
                raise RuntimeError("The graph did not make progress")
            return self._outcome(view)

    async def delete(self, run_id: str) -> None:
        """Remove the run's checkpoints, namespaces and pending writes. Does nothing if absent."""
        thread_id = self._thread_id(run_id)
        async with self._exclusive(thread_id):
            # AsyncSqliteSaver creates its tables on first use, so a delete on a fresh file would
            # fail with "no such table". Any read triggers the setup.
            await self._checkpointer.aget_tuple(self._config(thread_id))
            await self._checkpointer.adelete_thread(thread_id)

    # --- Planning -------------------------------------------------------------------------

    def _plan(self, view: _View, answers: Mapping[str, JSON]) -> str | dict[str, JSON] | None:
        """What to run: "start", "continue", a resume mapping, or None for "return the state"."""
        if not view.exists:
            return "start"
        if view.finished:
            return None
        if not view.questions:
            return "continue"
        live = [q for q in view.questions if not q.answered]
        if any(q.id not in answers for q in live):
            return "continue" if len(live) < len(view.questions) else None
        if not live:
            return "continue"
        # Validate every answer first. Only pending ids go into the mapping. `q.request` is what the
        # user was shown, so its digest ties the answer to that question.
        return {
            q.id: {
                "question": digest(q.request),
                "answer": parse_answer(q.request, answers[q.id]).to_json(),
                "asked": q.asked,
            }
            for q in live
        }

    def _outcome(self, view: _View) -> Outcome:
        if view.finished:
            return Completed(self._result(view.values))
        if not view.questions:
            # No question and not finished: a static breakpoint or another kind of pause.
            raise UnsupportedInterrupt("The graph paused without asking a question")
        return NeedsInput({q.id: q.request for q in view.questions if not q.answered})

    # --- Reading persisted state ---------------------------------------------------------

    async def _read(self, config: dict[str, Any], *, managed: bool = False) -> _View:
        saved = await self._checkpointer.aget_tuple(config)
        if saved is None:
            return _View()
        if not managed:
            registration = saved.metadata.get("kit_graph_registration")
            recorded = json.loads(registration)["version"] if registration is not None else None
            if recorded != self.graph_version:
                raise GraphVersionHold()
        snapshot = await self._graph.aget_state(config)
        if snapshot.config["configurable"].get("checkpoint_id") != saved.config["configurable"].get(
            "checkpoint_id"
        ):
            raise RuntimeError("The run changed while its state was being read")
        if not snapshot.tasks:
            return _View(exists=True, finished=True, values=self._output(snapshot))
        stored = _stored_answer_counts(saved.pending_writes or [])
        questions: list[_Question] = []
        for task in snapshot.tasks:
            count = stored.get(task.id, 0)
            for item in task.interrupts:
                request = _kit_request(item.value)
                ns = f"{task.name}:{task.id}"
                # The question's slot is its position in the task's own answer list. An id that
                # matches no slot came from another namespace, which means a subgraph.
                slot = next((i for i in range(count + 1) if _interrupt_id(ns, i) == item.id), None)
                if slot is None:
                    raise UnsupportedInterrupt("Questions asked inside a subgraph are not supported")
                # Earlier versions did not save how many times a question had been asked.
                asked = item.value.get("asked", 1)
                questions.append(_Question(item.id, request, answered=slot < count, asked=asked))
        return _View(exists=True, questions=questions)

    def _output(self, snapshot: StateSnapshot) -> Any:
        """The value `ainvoke` returns for this state, without running anything."""
        channels = self._graph.output_channels
        values = snapshot.values
        if isinstance(channels, str):
            if self._graph.stream_channels_asis == channels:
                return values
            return values.get(channels) if isinstance(values, dict) else None
        return {key: values[key] for key in channels if key in values}

    # --- Results ----------------------------------------------------------------------------

    def _result(self, output: Any) -> JSON:
        if self._to_result is None:
            return _default_result(output)
        result = self._to_result(output)
        if not isinstance(result, dict) or not isinstance(result.get("content"), list):
            raise TypeError("to_result must return a dict with a `content` list")
        if result.setdefault("resultType", "complete") != "complete":
            raise TypeError('to_result must return resultType "complete"')
        return result

    # --- Identity and locking ---------------------------------------------------------------

    def _thread_id(self, run_id: str) -> str:
        # JSON quoting makes the pair unambiguous: ("a:b", "c") and ("a", "b:c") differ.
        return canonical_json([self._name, run_id])

    @staticmethod
    def _config(thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}

    @asynccontextmanager
    async def _exclusive(self, thread_id: str) -> AsyncIterator[None]:
        """One caller at a time per run. The entry is dropped when nobody uses it.

        Dropping it matters twice: no memory grows with the number of runs, and a lock is never
        reused by a different event loop (an asyncio.Lock binds to the loop that contended it).
        """
        entry = self._locks.get(thread_id)
        if entry is None:
            entry = self._locks[thread_id] = _Lock()
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0:
                del self._locks[thread_id]


# --- Helpers ------------------------------------------------------------------------------------


def _stored_answer_counts(pending_writes: list[tuple[str, str, Any]]) -> dict[str, int]:
    return {
        task_id: len(value) if isinstance(value, list) else 1
        for task_id, channel, value in pending_writes
        if channel == _RESUME and task_id != _NULL_TASK_ID
    }


def _kit_request(payload: Any) -> JSON:
    """The request wire form from an `ask_user` payload. Raises UnsupportedInterrupt otherwise."""
    if (
        isinstance(payload, dict)
        and set(payload) - {"asked"} == {_MARKER, "request"}
        and payload[_MARKER] == _PAYLOAD_VERSION
        and type(payload.get("asked", 1)) is int
    ):
        try:
            parse_request(payload["request"])
        except ValueError:
            pass
        else:
            return payload["request"]
    raise UnsupportedInterrupt("The graph asked a question that is not an ask_user request")


def _default_result(output: Any) -> JSON:
    # LangChain messages are pydantic models, so they become {type, content, id, ...} dicts.
    structured = to_jsonable_python(output)
    if not isinstance(structured, dict):
        raise TypeError("The graph output is not an object; pass to_result to shape it")
    # allow_nan=False rejects NaN and Infinity, which are not JSON.
    text = json.dumps(structured, ensure_ascii=False, allow_nan=False)
    return {
        "resultType": "complete",
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured,
        "isError": False,
    }
