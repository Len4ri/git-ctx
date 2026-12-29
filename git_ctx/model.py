"""Core data model, schema validation, and domain exceptions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .ulid import is_valid_ulid

SCHEMA_VERSION = 1
VALID_KINDS = ("dead_end", "decision", "fact", "howto", "next")
VALID_STATUSES = ("active", "retired")
VALID_ANCHOR_KINDS = ("span", "file", "glob")

MAX_TEXT_LEN = 1024
MAX_WHY_LEN = 1024
MAX_LABEL_LEN = 160
MAX_ANCHORS = 10
MAX_BATCH_NOTES = 20
MAX_NOTE_FILE_BYTES = 65_536


class CtxError(Exception):
    """Operational error (exit code 1)."""


class ValidationError(Exception):
    """Input validation error (exit code 2)."""

    def __init__(self, message: str, example: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.example = example

    def format_message(self) -> str:
        if self.example:
            return f"validation error: {self.message}\nexample: {self.example}"
        return f"validation error: {self.message}"


class RepoError(Exception):
    """Not inside a Git repository (exit code 3)."""


class UnsupportedVersionError(Exception):
    """Note schema version is newer than this binary supports."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_valid_utf8(value: str, field_name: str, as_validation: bool = True) -> None:
    """Reject lone UTF-16 surrogates or unencodable strings."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        msg = f"{field_name} contains invalid Unicode surrogate characters"
        if as_validation:
            raise ValidationError(msg) from exc
        raise ValueError(msg) from exc


def validate_glob_syntax(pattern: str) -> str | None:
    """Validate glob bracket expressions (supporting backslash-escaped `\\[`) and return error if invalid."""
    if not pattern or "\x00" in pattern:
        return "glob pattern cannot be empty or contain NUL"
    try:
        pattern.encode("utf-8")
    except UnicodeEncodeError:
        return "glob pattern contains invalid Unicode surrogates"
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if pattern[i] == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            close = pattern.find("]", j)
            if close == -1:
                return f"unclosed '[' in glob pattern: {pattern!r}"
            body = pattern[j:close]
            k = 0
            while k < len(body):
                if k + 2 < len(body) and body[k + 1] == "-":
                    if ord(body[k]) > ord(body[k + 2]):
                        return f"invalid character range '{body[k]}-{body[k + 2]}' in glob pattern: {pattern!r}"
                    k += 3
                else:
                    k += 1
            i = close + 1
        else:
            i += 1
    return None


@dataclass
class Span:
    lines: int
    start_hint: int
    sha256: str
    head: str | None = None
    tail: str | None = None
    ws_sha256: str | None = None
    ws_head: str | None = None
    ws_tail: str | None = None
    occurrences: int = 1

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "lines": self.lines,
            "start_hint": self.start_hint,
            "sha256": self.sha256,
        }
        if self.head:
            d["head"] = self.head
        if self.tail:
            d["tail"] = self.tail
        if self.ws_sha256:
            d["ws_sha256"] = self.ws_sha256
        if self.ws_head:
            d["ws_head"] = self.ws_head
        if self.ws_tail:
            d["ws_tail"] = self.ws_tail
        if self.occurrences != 1:
            d["occurrences"] = self.occurrences
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Span:
        if not isinstance(raw, dict):
            raise ValueError("span must be an object")
        lines = raw.get("lines")
        start_hint = raw.get("start_hint")
        sha256 = raw.get("sha256")
        if not isinstance(lines, int) or isinstance(lines, bool) or lines < 1 or lines > 500:
            raise ValueError("span.lines must be an integer between 1 and 500")
        if not isinstance(start_hint, int) or isinstance(start_hint, bool) or start_hint < 1:
            raise ValueError("span.start_hint must be a positive integer")
        if not isinstance(sha256, str) or len(sha256) != 64:
            raise ValueError("span.sha256 must be a 64-char hex digest")

        def _opt_hash(key: str, expected_len: int | None = None) -> str | None:
            val = raw.get(key)
            if val is None:
                return None
            if not isinstance(val, str):
                raise ValueError(f"span.{key} must be a string")
            ensure_valid_utf8(val, f"span.{key}", as_validation=False)
            if expected_len is not None and len(val) != expected_len:
                raise ValueError(f"span.{key} must be {expected_len} chars")
            return val

        occ = raw.get("occurrences", 1)
        if not isinstance(occ, int) or isinstance(occ, bool) or occ < 1:
            occ = 1
        return cls(
            lines=lines,
            start_hint=start_hint,
            sha256=sha256,
            head=_opt_hash("head"),
            tail=_opt_hash("tail"),
            ws_sha256=_opt_hash("ws_sha256", 64),
            ws_head=_opt_hash("ws_head"),
            ws_tail=_opt_hash("ws_tail"),
            occurrences=occ,
        )


@dataclass
class Anchor:
    kind: str  # "span" | "file" | "glob"
    path: str
    span: Span | None = None
    sha256: str | None = None
    label: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"kind": self.kind, "path": self.path}
        if self.span is not None:
            d["span"] = self.span.to_dict()
        if self.sha256 is not None:
            d["sha256"] = self.sha256
        if self.label:
            d["label"] = self.label
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Anchor:
        if not isinstance(raw, dict):
            raise ValueError("anchor must be an object")
        path = raw.get("path")
        if not isinstance(path, str) or not path:
            raise ValueError("anchor.path must be a non-empty string")
        ensure_valid_utf8(path, "anchor.path", as_validation=False)
        kind = raw.get("kind")
        if kind is None:
            if "span" in raw:
                kind = "span"
            elif "sha256" in raw:
                kind = "file"
            else:
                kind = "glob"
        if kind not in VALID_ANCHOR_KINDS:
            raise ValueError(f"invalid anchor kind: {kind}")
        if kind == "glob":
            glob_err = validate_glob_syntax(path)
            if glob_err:
                raise ValueError(glob_err)
        span = Span.from_dict(raw["span"]) if kind == "span" else None
        sha256 = raw.get("sha256")
        if kind == "file" and (not isinstance(sha256, str) or len(sha256) != 64):
            raise ValueError("file anchor requires 64-char sha256")
        label = raw.get("label")
        if label is not None:
            if not isinstance(label, str):
                label = None
            else:
                ensure_valid_utf8(label, "anchor.label", as_validation=False)
        return cls(kind=kind, path=path, span=span, sha256=sha256, label=label)


@dataclass
class Note:
    v: int
    id: str
    kind: str
    text: str
    why: str | None = None
    anchors: list[Anchor] = field(default_factory=list)
    status: str = "active"
    retired_reason: str | None = None
    superseded_by: str | None = None
    branch: str | None = None
    commit: str | None = None
    client: str | None = None
    session: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "v": self.v,
            "id": self.id,
            "kind": self.kind,
            "text": self.text,
        }
        if self.why is not None:
            d["why"] = self.why
        d["anchors"] = [a.to_dict() for a in self.anchors]
        d["status"] = self.status
        if self.retired_reason is not None:
            d["retired_reason"] = self.retired_reason
        if self.superseded_by is not None:
            d["superseded_by"] = self.superseded_by
        if self.branch is not None:
            d["branch"] = self.branch
        if self.commit is not None:
            d["commit"] = self.commit
        if self.client is not None:
            d["client"] = self.client
        if self.session is not None:
            d["session"] = self.session
        d["created_at"] = self.created_at
        d["updated_at"] = self.updated_at
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Note:
        if not isinstance(raw, dict):
            raise ValueError("note payload must be a JSON object")
        version = raw.get("v")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise ValueError("note.v must be a positive integer")
        if version > SCHEMA_VERSION:
            raise UnsupportedVersionError(f"unsupported note version v={version}")
        note_id = raw.get("id")
        if not isinstance(note_id, str) or not is_valid_ulid(note_id):
            raise ValueError("note.id must be a valid ULID")
        kind = raw.get("kind")
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid note kind: {kind}")
        text = raw.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("note.text must be a non-empty string")
        ensure_valid_utf8(text, "note.text", as_validation=False)
        why = raw.get("why")
        if why is not None:
            if not isinstance(why, str):
                raise ValueError("note.why must be a string or null")
            ensure_valid_utf8(why, "note.why", as_validation=False)
        anchors_raw = raw.get("anchors", [])
        if not isinstance(anchors_raw, list):
            raise ValueError("note.anchors must be a list")
        anchors = [Anchor.from_dict(a) for a in anchors_raw]
        status = raw.get("status", "active")
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid note status: {status}")

        def _opt_str(key: str) -> str | None:
            val = raw.get(key)
            if isinstance(val, str):
                ensure_valid_utf8(val, f"note.{key}", as_validation=False)
                return val
            return None

        return cls(
            v=version,
            id=note_id,
            kind=kind,
            text=text,
            why=why,
            anchors=anchors,
            status=status,
            retired_reason=_opt_str("retired_reason"),
            superseded_by=_opt_str("superseded_by"),
            branch=_opt_str("branch"),
            commit=_opt_str("commit"),
            client=_opt_str("client"),
            session=_opt_str("session"),
            created_at=_opt_str("created_at") or utc_now_iso(),
            updated_at=_opt_str("updated_at") or utc_now_iso(),
        )


@dataclass
class EvaluatedNote:
    note: Note
    visibility: str  # "private" | "shared"
    validity: str    # "current" | "needs_check" | "code_changed" | "moved" | "gone" | "retired"
    reason: str | None = None
    moved_to: str | None = None
    moved_start_line: int | None = None
    moved_anchor_index: int | None = None
    matched_paths: list[str] = field(default_factory=list)
    resolved_lines: dict[int, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = self.note.to_dict()
        d["visibility"] = self.visibility
        d["validity"] = self.validity
        if self.reason:
            d["validity_reason"] = self.reason
        if self.moved_to:
            d["moved_to"] = self.moved_to
        if self.moved_start_line is not None:
            d["moved_start_line"] = self.moved_start_line
        if self.matched_paths:
            d["matched_paths"] = self.matched_paths
        if self.resolved_lines:
            d["resolved_lines"] = {str(k): v for k, v in self.resolved_lines.items()}
        return d


def validate_new_note_fields(
    kind: str,
    text: str,
    why: str | None,
    anchors: list[Anchor],
) -> None:
    if kind not in VALID_KINDS:
        raise ValidationError(
            f"unknown kind '{kind}'; expected one of: {', '.join(VALID_KINDS)}",
            example='git ctx note dead_end "Polling localStorage" --why "Loop in Safari 17" --at src/auth.ts:10-25',
        )
    if not text or not text.strip():
        raise ValidationError(
            "note text cannot be empty",
            example=f'git ctx note {kind} "Describe what was learned" --at path/to/file.py:10-20',
        )
    ensure_valid_utf8(text, "note text", as_validation=True)
    if len(text) > MAX_TEXT_LEN:
        raise ValidationError(
            f"note text exceeds {MAX_TEXT_LEN} characters ({len(text)} given); keep notes concise",
        )
    if why is not None:
        ensure_valid_utf8(why, "--why", as_validation=True)
        if len(why) > MAX_WHY_LEN:
            raise ValidationError(
                f"--why exceeds {MAX_WHY_LEN} characters ({len(why)} given)",
            )
    if kind == "dead_end" and (not why or not why.strip()):
        raise ValidationError(
            "dead_end requires --why with the observed failure and conditions",
            example='git ctx note dead_end "LocalStorage polling" --why "Refresh loop in multi-tab test (Safari 17)" --at src/auth.ts:10-25',
        )
    if kind == "decision" and (not why or not why.strip()):
        raise ValidationError(
            "decision requires --why with the rationale",
            example='git ctx note decision "Use BroadcastChannel for refresh" --why "Per-tab locks cannot coordinate tabs" --at src/auth.ts',
        )
    if kind == "fact" and not anchors:
        raise ValidationError(
            "fact requires at least one --at anchor (span, file, or glob)",
            example='git ctx note fact "refresh() retries once on 401" --at src/auth.ts:10-25',
        )
    if len(anchors) > MAX_ANCHORS:
        raise ValidationError(f"at most {MAX_ANCHORS} anchors allowed per note")
