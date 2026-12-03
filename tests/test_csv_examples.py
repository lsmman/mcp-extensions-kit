"""Keep the runnable CSV example and both README snippets in sync."""

import ast
import csv
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = [
    ("README.md", "{rows} rows."),
    ("README.ko.md", "{rows} rows."),
    ("examples/demo_server.py", "The file has {rows} data rows."),
]


@pytest.fixture(params=EXAMPLES, ids=[path for path, _ in EXAMPLES])
def csv_example(request):
    path, message = request.param
    source = (ROOT / path).read_text(encoding="utf-8")
    if path.endswith(".md"):
        source = next(block for block in source.split("```python")[1:] if '"summarize_csv"' in block)
        source = source.split("```")[0]

    # Execute the example tool without starting a server or registering the other tools.
    tree = ast.parse(source, filename=path)
    tree.body = [
        node for node in tree.body
        if isinstance(node, ast.Import)
        or (isinstance(node, ast.ImportFrom) and node.module != "mcp_extensions_kit")
        or (isinstance(node, ast.AsyncFunctionDef) and node.name == "summarize_csv")
    ]
    namespace = {
        "server": SimpleNamespace(tool=lambda *args, **kwargs: lambda fn: fn),
        "FileSpec": lambda *args, **kwargs: None,
        "ToolCall": SimpleNamespace,
        "ToolOutput": lambda text, files: SimpleNamespace(text=text, files=files),
        "OutputFile": lambda name, mime_type, data: (name, mime_type, data),
    }
    exec(compile(tree, path, "exec"), namespace)
    return namespace["summarize_csv"], message


@pytest.mark.parametrize(
    ("data", "rows"),
    [
        (b"", 0),
        (b"id,note\n", 0),
        (b'id,note\r\n1,"first line\r\nsecond line"\r\n', 1),
        (b"id,note\n1,first\n2,second\n", 2),
        (b'id,note\n1,"' + b"x" * (csv.field_size_limit() + 1) + b'\ncontinued"\n', 1),
    ],
    ids=["empty", "header-only", "quoted-newline", "two-records", "large-quoted-field"],
)
def test_csv_example_counts_records(csv_example, data, rows):
    summarize_csv, message = csv_example
    call = SimpleNamespace(files={"file": SimpleNamespace(data=data)})
    field_limit = csv.field_size_limit()

    output = anyio.run(summarize_csv, call)

    assert output.text == message.format(rows=rows)
    assert output.files == [("summary.csv", "text/csv", f"rows,{rows}\n".encode())]
    assert csv.field_size_limit() == field_limit


def test_csv_example_restores_field_limit_on_error(csv_example, monkeypatch):
    summarize_csv, _ = csv_example
    field_limit = csv.field_size_limit()
    data = b"x" * (field_limit + 1)
    call = SimpleNamespace(files={"file": SimpleNamespace(data=data)})

    def fail_during_parsing(source):
        assert csv.field_size_limit() == len(data)
        raise csv.Error("test parsing error")

    monkeypatch.setattr(csv, "reader", fail_during_parsing)
    with pytest.raises(csv.Error, match="test parsing error"):
        anyio.run(summarize_csv, call)

    assert csv.field_size_limit() == field_limit
