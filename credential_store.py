"""Local OAuth credential storage.

Windows uses the current-user DPAPI as the primary store. Windows Credential
Manager is retained only as a bounded fallback for machines where DPAPI is
unavailable, and old chunked records remain readable for migration.
"""

from __future__ import annotations

import base64
import copy
import ctypes
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

_WIN_DPAPI = None
_WIN_CREDENTIALS = None
_CM_CHUNK_SIZE = 4000
_CM_FALLBACK_MAX_BYTES = 4096


def _get_win_dpapi():
    """Cache crypt32/kernel32 handles used for DPAPI."""
    global _WIN_DPAPI
    if _WIN_DPAPI is None:
        from ctypes import wintypes

        class Blob(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD),
                        ("data", ctypes.POINTER(ctypes.c_ubyte))]

        crypto = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        crypto.CryptProtectData.restype = wintypes.BOOL
        crypto.CryptUnprotectData.restype = wintypes.BOOL
        _WIN_DPAPI = (Blob, crypto, kernel)
    return _WIN_DPAPI


def _get_win_credentials():
    """Return the Windows Credential Manager API used by the guarded fallback."""
    global _WIN_CREDENTIALS
    if _WIN_CREDENTIALS is None:
        class Credential(ctypes.Structure):
            _fields_ = [
                ("flags", ctypes.c_uint32),
                ("type", ctypes.c_uint32),
                ("target_name", ctypes.c_wchar_p),
                ("comment", ctypes.c_wchar_p),
                ("last_written", ctypes.c_byte * 8),
                ("blob_size", ctypes.c_uint32),
                ("blob", ctypes.POINTER(ctypes.c_ubyte)),
                ("persist", ctypes.c_uint32),
                ("attribute_count", ctypes.c_uint32),
                ("attributes", ctypes.c_void_p),
                ("target_alias", ctypes.c_wchar_p),
                ("user_name", ctypes.c_wchar_p),
            ]

        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi.CredWriteW.argtypes = [ctypes.POINTER(Credential), ctypes.c_uint32]
        advapi.CredWriteW.restype = ctypes.c_int
        advapi.CredReadW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32,
                                     ctypes.c_uint32,
                                     ctypes.POINTER(ctypes.POINTER(Credential))]
        advapi.CredReadW.restype = ctypes.c_int
        advapi.CredDeleteW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32,
                                       ctypes.c_uint32]
        advapi.CredDeleteW.restype = ctypes.c_int
        advapi.CredFree.argtypes = [ctypes.c_void_p]
        advapi.CredFree.restype = None
        _WIN_CREDENTIALS = Credential, advapi
    return _WIN_CREDENTIALS


class CredentialStore:
    def __init__(self, root: Path):
        self.root = root
        self._cache: dict[str, tuple[int, int, dict]] = {}
        digest = hashlib.sha256(str(root.resolve()).casefold().encode()).hexdigest()
        self._credential_namespace = digest[:16]

    def _path(self, id_: str) -> Path:
        if not re.fullmatch(r"(?:ag|cg)-[a-f0-9]{24}", id_):
            raise ValueError("Invalid credential reference")
        return self.root / (id_ + ".json")

    @staticmethod
    def _dpapi(data: bytes, *, decrypt=False) -> bytes:
        Blob, crypto, kernel = _get_win_dpapi()
        buffer = ctypes.create_string_buffer(data)
        source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
        result = Blob()
        operation = crypto.CryptUnprotectData if decrypt else crypto.CryptProtectData
        if not operation(ctypes.byref(source), None, None, None, None, 1,
                         ctypes.byref(result)):
            raise OSError("Windows credential protection failed")
        try:
            return ctypes.string_at(result.data, result.size)
        finally:
            kernel.LocalFree(ctypes.cast(result.data, ctypes.c_void_p))

    @staticmethod
    def _credential_target(id_: str, index: int, namespace: str | None = None) -> str:
        if namespace:
            return f"turn-model-free:{namespace}:{id_}:{index}"
        return f"turn-model-free:{id_}:{index}"

    def _credential_targets(self, id_: str, index: int,
                            namespace: str | None = None) -> tuple[str, ...]:
        current = self._credential_target(id_, index, namespace or self._credential_namespace)
        legacy = self._credential_target(id_, index)
        return (current, legacy) if current != legacy else (current,)

    def _credential_write(self, id_: str, data: bytes) -> int:
        Credential, advapi = _get_win_credentials()
        chunks = [data[i:i + _CM_CHUNK_SIZE]
                  for i in range(0, len(data), _CM_CHUNK_SIZE)] or [b""]
        try:
            for index, chunk in enumerate(chunks):
                buffer = ((ctypes.c_ubyte * len(chunk)).from_buffer_copy(chunk)
                          if chunk else None)
                record = Credential()
                record.type = 1
                record.target_name = self._credential_target(
                    id_, index, self._credential_namespace)
                record.blob_size = len(chunk)
                record.blob = (ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
                               if buffer is not None else None)
                record.persist = 2
                record.user_name = os.environ.get("USERNAME") or "turn-model-free"
                if not advapi.CredWriteW(ctypes.byref(record), 0):
                    raise OSError(f"Windows Credential Manager write failed: "
                                  f"{ctypes.get_last_error()}")
        except Exception:
            self._credential_delete_indices(id_, range(len(chunks)),
                                            namespace=self._credential_namespace)
            raise
        return len(chunks)

    def _credential_read(self, id_: str, count: int,
                         namespace: str | None = None) -> bytes:
        Credential, advapi = _get_win_credentials()
        chunks = []
        for index in range(count):
            pointer = ctypes.POINTER(Credential)()
            error = None
            for target in self._credential_targets(id_, index, namespace):
                if advapi.CredReadW(target, 1, 0, ctypes.byref(pointer)):
                    break
                error = ctypes.get_last_error()
            else:
                raise OSError(f"Windows Credential Manager read failed: {error}")
            try:
                record = pointer.contents
                chunks.append(ctypes.string_at(record.blob, record.blob_size)
                              if record.blob_size else b"")
            finally:
                advapi.CredFree(ctypes.cast(pointer, ctypes.c_void_p))
        return b"".join(chunks)

    def _credential_delete(self, id_: str, count: int,
                           namespace: str | None = None) -> None:
        self._credential_delete_indices(id_, range(max(1, count)), namespace=namespace)

    def _credential_delete_indices(self, id_: str, indices, *,
                                   namespace: str | None = None) -> None:
        _, advapi = _get_win_credentials()
        for index in indices:
            for target in self._credential_targets(id_, index, namespace):
                advapi.CredDeleteW(target, 1, 0)

    @staticmethod
    def _read_envelope(path: Path) -> dict:
        try:
            value = json.loads(path.read_bytes())
        except (OSError, ValueError, TypeError):
            return {}
        return value if isinstance(value, dict) else {}

    def save(self, id_: str, value: dict) -> None:
        path = self._path(id_)
        data = json.dumps(value, ensure_ascii=True, allow_nan=False).encode()
        previous = self._read_envelope(path)
        cm_written = False
        envelope: dict
        try:
            if os.name == "nt":
                try:
                    protected = self._dpapi(data)
                    envelope = {
                        "version": 1,
                        "protection": "windows-dpapi-user",
                        "payload": base64.b64encode(protected).decode(),
                    }
                except OSError as exc:
                    if len(data) > _CM_FALLBACK_MAX_BYTES:
                        raise OSError(
                            "Windows DPAPI unavailable and credential record is "
                            "too large for the bounded Credential Manager fallback"
                        ) from exc
                    chunks = self._credential_write(id_, data)
                    cm_written = True
                    envelope = {
                        "version": 3,
                        "protection": "windows-credential-manager",
                        "namespace": self._credential_namespace,
                        "chunks": chunks,
                    }
            else:
                envelope = {
                    "version": 1,
                    "protection": "posix-private-file",
                    "payload": base64.b64encode(data).decode(),
                }

            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.root.is_symlink():
                raise OSError("Credential directory must not be a symbolic link")
            if os.name != "nt":
                self.root.chmod(0o700)
            name = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.root, prefix=".credential-",
                                                 delete=False) as file:
                    name = file.name
                    if os.name != "nt":
                        os.chmod(name, 0o600)
                    file.write(json.dumps(envelope, ensure_ascii=True).encode())
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(name, path)
                name = None
            finally:
                if name is not None:
                    Path(name).unlink(missing_ok=True)
        except Exception:
            if cm_written:
                self._credential_delete(id_, int(envelope.get("chunks", 1)),
                                        namespace=envelope.get("namespace"))
            raise

        if os.name == "nt" and previous.get("protection") == "windows-credential-manager":
            old_count = int(previous.get("chunks", 1))
            old_namespace = previous.get("namespace")
            if cm_written and old_namespace == self._credential_namespace:
                new_count = int(envelope.get("chunks", 1))
                self._credential_delete_indices(
                    id_, range(new_count, old_count), namespace=old_namespace)
            else:
                self._credential_delete(id_, old_count, namespace=old_namespace)
        try:
            stat = path.stat()
            self._cache[id_] = (stat.st_mtime_ns, stat.st_size, copy.deepcopy(value))
        except OSError:
            self._cache.pop(id_, None)

    def load(self, id_: str) -> dict:
        path = self._path(id_)
        stat = path.stat()
        cached = self._cache.get(id_)
        if cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return copy.deepcopy(cached[2])
        data = path.read_bytes()
        if len(data) > 8 * 1024 * 1024:
            raise OSError("Credential record too large")
        envelope = json.loads(data)
        protection = envelope.get("protection")
        if protection == "windows-credential-manager":
            if os.name != "nt":
                raise OSError("Windows Credential Manager requires the original Windows user")
            payload = self._credential_read(id_, int(envelope.get("chunks", 1)),
                                            namespace=envelope.get("namespace"))
        else:
            payload = base64.b64decode(envelope["payload"], validate=True)
            if protection == "windows-dpapi-user":
                if os.name != "nt":
                    raise OSError("Windows credentials require the original Windows user")
                payload = self._dpapi(payload, decrypt=True)
            elif protection != "posix-private-file" or os.name == "nt":
                raise OSError("Unexpected credential protection")
        value = json.loads(payload)
        if not isinstance(value, dict):
            raise OSError("Invalid credential record")
        self._cache[id_] = (stat.st_mtime_ns, stat.st_size, copy.deepcopy(value))
        return value

    def delete(self, id_: str) -> None:
        self._cache.pop(id_, None)
        path = self._path(id_)
        envelope = self._read_envelope(path)
        if os.name == "nt" and envelope.get("protection") == "windows-credential-manager":
            self._credential_delete(id_, int(envelope.get("chunks", 1)),
                                    namespace=envelope.get("namespace"))
        path.unlink(missing_ok=True)
