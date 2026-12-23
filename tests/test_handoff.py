import json
import os
from pathlib import PureWindowsPath

import pytest

from switchyard import cli, handoff
from test_signins import clis, sign_in  # noqa: F401

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the stand-in CLI is a shebang script")


def lines(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + '\n{"half written')
    return path


def claude_log(home, folder, *said, name="a"):
    return lines(home / "projects/x" / f"{name}.jsonl", {"type": "queue-operation"}, *(
        {"type": role, "cwd": str(folder), "message": {"role": role, "content": content}, **extra}
        for role, content, extra in said))


def codex_log(home, folder, *payloads):
    return lines(home / "sessions/2026/12/23/r.jsonl", {"type": "session_meta", "payload": {"cwd": str(folder)}},
                 *({"type": "response_item", "payload": p} for p in payloads))


def test_reads_claude_and_codex_sessions(tmp_path):
    c = claude_log(tmp_path / "c", tmp_path,
                   ("user", "<system-reminder>hidden</system-reminder>", {}), ("user", "fix the bug", {}),
                   ("assistant", [{"type": "thinking", "thinking": "secret"}, {"type": "text", "text": "on it"},
                                  {"type": "tool_use", "name": "Edit", "input": {"file": "a.py"}}], {}),
                   ("user", [{"type": "tool_result", "content": "big output"}], {}),
                   ("assistant", "from a subagent", {"isSidechain": True}))
    assert handoff.conversation(c) == [("user", "fix the bug"), ("assistant", "on it"),
                                       ("tool", 'Edit: {"file": "a.py"}')]
    x = codex_log(tmp_path / "x", tmp_path,
                  {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "rules"}]},
                  {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "add a test"}]},
                  {"type": "reasoning", "encrypted_content": "zzz"},
                  {"type": "function_call", "name": "shell", "arguments": '{"cmd": "ls"}'},
                  {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]})
    assert handoff.conversation(x) == [("user", "add a test"), ("tool", 'shell: {"cmd": "ls"}'), ("assistant", "done")]


def test_read_rule_on_windows_paths():
    assert handoff.read_rule(PureWindowsPath("C:\\\\data\\\\handoff.md")) == "Read(//c/data/handoff.md)"


def test_long_sessions_are_cut_and_compacted_ones_start_at_the_summary(tmp_path):
    said = [("user", "THE GOAL", {})] + [("assistant", f"step {i} " + "x" * 2000, {}) for i in range(100)]
    row = {"id": 1, "cli": "claude", "label": "a"}
    text = handoff.render(handoff.Session(row, claude_log(tmp_path / "1", tmp_path, *said), 0), "/p")
    assert "THE GOAL" in text and "step 99 " in text and "step 5 " not in text and "older messages" in text
    assert len(text) < handoff.MAX_CHARS + 6000
    said.append(("user", "SUMMARY", {"isCompactSummary": True}))
    assert handoff.conversation(claude_log(tmp_path / "2", tmp_path, *said)) == [("user", "SUMMARY")]


@pytest.fixture()
def launched(app_env, clis, monkeypatch, tmp_path):  # noqa: F811
    """Two Claude accounts and one ChatGPT account, standing in a project folder."""
    app, client, _ = app_env
    for name, label in (("claude", "personal"), ("claude", "work"), ("chatgpt", "work")):
        sign_in(client, name, label)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("SWITCHYARD_DATA_DIR", str(tmp_path))
    calls = []
    monkeypatch.setattr(cli, "_launch", lambda s, db, signins, row, args: calls.append((row, args)))
    return app.state.signins, project, calls


def test_switch_hands_over_this_folders_latest_session(launched, monkeypatch, capsys):
    signins, project, calls = launched
    old, new, gpt = signins.get("claude", "personal"), signins.get("claude", "work"), signins.get("chatgpt", "work")
    claude_log(signins.home(old), project, ("user", "build the thing", {}))
    other = claude_log(signins.home(old), "/somewhere/else", ("user", "WRONG FOLDER", {}), name="b")
    os.utime(other, (4e9, 4e9))
    cli.main(["switch", "claude", "work"])
    row, args = calls[-1]
    assert row["id"] == new["id"] and args[1:] == ["--allowedTools", f"Read(/{signins.handoff_dir(new)}/handoff.md)"]
    text = (signins.handoff_dir(new) / "handoff.md").read_text()
    assert "build the thing" in text and "WRONG FOLDER" not in text
    assert str(signins.handoff_dir(new) / "handoff.md") in args[0]

    monkeypatch.setattr("builtins.input", lambda _: "1")  # the menu lists chatgpt first
    cli.main(["switch"])
    assert calls[-1][0]["id"] == gpt["id"] and len(calls[-1][1]) == 1
    assert "last used in this folder" in capsys.readouterr().out


def test_switch_does_nothing_without_a_valid_pick(launched, monkeypatch):
    signins, project, calls = launched
    claude_log(signins.home(signins.get("claude", "work")), project, ("user", "hi", {}))
    for answer in ("", "9", "nope"):
        monkeypatch.setattr("builtins.input", lambda _, a=answer: a)
        with pytest.raises(SystemExit):
            cli.main(["switch"])
    with pytest.raises(SystemExit):
        cli.main(["switch", "claude", "work"])  # already the current one
    assert calls == []
