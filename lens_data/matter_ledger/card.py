"""Validated bilingual updates, with Turn-1 origin grounding and a single SQLite commit."""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import urllib.parse
from typing import Mapping, Optional

from ..session_archive import archive_path, read_native, snapshot_backup
from .policy import RefVerificationError, load_policy_overlay, resolve_xdg_paths, verify_session_ref
from .store import VALID_TRACE_KINDS, LedgerError, SqliteLedgerStore, validate_reviewed_copy

_FIELDS = {
    "seedText": "title",
    "brief": "summary",
    "doneWhen": "done_when",
    "nextAction": "next_action",
    "summary": "trace",
}
_OPTIONAL_KEYS = {"code", "originRef", "splitFrom", "category", "projectGroup"}
_SESSION_REF_RE = re.compile(r"^(?:session|conversation)://([\w.:-]+)(?:#turn=([1-9][0-9]{0,8}))?$")


def _validate_external_or_session_ref(raw_ref: str, *, home: Path, require_turn: bool) -> Optional[tuple[str, int]]:
    cleaned = raw_ref.strip()
    if cleaned.lower().startswith(("session://", "conversation://")):
        try:
            verify_session_ref(cleaned, environ=dict(os.environ, HOME=str(home)), require_turn=require_turn)
        except RefVerificationError as exc:
            raise LedgerError(exc.code, str(exc)) from exc
        m = _SESSION_REF_RE.fullmatch(cleaned)
        if not m:
            raise LedgerError("ERR_INVALID_REF", "Invalid session reference")
        return m.group(1), int(m.group(2) or 1)

    if cleaned.lower().startswith(("extchat://", "https://", "http://")):
        parsed = urllib.parse.urlsplit(cleaned)
        if parsed.scheme in ("extchat", "https", "http") and parsed.netloc and not any(c.isspace() for c in cleaned):
            return None
    raise LedgerError("ERR_INVALID_REF", "Use session://<id>#turn=<n>, extchat://<source>/<slug>, or https://...")


def _enforce_origin_and_coalescing_gates(
    *,
    sid: str,
    turn_n: int,
    seed_zh: str,
    origin_ref: Optional[str],
    split_from: Optional[str],
    home: Path,
    ledger_path: Path,
) -> None:
    """Block subagent primary anchors, duplicate same-session splits, and ungrounded late-turn tail slicing."""
    conv_path = archive_path(home)
    if conv_path.is_file():
        with closing(read_native(conv_path)) as con:
            row = con.execute("SELECT turns, system, title FROM conversations WHERE id=?", (sid,)).fetchone()
            if row is not None:
                total_turns, is_system, _title = int(row[0] or 0), int(row[1] or 0), str(row[2] or "")
                if is_system:
                    raise LedgerError(
                        "ERR_SUBAGENT_ORIGIN",
                        "Automated subagent logs cannot anchor a new matter; cite the human conversation instead",
                    )
                if total_turns >= 5 and turn_n >= 4 and not origin_ref and not split_from:
                    t1_row = con.execute(
                        "SELECT body FROM messages WHERE session=? AND turn=1 AND role IN ('user','intent') ORDER BY pos LIMIT 1",
                        (sid,),
                    ).fetchone()
                    t1_preview = " ".join(str(t1_row[0] if t1_row else "").split())[:120]
                    raise LedgerError(
                        "ERR_TAIL_SLICE_UNGROUNDED",
                        f"Refusing to create a standalone matter from late turn #{turn_n}/{total_turns} without Turn-1 originRef or splitFrom. "
                        f"Turn 1 asked: {t1_preview!r}",
                    )

    if origin_ref:
        orig_parsed = _validate_external_or_session_ref(origin_ref, home=home, require_turn=True)
        if orig_parsed is None or orig_parsed[0] != sid or orig_parsed[1] > 3:
            raise LedgerError("ERR_ORIGIN_REF", "originRef must point to turns 1..3 of the same conversation")

    if ledger_path.is_file() and not split_from:
        with closing(read_native(ledger_path)) as lcon:
            hit = lcon.execute(
                """
                SELECT DISTINCT m.code, m.seed_text
                FROM matters m
                LEFT JOIN traces t ON t.matter_id = m.id
                WHERE m.status_gate != 'resolved'
                  AND m.seed_text != :seed_zh
                  AND (
                    m.resume_point LIKE :pref
                    OR t.raw_ref LIKE :pref
                  )
                LIMIT 1
                """,
                {"pref": f"session://{sid}%", "seed_zh": seed_zh},
            ).fetchone()
            if hit is not None:
                raise LedgerError(
                    "ERR_SAME_SESSION_OPEN",
                    f"Conversation already belongs to open matter {hit[0]} ({hit[1]}); pass code={hit[0]!r} to update it or splitFrom={hit[0]!r}",
                )


def check_card(payload: Mapping, home: Path) -> dict:
    required = set(_FIELDS) | {"kind", "rawRef"}
    if (
        not isinstance(payload, dict)
        or not required <= payload.keys()
        or payload.keys() - required - _OPTIONAL_KEYS
    ):
        raise LedgerError(
            "ERR_CARD_FIELDS",
            "Expected seedText, brief, doneWhen, nextAction, summary, kind, rawRef and optional code/originRef/splitFrom/category/projectGroup",
        )
    code = payload.get("code")
    if code is not None and (not isinstance(code, str) or not re.fullmatch(r"m-[0-9a-f]{4}", code)):
        raise LedgerError("ERR_CARD_FIELDS", "Invalid matter code")
    split_from = payload.get("splitFrom")
    if split_from is not None and (not isinstance(split_from, str) or not re.fullmatch(r"m-[0-9a-f]{4}", split_from)):
        raise LedgerError("ERR_CARD_FIELDS", "Invalid splitFrom matter code")
    origin_ref = payload.get("originRef")
    if origin_ref is not None and (not isinstance(origin_ref, str) or not origin_ref.strip()):
        raise LedgerError("ERR_CARD_FIELDS", "originRef must be a non-empty turn URI")

    result: dict = {}
    for key, slot in _FIELDS.items():
        pair = payload[key]
        if (
            not isinstance(pair, dict)
            or pair.keys() != {"en", "zh-CN"}
            or not all(isinstance(v, str) and v.strip() for v in pair.values())
        ):
            raise LedgerError("ERR_COPY_LANGUAGE", f"{key} requires English and Chinese text")
        en, zh = validate_reviewed_copy(pair["en"], pair["zh-CN"], slot=slot)
        result[key] = {"en": en, "zh-CN": zh}

    for opt_label in ("category", "projectGroup"):
        if payload.get(opt_label) is not None:
            pair = payload[opt_label]
            if (
                not isinstance(pair, dict)
                or pair.keys() != {"en", "zh-CN"}
                or not all(isinstance(v, str) and v.strip() for v in pair.values())
            ):
                raise LedgerError("ERR_COPY_LANGUAGE", f"{opt_label} requires English and Chinese text")
            en_l, zh_l = validate_reviewed_copy(pair["en"], pair["zh-CN"], slot="label")
            result[opt_label] = {"en": en_l, "zh-CN": zh_l}

    if (
        not isinstance(payload["kind"], str)
        or payload["kind"] not in VALID_TRACE_KINDS
        or not isinstance(payload["rawRef"], str)
    ):
        raise LedgerError("ERR_CARD_FIELDS", "Invalid event kind or source")

    sess_turn = _validate_external_or_session_ref(payload["rawRef"], home=home, require_turn=True)
    env = dict(os.environ, HOME=str(home))
    ledger_path = Path(resolve_xdg_paths(env, db_path_override=load_policy_overlay(environ=env).custom_db_path).db_path)

    if code is None and sess_turn is not None:
        _enforce_origin_and_coalescing_gates(
            sid=sess_turn[0],
            turn_n=sess_turn[1],
            seed_zh=result["seedText"]["zh-CN"],
            origin_ref=origin_ref.strip() if isinstance(origin_ref, str) else None,
            split_from=split_from,
            home=home,
            ledger_path=ledger_path,
        )

    result.update(
        kind=payload["kind"],
        rawRef=payload["rawRef"].strip(),
        code=code,
        originRef=origin_ref.strip() if isinstance(origin_ref, str) else None,
        splitFrom=split_from,
    )
    return result


def write_card(payload: Mapping, *, home: Path, dry_run: bool = False) -> dict:
    data = check_card(payload, home)
    env = dict(os.environ, HOME=str(home))
    paths = resolve_xdg_paths(env, db_path_override=load_policy_overlay(environ=env).custom_db_path)
    path = Path(paths.db_path)
    code = data["code"]
    if dry_run:
        if code:
            if not path.is_file():
                raise LedgerError("ERR_MATTER_NOT_FOUND", "No such matter")
            with closing(read_native(path)) as con:
                if not con.execute(
                    "SELECT 1 FROM matters WHERE code=? AND status_gate!='resolved'", (code,)
                ).fetchone():
                    raise LedgerError("ERR_MATTER_NOT_FOUND", "Choose an open matter")
        return {"ok": True, "dryRun": True, "code": code}
    if path.exists():
        snapshot_backup(path)
    store = SqliteLedgerStore(path, keep_open=True)
    values = {key: data[key]["zh-CN"] for key in _FIELDS}
    cat_zh = data["category"]["zh-CN"] if "category" in data else None
    grp_zh = data["projectGroup"]["zh-CN"] if "projectGroup" in data else None
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    try:
        with store.transaction() as con:
            key = "card:" + digest
            previous = con.execute(
                "SELECT m.code FROM traces t JOIN matters m ON m.id=t.matter_id WHERE t.idempotency_key=?",
                (key,),
            ).fetchone()
            if previous:
                return {"ok": True, "code": previous[0], "updated": False}
            if code:
                matter = store.get_matter(code)
                if not matter or matter.status_gate == "resolved":
                    raise LedgerError("ERR_MATTER_NOT_FOUND", "Choose an open matter")
            else:
                matter = store.seed_matter(
                    values["seedText"],
                    visibility="local_only",
                    category=cat_zh,
                    project_group=grp_zh,
                    curated=True,
                )
            if data.get("originRef") and data["originRef"] != data["rawRef"]:
                store.append_trace(
                    values["seedText"],
                    kind="intent",
                    matter_id=matter.id,
                    actor_source="review",
                    raw_ref=data["originRef"],
                    idempotency_key=f"{key}:origin",
                    visibility="local_only",
                    curated=True,
                )
            store.append_trace(
                values["summary"],
                kind=data["kind"],
                matter_id=matter.id,
                actor_source="review",
                raw_ref=data["rawRef"],
                idempotency_key=key,
                visibility="local_only",
                curated=True,
            )
            fold_kwargs: dict = {
                "new_brief": values["brief"],
                "done_when": values["doneWhen"],
                "lock_brief": True,
                "next_action": values["nextAction"],
                "resume_point": data["rawRef"],
                "curated": True,
            }
            if cat_zh is not None:
                fold_kwargs["category"] = cat_zh
            if grp_zh is not None:
                fold_kwargs["project_group"] = grp_zh
            store.fold_matter(matter.code, **fold_kwargs)
            for field, slot in _FIELDS.items():
                original = matter.seed_text if field == "seedText" else values[field]
                store.set_copy(matter.code, slot, original, en=data[field]["en"], zh=values[field])
            for opt_label in ("category", "projectGroup"):
                if opt_label in data:
                    store.set_copy(
                        matter.code,
                        "label",
                        data[opt_label]["zh-CN"],
                        en=data[opt_label]["en"],
                        zh=data[opt_label]["zh-CN"],
                    )
            return {"ok": True, "code": matter.code, "updated": True}
    finally:
        store.close()


def main() -> int:
    parser = argparse.ArgumentParser(prog="backread write-card", description="Read one reviewed matter from standard input")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(write_card(json.load(sys.stdin), home=Path.home(), dry_run=args.dry_run)))
        return 0
    except (LedgerError, ValueError, OSError, sqlite3.Error) as error:
        print(
            json.dumps({"ok": False, "error": getattr(error, "code", "ERR_CARD"), "message": str(error)}),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
