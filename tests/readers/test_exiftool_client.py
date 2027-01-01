"""Tests du client ExifTool (readers.exiftool_client)."""

from __future__ import annotations

import io
import json
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, cast

import pytest

from core.exceptions import ExifToolError, ExifToolTimeoutError
from readers import exiftool_client
from readers.exiftool_client import (
    ExifToolClient,
    StayOpenExifTool,
    check_exiftool,
    find_exiftool,
)


def completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["exiftool"], returncode=returncode, stdout=stdout, stderr=""
    )


_STREAM_EOF = object()


class _LineStream:
    """Flux binaire ligne par ligne qui se débloque proprement à la fermeture."""

    def __init__(self, lines=(), *, eof=False) -> None:
        self._items: queue.Queue[object] = queue.Queue()
        self._pending_lines = list(lines)
        self._remaining_lines = len(self._pending_lines)
        self.drained = threading.Event()
        if self._remaining_lines == 0:
            self.drained.set()
        if eof:
            self._items.put(_STREAM_EOF)
        self.closed = False

    def release(self) -> None:
        for line in self._pending_lines:
            self._items.put(line)
        self._pending_lines.clear()

    def readline(self) -> bytes:
        item = self._items.get()
        if item is _STREAM_EOF:
            return b""
        if self._remaining_lines > 0:
            self._remaining_lines -= 1
            if self._remaining_lines == 0:
                self.drained.set()
        return cast(bytes, item)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._items.put(_STREAM_EOF)


class _GatedStderrStream:
    """Avertissement suivi d'un marqueur prêt publié uniquement sur décision du test."""

    def __init__(self) -> None:
        self.closed = False
        self.warning_read = threading.Event()
        self.allow_ready = threading.Event()
        self.drained = threading.Event()
        self._calls = 0

    def readline(self) -> bytes:
        self._calls += 1
        if self._calls == 1:
            self.drained.wait()
            return b"Warning: avertissement commande\n"
        if self._calls == 2:
            self.warning_read.set()
            self.allow_ready.wait()
            return b"{ready}\n"
        return b""

    def release(self) -> None:
        self.drained.set()

    def close(self) -> None:
        self.closed = True
        self.allow_ready.set()
        self.drained.set()


class _CommandStream(io.BytesIO):
    def __init__(self, on_write) -> None:
        super().__init__()
        self._on_write = on_write

    def write(self, data) -> int:
        written = super().write(data)
        self._on_write()
        return written


class _BlockingStream:
    """Flux dont write() reste bloqué tant que close() n'est pas appelé."""

    def __init__(self) -> None:
        self.closed = False
        self._released = threading.Event()

    def write(self, data: bytes) -> int:
        self._released.wait()
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True
        self._released.set()


class _FakeStayOpenPopen:
    """Processus minimal piloté par files de lignes, sans attente réseau/disque."""

    def __init__(
        self,
        *,
        stdout_lines=(),
        stderr_lines=(),
        stdout_eof=False,
        stderr_eof=False,
        returncode=None,
        wait_outcome="success",
    ) -> None:
        self.stdout = _LineStream(stdout_lines, eof=stdout_eof)
        self.stderr: Any = _LineStream((*stderr_lines, b"{ready}\n"), eof=stderr_eof)
        self.stdin: Any = _CommandStream(self._release_output)
        self.returncode = returncode
        self.pid = 12345
        self.wait_outcome = wait_outcome
        self.wait_calls = 0
        self.terminated = 0
        self.killed = 0

    def _release_output(self) -> None:
        self.stderr.release()
        assert self.stderr.drained.wait(timeout=1.0)
        self.stdout.release()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.wait_outcome == "always_timeout":
            raise subprocess.TimeoutExpired(cmd="fake-stay-open", timeout=timeout)
        if self.wait_outcome == "timeout_until_kill" and not self.killed:
            raise subprocess.TimeoutExpired(cmd="fake-stay-open", timeout=timeout)
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode

    def terminate(self) -> None:
        self.terminated += 1

    def kill(self) -> None:
        self.killed += 1


def install_fake_popen(monkeypatch: pytest.MonkeyPatch, process: _FakeStayOpenPopen) -> None:
    monkeypatch.setattr(exiftool_client.subprocess, "Popen", lambda *_args, **_kwargs: process)


class TestExecutableDiscovery:
    def test_creation_flags_hide_console_on_windows(self) -> None:
        expected = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        assert exiftool_client._creation_flags() == expected

    def test_embedded_executable_is_found(self) -> None:
        executable = find_exiftool()
        assert executable is not None
        assert executable.is_file()
        assert executable.parent.name == "exiftool"

    def test_no_executable_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(exiftool_client, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(exiftool_client.shutil, "which", lambda _name: None)
        assert find_exiftool() is None

    def test_path_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(exiftool_client, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(
            exiftool_client.shutil, "which", lambda _name: r"C:\tools\exiftool.exe"
        )
        assert find_exiftool() == Path(r"C:\tools\exiftool.exe")


class TestCheckExifTool:
    def test_version_is_returned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            exiftool_client.subprocess, "run", lambda *args, **kwargs: completed("13.10\n")
        )
        assert check_exiftool(Path("exiftool")) == "13.10"

    def test_non_zero_exit_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            exiftool_client.subprocess,
            "run",
            lambda *args, **kwargs: completed("", returncode=1),
        )
        assert check_exiftool(Path("exiftool")) is None

    def test_os_error_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def failing(*args, **kwargs):
            raise OSError("absent")

        monkeypatch.setattr(exiftool_client.subprocess, "run", failing)
        assert check_exiftool(Path("exiftool")) is None

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def failing(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="exiftool", timeout=15)

        monkeypatch.setattr(exiftool_client.subprocess, "run", failing)
        assert check_exiftool(Path("exiftool")) is None


class TestFromConfig:
    def test_defaults_when_section_is_absent(self) -> None:
        client = ExifToolClient.from_config({}, executable=Path("exiftool"))
        assert client.batch_size == 200
        assert client.timeout_seconds == 120.0
        assert client.write_timeout_seconds == 60.0

    def test_section_values_are_applied(self) -> None:
        client = ExifToolClient.from_config(
            {
                "exiftool": {
                    "batch_size": 50,
                    "timeout_seconds": 30,
                    "write_timeout_seconds": 15,
                }
            },
            executable=Path("exiftool"),
        )
        assert client.batch_size == 50
        assert client.timeout_seconds == 30.0
        assert client.write_timeout_seconds == 15.0

    def test_batch_size_is_at_least_one(self) -> None:
        client = ExifToolClient(executable=Path("exiftool"), batch_size=0)
        assert client.batch_size == 1


class TestAvailability:
    def test_no_executable_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(exiftool_client, "find_exiftool", lambda: None)
        client = ExifToolClient(executable=None)
        assert client.available is False
        assert client.version is None

    def test_version_check_is_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[Path] = []

        def fake_check(executable: Path) -> str:
            calls.append(executable)
            return "13.10"

        monkeypatch.setattr(exiftool_client, "check_exiftool", fake_check)
        client = ExifToolClient(executable=Path("exiftool"))

        assert client.available is True
        assert client.available is True
        assert client.version == "13.10"
        assert len(calls) == 1

    def test_failed_check_stays_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(exiftool_client, "check_exiftool", lambda _path: None)
        client = ExifToolClient(executable=Path("exiftool"))
        assert client.available is False
        assert client.version is None


class TestArgumentFile:
    def test_newline_in_argument_is_refused(self) -> None:
        client = ExifToolClient(executable=Path("exiftool"))
        with pytest.raises(ExifToolError, match="caractère interdit"):
            client._write_argfile(["a\nb"])

    def test_file_is_utf8_with_one_argument_per_line(self) -> None:
        client = ExifToolClient(executable=Path("exiftool"))
        argfile = client._write_argfile(["ligne 1", "ligne 2"])
        try:
            assert argfile.read_text(encoding="utf-8") == "ligne 1\nligne 2\n"
        finally:
            argfile.unlink(missing_ok=True)


class TestReadJsonBatch:
    def make_client(self) -> ExifToolClient:
        return ExifToolClient(
            executable=Path("exiftool"), timeout_seconds=5, batch_size=10
        )

    def test_empty_batch_returns_empty_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = self.make_client()

        def failing(*args, **kwargs):
            raise AssertionError("_run ne doit pas être appelé")

        monkeypatch.setattr(client, "_run", failing)
        assert client.read_json_batch([]) == []

    def test_success_returns_payload_and_cleans_argfile(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()
        payload = [{"SourceFile": str(tmp_path / "a.jpg"), "Make": "Canon"}]
        seen: dict[str, object] = {}

        def fake_run(args, timeout):
            argfile = Path(args[1])
            seen["content"] = argfile.read_text(encoding="utf-8")
            seen["argfile"] = argfile
            seen["timeout"] = timeout
            return completed(json.dumps(payload))

        monkeypatch.setattr(client, "_run", fake_run)
        result = client.read_json_batch([tmp_path / "a.jpg"])

        assert result == payload
        assert seen["timeout"] == 5.0
        content = str(seen["content"])
        assert "-charset\nfilename=utf8" in content
        assert "-json" in content
        assert "-n" in content
        assert str(tmp_path / "a.jpg") in content
        assert not Path(str(seen["argfile"])).exists()

    def test_argfile_cleanup_failure_is_logged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        client = self.make_client()
        created: list[Path] = []
        real_unlink = Path.unlink

        def fake_run(args, timeout):
            argfile = Path(args[1])
            created.append(argfile)
            return completed("[]")

        def failing_unlink(self, *args, **kwargs):
            if created and self == created[0]:
                raise PermissionError("argfile verrouillé")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(client, "_run", fake_run)
        monkeypatch.setattr(Path, "unlink", failing_unlink)
        with caplog.at_level("WARNING", logger="readers.exiftool_client"):
            assert client.read_json_batch([tmp_path / "a.jpg"]) == []
        assert len(created) == 1
        assert "argfile" in caplog.text
        assert "suppression" in caplog.text
        real_unlink(created[0], missing_ok=True)

    def test_timeout_is_retried_once(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()
        calls: list[int] = []

        def fake_run(args, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(cmd="exiftool", timeout=timeout)
            return completed(json.dumps([{"SourceFile": "a"}]))

        monkeypatch.setattr(client, "_run", fake_run)
        assert client.read_json_batch([tmp_path / "a.jpg"]) == [{"SourceFile": "a"}]
        assert len(calls) == 2

    def test_two_timeouts_raise(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()

        def fake_run(args, timeout):
            raise subprocess.TimeoutExpired(cmd="exiftool", timeout=timeout)

        monkeypatch.setattr(client, "_run", fake_run)
        with pytest.raises(ExifToolTimeoutError):
            client.read_json_batch([tmp_path / "a.jpg"])

    def test_non_zero_exit_is_retried_then_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()
        calls: list[int] = []

        def fake_run(args, timeout):
            calls.append(1)
            return completed("", returncode=1)

        monkeypatch.setattr(client, "_run", fake_run)
        with pytest.raises(ExifToolError, match="code 1"):
            client.read_json_batch([tmp_path / "a.jpg"])
        assert len(calls) == 2

    def test_non_zero_exit_then_success(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()
        calls: list[int] = []

        def fake_run(args, timeout):
            calls.append(1)
            if len(calls) == 1:
                return completed("", returncode=1)
            return completed("[]")

        monkeypatch.setattr(client, "_run", fake_run)
        assert client.read_json_batch([tmp_path / "a.jpg"]) == []

    def test_non_zero_exit_with_valid_json_is_parsed_after_retry(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()
        calls: list[int] = []
        payload = [
            {"SourceFile": str(tmp_path / "a.jpg"), "Make": "Canon"},
            {"SourceFile": str(tmp_path / "b.jpg"), "Error": "File is empty"},
        ]

        def fake_run(args, timeout):
            calls.append(1)
            return completed(json.dumps(payload), returncode=1)

        monkeypatch.setattr(client, "_run", fake_run)
        assert client.read_json_batch([tmp_path / "a.jpg", tmp_path / "b.jpg"]) == payload
        assert len(calls) == 2

    def test_non_zero_exit_with_non_list_json_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()
        monkeypatch.setattr(
            client, "_run", lambda args, timeout: completed('{"a": 1}', returncode=1)
        )
        with pytest.raises(ExifToolError, match="racine non liste"):
            client.read_json_batch([tmp_path / "a.jpg"])

    def test_empty_stdout_is_retried_then_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()
        calls: list[int] = []

        def fake_run(args, timeout):
            calls.append(1)
            return completed("")

        monkeypatch.setattr(client, "_run", fake_run)
        with pytest.raises(ExifToolError, match="vide"):
            client.read_json_batch([tmp_path / "a.jpg"])
        assert len(calls) == 2

    def test_invalid_json_twice_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()
        monkeypatch.setattr(client, "_run", lambda args, timeout: completed("pas du json"))
        with pytest.raises(ExifToolError, match="JSON"):
            client.read_json_batch([tmp_path / "a.jpg"])

    def test_non_list_root_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()
        monkeypatch.setattr(
            client, "_run", lambda args, timeout: completed('{"a": 1}')
        )
        with pytest.raises(ExifToolError, match="racine non liste"):
            client.read_json_batch([tmp_path / "a.jpg"])

    def test_extra_args_are_added_to_argfile(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client = self.make_client()
        content: list[str] = []

        def fake_run(args, timeout):
            content.append(Path(args[1]).read_text(encoding="utf-8"))
            return completed("[]")

        monkeypatch.setattr(client, "_run", fake_run)
        client.read_json_batch([tmp_path / "a.jpg"], extra_args=("-Orientation#",))
        assert "-Orientation#" in content[0]


class TestRunWriteBatch:
    def test_empty_commands_do_nothing(self) -> None:
        client = ExifToolClient(executable=Path("exiftool"))
        result = client.run_write_batch([])
        assert result.returncode == 0
        assert result.stdout == ""

    def test_commands_are_separated_by_execute(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ExifToolClient(executable=Path("exiftool"))
        content: list[str] = []

        def fake_run(args, timeout):
            content.append(Path(args[1]).read_text(encoding="utf-8"))
            return completed("ok")

        monkeypatch.setattr(client, "_run", fake_run)
        result = client.run_write_batch(
            [["-Artist=Alice", "a.jpg"], ["-Artist=Bob", "b.jpg"]]
        )

        assert result.stdout == "ok"
        lines = content[0].splitlines()
        assert lines.count("-execute") == 2
        assert "-Artist=Alice" in lines
        assert "-Artist=Bob" in lines
        assert lines[-1] == "-execute"

    def test_non_zero_returncode_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ExifToolClient(executable=Path("exiftool"))
        monkeypatch.setattr(
            client,
            "_run",
            lambda args, timeout: subprocess.CompletedProcess(
                args=["exiftool"],
                returncode=2,
                stdout="",
                stderr="erreur d'écriture",
            ),
        )
        with pytest.raises(ExifToolError, match="code 2"):
            client.run_write_batch([["-Artist=Alice", "a.jpg"]])

    def test_argfile_cleanup_failure_is_logged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        client = ExifToolClient(executable=Path("exiftool"))
        created: list[Path] = []
        real_unlink = Path.unlink

        def fake_run(args, timeout):
            argfile = Path(args[1])
            created.append(argfile)
            return completed("ok")

        def failing_unlink(self, *args, **kwargs):
            if created and self == created[0]:
                raise PermissionError("argfile verrouillé")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(client, "_run", fake_run)
        monkeypatch.setattr(Path, "unlink", failing_unlink)
        with caplog.at_level("WARNING", logger="readers.exiftool_client"):
            result = client.run_write_batch([["-Artist=Alice", "a.jpg"]])
        assert result.returncode == 0
        assert len(created) == 1
        assert "argfile" in caplog.text
        assert "suppression" in caplog.text
        real_unlink(created[0], missing_ok=True)

    def test_timeout_raises_and_cleans_argfile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ExifToolClient(executable=Path("exiftool"))
        argfiles: list[Path] = []
        timeouts: list[float] = []

        def fake_run(args, timeout):
            argfiles.append(Path(args[1]))
            timeouts.append(timeout)
            raise subprocess.TimeoutExpired(cmd="exiftool", timeout=timeout)

        monkeypatch.setattr(client, "_run", fake_run)
        with pytest.raises(ExifToolTimeoutError, match="lot d'écriture"):
            client.run_write_batch([["-Artist=Alice", "a.jpg"]])

        assert timeouts == [240.0]
        assert len(argfiles) == 1
        assert not argfiles[0].exists()


class TestStayOpen:
    def test_not_started_execute_raises(self) -> None:
        process = StayOpenExifTool(Path("exiftool"))
        assert process.is_running is False
        with pytest.raises(ExifToolError, match="pas démarré"):
            process.execute([])

    def test_client_without_executable_refuses_stay_open(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(exiftool_client, "find_exiftool", lambda: None)
        client = ExifToolClient(executable=None)
        with pytest.raises(ExifToolError, match="introuvable"):
            client.stay_open()

    def test_stay_open_uses_write_timeout(self) -> None:
        client = ExifToolClient(
            executable=Path("exiftool"), write_timeout_seconds=12.0
        )
        process = client.stay_open()
        assert isinstance(process, StayOpenExifTool)
        assert process._timeout == 12.0

    def test_start_execute_and_stop_roundtrip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeStayOpenPopen(
            stdout_lines=(b"lecture en cours\n", b"1 image files updated\n", b"{ready}\n"),
            stderr_lines=(b"Warning: note mineure\n",),
        )
        install_fake_popen(monkeypatch, fake)
        process = StayOpenExifTool(Path("exiftool"), write_timeout_seconds=1.0)

        process.start()
        process.start()  # idempotent : pas de second processus
        assert process.is_running is True

        result = process.execute(["-Artist=Alice", "photo.jpg"])

        assert result.output == "lecture en cours\n1 image files updated"
        assert result.stderr == "Warning: note mineure"
        assert fake.stdin.getvalue() == b"-Artist=Alice\nphoto.jpg\n-echo4\n{ready}\n-execute\n"
        process.stop()
        process.stop()  # arrêt idempotent
        assert process.is_running is False
        assert fake.stdin.closed is True
        assert fake.stdout.closed is True
        assert fake.stderr.closed is True
        assert fake.wait_calls >= 1

    def test_stderr_barrier_waits_for_ready_before_returning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeStayOpenPopen(stdout_lines=(b"done\n", b"{ready}\n"))
        fake.stderr = _GatedStderrStream()
        install_fake_popen(monkeypatch, fake)
        process = StayOpenExifTool(Path("exiftool"), write_timeout_seconds=1.0)
        process.start()
        results: list[Any] = []
        errors: list[Exception] = []

        def run_execute() -> None:
            try:
                results.append(process.execute([]))
            except Exception as exc:  # noqa: BLE001 — erreur conservée pour assertion
                errors.append(exc)

        thread = threading.Thread(target=run_execute)
        thread.start()
        assert fake.stderr.warning_read.wait(timeout=1.0)
        assert results == []
        assert errors == []

        fake.stderr.allow_ready.set()
        thread.join(timeout=1.0)
        assert not thread.is_alive()
        assert errors == []
        assert results[0].stderr == "Warning: avertissement commande"
        process.stop()

    def test_execute_validates_arguments_before_start(self) -> None:
        process = StayOpenExifTool(Path("exiftool"))
        invalid_args: list[list[Any]] = [
            ["bad\nline"],
            ["bad\rline"],
            ["bad\x00line"],
            ["-execute2"],
            ["-stay_open=True"],
            [42],
        ]
        for args in invalid_args:
            with pytest.raises(ExifToolError):
                process.execute(args)

    def test_cancel_check_does_not_abort_ready_command(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeStayOpenPopen(stdout_lines=(b"done\n", b"{ready}\n"))
        install_fake_popen(monkeypatch, fake)
        process = StayOpenExifTool(Path("exiftool"), write_timeout_seconds=1.0)
        calls = 0

        def cancel_check() -> bool:
            nonlocal calls
            calls += 1
            return True

        process.start()
        result = process.execute([], cancel_check=cancel_check)

        assert result.output == "done"
        assert calls >= 1
        process.stop()

    def test_timeout_terminates_without_kill(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeStayOpenPopen()
        install_fake_popen(monkeypatch, fake)
        process = StayOpenExifTool(Path("exiftool"), write_timeout_seconds=0.01)

        process.start()
        with pytest.raises(ExifToolTimeoutError):
            process.execute([])

        assert fake.terminated == 1
        assert fake.killed == 0
        assert fake.stdout.closed is True
        assert process.is_running is False

    def test_timeout_kills_when_terminate_does_not_stop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeStayOpenPopen(wait_outcome="timeout_until_kill")
        install_fake_popen(monkeypatch, fake)
        process = StayOpenExifTool(Path("exiftool"), write_timeout_seconds=0.01)

        process.start()
        with pytest.raises(ExifToolTimeoutError):
            process.execute([])

        assert fake.terminated == 1
        assert fake.killed == 1
        assert fake.stdout.closed is True
        assert process.is_running is False

    def test_execute_blocking_stdin_times_out_and_terminates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeStayOpenPopen()
        fake.stdin = _BlockingStream()
        install_fake_popen(monkeypatch, fake)
        process = StayOpenExifTool(Path("exiftool"), write_timeout_seconds=0.01)
        process.start()

        with pytest.raises(ExifToolTimeoutError):
            process.execute([])

        assert fake.terminated == 1
        assert fake.stdin.closed is True
        assert process.is_running is False

    def test_stop_blocking_stdin_times_out_and_terminates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeStayOpenPopen()
        fake.stdin = _BlockingStream()
        install_fake_popen(monkeypatch, fake)
        monkeypatch.setattr(exiftool_client, "KILL_GRACE_SECONDS", 0.01)
        process = StayOpenExifTool(Path("exiftool"), write_timeout_seconds=1.0)
        process.start()

        with pytest.raises(ExifToolTimeoutError):
            process.stop()

        assert fake.terminated == 1
        assert fake.stdin.closed is True
        assert process.is_running is False

    def test_blocking_stdin_and_failed_kill_keeps_references(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeStayOpenPopen(wait_outcome="always_timeout")
        fake.stdin = _BlockingStream()
        install_fake_popen(monkeypatch, fake)
        process = StayOpenExifTool(Path("exiftool"), write_timeout_seconds=0.01)
        process.start()

        with pytest.raises(ExifToolTimeoutError):
            process.execute([])

        assert process._process is fake
        assert process.is_running is True
        assert fake.stdin.closed is False
        fake.stdin.close()

    def test_stop_surviving_process_keeps_references_and_pipes_open(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeStayOpenPopen(wait_outcome="always_timeout")
        install_fake_popen(monkeypatch, fake)
        process = StayOpenExifTool(Path("exiftool"), write_timeout_seconds=1.0)
        process.start()

        process.stop()

        assert process._process is fake
        assert process.is_running is True
        assert fake.stdin.closed is False
        assert fake.stdout.closed is False
        assert fake.stderr.closed is False

    def test_premature_stdout_eof_raises_and_cleans_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _FakeStayOpenPopen(stdout_eof=True, stderr_eof=True)
        poll_calls = 0

        def poll():
            nonlocal poll_calls
            poll_calls += 1
            return None if poll_calls == 1 else 0

        fake.poll = poll  # type: ignore[method-assign]
        install_fake_popen(monkeypatch, fake)
        process = StayOpenExifTool(Path("exiftool"), write_timeout_seconds=1.0)

        process.start()
        with pytest.raises(ExifToolError, match="arrêté prématurément"):
            process.execute([])

        assert process.is_running is False
        assert fake.stdout.closed is True
        assert fake.stderr.closed is True

    def test_start_oserror_is_wrapped_in_exiftool_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def failing_popen(*_args, **_kwargs):
            raise OSError("exécutable absent")

        monkeypatch.setattr(exiftool_client.subprocess, "Popen", failing_popen)
        process = StayOpenExifTool(Path("exiftool"))

        with pytest.raises(ExifToolError, match="Impossible de lancer ExifTool"):
            process.start()
        assert process.is_running is False


def test_pump_stdout_read1_batches_lines_without_splitting_utf8() -> None:
    payload_text = (
        '[\n  {"Make": "Canon Élite °C", "Lens": "蔡司"}\n]\n{ready}\n'
        "ligne_finale_sans_eol"
    )
    raw_all = payload_text.encode("utf-8")

    class _Read1Stream:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._pos = 0
            self.calls = 0

        def read1(self, _n: int) -> bytes:
            self.calls += 1
            if self._pos >= len(self._data):
                return b""
            size = min((self._pos % 15) + 3, len(self._data) - self._pos)
            chunk = self._data[self._pos : self._pos + size]
            self._pos += size
            return chunk

    stream = _Read1Stream(raw_all)
    fake_proc = type("P", (), {"stdout": stream})()
    process = StayOpenExifTool(Path("exiftool"))
    process._pump_stdout(fake_proc)  # type: ignore[arg-type]

    expected_lines = (
        [ln.rstrip("\r\n") for ln in payload_text.rstrip("\n").split("\n")]
        if payload_text.endswith("\n")
        else payload_text.split("\n")
    )
    assert list(process._stdout_queue) == expected_lines
    assert process._stdout_eof is True
    assert stream.calls > 5  # réellement découpé en nombreux petits blocs
    joined = "\n".join(process._stdout_queue)
    assert "Canon Élite °C" in joined and "蔡司" in joined and "\ufffd" not in joined
