"""Deterministic subprocess fixture for Pi's stdio protocol, with file-based test gates."""
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path


def emit(kind, **data):
    print(json.dumps({"type": kind, **data}), flush=True)


def wait_for(gate):
    while not (root / gate).exists():
        time.sleep(0.01)


def assistant(text, **fields):
    emit("message_end", message={"role": "assistant", "content": [{"type": "text", "text": text}], **fields})


args = sys.argv[1:]
cwd = Path.cwd()
root = cwd.parent
assert cwd == root / "Project"
config = Path(os.environ["PI_CODING_AGENT_DIR"])
assert config == root / "selected-pi-agent"
if args == ["--mode", "rpc"]:
    path = config / "sessions" / cwd.name / f"{uuid.uuid4()}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
else:
    assert args[:3] == ["--mode", "rpc", "--session"] and len(args) == 4
    path = Path(args[3])
    assert path.is_file()
model = {"provider": "fixture", "id": "default"}
thinking_level = "low"
history = []
name = None
if path.is_file():
    header, *history = path.read_text().splitlines()
    saved = json.loads(header)
    model = saved["model"]
    thinking_level = saved["thinkingLevel"]
    name = saved.get("name")
with (root / "launches").open("a") as log:
    log.write(f"{os.getpid()}\n")
with (root / "launch-args").open("a") as log:
    log.write(json.dumps(args) + "\n")


def respond(request, **data):
    emit("response", id=request["id"], command=request["type"], success=True, data=data)


def reject(request, error):
    emit("response", id=request["id"], command=request["type"], success=False, error=error)


def interaction(method):
    emit("extension_ui_request", id="ui", method=method, title="Allow command?")


if (root / "startup-approval").is_file():
    interaction("select")
bound_path = path
pending_steer = None
steer_target_text = None
question_prompt = None
question_id = None
question_abort = None
for line in sys.stdin:
    request = json.loads(line)
    with (root / "commands").open("a") as log:
        log.write(json.dumps(request) + "\n")
    missing_reply = root / f"drop-{request['type']}"
    if missing_reply.exists():
        missing_reply.with_suffix(".received").touch()
        continue
    match request["type"]:
        case "get_state":
            respond(
                request, sessionFile=str(bound_path), isStreaming=False, isCompacting=False, pendingMessageCount=0,
                model=model, thinkingLevel=thinking_level,
            )
        case "set_model":
            if request["provider"] != "fixture" or request["modelId"] not in {"chosen", "limited", "mismatch"}:
                reject(request, "Synthetic model not found")
                continue
            selected = {"provider": request["provider"], "id": request["modelId"]}
            if selected["id"] != "mismatch":
                model = selected
            respond(request, **selected)
        case "set_thinking_level":
            level = request["level"]
            if level == "max":
                reject(request, "Synthetic thinking level not supported")
                continue
            thinking_level = "medium" if model["id"] == "limited" and level == "xhigh" else level
            respond(request)
        case "set_session_name":
            name = request["name"]
            respond(request)
        case "prompt":
            message = request["message"]
            if message in {"questions", "cancel question", "expire question", "deadline question"}:
                question_prompt = request
                question_id = "selection" if message == "questions" else "input"
                if message == "questions":
                    emit("extension_ui_request", id=question_id, method="select", title="Pick one", options=["A", "B"])
                else:
                    respond(request, disposition="started")
                    fields = {"timeout": 400} if message == "expire question" else {}
                    emit("extension_ui_request", id=question_id, method="input", title="Enter text", **fields)
                    if message == "expire question":
                        time.sleep(0.45)
                        (root / "native-question-expired").touch()
                        wait_for("finish-expired-question")
                        assistant("native timeout", stopReason="stop")
                        emit("agent_end")
                        emit("agent_settled", aborted=False)
                        question_id = None
                continue
            if message in {"handled", "handled error", "handled rebind"}:
                emit("extension_ui_request", id="info", method="setStatus", statusText="Native status")
                if message == "handled error":
                    emit("extension_error", error="Synthetic command failure")
                if message == "handled rebind":
                    bound_path = path.with_name("different-session.jsonl")
                respond(request, disposition="handled")
                continue
            respond(request, disposition="started")
            if message == "invalid":
                print("not JSON", flush=True)
                break
            if message == "approval":
                interaction("confirm")
                continue
            if message == "unknown interaction":
                interaction("futurePermission")
                continue
            if message == "provider error":
                assistant("", stopReason="error", errorMessage="Synthetic provider failure")
                emit("agent_end")
                emit("agent_settled", aborted=False)
                continue
            emit("message_update", assistantMessageEvent={"type": "text_delta", "delta": "fixture progress"})
            text = None
            if message == "edit and test":
                emit("extension_ui_request", id="info", method="notify", message="Starting work")
                target = Path("sample.py")
                for tool in ("read", "edit", "bash"):
                    emit("tool_execution_start", toolName=tool)
                    if tool == "read":
                        observed = target.read_text()
                    elif tool == "edit":
                        assert observed == "VALUE = 1\n"
                        target.write_text(observed.replace("1", "2"))
                    else:
                        result = subprocess.run(
                            [sys.executable, "-B", "-m", "unittest", "-q", "test_sample"],
                            check=True, capture_output=True, text=True,
                        )
                        assert "Ran 1 test" in result.stderr
                    emit("tool_execution_end", toolName=tool, isError=False)
                text = "read VALUE = 1; changed VALUE = 2; focused test passed"
            elif message == "verify edit":
                assert history == ["edit and test"]
                text = Path("sample.py").read_text().strip()
            history.append(message)
            header = json.dumps({
                "type": "session", "id": path.stem, "cwd": str(cwd), "model": model,
                "thinkingLevel": thinking_level, "name": name,
            })
            path.write_text("\n".join([header, *history]) + "\n")
            if message in {"cancel", "timeout"}:
                continue
            if message == "long result":
                text = "x" * 200_000 + "fixture end"
            if text is None:
                text = f"{os.getpid()}:" + "|".join(history)
            if message == "steer target":
                steer_target_text = text
                emit("tool_execution_start", toolName="read")
                continue
            assistant(text, stopReason="stop")
            emit("agent_end")
            if message in {"first", "deadline resume"}:
                (root / "agent-ended").touch()
                wait_for("finish-first")
            emit("agent_settled", aborted=False)
        case "steer":
            assert steer_target_text is not None
            match request["message"]:
                case "queue first":
                    pending_steer = request
                    respond({**request, "id": request["id"] + "-unrelated"}, disposition="handled")
                    (root / "first-steer-received").touch()
                case "handle second":
                    assert pending_steer is not None
                    respond(request, disposition="handled")
                    respond(pending_steer, disposition="queued")
                    pending_steer = None
                    wait_for("finish-steered")
                    emit("tool_execution_end", toolName="read", isError=False)
                    assistant(steer_target_text, stopReason="stop")
                    emit("agent_end")
                    emit("agent_settled", aborted=False)
                    steer_target_text = None
                case "reject steer":
                    reject(request, "Synthetic steer rejection")
                case "malformed steer":
                    respond(request, disposition="invalid")
                case "hold for abort":
                    pending_steer = request
                    (root / "first-steer-received").touch()
                case "settle before receipt":
                    emit("tool_execution_end", toolName="read", isError=False)
                    assistant(steer_target_text, stopReason="stop")
                    emit("agent_end")
                    emit("agent_settled", aborted=False)
                    respond(request, disposition="queued")
                    steer_target_text = None
                case _:
                    raise AssertionError(request)
        case "abort":
            if question_id is not None:
                question_abort = request
                (root / "abort-received").touch()
                continue  # Like an extension whose dialog does not observe the abort signal.
            if pending_steer is not None:
                (root / "abort-received").touch()
                wait_for("release-late-steer")
                respond(pending_steer, disposition="queued")
                pending_steer = None
            respond(request)
            (root / "abort-received").touch()
            (root / "abort-acknowledged").touch()
            wait_for("finish-abort")
            emit("agent_end")
            emit("agent_settled", aborted=True)
        case "extension_ui_response":
            assert request["id"] == question_id
            if question_abort is not None:
                assert request == {"type": "extension_ui_response", "id": question_id, "cancelled": True}
                respond(question_abort)
                emit("agent_end")
                emit("agent_settled", aborted=True)
                question_id = None
            elif question_prompt["message"] == "questions":
                if question_id == "selection":
                    assert request == {"type": "extension_ui_response", "id": question_id, "value": "B"}
                    respond(question_prompt, disposition="started")
                    question_id = "confirmation"
                    emit("extension_ui_request", id=question_id, method="confirm", title="Confirm", message="Proceed?")
                elif question_id == "confirmation":
                    assert request == {"type": "extension_ui_response", "id": question_id, "confirmed": False}
                    question_id = "input"
                    emit("extension_ui_request", id=question_id, method="input", title="Enter text", placeholder="Example")
                else:
                    assert request == {"type": "extension_ui_response", "id": question_id, "value": "你好"}
                    assistant(f"{os.getpid()}:answered in original prompt", stopReason="stop")
                    emit("agent_end")
                    emit("agent_settled", aborted=False)
                    question_id = None
            else:
                raise AssertionError(request)
        case _:
            raise AssertionError(request)

with (root / "exits").open("a") as log:
    log.write(f"{os.getpid()}\n")
