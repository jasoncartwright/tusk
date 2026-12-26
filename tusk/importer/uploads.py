"""Uploaded files, kept between choosing one and importing it.

They live in a private temporary directory, belong to the user who uploaded
them, and are deleted after the import, after an hour, on sign-out and when
the process ends.
"""

from __future__ import annotations

import functools
import secrets
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from django.contrib.auth.signals import user_logged_out
from django.dispatch import receiver

KEEP_SECONDS = 3600
MAX_PER_USER = 5


@dataclass(frozen=True)
class Upload:
    owner_id: int
    token: str
    name: str
    path: Path
    at: float = field(default_factory=time.monotonic)


@functools.cache
def _directory() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="tusk-imports-")


class Uploads:
    def __init__(self):
        self._items: dict[str, Upload] = {}

    def add(self, owner_id: int, file) -> Upload:
        """Keep an uploaded file. Blocking: call it in a thread."""
        self.sweep()
        mine = [u for u in self._items.values() if u.owner_id == owner_id]
        for old in mine[: len(mine) - MAX_PER_USER + 1]:
            self.remove(old)
        token = secrets.token_urlsafe(18)
        path = Path(_directory().name) / token
        with open(path, "xb") as out:
            for chunk in file.chunks():
                out.write(chunk)
        upload = Upload(owner_id, token, file.name or "", path)
        self._items[token] = upload
        return upload

    def get(self, owner_id: int, token: str) -> Upload | None:
        self.sweep()
        upload = self._items.get(token)
        return upload if upload is not None and upload.owner_id == owner_id else None

    def take(self, upload: Upload) -> bool:
        """Claim a file for its import, so that a second click can't import it
        again. False if it's already claimed."""
        return self._items.pop(upload.token, None) is not None

    def put_back(self, upload: Upload) -> None:
        self._items[upload.token] = upload

    def remove(self, upload: Upload) -> None:
        self._items.pop(upload.token, None)
        upload.path.unlink(missing_ok=True)

    def sweep(self) -> None:
        cutoff = time.monotonic() - KEEP_SECONDS
        for upload in [u for u in self._items.values() if u.at < cutoff]:
            self.remove(upload)

    def forget(self, owner_id: int) -> None:
        for upload in [u for u in self._items.values() if u.owner_id == owner_id]:
            self.remove(upload)


uploads = Uploads()


@receiver(user_logged_out)
def forget_uploads(sender, request, user, **kwargs):
    if user is not None:
        uploads.forget(user.pk)
