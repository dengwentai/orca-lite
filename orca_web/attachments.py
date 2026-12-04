from __future__ import annotations

import base64
import binascii
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import BinaryIO, Callable, Dict, Iterable, Optional, Tuple

from .models import (
    Attachment,
    NotFoundError,
    ValidationError,
    new_id,
    utc_now_iso,
)
from .store import Store

MAX_ATTACHMENT_BODY_BYTES = 15 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
ALLOWED_IMAGE_TYPES: Dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _matches_image_magic(media_type: str, data: bytes) -> bool:
    if media_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if media_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if media_type == "image/gif":
        return data.startswith(b"GIF87a") or data.startswith(b"GIF89a")
    if media_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _sanitize_attachment_filename(raw: Optional[str], ext: str) -> str:
    fallback = f"image{ext}"
    if not isinstance(raw, str):
        return fallback
    cleaned = raw.replace("\\", "/").split("/")[-1]
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", cleaned).strip()
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:128]


class AttachmentStore:
    def __init__(self, store: Store, db_path: str) -> None:
        self.store = store
        self._temp_dir: Optional[Path] = None
        if db_path == ":memory:":
            self._temp_dir = Path(tempfile.mkdtemp(prefix="orca_att_"))
            try:
                os.chmod(self._temp_dir, 0o700)
            except OSError:
                pass
            self.attachments_dir = self._temp_dir
        else:
            self.attachments_dir = Path(db_path).expanduser().resolve().parent / "attachments"

    def write_attachment_file(
        self,
        session_id: str,
        att_id: str,
        ext: str,
        writer: Callable[[BinaryIO], None],
    ) -> Path:
        session_dir = self.attachments_dir / session_id
        self.attachments_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.attachments_dir, 0o700)
            os.chmod(session_dir, 0o700)
        except OSError:
            pass
        disk_path = session_dir / f"{att_id}{ext}"
        fd = os.open(str(disk_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            try:
                fh = os.fdopen(fd, "wb")
            except Exception:
                os.close(fd)
                raise
            with fh:
                writer(fh)
                fh.flush()
        except Exception:
            self.cleanup_attachment_file(str(disk_path))
            raise
        try:
            os.chmod(disk_path, 0o600)
        except OSError:
            pass
        return disk_path

    def create_attachment(
        self,
        session_id: str,
        media_type: str,
        data_base64: str,
        filename: Optional[str] = None,
    ) -> Attachment:
        if self.store.get_session(session_id) is None:
            raise NotFoundError(f"Session not found: {session_id}")
        clean_type = media_type.strip().lower() if isinstance(media_type, str) else ""
        ext = ALLOWED_IMAGE_TYPES.get(clean_type)
        if ext is None:
            raise ValidationError(
                "Unsupported image media_type; allowed: image/png, image/jpeg, image/webp, image/gif"
            )
        if not isinstance(data_base64, str) or not data_base64.strip():
            raise ValidationError("data_base64 is required")
        compact_b64 = "".join(data_base64.split())
        try:
            raw_bytes = base64.b64decode(compact_b64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValidationError("Invalid base64 image data") from exc
        if not raw_bytes:
            raise ValidationError("Attachment data cannot be empty")
        if len(raw_bytes) > MAX_ATTACHMENT_BYTES:
            raise ValidationError("Attachment exceeds maximum size of 10MB")
        if not _matches_image_magic(clean_type, raw_bytes):
            raise ValidationError("Image bytes do not match declared media_type")

        safe_name = _sanitize_attachment_filename(filename, ext)
        att_id = new_id()
        disk_path = self.write_attachment_file(
            session_id,
            att_id,
            ext,
            lambda fh: fh.write(raw_bytes),
        )
        att = Attachment(
            id=att_id,
            session_id=session_id,
            filename=safe_name,
            media_type=clean_type,
            size=len(raw_bytes),
            disk_path=str(disk_path),
            created_at=utc_now_iso(),
        )
        try:
            return self.store.create_attachment(att)
        except Exception:
            self.cleanup_attachment_file(str(disk_path))
            raise

    def clone_attachment_for_session(
        self,
        source_attachment_id: str,
        target_session_id: str,
        expected_source_session_id: Optional[str] = None,
    ) -> Optional[Attachment]:
        source = self.store.get_attachment(source_attachment_id)
        if source is None:
            return None
        if expected_source_session_id and source.session_id != expected_source_session_id:
            return None
        src_path = Path(source.disk_path)
        if not src_path.is_file():
            return None
        ext = ALLOWED_IMAGE_TYPES.get(source.media_type) or src_path.suffix or ".png"
        cloned_id = new_id()
        try:
            with open(src_path, "rb") as src_fh:
                dst_path = self.write_attachment_file(
                    target_session_id,
                    cloned_id,
                    ext,
                    lambda dst_fh: shutil.copyfileobj(src_fh, dst_fh),
                )
        except OSError:
            return None
        cloned = Attachment(
            id=cloned_id,
            session_id=target_session_id,
            filename=source.filename,
            media_type=source.media_type,
            size=source.size,
            disk_path=str(dst_path),
            created_at=utc_now_iso(),
        )
        try:
            return self.store.create_attachment(cloned)
        except Exception:
            self.cleanup_attachment_file(str(dst_path))
            raise

    def get_attachment(self, attachment_id: str) -> Attachment:
        att = self.store.get_attachment(attachment_id)
        if att is None:
            raise NotFoundError(f"Attachment not found: {attachment_id}")
        return att

    def read_attachment_bytes(self, attachment_id: str) -> Tuple[Attachment, bytes]:
        att = self.get_attachment(attachment_id)
        file_path = Path(att.disk_path)
        if not file_path.is_file():
            raise NotFoundError(f"Attachment file not found: {attachment_id}")
        return att, file_path.read_bytes()

    def delete_attachment(self, attachment_id: str) -> None:
        att = self.get_attachment(attachment_id)
        self.store.delete_attachment(attachment_id)
        self.cleanup_attachment_file(att.disk_path)

    def cleanup_attachment_file(self, disk_path: str) -> None:
        if not disk_path:
            return
        target = Path(disk_path)
        try:
            if target.exists():
                target.unlink()
        except OSError:
            pass
        parent = target.parent
        if parent != self.attachments_dir:
            try:
                parent.rmdir()
            except OSError:
                pass

    def cleanup_session_attachments(self, session_id: str) -> None:
        for att in self.store.list_attachments_for_session(session_id):
            self.cleanup_attachment_file(att.disk_path)
        session_dir = self.attachments_dir / session_id
        if session_dir.is_dir():
            shutil.rmtree(session_dir, ignore_errors=True)

    def cleanup_attachments(self, session_ids: Iterable[str]) -> None:
        for session_id in session_ids:
            self.cleanup_session_attachments(session_id)

    def cleanup_worktree_attachments(self, worktree_id: str) -> None:
        self.cleanup_attachments(rec.id for rec in self.store.list_sessions(worktree_id))

    def cleanup_repo_attachments(self, repo_id: str) -> None:
        for wt in self.store.list_worktrees(repo_id):
            self.cleanup_worktree_attachments(wt.id)

    def close(self) -> None:
        if self._temp_dir is not None:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
