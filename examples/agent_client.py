"""Preview an article outline and approve or decline it over MCP.

Run examples/demo_server.py first, then this client with a topic and
--decision approve or --decision decline. Only a preview is produced.
"""

import argparse
import json
import time

import httpx
from demo_client import BASE, call, rpc


def wait_for_task(http, task_id, timeout=10):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out waiting for task")
        result = rpc(http, "tasks/get", {"taskId": task_id}, name=task_id)
        status = result.get("status") if isinstance(result, dict) else None
        if not isinstance(status, str):
            raise ValueError("missing or invalid status")
        if status != "working":
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out waiting for task")
        time.sleep(min(0.2, remaining))


def review_task(http, task_id, state, approved):
    input_requests = state.get("inputRequests", {})
    if len(input_requests) != 1:
        raise ValueError("Expected exactly one input request")
    question_id = next(iter(input_requests))
    if approved:
        response = {"action": "accept", "content": {"confirm": True}}
    else:
        response = {"action": "decline"}
    return rpc(
        http, "tasks/update", {"taskId": task_id, "inputResponses": {question_id: response}}, name=task_id
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("topic")
    parser.add_argument("--decision", required=True, choices=("approve", "decline"))
    args = parser.parse_args()
    with httpx.Client(base_url=BASE, timeout=3, trust_env=False) as http:
        task = call(http, "plan_article", {"topic": args.topic})
        task_id = task["taskId"]
        state = wait_for_task(http, task_id)
        if state["status"] != "input_required":
            raise RuntimeError("Task did not request an explicit decision")
        review_task(http, task_id, state, args.decision == "approve")
        state = wait_for_task(http, task_id)
        if state["status"] != "completed" or state["result"].get("isError"):
            raise RuntimeError("Task did not complete successfully")
        print(json.dumps(state["result"]["structuredContent"]))


if __name__ == "__main__":
    main()
