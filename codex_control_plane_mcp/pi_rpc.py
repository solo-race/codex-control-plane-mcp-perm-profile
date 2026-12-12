from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class PiRpcError(Exception):
    pass


_STEER_REQUEST_PREFIX = "plane-steer:"
_RPC_TIMEOUT_SECONDS = 300


@dataclass(slots=True)
class PiSteerReceipt:
    status: str
    error: str | None = None


@dataclass(slots=True)
class PiTurnResult:
    status: str
    text: str = ""
    error: str | None = None
    settled: bool = False


@dataclass(slots=True)
class PiQuestion:
    interaction_id: str
    request_id: str
    method: str
    title: str
    message: str | None
    options: list[str]
    placeholder: str | None
    timeout_ms: int | float | None

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> PiQuestion:
        request_id, method, title = record.get("id"), record["method"], record.get("title")
        options = record.get("options") if method == "select" else []
        message = record.get("message") if method == "confirm" else None
        placeholder = record.get("placeholder") if method == "input" else None
        timeout_ms = record.get("timeout")
        if (
            not isinstance(request_id, str) or not request_id
            or not isinstance(title, str)
            or not isinstance(options, list) or not all(isinstance(option, str) for option in options)
            or (method == "confirm" and not isinstance(message, str))
            or (placeholder is not None and not isinstance(placeholder, str))
            or (timeout_ms is not None and (type(timeout_ms) not in (int, float) or not 0 <= timeout_ms <= 2**31 - 1))
        ):
            raise PiRpcError(f"Pi RPC sent an invalid {method} request.")
        return cls("int_" + uuid.uuid4().hex, request_id, method, title, message, options, placeholder, timeout_ms)


@dataclass(slots=True)
class _Session:
    process: asyncio.subprocess.Process | None = None
    operation_id: str | None = None
    accepted: bool = False
    settled: bool = False
    cancel_requested: bool = False
    abort_pending: bool = False
    rpc_deadline: asyncio.Timeout | None = None
    turn_deadline: asyncio.Timeout | None = None
    prompt_active: bool = False
    ack_time_remaining: float | None = None
    on_question: Callable[[PiQuestion], None] | None = None
    on_question_closed: Callable[[str, str], None] | None = None
    questions: dict[str, tuple[PiQuestion, asyncio.TimerHandle | None]] = field(default_factory=dict)
    pending_steers: dict[str, asyncio.Future[PiSteerReceipt]] = field(default_factory=dict)

    def send(self, command: str, request_id: str, **params: Any) -> None:
        assert self.process is not None and self.process.stdin is not None
        request = {"type": command, "id": request_id, **params}
        self.process.stdin.write((json.dumps(request, ensure_ascii=False) + "\n").encode())

    async def read(self) -> dict[str, Any]:
        assert self.process is not None and self.process.stdout is not None
        while True:
            try:
                line = await self.process.stdout.readline()
                if not line:
                    raise PiRpcError("Pi RPC closed its output before the expected response.")
                record = json.loads(line)
            except ValueError as exc:
                raise PiRpcError("Pi RPC sent invalid or oversized JSONL.") from exc
            if isinstance(record, dict):
                request_id = record.get("id")
                if isinstance(request_id, str) and request_id.startswith(_STEER_REQUEST_PREFIX):
                    receipt = self.pending_steers.pop(request_id, None)
                    if receipt is not None and not receipt.done():
                        receipt.set_result(_steer_receipt(record))
                    continue
                if record.get("type") == "response" and record.get("command") == "steer":
                    continue  # An uncorrelated receipt proves nothing.
            if not isinstance(record, dict) or not isinstance(record.get("type"), str):
                raise PiRpcError("Pi RPC sent an invalid record.")
            if record["type"] != "extension_ui_request":
                return record
            method = record.get("method")
            if method in ("notify", "setStatus", "setWidget", "setTitle", "set_editor_text"):
                continue
            if method in ("select", "confirm", "input") and self.prompt_active and not self.settled and self.on_question:
                question = PiQuestion.from_record(record)
                if self.cancel_requested:
                    if not self.accepted:
                        raise PiRpcError("Pi prompt was cancelled while waiting for input.")
                    self.send("extension_ui_response", question.request_id, cancelled=True)
                else:
                    self.open_question(question)
                continue
            kind = method if method in ("select", "confirm", "input", "editor") else "unsupported request"
            raise PiRpcError(f"Pi interaction blocked ({kind}): this host cannot relay the request; no response was sent.")

    def open_question(self, question: PiQuestion) -> None:
        assert self.on_question is not None
        loop = asyncio.get_running_loop()
        if any(pending.request_id == question.request_id for pending, _ in self.questions.values()):
            raise PiRpcError("Pi RPC reused a pending extension UI request id.")
        if not self.accepted and self.rpc_deadline is not None and (when := self.rpc_deadline.when()) is not None:
            # An extension command can ask before acknowledging the prompt.
            self.ack_time_remaining = max(0, when - loop.time())
            self.rpc_deadline.reschedule(None)
        timer = None
        if question.timeout_ms:
            timer = loop.call_later(question.timeout_ms / 1000, self.close_question, question.interaction_id, "expired")
        self.questions[question.interaction_id] = question, timer
        self.on_question(question)

    def close_question(self, interaction_id: str, status: str | None = None) -> None:
        _, timer = self.questions.pop(interaction_id)
        if timer is not None:
            timer.cancel()
        if not self.questions and self.ack_time_remaining is not None:
            if self.rpc_deadline is not None and not self.accepted:
                self.rpc_deadline.reschedule(asyncio.get_running_loop().time() + self.ack_time_remaining)
            self.ack_time_remaining = None
        if status is not None and self.on_question_closed is not None:
            self.on_question_closed(interaction_id, status)

    def finish_questions(self) -> None:
        for interaction_id in list(self.questions):
            self.close_question(interaction_id, "failed")

    async def request(self, command: str, **params: Any) -> dict[str, Any]:
        self.send(command, command, **params)
        while True:
            record = await self.read()
            if record["type"] == "extension_error":
                raise PiRpcError(_extension_error(record))
            if record["type"] == "response":
                return _response_data(record, command=command, request_id=command)

    async def check_idle(self, path: Path | None) -> dict[str, Any]:
        state = await self.request("get_state")
        session_file = state.get("sessionFile")
        if (
            not isinstance(session_file, str)
            or not Path(session_file).is_absolute()
            or (path is not None and session_file != str(path))
            or state.get("isStreaming") is not False
            or state.get("isCompacting") is not False
            or state.get("pendingMessageCount") != 0
        ):
            raise PiRpcError("Pi RPC is not bound to the requested idle session.")
        return state

    async def select(
        self, path: Path, state: dict[str, Any], *,
        provider: str | None, model_id: str | None, thinking_level: str | None,
    ) -> dict[str, str]:
        if provider is not None:
            await self.request("set_model", provider=provider, modelId=model_id)
        if thinking_level is not None:
            await self.request("set_thinking_level", level=thinking_level)
        if provider is not None or thinking_level is not None:
            # Pi acknowledges thinking changes even when it clamps the level.
            state = await self.check_idle(path)
        model = state.get("model")
        selection = {}
        if isinstance(model, dict):
            if isinstance(model.get("provider"), str) and isinstance(model.get("id"), str):
                selection.update(provider=model["provider"], modelId=model["id"])
        level = state.get("thinkingLevel")
        if isinstance(level, str):
            selection["thinkingLevel"] = level
        if provider is not None and (selection.get("provider"), selection.get("modelId")) != (provider, model_id):
            raise PiRpcError("Pi RPC state did not confirm the requested provider/model.")
        if thinking_level is not None and level != thinking_level:
            raise PiRpcError(f"Pi RPC did not apply the requested thinking level {thinking_level}.")
        return selection

    def request_abort(self) -> None:
        self.cancel_requested = True
        if not self.accepted and self.questions:
            # A preflight extension can be blocked in a dialog. Close the
            # process rather than let a synthetic answer continue the prompt.
            self.prompt_active = False
            self.finish_questions()
            assert self.process is not None
            with suppress(ProcessLookupError):
                self.process.terminate()
        if self.accepted and not self.abort_pending:
            if self.rpc_deadline is not None and self.rpc_deadline.when() is None:
                self.rpc_deadline.reschedule(asyncio.get_running_loop().time() + _RPC_TIMEOUT_SECONDS)
            self.abort_pending = True
            try:
                self.send("abort", f"{self.operation_id}:abort")
                for question, _ in self.questions.values():
                    self.send("extension_ui_response", question.request_id, cancelled=True)
            finally:
                self.finish_questions()

    def finish_steers(self, reason: str) -> None:
        for receipt in self.pending_steers.values():
            if not receipt.done():
                receipt.set_result(PiSteerReceipt("unknown", reason))
        self.pending_steers.clear()

    async def close(self) -> None:
        if self.process is None:
            return
        process = self.process
        assert process.stdin is not None and process.stdout is not None
        process.stdin.close()

        # Drain the pipe so an oversized or buffered record cannot block reap.
        async def reap() -> None:
            while await process.stdout.read(65_536):
                pass
            await process.wait()

        # EOF asks a ready Pi process to dispose its runtime. SIGTERM also lets
        # Pi clean up native tools; a hard kill is only for an unresponsive child.
        for stop in (None, process.terminate):
            if stop is not None:
                with suppress(ProcessLookupError):
                    stop()
            try:
                async with asyncio.timeout(1):
                    await reap()
                return
            except TimeoutError:
                pass
        with suppress(ProcessLookupError):
            process.kill()
        await reap()


def _extension_error(record: dict[str, Any]) -> str:
    detail = record.get("error")
    return f"Pi extension failed: {detail[:500]}" if isinstance(detail, str) and detail else "Pi extension failed."


def _has_bound_session_file(path: Path, cwd: Path) -> bool:
    try:
        with path.open("rb") as file:
            header = json.loads(file.readline().decode("utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        raise PiRpcError("Pi RPC could not validate the persisted session header.") from exc
    # Pi uses this cwd to construct the native runtime before get_state can be sent.
    if (
        not isinstance(header, dict) or header.get("type") != "session"
        or not isinstance(header.get("id"), str)
        or header.get("cwd") != str(cwd)
    ):
        raise PiRpcError("The persisted Pi session is not bound to the task cwd.")
    return True


def _response_data(record: dict[str, Any], *, command: str, request_id: str) -> dict[str, Any]:
    if record["type"] != "response" or record.get("id") != request_id or record.get("command") != command:
        raise PiRpcError(f"Pi RPC sent an unexpected response to {command}.")
    if record.get("success") is not True:
        detail = record.get("error")
        detail = f": {detail[:500]}" if isinstance(detail, str) and detail else "."
        raise PiRpcError(f"Pi RPC rejected {command}{detail}")
    data = record.get("data")
    return data if isinstance(data, dict) else {}


def _steer_receipt(record: dict[str, Any]) -> PiSteerReceipt:
    if record.get("type") == "response" and record.get("command") == "steer":
        if record.get("success") is False:
            detail = record.get("error")
            return PiSteerReceipt("rejected", detail[:500] if isinstance(detail, str) and detail else "Pi rejected steer.")
        data = record.get("data")
        if record.get("success") is True and isinstance(data, dict) and data.get("disposition") in ("queued", "handled"):
            return PiSteerReceipt(data["disposition"])
    return PiSteerReceipt("unknown", "Pi sent an unrecognized steer receipt; the command was not retried.")


class PiRpcRunner:
    def __init__(self, executable: Path, state_dir: Path, *, capacity: int) -> None:
        self.executable = executable.absolute()
        self.state_dir = state_dir.resolve() / "pi-rpc"
        self.capacity = max(1, capacity)
        self._sessions: dict[str, _Session] = {}

    async def run(
        self,
        *,
        session_id: str,
        operation_id: str,
        cwd: Path,
        resume: bool,
        message: str,
        timeout: int | None,
        on_accepted: Callable[[str, Path], None],
        on_progress: Callable[[str], None],
        on_selection: Callable[[dict[str, str]], None],
        on_question: Callable[[PiQuestion], None] | None = None,
        on_question_closed: Callable[[str, str], None] | None = None,
        saved_session_file: Path | None = None,
        title: str | None = None,
        provider: str | None = None,
        model_id: str | None = None,
        thinking_level: str | None = None,
    ) -> PiTurnResult:
        path = None
        if resume:
            # Old operation rows have no Pi-reported path; reopen their existing
            # file in place. Neither path comes from a client-supplied filename.
            path = saved_session_file or self.state_dir / "sessions" / f"{session_id}.jsonl"
        session = self._sessions.get(session_id)
        if session is not None and session.operation_id is not None:
            raise PiRpcError("Another Pi turn is already active in this session.")
        evicted = None
        if session is None:
            if len(self._sessions) >= self.capacity:
                idle_id = next((key for key, value in self._sessions.items() if value.operation_id is None), None)
                if idle_id is None:
                    raise PiRpcError("All Pi RPC process slots are busy.")
                evicted = self._sessions.pop(idle_id)
            session = self._sessions[session_id] = _Session()
        session.operation_id = operation_id
        session.accepted = session.settled = session.cancel_requested = session.abort_pending = False
        session.on_question, session.on_question_closed = on_question, on_question_closed
        keep = False
        try:
            if evicted is not None:
                await evicted.close()
            async with asyncio.timeout(timeout if timeout is not None else _RPC_TIMEOUT_SECONDS) as deadline:
                # Without a turn budget, bound startup through prompt acknowledgement,
                # then reuse this timer only if the caller requests abort.
                session.rpc_deadline = deadline if timeout is None else None
                session.turn_deadline = deadline if timeout is not None else None
                live = session.process is not None and session.process.returncode is None
                persisted = path is not None and _has_bound_session_file(path, cwd)
                if resume and not persisted and not live:
                    raise PiRpcError("The persisted Pi session is missing; a new session was not started.")
                if not live:
                    await self._start(session, path, cwd)
                state = await session.check_idle(path)
                path = Path(state["sessionFile"])
                if not session.cancel_requested:
                    selection = await session.select(
                        path, state, provider=provider, model_id=model_id, thinking_level=thinking_level,
                    )
                    if selection:
                        on_selection(selection)
                    if not resume and title and not session.cancel_requested:
                        await session.request("set_session_name", name=title)
                if session.cancel_requested:
                    result = PiTurnResult("interrupted")
                else:
                    try:
                        result = await self._turn(session, path, operation_id, message, on_accepted, on_progress)
                    except PiRpcError:
                        if not session.cancel_requested or session.accepted:
                            raise
                        result = PiTurnResult("interrupted")
                # Saved histories must have no Plane writer by the time the
                # operation is terminal. An unsaved native command can still
                # be followed up through the same live Plane process.
                keep = result.status != "interrupted" and not (persisted or path.is_file())
            return result
        finally:
            session.prompt_active = False
            session.rpc_deadline = session.turn_deadline = None
            session.finish_questions()
            session.on_question = session.on_question_closed = None
            session.finish_steers("Pi turn closed before a steer receipt; the command was not retried.")
            if not keep:
                del self._sessions[session_id]
                await session.close()
            else:
                session.operation_id = None

    def answer(
        self, *, session_id: str, operation_id: str, interaction_id: str, response: dict[str, Any],
    ) -> bool:
        session = self._sessions.get(session_id)
        if (
            session is None or session.operation_id != operation_id or not session.prompt_active
            or session.settled or session.cancel_requested or interaction_id not in session.questions
            or session.process is None or session.process.returncode is not None
            or session.process.stdin is None or session.process.stdin.is_closing()
        ):
            return False
        question, timer = session.questions[interaction_id]
        now = asyncio.get_running_loop().time()
        if timer is not None and timer.when() <= now:
            session.close_question(interaction_id, "expired")
            return False
        if session.turn_deadline is not None and session.turn_deadline.when() <= now:
            return False
        session.send("extension_ui_response", question.request_id, **response)
        session.close_question(interaction_id)
        return True

    async def steer(
        self, *, session_id: str, target_operation_id: str, operation_id: str, message: str, timeout: int,
    ) -> PiSteerReceipt:
        session = self._sessions.get(session_id)
        if (
            session is None or session.operation_id != target_operation_id or not session.accepted
            or session.settled or session.cancel_requested
            or session.process is None or session.process.returncode is not None
        ):
            return PiSteerReceipt("not_sent", "The target Pi turn is no longer active in this worker.")
        request_id = f"{_STEER_REQUEST_PREFIX}{operation_id}"
        receipt = asyncio.get_running_loop().create_future()
        session.pending_steers[request_id] = receipt
        try:
            session.send("steer", request_id, message=message)
            async with asyncio.timeout(timeout):
                return await receipt
        except TimeoutError:
            return PiSteerReceipt("unknown", "Pi did not acknowledge steer before the timeout; the command was not retried.")
        except (OSError, RuntimeError):
            return PiSteerReceipt("unknown", "Pi steer could not be confirmed on the RPC connection; the command was not retried.")
        finally:
            session.pending_steers.pop(request_id, None)

    def interrupt(self, operation_id: str) -> bool:
        for session in self._sessions.values():
            if session.operation_id == operation_id:
                session.request_abort()
                return True
        return False

    async def close(self) -> None:
        for session in self._sessions.values():
            await session.close()
        self._sessions.clear()

    async def _start(self, session: _Session, path: Path | None, cwd: Path) -> None:
        args = ["--mode", "rpc"]
        if path is not None:
            args.extend(("--session", str(path)))
        session.process = await asyncio.create_subprocess_exec(
            str(self.executable),
            *args,
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=8 * 1024 * 1024,
        )

    async def _turn(
        self,
        session: _Session,
        path: Path,
        operation_id: str,
        message: str,
        on_accepted: Callable[[str, Path], None],
        on_progress: Callable[[str], None],
    ) -> PiTurnResult:
        assert session.process is not None and session.process.stdin is not None
        session.prompt_active = True
        session.send("prompt", operation_id, message=message)
        await session.process.stdin.drain()
        text = preview = ""
        last_update = float("-inf")
        loop = asyncio.get_running_loop()
        final_message = False
        settled = False
        aborted = False
        error = None
        extension_error = None
        while not (session.accepted and settled and not session.abort_pending):
            record = await session.read()
            if not session.prompt_active:
                return PiTurnResult("interrupted")
            match record["type"]:
                case "response" if record.get("id") == f"{operation_id}:abort" and session.abort_pending:
                    _response_data(record, command="abort", request_id=f"{operation_id}:abort")
                    session.abort_pending = False
                case "response" if not session.accepted:
                    data = _response_data(record, command="prompt", request_id=operation_id)
                    disposition = data.get("disposition")
                    if disposition not in ("started", "handled"):
                        raise PiRpcError("Pi RPC did not start the requested prompt.")
                    on_accepted(disposition, path)
                    if disposition == "handled":
                        session.prompt_active = False
                        session.finish_questions()
                        await session.check_idle(path)
                        if extension_error:
                            return PiTurnResult("failed", error=extension_error)
                        return PiTurnResult("completed")
                    session.accepted = True
                    if session.rpc_deadline is not None:
                        session.rpc_deadline.reschedule(None)
                    if session.cancel_requested and not settled:
                        session.request_abort()
                case "response":
                    raise PiRpcError("Pi RPC sent an unexpected response during the turn.")
                case "extension_error":
                    extension_error = _extension_error(record)
                case "message_update":
                    event = record.get("assistantMessageEvent")
                    if isinstance(event, dict) and event.get("type") == "text_delta" and isinstance(event.get("delta"), str):
                        preview = (preview + event["delta"])[-2000:]
                        if loop.time() - last_update >= 0.25:
                            on_progress(preview)
                            last_update = loop.time()
                case "message_end":
                    assistant = record.get("message")
                    if not isinstance(assistant, dict) or assistant.get("role") != "assistant":
                        continue
                    blocks = assistant.get("content")
                    if not isinstance(blocks, list):
                        raise PiRpcError("Pi RPC sent invalid assistant content.")
                    text = "".join(
                        block["text"] for block in blocks
                        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
                    )
                    final_message = True
                    stop_reason = assistant.get("stopReason")
                    detail = assistant.get("errorMessage")
                    error = (detail[:500] if isinstance(detail, str) and detail else "Pi reported a model error.") if stop_reason == "error" else None
                case "agent_settled":
                    if not isinstance(record.get("aborted"), bool):
                        raise PiRpcError("Pi RPC sent invalid terminal run state.")
                    settled = session.settled = True
                    session.finish_questions()
                    session.finish_steers("Pi turn ended before a steer receipt; the command was not retried.")
                    aborted = record["aborted"]
        if aborted:
            return PiTurnResult("interrupted", text, settled=True)
        if extension_error or error:
            return PiTurnResult("failed", text, extension_error or error, settled=True)
        if not final_message:
            return PiTurnResult("failed", error="Pi RPC settled without an assistant result.", settled=True)
        return PiTurnResult("completed", text, settled=True)
