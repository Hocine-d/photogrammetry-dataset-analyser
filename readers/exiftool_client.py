"""Client ExifTool : couche dédiée à l'exécution d'ExifTool.

- Lecture : lots via ``-@ argfile`` avec ``-charset filename=utf8 -json -n`` ;
  un processus par tentative, avec relance unique en cas de timeout, de code
  retour non nul ou de sortie JSON invalide.
- Écriture : mode ``-stay_open True -@ -`` via :class:`StayOpenExifTool`
  (processus persistant, commandes séquentielles sur ``stdin``, écriture et
  ``flush`` bornés par un thread daemon, réponses délimitées par ``{ready}`` sur
  stdout et par ``-echo4 {ready}`` sur stderr, formant une barrière par commande),
  plus ``run_write_batch`` par fichier d'arguments.
- Aucun ``shell=True``, arguments en liste, sans fenêtre console sous Windows
  (``CREATE_NO_WINDOW``).

ExifTool embarqué : ``resources/exiftool/exiftool.exe`` sous Windows, ou
``resources/exiftool/exiftool`` puis ``resources/exiftool/exiftool.exe`` sur les
autres systèmes (seule la présence du fichier exécutable est vérifiée, sans
contrôle des dossiers ``exiftool_files/`` ou ``lib/``), puis repli sur le
``PATH``.
"""

from __future__ import annotations

import json
import logging
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from core.exceptions import ExifToolError, ExifToolTimeoutError

LOGGER = logging.getLogger(__name__)


def _remove_argfile(argfile: Path) -> None:
    """Supprime un argfile temporaire et journalise tout échec d'E/S."""
    try:
        argfile.unlink(missing_ok=True)
    except OSError as exc:
        LOGGER.warning(
            "Échec de la suppression de l'argfile ExifTool temporaire : %s", exc
        )


#: Racine du projet (contient resources/).
PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: Délai avant arrêt forcé d'un processus ExifTool récalcitrant (secondes).
KILL_GRACE_SECONDS = 10.0

#: Sentinelle de fin de réponse en mode -stay_open.
READY_SENTINEL = "{ready}"

#: Directives de contrôle interdites comme argument utilisateur dans execute().
_CONTROL_ARG_RE = re.compile(r"^-(?:execute\d*|stay_open(?:=.*)?)$", re.IGNORECASE)


def _creation_flags() -> int:
    """CREATE_NO_WINDOW sous Windows, 0 ailleurs."""
    if sys.platform == "win32":
        return subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
    return 0


def _normalize_executable(executable: Path | str | None) -> Path | None:
    """Normalise un chemin d'exécutable ; retourne ``None`` s'il est vide."""
    if executable is None:
        return None
    if isinstance(executable, str) and not executable.strip():
        return None
    candidate = Path(executable)
    if not candidate.parts:
        return None
    return candidate


def _coerce_non_negative_timeout(value: Any, default: float, name: str) -> float:
    """Convertit un délai en float fini >= 0 (repli sur ``default`` si ``None``)."""
    raw = default if value is None else value
    if isinstance(raw, bool):
        raise ValueError(f"{name} invalide : {value!r}")
    number = float(raw)
    if not math.isfinite(number) or number < 0.0:
        raise ValueError(f"{name} doit être un nombre fini >= 0 (reçu {value!r}).")
    return number


def _coerce_batch_size(value: Any, default: int = 200) -> int:
    """Convertit la taille de lot en entier >= 1 (repli sur ``default`` si ``None``)."""
    raw = default if value is None else value
    if isinstance(raw, bool):
        raise ValueError(f"batch_size invalide : {value!r}")
    return max(1, int(raw))


def _encode_stay_open_command(args: Sequence[str]) -> bytes:
    """Valide et sérialise une commande ``-stay_open`` avant écriture sur ``stdin``."""
    payload = bytearray()
    for arg in args:
        if not isinstance(arg, str):
            raise ExifToolError(f"Argument ExifTool non textuel : {arg!r}")
        if "\n" in arg or "\r" in arg or "\x00" in arg:
            raise ExifToolError(
                f"Argument ExifTool contenant un caractère interdit : {arg!r}"
            )
        if _CONTROL_ARG_RE.match(arg.strip()):
            raise ExifToolError(
                f"Directive de contrôle interdite dans execute() : {arg!r}"
            )
        try:
            payload.extend(arg.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ExifToolError(
                f"Argument ExifTool non encodable en UTF-8 : {arg!r}"
            ) from exc
        payload.extend(b"\n")
    payload.extend(b"-echo4\n{ready}\n")
    payload.extend(b"-execute\n")
    return bytes(payload)


def find_exiftool() -> Path | None:
    """Localise l'exécutable ExifTool : ressources embarquées puis PATH.

    Teste ``resources/exiftool/exiftool.exe`` sous Windows (ou ``exiftool``
    puis ``exiftool.exe`` sur les autres systèmes) via ``is_file()``, puis
    ``shutil.which("exiftool")``. Retourne ``None`` si aucun fichier n'est
    trouvé.
    """
    resource_dir = PROJECT_ROOT / "resources" / "exiftool"
    if sys.platform == "win32":
        candidates = (resource_dir / "exiftool.exe",)
    else:
        candidates = (resource_dir / "exiftool", resource_dir / "exiftool.exe")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    which = shutil.which("exiftool")
    if which:
        return Path(which)
    return None


def check_exiftool(executable: Path) -> str | None:
    """Exécute ``exiftool -ver`` (timeout 15 s) ; retourne la version ou ``None`` si échec."""
    normalized = _normalize_executable(executable)
    if normalized is None:
        return None
    try:
        result = subprocess.run(
            [str(normalized), "-ver"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_creation_flags(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOGGER.warning("ExifTool non fonctionnel (%s) : %s", normalized, exc)
        return None
    if result.returncode != 0:
        LOGGER.warning("ExifTool -ver a échoué (code %d)", result.returncode)
        return None
    version = result.stdout.strip()
    if not version:
        LOGGER.warning("ExifTool -ver a retourné une sortie vide (%s)", normalized)
        return None
    return version


@dataclass(frozen=True, slots=True)
class StayOpenResult:
    """Résultat d'une commande -stay_open : sortie stdout et stderr associées."""

    output: str
    stderr: str


class StayOpenExifTool:
    """Processus ExifTool persistant en mode ``-stay_open``.

    Une instance traite une suite sérialisée de commandes : ``execute(args)``
    envoie les arguments puis ``-execute``, avec ``write()`` et ``flush()`` eux
    aussi bornés, attend ``{ready}`` sur stdout **et** stderr (barrière de
    synchronisation, attente bornée par ``write_timeout_seconds``), puis collecte
    les lignes stderr de cette même commande, hors marqueur de protocole.
    """

    def __init__(self, executable: Path, write_timeout_seconds: float = 60.0) -> None:
        normalized = _normalize_executable(executable)
        if normalized is None:
            raise ValueError(f"Chemin d'exécutable ExifTool invalide : {executable!r}")
        self._executable: Path = normalized
        self._timeout = _coerce_non_negative_timeout(
            write_timeout_seconds, 60.0, "write_timeout_seconds"
        )
        self._process: subprocess.Popen[bytes] | None = None
        self._stdout_queue: deque[str] = deque()
        self._stdout_eof = False
        self._stderr_lines: deque[str] = deque()
        self._stderr_ready = False
        self._stderr_eof = False
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stderr_lock = threading.Lock()
        self._stderr_cond = threading.Condition(self._stderr_lock)
        self._state_lock = threading.Lock()
        self._exec_lock = threading.Lock()

    def __enter__(self) -> StayOpenExifTool:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()

    # -- cycle de vie ------------------------------------------------------

    @property
    def is_running(self) -> bool:
        with self._state_lock:
            process = self._process
            return process is not None and process.poll() is None

    def start(self) -> None:
        """Démarre le processus s'il ne tourne pas déjà ; lève :class:`ExifToolError` si impossible."""
        with self._state_lock:
            if self._process is not None and self._process.poll() is None:
                return
            if self._process is not None:
                self._cleanup_process_locked(self._process)
            with self._cond:
                self._stdout_queue.clear()
                self._stdout_eof = False
            with self._stderr_cond:
                self._stderr_lines.clear()
                self._stderr_ready = False
                self._stderr_eof = False
            try:
                process = subprocess.Popen(
                    [str(self._executable), "-stay_open", "True", "-@", "-"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=_creation_flags(),
                )
            except OSError as exc:
                raise ExifToolError(
                    f"Impossible de lancer ExifTool ({self._executable}) : {exc}"
                ) from exc

            try:
                stdout_thread = threading.Thread(
                    target=self._pump_stdout,
                    args=(process,),
                    name="exiftool-stdout",
                    daemon=True,
                )
                stderr_thread = threading.Thread(
                    target=self._pump_stderr,
                    args=(process,),
                    name="exiftool-stderr",
                    daemon=True,
                )
                self._process = process
                self._stdout_thread = stdout_thread
                self._stderr_thread = stderr_thread
                stdout_thread.start()
                stderr_thread.start()
            except Exception as exc:
                self._terminate(process)
                self._cleanup_process_locked(process)
                raise ExifToolError(
                    f"Impossible de démarrer les threads ExifTool : {exc}"
                ) from exc
            LOGGER.debug("Processus ExifTool -stay_open démarré : %s", self._executable)

    def _write_stdin_with_deadline(
        self,
        process: subprocess.Popen[bytes],
        payload: bytes,
        timeout_seconds: float,
    ) -> None:
        """Écrit et vide ``stdin`` dans un thread daemon, avec délai borné."""
        stream = process.stdin
        if stream is None:
            raise ExifToolError("Flux stdin ExifTool indisponible.")
        outcome: queue.Queue[BaseException | None] = queue.Queue(maxsize=1)

        def write_and_flush() -> None:
            try:
                stream.write(payload)
                stream.flush()
            except BaseException as exc:
                outcome.put(exc)
            else:
                outcome.put(None)

        writer = threading.Thread(
            target=write_and_flush,
            name="exiftool-stdin-write",
            daemon=True,
        )
        writer.start()
        try:
            error = outcome.get(timeout=max(0.0, timeout_seconds))
        except queue.Empty as exc:
            LOGGER.error(
                "Timeout d'écriture sur stdin ExifTool (%.3f s)",
                max(0.0, timeout_seconds),
            )
            self._terminate(process)
            self._cleanup_process_locked(process)
            raise ExifToolTimeoutError(
                f"ExifTool n'accepte pas de commande sur stdin dans le délai de "
                f"{timeout_seconds:.3f} s."
            ) from exc
        if error is not None:
            raise error

    def stop(self) -> None:
        """Arrête le processus avec écriture bornée, puis force si nécessaire."""
        with self._state_lock:
            process = self._process
            if process is None:
                self._join_threads()
                return
            if process.poll() is None:
                try:
                    if process.stdin is not None:
                        self._write_stdin_with_deadline(
                            process,
                            b"-stay_open\nFalse\n-execute\n",
                            KILL_GRACE_SECONDS,
                        )
                except (OSError, ValueError):
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    LOGGER.warning("ExifTool ne s'arrête pas ; arrêt forcé")
                    self._terminate(process)
            self._cleanup_process_locked(process)

    def _cleanup_process_locked(self, process: subprocess.Popen[bytes]) -> None:
        """Nettoie uniquement un processus dont la mort est confirmée."""
        if self._process is not process:
            return
        if process.poll() is None:
            LOGGER.error(
                "Nettoyage refusé : processus ExifTool encore actif (pid %s)",
                getattr(process, "pid", "inconnu"),
            )
            return
        self._process = None
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                close_fn = getattr(pipe, "close", None)
                if close_fn is not None:
                    try:
                        close_fn()
                    except (OSError, ValueError):
                        pass
        self._join_threads()

    def _terminate(self, process: subprocess.Popen[bytes]) -> bool:
        """Force l'arrêt et retourne uniquement une mort confirmée par ``poll()``."""
        try:
            process.terminate()
        except OSError:
            return False
        try:
            process.wait(timeout=KILL_GRACE_SECONDS)
            return process.poll() is not None
        except subprocess.TimeoutExpired:
            pass
        try:
            process.kill()
        except OSError:
            return False
        try:
            process.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            LOGGER.error(
                "Processus ExifTool impossible à arrêter (pid %s)",
                getattr(process, "pid", "inconnu"),
            )
        return process.poll() is not None

    def _join_threads(self) -> None:
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=2)
        self._stdout_thread = None
        self._stderr_thread = None

    # -- pompes ------------------------------------------------------------

    def _pump_stdout(self, process: subprocess.Popen[bytes]) -> None:
        stream: IO[bytes] | None = process.stdout
        if stream is None:
            with self._cond:
                self._stdout_eof = True
                self._cond.notify_all()
            return
        try:
            read1 = getattr(stream, "read1", None)
            if callable(read1):
                # Chemin rapide : lecture par blocs du tampon binaire (1 appel OS
                # par bloc de 64 Kio), regroupement des lignes sous un seul verrou
                # et une seule notification — évite des milliers de cycles de
                # verrou sur les grandes sorties JSON multi-lignes.
                pending_bytes = b""
                while True:
                    raw = read1(65536)
                    if not raw:
                        break
                    # Accumulation en octets : une ligne complète terminée par \n
                    # est une séquence UTF-8 autonome (jamais coupée dans un caractère).
                    raw_combined = pending_bytes + raw
                    parts = raw_combined.split(b"\n")
                    pending_bytes = parts.pop()
                    batch = [
                        ln.decode("utf-8", errors="replace").rstrip("\r\n")
                        for ln in parts
                    ]
                    if batch:
                        with self._cond:
                            self._stdout_queue.extend(batch)
                            self._cond.notify_all()
                if pending_bytes:
                    with self._cond:
                        last_line = pending_bytes.decode(
                            "utf-8", errors="replace"
                        ).rstrip("\r\n")
                        self._stdout_queue.append(last_line)
                        self._cond.notify_all()
            else:
                # Repli pour les flux/doubles ne fournissant que readline().
                for raw_line in iter(stream.readline, b""):
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    with self._cond:
                        self._stdout_queue.append(line)
                        self._cond.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with self._cond:
                self._stdout_eof = True
                self._cond.notify_all()

    def _pop_stdout_locked(self, output_lines: list[str]) -> bool:
        """Vide le tampon stdout (``_cond`` détenu) ; Vrai si ``{ready}`` trouvé.

        Préserve dans la file d'éventuelles lignes postérieures à la sentinelle.
        """
        while self._stdout_queue:
            batch = list(self._stdout_queue)
            try:
                idx = batch.index(READY_SENTINEL)
            except ValueError:
                self._stdout_queue.clear()
                output_lines.extend(batch)
                return False
            remainder = batch[idx + 1 :]
            self._stdout_queue.clear()
            if remainder:
                self._stdout_queue.extend(remainder)
            output_lines.extend(batch[:idx])
            return True
        return False

    def _pump_stderr(self, process: subprocess.Popen[bytes]) -> None:
        stream: IO[bytes] | None = process.stderr
        if stream is None:
            return
        try:
            for raw_line in iter(stream.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                with self._stderr_cond:
                    self._stderr_lines.append(line)
                    if line == READY_SENTINEL:
                        self._stderr_ready = True
                    self._stderr_cond.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with self._stderr_cond:
                self._stderr_eof = True
                self._stderr_cond.notify_all()

    def _stderr_result_when_ready(
        self, process: subprocess.Popen[bytes], start: float
    ) -> str:
        """Attend le marqueur stderr de la commande, avec la même deadline."""
        failure: ExifToolError | None = None
        with self._stderr_cond:
            while not self._stderr_ready:
                remaining = self._timeout - (time.monotonic() - start)
                if remaining <= 0:
                    failure = ExifToolTimeoutError(
                        f"ExifTool n'a pas fourni son marqueur stderr dans le délai de "
                        f"{self._timeout:.0f} s."
                    )
                    break
                if self._stderr_eof:
                    failure = ExifToolError(
                        "Le processus ExifTool s'est arrêté avant son marqueur stderr."
                    )
                    break
                self._stderr_cond.wait(timeout=min(0.2, remaining))
            else:
                lines = [line for line in self._stderr_lines if line != READY_SENTINEL]
                self._stderr_lines.clear()
                self._stderr_ready = False
                return "\n".join(lines)
        with self._state_lock:
            self._terminate(process)
            self._cleanup_process_locked(process)
        assert failure is not None
        raise failure

    # -- exécution ---------------------------------------------------------

    def execute(
        self,
        args: Sequence[str],
        cancel_check: Callable[[], bool] | None = None,
    ) -> StayOpenResult:
        """Envoie une commande et attend ``{ready}`` (attente bornée).

        ``cancel_check`` est consulté pendant l'attente (à chaque réveil, au
        moins toutes les 200 ms tant que du délai reste disponible) mais
        n'interrompt pas la commande déjà engagée : celle-ci est attendue
        jusqu'à ``{ready}``, l'arrêt du processus ou l'expiration du délai.

        Lève :class:`ExifToolError` si un argument est invalide, si le processus
        n'est pas démarré, si l'écriture sur ``stdin`` échoue ou si le processus
        se termine sans avoir produit ``{ready}``.
        Lève :class:`ExifToolTimeoutError` si le processus ne répond pas dans
        le délai ; le processus est alors arrêté via ``_terminate()``
        (``terminate()``, puis ``kill()`` si nécessaire).
        """
        payload = _encode_stay_open_command(args)

        with self._exec_lock:
            with self._state_lock:
                process = self._process
                if process is None or process.poll() is not None or process.stdin is None:
                    if process is not None:
                        self._cleanup_process_locked(process)
                    raise ExifToolError("Le processus ExifTool -stay_open n'est pas démarré.")
                with self._cond:
                    if self._stdout_eof:
                        self._cleanup_process_locked(process)
                        raise ExifToolError(
                            "Le processus ExifTool s'est arrêté prématurément (flux fermé)."
                        )
                    self._stdout_queue.clear()
                with self._stderr_cond:
                    self._stderr_lines.clear()
                    self._stderr_ready = False
                    self._stderr_eof = False

                try:
                    self._write_stdin_with_deadline(
                        process, payload, self._timeout
                    )
                except (OSError, ValueError) as exc:
                    self._terminate(process)
                    self._cleanup_process_locked(process)
                    raise ExifToolError(
                        f"Écriture vers ExifTool impossible : {exc}"
                    ) from exc

            output_lines: list[str] = []
            cancel_logged = False
            timed_out = False
            start = time.monotonic()

            while True:
                if not cancel_logged and cancel_check is not None and cancel_check():
                    # La commande reste attendue jusqu'à son issue ou au timeout.
                    cancel_logged = True
                    LOGGER.debug("Annulation demandée pendant l'attente de {ready}")
                with self._cond:
                    if self._pop_stdout_locked(output_lines):
                        return StayOpenResult(
                            output="\n".join(output_lines),
                            stderr=self._stderr_result_when_ready(process, start),
                        )

                    if self._stdout_eof:
                        break

                    remaining = self._timeout - (time.monotonic() - start)
                    if remaining <= 0:
                        timed_out = True
                        break

                    if process.poll() is not None:
                        # Laisse _pump_stdout vider les données déjà dans le tube OS.
                        self._cond.wait_for(
                            lambda: self._stdout_eof,
                            timeout=min(0.5, remaining),
                        )
                        if self._pop_stdout_locked(output_lines):
                            return StayOpenResult(
                                output="\n".join(output_lines),
                                stderr=self._stderr_result_when_ready(process, start),
                            )
                        break

                    self._cond.wait(timeout=min(0.2, remaining))

            if timed_out:
                LOGGER.error(
                    "Timeout d'écriture ExifTool (%.0f s) ; arrêt du processus",
                    self._timeout,
                )
                with self._state_lock:
                    self._terminate(process)
                    self._cleanup_process_locked(process)
                raise ExifToolTimeoutError(
                    f"ExifTool n'a pas répondu dans le délai de {self._timeout:.0f} s."
                )

            if process.poll() is None:
                try:
                    process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self._terminate(process)
            returncode = process.returncode
            with self._state_lock:
                self._cleanup_process_locked(process)
            raise ExifToolError(
                f"Le processus ExifTool s'est arrêté prématurément (code {returncode})."
            )


class ExifToolClient:
    """Client de haut niveau : lecture par lots et écriture -stay_open."""

    def __init__(
        self,
        executable: Path | None = None,
        timeout_seconds: float = 120.0,
        write_timeout_seconds: float = 60.0,
        batch_size: int = 200,
    ) -> None:
        if executable is not None:
            self.executable: Path | None = _normalize_executable(executable)
        else:
            self.executable = find_exiftool()
        self.timeout_seconds = _coerce_non_negative_timeout(
            timeout_seconds, 120.0, "timeout_seconds"
        )
        self.write_timeout_seconds = _coerce_non_negative_timeout(
            write_timeout_seconds, 60.0, "write_timeout_seconds"
        )
        self.batch_size = _coerce_batch_size(batch_size, 200)
        self._version_lock = threading.Lock()
        self._version: str | None = None

    @classmethod
    def from_config(
        cls, config: Mapping[str, Any], executable: Path | None = None
    ) -> ExifToolClient:
        """Client réglé par la section ``exiftool`` de la configuration.

        Clés lues : ``batch_size``, ``timeout_seconds`` (lecture),
        ``write_timeout_seconds``. Une clé absente ou à ``None`` garde la valeur
        par défaut du constructeur. À utiliser à la place de ``ExifToolClient()``
        pour appliquer les réglages de configuration.
        """
        raw_section = config.get("exiftool")
        section: Mapping[str, Any] = raw_section if isinstance(raw_section, Mapping) else {}
        timeout_val = section.get("timeout_seconds")
        write_timeout_val = section.get("write_timeout_seconds")
        batch_size_val = section.get("batch_size")
        client = cls(
            executable=executable,
            timeout_seconds=120.0 if timeout_val is None else timeout_val,
            write_timeout_seconds=60.0 if write_timeout_val is None else write_timeout_val,
            batch_size=200 if batch_size_val is None else batch_size_val,
        )
        LOGGER.info(
            "ExifTool : lots de %d fichiers, timeout de lecture %.0f s, d'écriture %.0f s",
            client.batch_size,
            client.timeout_seconds,
            client.write_timeout_seconds,
        )
        return client

    @property
    def available(self) -> bool:
        """Vrai si l'exécutable est défini et répond à ``-ver`` (version mise en cache au premier succès)."""
        if self.executable is None:
            return False
        with self._version_lock:
            if self._version is None:
                self._version = check_exiftool(self.executable)
            return self._version is not None

    @property
    def version(self) -> str | None:
        if self.executable is None:
            return None
        with self._version_lock:
            if self._version is None:
                self._version = check_exiftool(self.executable)
            return self._version

    # -- outils internes ---------------------------------------------------

    def _run(self, args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        """Exécute ExifTool une fois ; arguments en liste, sans shell (lève ``ExifToolError`` si introuvable)."""
        if self.executable is None:
            raise ExifToolError("ExifTool introuvable.")
        return subprocess.run(
            [str(self.executable), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_creation_flags(),
        )

    def _write_argfile(self, lines: Sequence[str]) -> Path:
        """Écrit un fichier d'arguments UTF-8 (un argument par ligne) ; refuse les caractères interdits."""
        for line in lines:
            if "\n" in line or "\r" in line or "\x00" in line:
                raise ExifToolError(
                    f"Argument ExifTool contenant un caractère interdit : {line!r}"
                )
        fd, name = tempfile.mkstemp(prefix="pdfa_exiftool_", suffix=".args")
        argfile = Path(name)
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            _remove_argfile(argfile)
            raise
        try:
            with fh:
                for line in lines:
                    fh.write(line + "\n")
        except UnicodeEncodeError as exc:
            _remove_argfile(argfile)
            raise ExifToolError(
                f"Impossible d'encoder l'argfile ExifTool en UTF-8 : {exc}"
            ) from exc
        except BaseException:
            _remove_argfile(argfile)
            raise
        return argfile

    # -- lecture par lots --------------------------------------------------

    def read_json_batch(self, paths: Sequence[Path], extra_args: Sequence[str] = ()) -> list[dict]:
        """Lit un lot de fichiers en JSON numérique via ``-@ argfile``.

        Effectue une relance unique en cas de timeout, de code retour non nul,
        de sortie vide ou de JSON invalide. Après la relance, une sortie JSON
        valide reste exploitée même si le code retour est non nul (les objets
        ``Error`` par ``SourceFile`` sont traités par l'appelant). Lève
        :class:`ExifToolTimeoutError` si la seconde tentative expire,
        :class:`ExifToolError` si la seconde tentative échoue autrement (ou sans
        relance si l'exécutable est absent, qu'un argument contient un saut de
        ligne ou que la racine JSON n'est pas une liste) ; une éventuelle
        ``OSError`` de lancement n'est pas interceptée.
        """
        if not paths:
            return []
        lines = ["-charset", "filename=utf8", "-json", "-n", *extra_args]
        for path in paths:
            raw = str(path)
            if not path.is_absolute() and raw.startswith(("-", "#")):
                raw = os.path.join(".", raw)
            lines.append(raw)
        argfile = self._write_argfile(lines)
        command = ["-@", str(argfile)]
        try:
            attempt = 1
            while True:
                try:
                    result = self._run(command, timeout=self.timeout_seconds)
                except subprocess.TimeoutExpired as exc:
                    LOGGER.warning(
                        "Timeout du lot ExifTool (tentative %d/2, %d fichiers)",
                        attempt,
                        len(paths),
                    )
                    if attempt >= 2:
                        raise ExifToolTimeoutError(
                            f"Timeout du lot ExifTool après relance ({len(paths)} fichiers)."
                        ) from exc
                    attempt += 1
                    continue
                if result.returncode != 0:
                    LOGGER.warning(
                        "Lot ExifTool en échec (code %d, tentative %d/2) : %s",
                        result.returncode,
                        attempt,
                        result.stderr.strip()[:300],
                    )
                    if attempt < 2:
                        attempt += 1
                        continue
                    # Après relance, un JSON valide reste exploitable malgré le code non nul.
                if not result.stdout.strip():
                    if result.returncode != 0:
                        raise ExifToolError(
                            f"ExifTool a échoué (code {result.returncode}) : "
                            f"{result.stderr.strip()[:300]}"
                        )
                    LOGGER.warning("Sortie ExifTool vide (tentative %d/2)", attempt)
                    if attempt >= 2:
                        raise ExifToolError("Sortie ExifTool vide après relance.")
                    attempt += 1
                    continue
                try:
                    payload = json.loads(result.stdout)
                except json.JSONDecodeError as exc:
                    if result.returncode != 0:
                        raise ExifToolError(
                            f"ExifTool a échoué (code {result.returncode}) : "
                            f"{result.stderr.strip()[:300]}"
                        ) from exc
                    LOGGER.warning("Sortie ExifTool illisible (tentative %d/2)", attempt)
                    if attempt >= 2:
                        raise ExifToolError(
                            f"Sortie JSON d'ExifTool illisible : {exc}"
                        ) from exc
                    attempt += 1
                    continue
                if not isinstance(payload, list):
                    raise ExifToolError("Sortie JSON d'ExifTool inattendue (racine non liste).")
                if result.returncode != 0:
                    LOGGER.warning(
                        "Lot ExifTool en échec (code %d) mais sortie JSON exploitable "
                        "(%d entrée(s))",
                        result.returncode,
                        len(payload),
                    )
                return payload
        finally:
            _remove_argfile(argfile)

    # -- écriture ----------------------------------------------------------

    def stay_open(self, timeout_seconds: float | None = None) -> StayOpenExifTool:
        """Crée (sans démarrer) un processus ``-stay_open`` ; lève :class:`ExifToolError` si introuvable.

        ``timeout_seconds`` permet de borner l'attente des réponses ``{ready}``
        (lecture en pool ou écriture) indépendamment de ``write_timeout_seconds``.
        """
        if self.executable is None:
            raise ExifToolError("ExifTool introuvable.")
        timeout = (
            self.write_timeout_seconds
            if timeout_seconds is None
            else _coerce_non_negative_timeout(
                timeout_seconds, self.write_timeout_seconds, "timeout_seconds"
            )
        )
        return StayOpenExifTool(self.executable, timeout)

    def run_write_batch(self, commands: Sequence[Sequence[str]]) -> subprocess.CompletedProcess[str]:
        """Applique plusieurs commandes d'écriture en un seul processus via ``-@ argfile``.

        Chaque commande est suivie de ``-execute`` (timeout
        ``write_timeout_seconds * 4``). Retourne un ``CompletedProcess`` vide
        de code ``0`` si ``commands`` est vide ; lève :class:`ExifToolError`
        si le code retour est non nul et :class:`ExifToolTimeoutError` en cas
        de dépassement de délai.
        """
        if not commands:
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
        lines: list[str] = ["-charset", "filename=utf8"]
        for index, command in enumerate(commands):
            if index > 0 and "-charset" not in command:
                lines.extend(("-charset", "filename=utf8"))
            lines.extend(command)
            lines.append("-execute")
        argfile = self._write_argfile(lines)
        timeout = self.write_timeout_seconds * 4
        try:
            result = self._run(["-@", str(argfile)], timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise ExifToolTimeoutError(
                f"Timeout du lot d'écriture ExifTool ({len(commands)} commandes, {timeout:.0f} s)."
            ) from exc
        finally:
            _remove_argfile(argfile)
        if result.returncode != 0:
            raise ExifToolError(
                f"ExifTool a échoué (code {result.returncode}) : "
                f"{result.stderr.strip()[:300]}"
            )
        return result