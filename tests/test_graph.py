"""Tests for GraphRunner and ask_user, with real StateGraphs and real checkpointers.

A "restart" closes the saver, opens the same file with a new saver and builds a new GraphRunner.
Node executions are counted in a file, so counts also work across processes.
"""

from __future__ import annotations

import asyncio
import gzip
import inspect
import json
import operator
import os
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, TypedDict

import anyio
import pytest
from langchain_core.messages import AnyMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, Send, interrupt
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel
from pydantic_core import to_jsonable_python

from mcp_extensions_kit import graph as graph_module
from mcp_extensions_kit.contracts import INVALID_PARAMS, Completed, NeedsInput, digest
from mcp_extensions_kit.elicitation import FormRequest, UrlRequest
from mcp_extensions_kit.graph import GraphRunner, UnsupportedInterrupt, ask_user

# --- Helpers ---------------------------------------------------------------------------------


class Die(BaseException):
    """Stands in for a process that is gone. Not an Exception, so nothing may swallow it."""


class Log:
    """Counts node executions in a file, so a separate process can add to the same count."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def add(self, label: str) -> None:
        with open(self.path, "a") as f:
            f.write(label + "\n")

    def counts(self) -> Counter[str]:
        if not self.path.exists():
            return Counter()
        return Counter(self.path.read_text().split())


@pytest.fixture
def log(tmp_path: Path) -> Log:
    return Log(tmp_path / "runs.log")


def form(message: str = "Name?") -> FormRequest:
    schema = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
    return FormRequest(message, schema)


def accept(value: str) -> dict[str, Any]:
    return {"action": "accept", "content": {"name": value}}


def sole(outcome: Any) -> str:
    assert isinstance(outcome, NeedsInput)
    assert len(outcome.requests) == 1
    return next(iter(outcome.requests))


def ids(outcome: Any) -> set[str]:
    assert isinstance(outcome, NeedsInput)
    return set(outcome.requests)


def structured(outcome: Any) -> dict[str, Any]:
    assert isinstance(outcome, Completed)
    return outcome.result["structuredContent"]


@asynccontextmanager
async def runner_on(
    db: Path, builder: StateGraph, name: str = "g", **kwargs: Any
) -> AsyncIterator[GraphRunner]:
    async with AsyncSqliteSaver.from_conn_string(str(db)) as saver:
        yield GraphRunner(builder, saver, name=name, **kwargs)


class Free(TypedDict, total=False):
    who: str
    greeting: str
    nested: dict
    got: dict


def linear(*nodes: tuple[str, Callable[..., Any]], state: type = Free) -> StateGraph:
    builder = StateGraph(state)
    previous = START
    for name, fn in nodes:
        builder.add_node(name, fn)
        builder.add_edge(previous, name)
        previous = name
    builder.add_edge(previous, END)
    return builder


class Trail(TypedDict, total=False):
    trail: list[str]
    answers: list[Any]


def build_ask(log: Log) -> StateGraph:
    """prep -> ask (one question) -> finish. `prep` and `finish` are counted."""

    def prep(state: Trail) -> Trail:
        log.add("prep")
        return {"trail": ["prep"]}

    def ask(state: Trail) -> Trail:
        log.add("ask")
        return {"answers": [ask_user(form()).to_json()]}

    def finish(state: Trail) -> Trail:
        log.add("finish")
        return {"trail": [*state["trail"], "finish"]}

    return linear(("prep", prep), ("ask", ask), ("finish", finish), state=Trail)


class Flags:
    boom = False
    slow = False
    raise_die = False


def build_two(log: Log, flags: Flags) -> StateGraph:
    """One node with two questions, and a failure between them when `flags.boom` is set."""

    def node(state: Trail) -> Trail:
        log.add("node")
        first = ask_user(form("first")).content["name"]
        log.add("after-first")
        if flags.boom:
            raise RuntimeError("boom")
        if flags.raise_die:
            raise Die("gone")
        second = ask_user(form("second")).content["name"]
        return {"answers": [first, second]}

    return linear(("node", node), state=Trail)


# --- Basic runs --------------------------------------------------------------------------------


def test_run_without_questions_completes_with_json_and_structured_content():
    def greet(state: dict) -> dict:
        return {"greeting": f"안녕 {state['who']}"}

    async def main():
        runner = GraphRunner(linear(("greet", greet)), InMemorySaver(), name="g")
        outcome = await runner.advance("r1", {"who": "세계"}, {})
        assert isinstance(outcome, Completed)
        result = outcome.result
        assert result["resultType"] == "complete"
        assert result["structuredContent"] == {"who": "세계", "greeting": "안녕 세계"}
        assert result["content"] == [
            {"type": "text", "text": json.dumps(result["structuredContent"], ensure_ascii=False)}
        ]
        assert "안녕" in result["content"][0]["text"]  # not escaped

    anyio.run(main)


def test_question_then_answer_completes_and_node_sees_validated_answer(tmp_path, log):
    async def main():
        async with runner_on(tmp_path / "g.db", build_ask(log)) as runner:
            paused = await runner.advance("r1", {}, {})
            key = sole(paused)
            assert paused.requests[key] == form().to_wire()
            done = await runner.advance("r1", {}, {key: accept("Ada")})
        assert structured(done) == {
            "trail": ["prep", "finish"],
            "answers": [{"action": "accept", "content": {"name": "Ada"}}],
        }
        assert log.counts() == {"prep": 1, "ask": 2, "finish": 1}

    anyio.run(main)


def test_to_input_gets_a_copy_of_the_arguments():
    arguments = {"nested": {"n": 1}}

    def to_input(args: dict) -> dict:
        args["nested"]["n"] = 99
        return args

    async def main():
        runner = GraphRunner(linear(("n", lambda s: {})), InMemorySaver(), name="g", to_input=to_input)
        outcome = await runner.advance("r1", arguments, {})
        assert structured(outcome)["nested"] == {"n": 99}
        assert arguments == {"nested": {"n": 1}}

    anyio.run(main)


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_decline_and_cancel_answers_reach_the_node_without_content(tmp_path, log, action):
    async def main():
        async with runner_on(tmp_path / "g.db", build_ask(log)) as runner:
            key = sole(await runner.advance("r1", {}, {}))
            done = await runner.advance("r1", {}, {key: {"action": action, "content": {"name": "x"}}})
        assert structured(done)["answers"] == [{"action": action}]

    anyio.run(main)


def test_url_request_round_trip(tmp_path):
    def node(state: dict) -> dict:
        answer = ask_user(UrlRequest("Sign in", "https://example.com/auth"))
        return {"got": answer.to_json()}

    async def main():
        runner = GraphRunner(linear(("n", node)), InMemorySaver(), name="g")
        paused = await runner.advance("r1", {}, {})
        key = sole(paused)
        assert paused.requests[key]["params"]["mode"] == "url"
        done = await runner.advance("r1", {}, {key: {"action": "accept", "content": {"junk": 1}}})
        assert structured(done)["got"] == {"action": "accept"}

    anyio.run(main)


def test_bad_answer_is_rejected_before_anything_runs(tmp_path, log):
    async def main():
        async with runner_on(tmp_path / "g.db", build_ask(log)) as runner:
            key = sole(await runner.advance("r1", {}, {}))
            before = log.counts()
            for bad in ({"action": "accept", "content": {"name": 5}}, {"action": "maybe"}, "yes", None):
                with pytest.raises(MCPError) as caught:
                    await runner.advance("r1", {}, {key: bad})
                assert caught.value.error.code == INVALID_PARAMS
            assert log.counts() == before
            # The question is still pending, and a good answer still works.
            assert sole(await runner.advance("r1", {}, {})) == key
            assert isinstance(await runner.advance("r1", {}, {key: accept("ok")}), Completed)

    anyio.run(main)


# --- Restart ------------------------------------------------------------------------------------


def test_continues_after_closing_and_reopening_the_saver(tmp_path, log):
    db = tmp_path / "g.db"

    async def main():
        async with runner_on(db, build_ask(log)) as runner:
            key = sole(await runner.advance("r1", {}, {}))
        async with runner_on(db, build_ask(log)) as runner:
            # Still asking after the restart, with the same key.
            assert sole(await runner.advance("r1", {}, {})) == key
        async with runner_on(db, build_ask(log)) as runner:
            done = await runner.advance("r1", {}, {key: accept("Ada")})
        assert structured(done)["trail"] == ["prep", "finish"]
        assert log.counts()["prep"] == 1  # the finished node did not run again

    anyio.run(main)


def test_two_questions_in_one_node_have_different_ids_across_a_restart(tmp_path, log):
    db = tmp_path / "g.db"

    async def main():
        async with runner_on(db, build_two(log, Flags())) as runner:
            first = sole(await runner.advance("r1", {}, {}))
        async with runner_on(db, build_two(log, Flags())) as runner:
            second_out = await runner.advance("r1", {}, {first: accept("A")})
            second = sole(second_out)
            assert second != first
            assert second_out.requests[second]["params"]["message"] == "second"
        async with runner_on(db, build_two(log, Flags())) as runner:
            done = await runner.advance("r1", {}, {first: accept("A"), second: accept("B")})
        assert structured(done)["answers"] == ["A", "B"]

    anyio.run(main)


class Loop(TypedDict, total=False):
    names: Annotated[list[str], operator.add]


def test_loop_asks_the_same_question_every_iteration_with_new_ids(tmp_path):
    def ask(state: Loop) -> Loop:
        return {"names": [ask_user(form("same question")).content["name"]]}

    def more(state: Loop) -> str:
        return "ask" if len(state["names"]) < 3 else END

    builder = StateGraph(Loop)
    builder.add_node("ask", ask)
    builder.add_edge(START, "ask")
    builder.add_conditional_edges("ask", more, ["ask", END])

    async def main():
        seen: list[str] = []
        answered: dict[str, Any] = {}
        for n, name in enumerate("abc"):
            async with runner_on(tmp_path / "g.db", builder) as runner:  # a restart each round
                # Everything answered so far is sent again: old answers must never be reused.
                out = await runner.advance("r1", {}, dict(answered))
                key = sole(out)
                assert key not in seen
                seen.append(key)
                answered[key] = accept(name)
                if n == 2:
                    done = await runner.advance("r1", {}, dict(answered))
        assert len(set(seen)) == 3
        assert structured(done)["names"] == ["a", "b", "c"]

    anyio.run(main)


# --- Stale, unknown and partial answers ---------------------------------------------------------


def test_an_old_answer_is_never_given_to_the_next_question(tmp_path, log):
    async def main():
        async with runner_on(tmp_path / "g.db", build_two(log, Flags())) as runner:
            first = sole(await runner.advance("r1", {}, {}))
            out = await runner.advance("r1", {}, {first: accept("A")})
            second = sole(out)
            # The first question is used up. Sending its answer again, or an unknown key, changes nothing.
            again = await runner.advance("r1", {}, {first: accept("OTHER"), "nope": accept("x")})
            assert sole(again) == second
            done = await runner.advance("r1", {}, {first: accept("OTHER"), second: accept("B")})
        assert structured(done)["answers"] == ["A", "B"]

    anyio.run(main)


def test_answers_for_a_finished_run_are_ignored_and_nothing_runs(tmp_path, log):
    async def main():
        async with runner_on(tmp_path / "g.db", build_ask(log)) as runner:
            key = sole(await runner.advance("r1", {}, {}))
            done = await runner.advance("r1", {}, {key: accept("A")})
            counts = log.counts()
            again = await runner.advance("r1", {}, {key: accept("B"), "unknown": accept("C")})
            assert again == done
            assert log.counts() == counts

    anyio.run(main)


def test_unknown_answers_for_a_pending_run_are_ignored(tmp_path, log):
    async def main():
        async with runner_on(tmp_path / "g.db", build_ask(log)) as runner:
            key = sole(await runner.advance("r1", {}, {}))
            before = log.counts()
            out = await runner.advance("r1", {}, {"made-up": accept("x"), "": accept("y")})
            assert sole(out) == key
            assert log.counts() == before

    anyio.run(main)


class Fan(TypedDict, total=False):
    names: list[str]
    out: Annotated[list[str], operator.add]


def build_fan(log: Log) -> StateGraph:
    """Three workers in parallel through Send. Two ask a question, one does not."""

    def start(state: Fan) -> Fan:
        log.add("start")
        return {}

    def fan(state: Fan) -> list[Send]:
        return [Send("worker", {"name": n}) for n in state["names"]]

    def worker(state: dict) -> Fan:
        name = state["name"]
        log.add(f"worker-{name}")
        if name == "plain":
            return {"out": ["plain"]}
        return {"out": [f"{name}={ask_user(form(name)).content['name']}"]}

    builder = StateGraph(Fan)
    builder.add_node("start", start)
    builder.add_node("worker", worker)
    builder.add_edge(START, "start")
    builder.add_conditional_edges("start", fan, ["worker"])
    builder.add_edge("worker", END)
    return builder


def test_parallel_questions_with_partial_answers_run_nothing(tmp_path, log):
    async def main():
        async with runner_on(tmp_path / "g.db", build_fan(log)) as runner:
            args = {"names": ["a", "plain", "b"]}
            paused = await runner.advance("r1", args, {})
            keys = ids(paused)
            assert len(keys) == 2
            by_message = {w["params"]["message"]: k for k, w in paused.requests.items()}
            before = log.counts()
            assert before["start"] == 1 and before["worker-plain"] == 1

            # One answer is not enough: every pending question comes back and nothing runs.
            partial = await runner.advance("r1", args, {by_message["a"]: accept("A")})
            assert partial == paused
            assert log.counts() == before

        async with runner_on(tmp_path / "g.db", build_fan(log)) as runner:  # restart, still paused
            done = await runner.advance(
                "r1", args, {by_message["a"]: accept("A"), by_message["b"]: accept("B")}
            )
        assert sorted(structured(done)["out"]) == ["a=A", "b=B", "plain"]
        counts = log.counts()
        assert counts["start"] == 1
        assert counts["worker-plain"] == 1  # the branch that finished earlier did not run again

    anyio.run(main)


# --- A question that changes while the user answers ------------------------------------------------


class Box(dict):
    """Values a node reads while it runs, so they can change between two runs of the node."""


def message_of(outcome: Any) -> str:
    assert isinstance(outcome, NeedsInput), outcome
    return next(iter(outcome.requests.values()))["params"]["message"]


def build_act(box: Box, log: Log) -> StateGraph:
    """One node: ask `box["question"]`, then act."""

    def act(state: Free) -> Free:
        answer = ask_user(box["question"])
        log.add("acted")
        return {"who": answer.action}

    return linear(("act", act))


OTHER_SCHEMA = {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(form("Pay 10?"), form("Pay 500?"), id="message"),
        pytest.param(form("Pay?"), FormRequest("Pay?", OTHER_SCHEMA), id="schema"),
        pytest.param(
            UrlRequest("Pay?", "https://example.com/10"),
            UrlRequest("Pay?", "https://example.com/500"),
            id="url",
        ),
        pytest.param(form("Pay?"), UrlRequest("Pay?", "https://example.com/10"), id="kind"),
    ],
)
def test_an_answer_is_not_used_after_its_question_changed(tmp_path, log, before, after):
    def reply(request: FormRequest | UrlRequest) -> dict[str, Any]:
        if isinstance(request, UrlRequest):
            return {"action": "accept"}
        name = request.schema["required"][0]
        return {"action": "accept", "content": {name: "yes"}}

    async def main():
        box, db = Box(question=before), tmp_path / "c.db"
        async with runner_on(db, build_act(box, log)) as runner:
            first = sole(await runner.advance("r1", {}, {}))

        box["question"] = after
        async with runner_on(db, build_act(box, log)) as runner:  # also after a restart
            out = await runner.advance("r1", {}, {first: reply(before)})
            second = sole(out)
            assert second != first
            assert out.requests[second] == after.to_wire()
            assert log.counts()["acted"] == 0

            # Sending the old answer again changes nothing.
            assert sole(await runner.advance("r1", {}, {first: reply(before)})) == second
            assert log.counts()["acted"] == 0

            done = await runner.advance("r1", {}, {first: reply(before), second: reply(after)})
            assert structured(done)["who"] == "accept"
            assert log.counts()["acted"] == 1

    anyio.run(main)


def test_a_declined_question_is_asked_again_after_it_changed(log):
    async def main():
        box = Box(question=form("Pay 500?"))
        runner = GraphRunner(build_act(box, log), InMemorySaver(), name="g")
        first = sole(await runner.advance("r1", {}, {}))
        box["question"] = form("Pay 10?")
        out = await runner.advance("r1", {}, {first: {"action": "decline"}})
        assert message_of(out) == "Pay 10?" and log.counts()["acted"] == 0

    anyio.run(main)


def build_pair(box: Box, log: Log) -> StateGraph:
    """One node that asks two questions and then acts."""

    def pair(state: Trail) -> Trail:
        a = ask_user(form(box["a"]))
        b = ask_user(form(box["b"]))
        if box.get("boom"):
            raise RuntimeError("boom")
        log.add("acted")
        return {"answers": [a.content["name"], b.content["name"]]}

    return linear(("pair", pair), state=Trail)


def test_when_the_first_question_changes_later_answers_are_not_used_for_it(tmp_path, log):
    async def main():
        box, db = Box(a="A1", b="B"), tmp_path / "c.db"
        async with runner_on(db, build_pair(box, log)) as runner:
            first = sole(await runner.advance("r1", {}, {}))
            second = sole(await runner.advance("r1", {}, {first: accept("old a")}))

        box["a"] = "A2"
        async with runner_on(db, build_pair(box, log)) as runner:
            out = await runner.advance("r1", {}, {second: accept("old b")})
            assert message_of(out) == "A2"
            out = await runner.advance("r1", {}, {sole(out): accept("new a")})
            assert message_of(out) == "B", "the old answer came before the new first answer"
            assert log.counts()["acted"] == 0
            done = await runner.advance("r1", {}, {sole(out): accept("new b")})
            assert structured(done)["answers"] == ["new a", "new b"]
            assert log.counts()["acted"] == 1

    anyio.run(main)


def test_when_only_the_second_question_changes_the_first_answer_is_kept(log):
    async def main():
        box = Box(a="A", b="B1")
        runner = GraphRunner(build_pair(box, log), InMemorySaver(), name="g")
        first = sole(await runner.advance("r1", {}, {}))
        second = sole(await runner.advance("r1", {}, {first: accept("a")}))
        box["b"] = "B2"
        out = await runner.advance("r1", {}, {second: accept("old b")})
        assert message_of(out) == "B2" and log.counts()["acted"] == 0
        done = await runner.advance("r1", {}, {sole(out): accept("new b")})
        assert structured(done)["answers"] == ["a", "new b"]

    anyio.run(main)


def test_a_node_that_fails_after_a_changed_question_keeps_the_right_answers(log):
    async def main():
        box = Box(a="A1", b="B")
        runner = GraphRunner(build_pair(box, log), InMemorySaver(), name="g")
        first = sole(await runner.advance("r1", {}, {}))
        box["a"] = "A2"
        again = sole(await runner.advance("r1", {}, {first: accept("old a")}))
        second = sole(await runner.advance("r1", {}, {again: accept("new a")}))
        box["boom"] = True
        with pytest.raises(RuntimeError, match="boom"):
            await runner.advance("r1", {}, {second: accept("b")})
        box["boom"] = False
        done = await runner.advance("r1", {}, {first: accept("X"), again: accept("X"), second: accept("X")})
        assert structured(done)["answers"] == ["new a", "b"]
        assert log.counts()["acted"] == 1

    anyio.run(main)


def test_a_changed_question_in_one_parallel_node_does_not_repeat_the_other(log):
    class Fan(TypedDict, total=False):
        trail: Annotated[list[str], operator.add]

    async def main():
        box = Box(left="Left 1?", right="Right?")

        def node(side: str) -> Callable[..., Any]:
            def run(state: Fan) -> Fan:
                answer = ask_user(form(box[side]))
                log.add(side)
                return {"trail": [f"{side}:{answer.content['name']}"]}

            return run

        builder = StateGraph(Fan)
        for side in ("left", "right"):
            builder.add_node(side, node(side))
            builder.add_edge(START, side)
            builder.add_edge(side, END)
        runner = GraphRunner(builder, InMemorySaver(), name="g")
        out = await runner.advance("r1", {}, {})
        by_message = {r["params"]["message"]: key for key, r in out.requests.items()}
        box["left"] = "Left 2?"
        out = await runner.advance(
            "r1", {}, {by_message["Left 1?"]: accept("old"), by_message["Right?"]: accept("r")}
        )
        assert message_of(out) == "Left 2?" and len(out.requests) == 1
        assert log.counts() == Counter(right=1)
        done = await runner.advance("r1", {}, {sole(out): accept("new")})
        assert sorted(structured(done)["trail"]) == ["left:new", "right:r"]
        assert log.counts() == Counter(left=1, right=1)

    anyio.run(main)


def test_a_stored_answer_that_does_not_say_which_question_it_answers_is_not_used(log):
    """Runs saved by an earlier version hold the plain answer."""

    async def main():
        box = Box(a="A", b="B")
        runner = GraphRunner(build_pair(box, log), InMemorySaver(), name="g")
        first = sole(await runner.advance("r1", {}, {}))
        config = runner._config(runner._thread_id("r1"))
        await runner._graph.ainvoke(Command(resume={first: accept("a")}), config, durability="sync")
        out = await runner.advance("r1", {}, {})
        assert message_of(out) == "A", "asked again, so the plain answer was not used"
        assert log.counts()["acted"] == 0

    anyio.run(main)


def test_a_changed_question_is_asked_again_however_many_answers_follow_it(log):
    async def main():
        box, count = Box(first="Q0 v1"), 60

        def many(state: Trail) -> Trail:
            answers = [ask_user(form(box["first"] if i == 0 else f"Q{i}")) for i in range(count)]
            log.add("acted")
            return {"answers": [a.content["name"] for a in answers]}

        runner = GraphRunner(linear(("many", many), state=Trail), InMemorySaver(), name="g")
        out = await runner.advance("r1", {}, {})
        for i in range(count - 1):
            out = await runner.advance("r1", {}, {sole(out): accept(f"old {i}")})
        assert message_of(out) == f"Q{count - 1}"

        box["first"] = "Q0 v2"
        out = await runner.advance("r1", {}, {sole(out): accept("old last")})
        for i in range(count):
            assert message_of(out) == ("Q0 v2" if i == 0 else f"Q{i}")
            assert log.counts()["acted"] == 0
            out = await runner.advance("r1", {}, {sole(out): accept(f"new {i}")})
        assert structured(out)["answers"] == [f"new {i}" for i in range(count)]
        assert log.counts()["acted"] == 1

    anyio.run(main)


def test_a_question_waiting_since_an_earlier_version_can_still_be_answered(tmp_path, log):
    """Earlier versions saved only the marker and the request with a question."""

    async def main():
        request, db = form("Go?"), tmp_path / "c.db"

        def earlier(state: Free) -> Free:
            interrupt({graph_module._MARKER: graph_module._PAYLOAD_VERSION, "request": request.to_wire()})
            return {}

        async with runner_on(db, linear(("act", earlier))) as runner:
            key = sole(await runner.advance("r1", {}, {}))
        async with runner_on(db, build_act(Box(question=request), log)) as runner:
            done = await runner.advance("r1", {}, {key: accept("yes")})
            assert structured(done)["who"] == "accept" and log.counts()["acted"] == 1

    anyio.run(main)


def test_a_question_that_changes_every_time_stops_instead_of_asking_forever(log):
    async def main():
        runs = iter(range(1000))

        def act(state: Free) -> Free:
            ask_user(form(f"secret question {next(runs)}"))
            log.add("acted")
            return {}

        runner = GraphRunner(linear(("act", act)), InMemorySaver(), name="g")
        out = await runner.advance("r1", {}, {})
        with pytest.raises(RuntimeError) as caught:
            for _ in range(200):
                out = await runner.advance("r1", {}, {sole(out): accept("yes")})
        assert "changed" in str(caught.value) and "secret" not in str(caught.value)
        assert log.counts()["acted"] == 0

    anyio.run(main)


# --- The crash window after an answer was stored -------------------------------------------------


def test_langgraph_still_lists_an_answered_question_as_pending_after_the_node_failed(log):
    """Documents the LangGraph behavior that the window handling depends on."""

    async def main():
        flags = Flags()
        saver = InMemorySaver()
        runner = GraphRunner(build_two(log, flags), saver, name="g")
        first = sole(await runner.advance("r1", {}, {}))
        flags.boom = True
        with pytest.raises(RuntimeError, match="boom"):
            await runner.advance("r1", {}, {first: accept("A")})

        config = runner._config(runner._thread_id("r1"))
        snapshot = await runner._graph.aget_state(config)
        assert [i.id for t in snapshot.tasks for i in t.interrupts] == [first]  # looks unanswered
        stored = (await saver.aget_tuple(config)).pending_writes
        [request] = [i.value["request"] for t in snapshot.tasks for i in t.interrupts]
        saved = {"question": digest(request), "answer": accept("A"), "asked": 1}
        assert [(c, v) for _, c, v in stored if c == "__resume__"] == [("__resume__", [saved])]

    anyio.run(main)


@pytest.mark.parametrize("retry_answers", ["none", "same", "other"])
def test_node_fails_after_its_first_answer_was_stored(log, retry_answers):
    async def main():
        flags = Flags()
        runner = GraphRunner(build_two(log, flags), InMemorySaver(), name="g")
        first = sole(await runner.advance("r1", {}, {}))
        flags.boom = True
        with pytest.raises(RuntimeError):
            await runner.advance("r1", {}, {first: accept("A")})
        flags.boom = False

        retry = {
            "none": {},
            "same": {first: accept("A")},
            "other": {first: accept("OTHER")},
        }[retry_answers]
        out = await runner.advance("r1", {}, retry)
        # The first answer was used already. The real pending question is the second one, and the
        # first answer must not have been given to it.
        second = sole(out)
        assert second != first
        assert out.requests[second]["params"]["message"] == "second"

        done = await runner.advance("r1", {}, {first: accept("OTHER"), second: accept("B")})
        assert structured(done)["answers"] == ["A", "B"]

    anyio.run(main)


def test_a_node_that_dies_after_its_first_answer_stores_nothing_so_the_answer_is_sent_again(log):
    """A BaseException is how a dying process looks to LangGraph: nothing is committed."""

    async def main():
        flags = Flags()
        runner = GraphRunner(build_two(log, flags), InMemorySaver(), name="g")
        first = sole(await runner.advance("r1", {}, {}))
        flags.raise_die = True
        with pytest.raises(Die):
            await runner.advance("r1", {}, {first: accept("A")})
        flags.raise_die = False

        assert sole(await runner.advance("r1", {}, {})) == first  # the answer was not stored
        second = sole(await runner.advance("r1", {}, {first: accept("A")}))
        assert second != first
        done = await runner.advance("r1", {}, {first: accept("A"), second: accept("B")})
        assert structured(done)["answers"] == ["A", "B"]

    anyio.run(main)


class FlakySaver(InMemorySaver):
    """Fails one chosen write, as a process that dies in the middle of saving would."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_writes: Callable[[list[tuple[str, Any]]], bool] | None = None
        self.fail_put_number: int | None = None
        self.puts = 0

    async def aput_writes(self, config, writes, task_id, task_path=""):
        if self.fail_writes is not None and self.fail_writes(list(writes)):
            self.fail_writes = None
            raise Die("lost while writing")
        return await super().aput_writes(config, writes, task_id, task_path)

    async def aput(self, config, checkpoint, metadata, new_versions):
        self.puts += 1
        if self.puts == self.fail_put_number:
            raise Die("lost while saving a checkpoint")
        return await super().aput(config, checkpoint, metadata, new_versions)


def test_losing_the_commit_of_the_second_question_keeps_the_first_answer_usable(log):
    async def main():
        saver = FlakySaver()
        runner = GraphRunner(build_two(log, Flags()), saver, name="g")
        first = sole(await runner.advance("r1", {}, {}))
        # The node answers its first question, then asks the second. Losing the write that
        # stores that pause also loses the stored answer, so the first question is just pending.
        saver.fail_writes = lambda writes: any(channel == "__interrupt__" for channel, _ in writes)
        with pytest.raises(Die):
            await runner.advance("r1", {}, {first: accept("A")})

        out = await runner.advance("r1", {}, {first: accept("A")})
        second = sole(out)
        assert second != first
        done = await runner.advance("r1", {}, {first: accept("A"), second: accept("B")})
        assert structured(done)["answers"] == ["A", "B"]

    anyio.run(main)


@pytest.mark.parametrize("answer_early", [False, True], ids=["settle-first", "answer-live-question"])
def test_parallel_node_with_a_stored_answer_and_another_still_asking(log, answer_early):
    class Pair(TypedDict, total=False):
        out: Annotated[list[str], operator.add]

    flags = Flags()
    saver = InMemorySaver()

    def b2_is_saved() -> bool:
        for by_task in saver.writes.values():
            for _, channel, blob, _ in by_task.values():
                if channel == "__interrupt__":
                    for item in saver.serde.loads_typed(blob):
                        if item.value["request"]["params"]["message"] == "B2":
                            return True
        return False

    def first_node(state: Pair) -> Pair:
        log.add("A")
        a1 = ask_user(form("A1")).content["name"]
        if flags.boom:
            # LangGraph may stop its sibling when a task fails. Wait until B has saved its second
            # question, so that the state this test builds does not depend on timing.
            deadline = time.monotonic() + 10
            while not b2_is_saved() and time.monotonic() < deadline:
                time.sleep(0.01)
            raise RuntimeError("boom")
        a2 = ask_user(form("A2")).content["name"]
        return {"out": [f"A:{a1}+{a2}"]}

    def second_node(state: Pair) -> Pair:
        log.add("B")
        b1 = ask_user(form("B1")).content["name"]
        b2 = ask_user(form("B2")).content["name"]
        return {"out": [f"B:{b1}+{b2}"]}

    builder = StateGraph(Pair)
    builder.add_node("a", first_node)
    builder.add_node("b", second_node)
    builder.add_edge(START, "a")
    builder.add_edge(START, "b")
    builder.add_edge("a", END)
    builder.add_edge("b", END)

    def by_message(out: NeedsInput) -> dict[str, str]:
        return {w["params"]["message"]: k for k, w in out.requests.items()}

    async def main():
        runner = GraphRunner(builder, saver, name="g")
        keys = by_message(await runner.advance("r1", {}, {}))
        assert set(keys) == {"A1", "B1"}
        answers = {keys["A1"]: accept("a1"), keys["B1"]: accept("b1")}

        # A fails after storing its answer. B stores its answer and asks its second question.
        flags.boom = True
        with pytest.raises(RuntimeError, match="boom"):
            await runner.advance("r1", {}, answers)
        flags.boom = False

        if answer_early:
            # B's second question is live, and the caller already answers it while A's stored answer
            # still hides A's next question. Only B's question may be resumed.
            config = runner._config(runner._thread_id("r1"))
            snapshot = await runner._graph.aget_state(config)
            pending = [i for t in snapshot.tasks for i in t.interrupts]
            b2 = next(i.id for i in pending if i.value["request"]["params"]["message"] == "B2")
            out = await runner.advance("r1", {}, {**answers, b2: accept("b2")})
            (a2,) = ids(out)
            assert out.requests[a2]["params"]["message"] == "A2"
            done = await runner.advance("r1", {}, {**answers, b2: accept("b2"), a2: accept("a2")})
        else:
            # A's stored answer hides its next question and B asks one nobody answered. The kit
            # lets A reach its next question so the caller sees every real question at once.
            out = await runner.advance("r1", {}, answers)
            later = by_message(out)
            assert set(later) == {"A2", "B2"}
            assert not set(later.values()) & set(keys.values())

            done = await runner.advance(
                "r1", {}, {**answers, later["A2"]: accept("a2"), later["B2"]: accept("b2")}
            )
        assert sorted(structured(done)["out"]) == ["A:a1+a2", "B:b1+b2"]

    anyio.run(main)


@pytest.mark.parametrize("lost_save", [1, 2, 3], ids=["nothing-saved", "input-saved", "first-step-saved"])
def test_crash_while_saving_an_early_checkpoint_continues_cleanly(log, lost_save):
    async def main():
        saver = FlakySaver()
        saver.fail_put_number = lost_save
        runner = GraphRunner(build_ask(log), saver, name="g")
        with pytest.raises(Die):
            await runner.advance("r1", {}, {})
        # Whatever was saved, the next call reaches the first question and nothing runs twice.
        key = sole(await runner.advance("r1", {}, {}))
        done = await runner.advance("r1", {}, {key: accept("A")})
        assert structured(done)["trail"] == ["prep", "finish"]
        assert log.counts()["prep"] == 1

    anyio.run(main)


# --- Finished runs and results ------------------------------------------------------------------


class Wide(TypedDict):
    x: int
    secret: str


class Narrow(TypedDict):
    x: int


@dataclass
class DataState:
    x: int = 0
    note: str = ""


class ModelState(BaseModel):
    x: int = 0
    note: str = ""


def build_output_schema() -> StateGraph:
    def node(state: Wide) -> Wide:
        return {"x": 1, "secret": "not part of the output"}

    builder = StateGraph(Wide, output_schema=Narrow)
    builder.add_node("n", node)
    builder.add_edge(START, "n")
    builder.add_edge("n", END)
    return builder


def build_dataclass() -> StateGraph:
    def node(state: DataState) -> dict:
        return {"x": state.x + 1, "note": "한글"}

    builder = StateGraph(DataState)
    builder.add_node("n", node)
    builder.add_edge(START, "n")
    builder.add_edge("n", END)
    return builder


def build_model() -> StateGraph:
    def node(state: ModelState) -> dict:
        return {"x": state.x + 1, "note": "한글"}

    builder = StateGraph(ModelState)
    builder.add_node("n", node)
    builder.add_edge(START, "n")
    builder.add_edge("n", END)
    return builder


@pytest.mark.parametrize("make", [build_output_schema, build_dataclass, build_model])
def test_fresh_and_recovered_results_are_identical_and_match_ainvoke(tmp_path, make):
    async def main():
        config = {"configurable": {"thread_id": "d"}}
        direct = await make().compile(checkpointer=InMemorySaver()).ainvoke({}, config)
        expected = to_jsonable_python(direct)

        async with runner_on(tmp_path / "g.db", make()) as runner:
            fresh = await runner.advance("r1", {}, {})
        async with runner_on(tmp_path / "g.db", make()) as runner:
            recovered = await runner.advance("r1", {}, {})
        assert isinstance(fresh, Completed)
        assert recovered == fresh
        assert json.dumps(recovered.result) == json.dumps(fresh.result)
        assert fresh.result["structuredContent"] == expected

    anyio.run(main)


def test_output_schema_hides_state_only_fields(tmp_path):
    async def main():
        async with runner_on(tmp_path / "g.db", build_output_schema()) as runner:
            out = await runner.advance("r1", {}, {})
        assert structured(out) == {"x": 1}

    anyio.run(main)


def test_finished_run_returns_the_saved_result_without_running_anything(tmp_path, log):
    async def main():
        async with runner_on(tmp_path / "g.db", build_ask(log)) as runner:
            key = sole(await runner.advance("r1", {}, {}))
            done = await runner.advance("r1", {}, {key: accept("A")})
        counts = log.counts()
        async with runner_on(tmp_path / "g.db", build_ask(log)) as runner:
            assert await runner.advance("r1", {}, {}) == done
        assert log.counts() == counts

    anyio.run(main)


class Chat(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    score: float


def test_default_result_converts_messages_and_rejects_nan_and_infinity():
    def build(score: float) -> StateGraph:
        def node(state: Chat) -> Chat:
            return {"messages": [HumanMessage("안녕", id="m1")], "score": score}

        return linear(("n", node), state=Chat)

    async def main():
        runner = GraphRunner(build(1.5), InMemorySaver(), name="g")
        out = await runner.advance("r1", {"messages": []}, {})
        message = structured(out)["messages"][0]
        assert message["type"] == "human"
        assert message["content"] == "안녕"
        assert message["id"] == "m1"
        for bad in (float("nan"), float("inf"), float("-inf")):
            runner = GraphRunner(build(bad), InMemorySaver(), name="g")
            with pytest.raises(ValueError):
                await runner.advance("r1", {"messages": []}, {})

    anyio.run(main)


def test_default_result_needs_an_object():
    async def main():
        builder = StateGraph(list)  # a graph whose whole state is a list
        builder.add_node("n", lambda state: ["x"])
        builder.add_edge(START, "n")
        builder.add_edge("n", END)
        runner = GraphRunner(builder, InMemorySaver(), name="g", to_input=lambda args: [])
        with pytest.raises(TypeError):
            await runner.advance("r1", {}, {})

    anyio.run(main)


def test_custom_to_result_gets_the_ainvoke_output_and_may_omit_result_type():
    seen: list[Any] = []

    def to_result(output: Any) -> dict:
        seen.append(output)
        return {"content": [{"type": "text", "text": "custom"}], "isError": True}

    async def main():
        runner = GraphRunner(build_output_schema(), InMemorySaver(), name="g", to_result=to_result)
        first = await runner.advance("r1", {}, {})
        second = await runner.advance("r1", {}, {})
        assert first == second == Completed(
            {"content": [{"type": "text", "text": "custom"}], "isError": True, "resultType": "complete"}
        )
        assert seen == [{"x": 1}, {"x": 1}]

    anyio.run(main)


@pytest.mark.parametrize(
    "bad",
    [
        "text",
        None,
        [],
        {},
        {"content": "text"},
        {"content": {}},
        {"resultType": "task", "content": []},
        {"resultType": "input_required", "content": []},
    ],
)
def test_custom_to_result_must_return_a_complete_result_with_content(bad):
    async def main():
        runner = GraphRunner(build_output_schema(), InMemorySaver(), name="g", to_result=lambda output: bad)
        with pytest.raises(TypeError):
            await runner.advance("r1", {}, {})

    anyio.run(main)


# --- Exceptions and cancellation ---------------------------------------------------------------


def test_a_failed_node_propagates_and_a_later_call_retries_only_that_node(tmp_path, log):
    flags = Flags()

    def build() -> StateGraph:
        def one(state: Trail) -> Trail:
            log.add("one")
            return {"trail": ["one"]}

        def two(state: Trail) -> Trail:
            log.add("two")
            if flags.boom:
                raise RuntimeError("boom")
            return {"trail": [*state["trail"], "two"]}

        return linear(("one", one), ("two", two), state=Trail)

    async def main():
        flags.boom = True
        async with runner_on(tmp_path / "g.db", build()) as runner:
            with pytest.raises(RuntimeError, match="boom"):
                await runner.advance("r1", {}, {})
        flags.boom = False
        async with runner_on(tmp_path / "g.db", build()) as runner:
            done = await runner.advance("r1", {}, {})
        assert structured(done)["trail"] == ["one", "two"]
        assert log.counts() == {"one": 1, "two": 2}

    anyio.run(main)


def test_a_node_that_died_leaves_a_run_that_continues_without_repeating_finished_nodes(log):
    flags = Flags()

    def build() -> StateGraph:
        def one(state: Trail) -> Trail:
            log.add("one")
            return {"trail": ["one"]}

        def two(state: Trail) -> Trail:
            log.add("two")
            if flags.raise_die:
                raise Die("gone")
            return {"trail": [*state["trail"], "two"]}

        return linear(("one", one), ("two", two), state=Trail)

    async def main():
        saver = InMemorySaver()
        flags.raise_die = True
        with pytest.raises(Die):
            await GraphRunner(build(), saver, name="g").advance("r1", {}, {})
        flags.raise_die = False
        done = await GraphRunner(build(), saver, name="g").advance("r1", {}, {})
        assert structured(done)["trail"] == ["one", "two"]
        assert log.counts() == {"one": 1, "two": 2}

    anyio.run(main)


def test_cancellation_propagates_and_the_run_can_continue(tmp_path, log):
    flags = Flags()

    def build() -> StateGraph:
        def one(state: Trail) -> Trail:
            log.add("one")
            return {"trail": ["one"]}

        async def two(state: Trail) -> Trail:
            log.add("two")
            if flags.slow:
                await asyncio.sleep(30)
            return {"trail": [*state["trail"], "two"]}

        return linear(("one", one), ("two", two), state=Trail)

    async def main():
        flags.slow = True
        async with runner_on(tmp_path / "g.db", build()) as runner:
            with anyio.move_on_after(1.0) as scope:
                await runner.advance("r1", {}, {})
            assert scope.cancelled_caught
            assert runner._locks == {}  # the lock was released

            flags.slow = False
            done = await runner.advance("r1", {}, {})
        assert structured(done)["trail"] == ["one", "two"]
        assert log.counts()["one"] == 1

    anyio.run(main)


def test_cancellation_after_an_answer_was_used_does_not_hand_it_to_the_next_question(tmp_path):
    flags = Flags()

    def build() -> StateGraph:
        async def node(state: Trail) -> Trail:
            first = ask_user(form("first")).content["name"]
            if flags.slow:
                await asyncio.sleep(30)
            second = ask_user(form("second")).content["name"]
            return {"answers": [first, second]}

        return linear(("node", node), state=Trail)

    async def main():
        async with runner_on(tmp_path / "g.db", build()) as runner:
            first = sole(await runner.advance("r1", {}, {}))
            flags.slow = True
            with anyio.move_on_after(1.0) as scope:
                await runner.advance("r1", {}, {first: accept("A")})
            assert scope.cancelled_caught
            flags.slow = False

            second = sole(await runner.advance("r1", {}, {first: accept("A")}))
            assert second != first
            done = await runner.advance("r1", {}, {first: accept("A"), second: accept("B")})
        assert structured(done)["answers"] == ["A", "B"]

    anyio.run(main)


# --- Interrupts the kit cannot use --------------------------------------------------------------

SECRET = "payload-with-a-secret-value"


def test_a_raw_interrupt_raises_unsupported_without_the_payload():
    def node(state: dict) -> dict:
        interrupt({"password": SECRET})
        return {}

    async def main():
        runner = GraphRunner(linear(("n", node)), InMemorySaver(), name="g")
        with pytest.raises(UnsupportedInterrupt) as caught:
            await runner.advance("r1", {}, {})
        assert SECRET not in str(caught.value) and SECRET not in repr(caught.value)
        assert isinstance(caught.value, RuntimeError)
        # Still unsupported on the next call, and never an answered question.
        with pytest.raises(UnsupportedInterrupt):
            await runner.advance("r1", {}, {})

    anyio.run(main)


@pytest.mark.parametrize(
    "payload",
    [
        {graph_module._MARKER: 1, "request": {"method": "elicitation/create", "params": {"mode": "x"}}},
        {graph_module._MARKER: 2, "request": form().to_wire()},
        {graph_module._MARKER: 1, "request": form().to_wire(), "extra": SECRET},
        {"request": form().to_wire()},
        form().to_wire(),
        SECRET,
    ],
)
def test_interrupt_payloads_that_do_not_parse_raise_unsupported(payload):
    def node(state: dict) -> dict:
        interrupt(payload)
        return {}

    async def main():
        runner = GraphRunner(linear(("n", node)), InMemorySaver(), name="g")
        with pytest.raises(UnsupportedInterrupt) as caught:
            await runner.advance("r1", {}, {})
        assert SECRET not in str(caught.value)

    anyio.run(main)


def test_one_foreign_interrupt_among_kit_questions_raises_instead_of_returning_some():
    class S(TypedDict, total=False):
        out: Annotated[list[str], operator.add]

    def kit(state: S) -> S:
        return {"out": [ask_user(form("kit")).content["name"]]}

    def foreign(state: S) -> S:
        return {"out": [interrupt(SECRET)]}

    builder = StateGraph(S)
    builder.add_node("kit", kit)
    builder.add_node("foreign", foreign)
    builder.add_edge(START, "kit")
    builder.add_edge(START, "foreign")
    builder.add_edge("kit", END)
    builder.add_edge("foreign", END)

    async def main():
        runner = GraphRunner(builder, InMemorySaver(), name="g")
        with pytest.raises(UnsupportedInterrupt) as caught:
            await runner.advance("r1", {}, {})
        assert SECRET not in str(caught.value)

    anyio.run(main)


def test_a_pause_without_any_question_is_unsupported():
    """Static breakpoints are not used. If a graph still stops that way, say so instead of hanging."""

    async def main():
        runner = GraphRunner(linear(("a", lambda s: {}), ("b", lambda s: {})), InMemorySaver(), name="g")
        runner._graph = linear(("a", lambda s: {}), ("b", lambda s: {})).compile(
            checkpointer=runner._checkpointer, interrupt_before=["b"]
        )
        with pytest.raises(UnsupportedInterrupt):
            await runner.advance("r1", {}, {})

    anyio.run(main)


def build_subgraph_question(call: bool) -> StateGraph:
    def inner(state: dict) -> dict:
        return {"got": ask_user(form("from a subgraph")).to_json()}

    sub = StateGraph(Free)
    sub.add_node("inner", inner)
    sub.add_edge(START, "inner")
    sub.add_edge("inner", END)
    compiled = sub.compile()

    def calls_it(state: dict) -> dict:
        return compiled.invoke({})

    return linear(("sub", calls_it if call else compiled))


@pytest.mark.parametrize("call", [False, True], ids=["as-node", "called-in-node"])
def test_questions_from_subgraphs_raise_unsupported_and_never_hang(tmp_path, call):
    async def main():
        async with runner_on(tmp_path / "g.db", build_subgraph_question(call)) as runner:
            with anyio.fail_after(20):
                with pytest.raises(UnsupportedInterrupt):
                    await runner.advance("r1", {}, {})
                with pytest.raises(UnsupportedInterrupt):
                    await runner.advance("r1", {}, {"anything": accept("x")})

    anyio.run(main)


# --- Identity, compile, durability ---------------------------------------------------------------


def test_runs_with_the_same_run_id_and_a_shared_saver_do_not_share_state(log):
    async def main():
        saver = InMemorySaver()
        # Naive "name:run_id" keys would collide for these two pairs.
        one = GraphRunner(build_ask(log), saver, name="a:b")
        two = GraphRunner(build_ask(log), saver, name="a")
        assert one._thread_id("c") != two._thread_id("b:c")
        assert one._thread_id("c") != GraphRunner(build_ask(log), saver, name="x")._thread_id("c")

        key_one = sole(await one.advance("c", {}, {}))
        key_two = sole(await two.advance("b:c", {}, {}))
        assert key_one != key_two
        # Answering the first graph's question does not finish or touch the second graph.
        assert isinstance(await one.advance("c", {}, {key_one: accept("A")}), Completed)
        assert sole(await two.advance("b:c", {}, {key_one: accept("A")})) == key_two
        # The same graph name with another run id is another run, too.
        assert sole(await one.advance("other", {}, {})) not in {key_one, key_two}

    anyio.run(main)


def test_graph_is_compiled_once_with_the_checkpointer_and_no_breakpoints(log):
    builder = build_ask(log)
    calls: list[dict[str, Any]] = []
    original = builder.compile

    def spy(*args: Any, **kwargs: Any):
        calls.append({"args": args, **kwargs})
        return original(*args, **kwargs)

    builder.compile = spy  # type: ignore[method-assign]

    async def main():
        saver = InMemorySaver()
        runner = GraphRunner(builder, saver, name="g")
        assert calls == [{"args": (), "checkpointer": saver}]
        key = sole(await runner.advance("r1", {}, {}))
        await runner.advance("r1", {}, {key: accept("A")})
        await runner.advance("r1", {}, {})
        assert len(calls) == 1
        assert runner._graph.checkpointer is saver
        assert not runner._graph.interrupt_before_nodes and not runner._graph.interrupt_after_nodes

    anyio.run(main)


def test_every_run_uses_sync_durability(log, monkeypatch):
    async def main():
        runner = GraphRunner(build_two(log, Flags()), InMemorySaver(), name="g")
        seen: list[tuple[Any, Any]] = []
        original = runner._graph.ainvoke

        async def spy(graph_input, config=None, **kwargs):
            seen.append((type(graph_input).__name__, kwargs.get("durability")))
            return await original(graph_input, config, **kwargs)

        monkeypatch.setattr(runner._graph, "ainvoke", spy)
        first = sole(await runner.advance("r1", {}, {}))
        second = sole(await runner.advance("r1", {}, {first: accept("A")}))
        await runner.advance("r1", {}, {first: accept("A"), second: accept("B")})
        assert [kind for kind, _ in seen] == ["dict", "Command", "Command"]
        assert {d for _, d in seen} == {"sync"}

    anyio.run(main)


def test_langgraph_names_the_kit_relies_on_have_not_changed():
    from langgraph._internal._constants import NULL_TASK_ID, RESUME

    assert graph_module._RESUME == RESUME
    assert graph_module._NULL_TASK_ID == NULL_TASK_ID


# --- Locking ------------------------------------------------------------------------------------


def test_concurrent_calls_for_one_run_do_not_overlap_and_other_runs_are_not_blocked():
    state = {"active": 0, "max": 0, "runs": 0}

    class S(TypedDict, total=False):
        answer: str

    async def node(s: S) -> S:
        state["runs"] += 1
        state["active"] += 1
        state["max"] = max(state["max"], state["active"])
        try:
            await asyncio.sleep(0.2)
            answer = ask_user(form()).content["name"]
        finally:
            state["active"] -= 1
        return {"answer": answer}

    builder = StateGraph(S)
    builder.add_node("n", node)
    builder.add_edge(START, "n")
    builder.add_edge("n", END)

    async def main():
        runner = GraphRunner(builder, InMemorySaver(), name="g")
        key = sole(await runner.advance("same", {}, {}))
        assert state["runs"] == 1

        results: list[Any] = []

        async def call(answers: dict) -> None:
            results.append(await runner.advance("same", {}, answers))

        async with anyio.create_task_group() as group:
            group.start_soon(call, {key: accept("A")})
            group.start_soon(call, {key: accept("A")})
        assert state["max"] == 1
        # The second call waited, then found the finished run. The node ran once more, not twice.
        assert state["runs"] == 2
        assert results[0] == results[1]
        assert runner._locks == {}  # nothing is kept for finished calls

        # Different runs are independent and may run at the same time.
        state["max"] = 0
        async with anyio.create_task_group() as group:
            group.start_soon(runner.advance, "one", {}, {})
            group.start_soon(runner.advance, "two", {}, {})
        assert state["max"] == 2
        assert runner._locks == {}

    anyio.run(main)


def test_one_runner_can_be_used_from_several_event_loops_one_after_another():
    state = {"active": 0, "max": 0}

    class S(TypedDict, total=False):
        done: bool

    async def node(s: S) -> S:
        state["active"] += 1
        state["max"] = max(state["max"], state["active"])
        await asyncio.sleep(0.05)
        state["active"] -= 1
        return {"done": True}

    builder = StateGraph(S)
    builder.add_node("n", node)
    builder.add_edge(START, "n")
    builder.add_edge("n", END)
    runner = GraphRunner(builder, InMemorySaver(), name="g")

    async def contend(run_id: str) -> None:
        # Both calls overlap, so the second one waits on the lock.
        async with anyio.create_task_group() as group:
            group.start_soon(runner.advance, run_id, {}, {})
            group.start_soon(runner.advance, run_id, {}, {})

    anyio.run(contend, "r1")
    anyio.run(contend, "r1")  # same run, new loop: no "bound to a different event loop" error
    anyio.run(contend, "r2")
    assert state["max"] == 1
    assert runner._locks == {}


# --- delete ----------------------------------------------------------------------------------


def rows(db: Path, table: str, thread_id: str, extra: str = "") -> int:
    with sqlite3.connect(db) as conn:
        query = f"SELECT count(*) FROM {table} WHERE thread_id = ? {extra}"  # noqa: S608
        return conn.execute(query, (thread_id,)).fetchone()[0]


def test_delete_removes_checkpoints_namespaces_and_pending_writes(tmp_path, log):
    db = tmp_path / "g.db"

    async def main():
        async with runner_on(db, build_subgraph_question(False)) as runner:
            with pytest.raises(UnsupportedInterrupt):
                await runner.advance("r1", {}, {})
            thread = runner._thread_id("r1")
            # A second run on the same file must survive the delete.
            other = runner._thread_id("keep")
            with pytest.raises(UnsupportedInterrupt):
                await runner.advance("keep", {}, {})

            assert rows(db, "checkpoints", thread, "AND checkpoint_ns != ''") > 0
            assert rows(db, "writes", thread) > 0

            await runner.delete("r1")
            assert rows(db, "checkpoints", thread) == 0
            assert rows(db, "writes", thread) == 0
            assert rows(db, "checkpoints", other) > 0
            assert rows(db, "writes", other) > 0

    anyio.run(main)


def test_delete_of_a_missing_run_does_nothing_and_a_deleted_run_starts_again(tmp_path, log):
    async def main():
        async with runner_on(tmp_path / "g.db", build_ask(log)) as runner:
            await runner.delete("never-existed")
            key = sole(await runner.advance("r1", {}, {}))
            await runner.delete("r1")
            await runner.delete("r1")  # twice is fine
            again = await runner.advance("r1", {}, {key: accept("A")})  # the old answer means nothing
            assert isinstance(again, NeedsInput)  # started from scratch, so it asks again
            assert log.counts() == {"prep": 2, "ask": 2}

    anyio.run(main)


def test_delete_works_for_the_in_memory_saver_too(log):
    async def main():
        saver = InMemorySaver()
        runner = GraphRunner(build_ask(log), saver, name="g")
        await runner.advance("r1", {}, {})
        thread = runner._thread_id("r1")
        assert thread in saver.storage
        await runner.delete("r1")
        assert thread not in saver.storage
        assert not [key for key in saver.writes if key[0] == thread]

    anyio.run(main)


# --- A real process that dies ------------------------------------------------------------------

CHILD = textwrap.dedent(
    """
    import asyncio, json, os, sys
    from typing import TypedDict

    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from langgraph.graph import END, START, StateGraph

    from mcp_extensions_kit.contracts import Completed
    from mcp_extensions_kit.elicitation import FormRequest
    from mcp_extensions_kit.graph import GraphRunner, ask_user

    db, counter, mode, answers = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
    crash = os.environ.get("CRASH") == "1"


    def bump(label):
        fd = os.open(counter, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        os.write(fd, (label + "\\n").encode())
        os.fsync(fd)
        os.close(fd)


    class S(TypedDict, total=False):
        trail: list
        answers: list


    def form(message):
        schema = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
        return FormRequest(message, schema)


    def first(state):
        bump("first")
        return {"trail": ["first"]}


    def second(state):
        bump("second")
        if mode == "plain" and crash:
            os._exit(7)  # dies after `first` was saved
        return {"trail": state["trail"] + ["second"]}


    def asking(state):
        bump("asking")
        a = ask_user(form("one")).content["name"]
        bump("answered-one")
        if mode == "after_answer" and crash:
            os._exit(7)  # dies after the answer was used and before the next question
        b = ask_user(form("two")).content["name"]
        return {"answers": [a, b]}


    def third(state):
        bump("third")
        return {"trail": state["trail"] + ["third"]}


    builder = StateGraph(S)
    builder.add_node("first", first)
    builder.add_node("second", second if mode == "plain" else asking)
    builder.add_node("third", third)
    builder.add_edge(START, "first")
    builder.add_edge("first", "second")
    builder.add_edge("second", "third")
    builder.add_edge("third", END)


    async def main():
        async with AsyncSqliteSaver.from_conn_string(db) as saver:
            runner = GraphRunner(builder, saver, name="child")
            out = await runner.advance("run-1", {}, answers)
        if isinstance(out, Completed):
            print(json.dumps({"kind": "done", "result": out.result}))
        else:
            print(json.dumps({"kind": "needs", "requests": out.requests}))


    asyncio.run(main())
    """
)


def run_child(tmp_path: Path, mode: str, answers: dict, *, crash: bool) -> subprocess.CompletedProcess:
    script = tmp_path / "child.py"
    script.write_text(CHILD)
    env = {**os.environ, "CRASH": "1" if crash else "0"}
    return subprocess.run(
        [sys.executable, str(script), str(tmp_path / "child.db"), str(tmp_path / "child.log"), mode,
         json.dumps(answers)],
        capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path,
    )  # fmt: skip


def child_counts(tmp_path: Path) -> Counter[str]:
    return Counter((tmp_path / "child.log").read_text().split())


def reply(process: subprocess.CompletedProcess) -> dict:
    assert process.returncode == 0, process.stderr
    return json.loads(process.stdout.strip().splitlines()[-1])


def same_shape() -> StateGraph:
    # Only the state schema matters for reading a finished run.
    return linear(("first", lambda s: {}), state=Trail_)


class Trail_(TypedDict, total=False):
    trail: list
    answers: list


def test_a_killed_process_does_not_rerun_nodes_that_finished(tmp_path):
    died = run_child(tmp_path, "plain", {}, crash=True)
    assert died.returncode == 7
    assert child_counts(tmp_path) == {"first": 1, "second": 1}

    # A new process continues the same run.
    done = reply(run_child(tmp_path, "plain", {}, crash=False))
    assert done["kind"] == "done"
    assert done["result"]["structuredContent"] == {"trail": ["first", "second", "third"]}
    assert child_counts(tmp_path) == {"first": 1, "second": 2, "third": 1}

    # And a runner in this process reads the finished run without running anything.
    async def main():
        async with runner_on(tmp_path / "child.db", same_shape(), name="child") as runner:
            return await runner.advance("run-1", {}, {})

    again = anyio.run(main)
    assert again == Completed(done["result"])
    assert child_counts(tmp_path) == {"first": 1, "second": 2, "third": 1}


def test_a_process_killed_right_after_an_answer_is_used_keeps_that_answer_for_its_question(tmp_path):
    paused = reply(run_child(tmp_path, "after_answer", {}, crash=False))
    assert paused["kind"] == "needs"
    (first_key,) = paused["requests"]
    answers = {first_key: accept("A")}

    died = run_child(tmp_path, "after_answer", answers, crash=True)
    assert died.returncode == 7

    # The same answers again, from a new process. The first answer belongs to the first question.
    out = reply(run_child(tmp_path, "after_answer", answers, crash=False))
    assert out["kind"] == "needs"
    (second_key,) = out["requests"]
    assert second_key != first_key
    assert out["requests"][second_key]["params"]["message"] == "two"

    done = reply(run_child(tmp_path, "after_answer", {**answers, second_key: accept("B")}, crash=False))
    assert done["kind"] == "done"
    assert done["result"]["structuredContent"]["answers"] == ["A", "B"]
    assert child_counts(tmp_path)["first"] == 1
    assert child_counts(tmp_path)["third"] == 1


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("case", ["parallel", "send", "failed", "outer", "inner"])
def test_graph_version_holds_before_reading_changed_topology(tmp_path, log, backend, case):
    """All five additional #81 graphs, including the inner rename that can still publish."""
    memory = InMemorySaver()
    broken = True

    def build(changed):
        target = "renamed" if changed else "review"

        def draft(state):
            log.add("draft")
            return {}

        def review(state):
            log.add("review")
            if case in {"parallel", "send"}:
                ask_user(form())
            elif broken:
                raise RuntimeError("example node failure")
            log.add("approved")
            return {}

        def publish(state):
            log.add("publish")
            return {"who": "published"}

        if case in {"inner", "outer"}:
            inner = linear((target if case == "inner" else "review", review))
            return linear(("draft", draft), (target if case == "outer" else "outer", inner.compile()),
                          ("publish", publish))
        graph = StateGraph(Free)
        graph.add_node("draft", draft)
        graph.add_node(target, review)
        graph.add_node("publish", publish)
        graph.add_edge(START, "draft")
        if case == "send":
            graph.add_conditional_edges("draft", lambda state: [Send(target, state)], [target])
        else:
            graph.add_edge("draft", target)
        if case == "parallel":
            graph.add_node("second", lambda state: {"greeting": ask_user(form()).content["name"]})
            graph.add_edge("draft", "second")
            graph.add_edge([target, "second"], "publish")
        else:
            graph.add_edge(target, "publish")
        graph.add_edge("publish", END)
        return graph

    @asynccontextmanager
    async def open_runner(version, changed=False):
        # The same tests run against main and reach the original false success there.
        supported = "graph_version" in inspect.signature(GraphRunner).parameters
        options = {"graph_version": version} if supported else {}
        if backend == "sqlite":
            async with runner_on(tmp_path / "graph.db", build(changed), **options) as runner:
                yield runner
        else:
            yield GraphRunner(build(changed), memory, name="g", **options)

    async def main():
        nonlocal broken
        answers = {}
        async with open_runner("v1") as original:
            if case in {"parallel", "send"}:
                paused = await original.advance("run", {"who": "example"}, {})
                answers = {key: accept("yes") for key in paused.requests}
                assert len(answers) == (2 if case == "parallel" else 1)
            else:
                with pytest.raises(RuntimeError, match="example node failure"):
                    await original.advance("run", {"who": "example"}, {})
        before = log.counts()
        broken = False
        async with open_runner("v2", changed=True) as incompatible:
            try:
                result = await incompatible.advance("run", {}, answers)
            except RuntimeError as exc:
                assert "graph version" in str(exc)
            else:
                assert not isinstance(result, Completed) or result.result["isError"], "false success"
                pytest.fail("expected a graph version hold")
        assert log.counts() == before
        async with open_runner("v1") as restored:
            assert structured(await restored.advance("run", {}, answers))["who"] == "published"
            assert structured(await restored.advance("run", {}, {}))["who"] == "published"
        async with open_runner("v2", changed=True) as deployed:
            with pytest.raises(graph_module.GraphVersionHold):
                await deployed.advance("run", {}, {})
        assert log.counts()["draft"] == log.counts()["publish"] == log.counts()["approved"] == 1

    anyio.run(main)


@pytest.mark.parametrize("original,current", [("v1", "v2"), ("v1", None)])
def test_versioned_conditional_end_requires_original_version(tmp_path, log, original, current):
    graph = StateGraph(Free)

    def draft(state):
        log.add("draft")
        return state

    def publish(state):
        log.add("publish")
        return state

    graph.add_node("draft", draft)
    graph.add_node("publish", publish)
    graph.add_edge(START, "draft")
    graph.add_conditional_edges("draft", lambda state: END if state["who"] == "stop" else "publish")
    graph.add_edge("publish", END)

    async def main():
        async with runner_on(tmp_path / "g.db", graph, graph_version=original) as first:
            done = await first.advance("run", {"who": "stop"}, {})
        async with runner_on(tmp_path / "g.db", graph, graph_version=current) as restarted:
            with pytest.raises(graph_module.GraphVersionHold):
                await restarted.advance("run", {}, {})
        async with runner_on(tmp_path / "g.db", graph, graph_version=original) as restored:
            assert await restored.advance("run", {}, {}) == done
        assert structured(done) == {"who": "stop"} and log.counts() == {"draft": 1}

    anyio.run(main)

@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_exact_graph_version_and_removal(tmp_path, log, backend):
    memory = InMemorySaver()

    @asynccontextmanager
    async def registered(version):
        if backend == "memory":
            yield GraphRunner(build_ask(log), memory, name="g", graph_version=version)
        else:
            async with runner_on(tmp_path / "g.db", build_ask(log), graph_version=version) as runner:
                yield runner

    async def main():
        version = "v\x00é😀"
        async with registered(version) as first:
            paused = await first.advance("run", {}, {})
        answers = {sole(paused): accept("yes")}
        before = log.counts()
        for mismatch in (None, version.replace("\x00", ""), "v\x00e\u0301😀"):
            async with registered(mismatch) as other:
                with pytest.raises(RuntimeError, match="graph version"):
                    await other.advance("run", {}, answers)
            assert log.counts() == before
        async with registered(version) as original:
            assert isinstance(await original.advance("run", {}, answers), Completed)
        async with registered("v2") as other:
            with pytest.raises(graph_module.GraphVersionHold):
                await other.advance("run", {}, {})
        assert log.counts()["finish"] == 1

    anyio.run(main)


def legacy_review_graph(scheduled, events):
    field = "branch:to:review" if scheduled else "branch:to:label"
    state = TypedDict("LegacyState", {field: str | None, "finished": bool}, total=False)

    def draft(data):
        events.append("draft")
        return {field: "label" if scheduled else None, "finished": not scheduled}

    def review(data):
        events.append("review")
        return {"finished": True}

    graph = StateGraph(state)
    graph.add_node("draft", draft)
    graph.add_node("review", review)
    graph.add_edge(START, "draft")
    graph.add_edge("draft", END)
    graph.add_edge("review", END)
    return graph


@pytest.mark.parametrize("scheduled", [True, False], ids=["before-review", "completed-null-label"])
@pytest.mark.parametrize("version", [None, "new"])
def test_direct_resume_from_main_database(tmp_path, scheduled, version):
    """main created both checkpoints and supplied the expected result and node trace."""
    fixture = Path(__file__).with_name("fixtures") / "direct-main-95a5ec6.json.gz"
    with gzip.open(fixture, "rt") as file:
        baseline = json.load(file)
    db = tmp_path / "graph.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(baseline["database"])
    name = "scheduled" if scheduled else "completed"
    events = []
    graph = legacy_review_graph(scheduled, events)

    async def main():
        if version is not None:
            # Main never recorded a version for either direct run.
            async with runner_on(db, graph, graph_version=version) as changed:
                with pytest.raises(RuntimeError, match="graph version"):
                    await changed.advance(name, {}, {})
            assert events == []
        async with runner_on(db, graph) as compatible:
            result = await compatible.advance(name, {}, {})
            assert isinstance(result, Completed)
            assert {"result": result.result, "nodes": events} == baseline[name]
            assert await compatible.advance(name, {}, {}) == result
            assert events == baseline[name]["nodes"]

    anyio.run(main)


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("change", ["rename", "remove"])
@pytest.mark.parametrize("stop", ["question", "crash"])
def test_unversioned_checkpoint_holds_before_changed_graph(tmp_path, backend, change, stop):
    memory = InMemorySaver()
    events = []
    crashed = False

    def build(review_name):
        def draft(state):
            events.append("draft")
            return {"who": "draft"}

        def review(state):
            nonlocal crashed
            events.append("review")
            if stop == "question":
                ask_user(form())
            elif not crashed:
                crashed = True
                raise Die()
            return {"who": "reviewed"}

        def publish(state):
            events.append("publish")
            assert state["who"] == "reviewed"
            return {"who": "published"}

        nodes = [("draft", draft)]
        if review_name:
            nodes.append((review_name, review))
        return linear(*nodes, ("publish", publish))

    @asynccontextmanager
    async def deploy(review_name, **options):
        graph = build(review_name)
        if backend == "sqlite":
            async with runner_on(tmp_path / "checkpoint.db", graph, **options) as runner:
                yield runner
        else:
            yield GraphRunner(graph, memory, name="g", **options)

    async def main():
        answers = {}
        async with deploy("review") as original:
            if stop == "question":
                question = await original.advance("run", {}, {})
                answers[sole(question)] = accept("ok")
            else:
                with pytest.raises(Die):
                    await original.advance("run", {}, {})
        supports_version = "graph_version" in inspect.signature(GraphRunner).parameters
        options = {"graph_version": "v2"} if supports_version else {}
        async with deploy("renamed" if change == "rename" else None, **options) as changed:
            try:
                result = await changed.advance("run", {}, answers)
            except RuntimeError as exc:
                assert "graph version" in str(exc)
            else:
                pytest.fail(f"expected a hold, got {result!r}")
        assert events == ["draft", "review"]
        async with deploy("review") as restored:
            done = await restored.advance("run", {}, answers)
        assert structured(done)["who"] == "published"
        assert events == ["draft", "review", "review", "publish"]

    anyio.run(main)


@pytest.fixture(params=["memory", "sqlite"])
def deploy_graph(tmp_path, request):
    memory = InMemorySaver()

    @asynccontextmanager
    async def deploy(graph, **options):
        if request.param == "memory":
            yield GraphRunner(graph, memory, name="g", **options)
        else:
            async with runner_on(tmp_path / "graph.db", graph, **options) as runner:
                yield runner

    return deploy


@pytest.mark.parametrize("key,value", [("answer", "done"), ("join::review", set())])
def test_first_version_holds_completed_direct_run(deploy_graph, key, value, monkeypatch):
    state = TypedDict("LegacyState", {key: object})
    calls = []

    def draft(data):
        calls.append("draft")
        return {key: value}

    graph = linear(("draft", draft), state=state)

    async def main():
        async with deploy_graph(graph) as original:
            done = await original.advance("run", {}, {})
            assert structured(done) == {key: [] if isinstance(value, set) else value}
        async with deploy_graph(graph, graph_version="v2") as changed:
            def unexpected_read(*args, **kwargs):
                pytest.fail("the new graph inspected an unversioned checkpoint")

            monkeypatch.setattr(changed._graph, "aget_state", unexpected_read)
            with pytest.raises(graph_module.GraphVersionHold):
                await changed.advance("run", {}, {})
        async with deploy_graph(graph) as restored:
            assert await restored.advance("run", {}, {}) == done
        assert calls == ["draft"]

    anyio.run(main)


@pytest.mark.parametrize("original_version", [None, "v1"])
@pytest.mark.parametrize("new_node", ["renamed", None], ids=["rename", "remove"])
def test_version_holds_interrupted_empty_join(deploy_graph, original_version, new_node):
    async def main():
        entries = []
        entered = anyio.Event()

        async def review(state):
            entries.append("review")
            if len(entries) == 1:
                entered.set()
                await anyio.sleep_forever()
            raise Die("original review resumed")

        def build(name):
            graph = StateGraph(Free)
            graph.add_node("draft", lambda state: {})
            graph.add_edge(START, "draft")
            graph.add_edge("draft", END)
            if name is not None:
                graph.add_node(name, review)
                graph.add_edge([], name)
                graph.add_edge(name, END)
            return graph

        options = {"graph_version": original_version} if original_version is not None else {}
        async with deploy_graph(build("review"), **options) as original, anyio.create_task_group() as group:
            group.start_soon(original.advance, "run", {"who": "waiting"}, {})
            with anyio.fail_after(5):
                await entered.wait()
            group.cancel_scope.cancel()
        async with deploy_graph(build(new_node), graph_version="v2") as changed:
            with pytest.raises(graph_module.GraphVersionHold):
                await changed.advance("run", {}, {})
        assert entries == ["review"]
        async with deploy_graph(build("review"), **options) as restored:
            with pytest.raises(Die, match="original review resumed"):
                await restored.advance("run", {}, {})
        assert entries == ["review", "review"]

    anyio.run(main)


def test_version_hold_before_and_after_original_result_is_ready(deploy_graph):
    calls = []

    def finish(state):
        calls.append("finish")
        return {"who": "done"}

    def broken_result(output):
        raise ValueError("result unavailable")

    graph = linear(("finish", finish))

    async def main():
        async with deploy_graph(graph, graph_version="v1", to_result=broken_result) as first:
            with pytest.raises(ValueError, match="result unavailable"):
                await first.advance("run", {}, {})
        async with deploy_graph(graph, graph_version="v2") as other:
            with pytest.raises(graph_module.GraphVersionHold):
                await other.advance("run", {}, {})
        async with deploy_graph(graph, graph_version="v1") as restored:
            assert structured(await restored.advance("run", {}, {})) == {"who": "done"}
        async with deploy_graph(graph, graph_version="v2") as other:
            with pytest.raises(graph_module.GraphVersionHold):
                await other.advance("run", {}, {})
        assert calls == ["finish"]

    anyio.run(main)


@pytest.mark.parametrize("declined", [True, False], ids=["error", "success"])
@pytest.mark.parametrize("current", ["v2", None], ids=["changed", "removed"])
def test_reading_direct_result_requires_original_version(deploy_graph, declined, current):
    class Publication(TypedDict):
        published: bool

    class Decision(Publication):
        declined: bool

    calls = []

    def finish(state):
        calls.append("finish")
        return {"declined": declined, "published": False}

    def as_result(output):
        calls.append("convert")
        return {"content": [], "isError": output.get("declined", False), "structuredContent": output}

    original = linear(("finish", finish), state=Decision)
    changed = linear(("publish", finish), state=Publication)

    async def main():
        async with deploy_graph(original, graph_version="v1", to_result=as_result) as runner:
            done = await runner.advance("run", {}, {})
            assert done.result["isError"] is declined
        async with deploy_graph(changed, graph_version=current, to_result=as_result) as runner:
            with pytest.raises(graph_module.GraphVersionHold):
                await runner.advance("run", {}, {})
        assert calls == ["finish", "convert"]
        async with deploy_graph(original, graph_version="v1", to_result=as_result) as runner:
            assert await runner.advance("run", {}, {}) == done
        assert calls == ["finish", "convert", "convert"]

    anyio.run(main)
