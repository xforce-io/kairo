"""#436: Ref home 上的自动 note、持久化诊断与只补入口。"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from markdown_it import MarkdownIt

MAX_GENERATED_CHARS = 800
DEFAULT_NOTE_TIMEOUT_CAP_S = 120
_ARTIFACT = "generated-note.txt"
_PERSONA = (
    "根据下面这一份详备纪要写一条短 note，供人以后扫读。"
    "只使用这一份纪要里已有的内容，不要补充别的材料，也不要写成决定、修正或待确认问题。"
    f"正文不超过 {MAX_GENERATED_CHARS} 个字符，标点和空白计入。"
    "用 Markdown 标出主次：先写一句加粗（**）的总判断，下面用列表写出最多五个主题，"
    "每条是一个加粗的短标签，冒号写在加粗外面，再跟一句结论（**标签**：结论）。"
    "不要写成 **标签：**结论。"
    "不要把纪要里的每句话都列成同级列表，次要过程和例子省掉。"
    "并且分成多行，不要输出零换行的一整段。"
    "直接输出 note 正文。"
)
# 与 web/render.py 同一套 CommonMark，列表标记含 + 与 1)。
_MD = MarkdownIt("commonmark", {"html": False, "linkify": True}).enable("table")
MAX_LIST_ITEMS = 6
# CommonMark will not close ** when the closer sits after a colon inside the span
# and the next character is not whitespace or punctuation. Models often emit
# **标签：**结论; the OK form is **标签**：结论.
_EMPHASIS_COLON_RE = re.compile(r"\*\*([^*]+?)([:：])\*\*")


def normalize_emphasis_colons(text: str) -> str:
    """Move a colon that sits inside **...：** / **...:** outside the span."""
    return _EMPHASIS_COLON_RE.sub(r"**\1**\2", text or "")


def _tokens(body: str):
    def walk(tokens):
        for token in tokens or []:
            yield token
            yield from walk(token.children)

    yield from walk(_MD.parse(body or ""))


def has_scan_structure(body: str) -> bool:
    """扫读短记要能分出主次：标题、加粗或列表至少一种。"""
    return any(
        token.type in ("heading_open", "strong_open", "list_item_open")
        for token in _tokens(body)
    )


def list_item_count(body: str) -> int:
    """只数最外层列表项，和预览里能扫到的同级条目一致。"""
    depth = 0
    count = 0
    for token in _tokens(body):
        if token.type in ("bullet_list_open", "ordered_list_open"):
            depth += 1
        elif token.type in ("bullet_list_close", "ordered_list_close"):
            depth -= 1
        elif token.type == "list_item_open" and depth == 1:
            count += 1
    return count


def prepared_body(text: str) -> str | None:
    body = normalize_emphasis_colons((text or "").strip())
    if not body or len(body) > MAX_GENERATED_CHARS or not has_scan_structure(body):
        return None
    if list_item_count(body) > MAX_LIST_ITEMS:
        return None
    return body


def resolve_note_timeout_cap() -> int:
    from kairo.provider import _config_path
    path = _config_path()
    try:
        raw = (tomllib.loads(path.read_text()).get("agent") or {}).get("note_timeout_s", 120)
        return max(1, int(raw)) if int(raw) > 0 else DEFAULT_NOTE_TIMEOUT_CAP_S
    except (OSError, ValueError, TypeError, tomllib.TOMLDecodeError):
        return DEFAULT_NOTE_TIMEOUT_CAP_S


def select_note_provider(*, runner=None):
    from kairo.provider import DroidProvider, StubProvider
    if os.environ.get("KAIRO_STUB"):
        return StubProvider()
    # 不钉 model / reasoning_effort:note 跟随 Droid 自己的默认模型。
    return DroidProvider(runner=runner)


def generation_path(ws, ref_id: str) -> Path:
    return ws.references_dir() / ref_id / "generated-note.json"


def read_generation(ws, ref_id: str) -> dict:
    return read_generation_path(generation_path(ws, ref_id))


def read_generation_path(path: Path) -> dict:
    if not path.exists():
        return {"status": "not-attempted", "reason": ""}
    try:
        data = json.loads(path.read_text())
        if (not isinstance(data, dict) or data.get("schema_version") != 1
                or data.get("status") not in {"running", "succeeded", "failed", "not-attempted"}
                or not isinstance(data.get("reason", ""), str)):
            raise ValueError("invalid note generation state")
        digest_hash = data.get("digest_hash")
        if data["status"] == "failed" and (not isinstance(digest_hash, str)
                or len(digest_hash) != 64
                or any(char not in "0123456789abcdef" for char in digest_hash)):
            raise ValueError("failed note generation state has no valid digest hash")
        return data
    except (OSError, ValueError, TypeError):
        return {"status": "failed", "reason": "note 生成状态无法读取", "code": "state-unreadable"}


def _write_generation(ws, ref_id: str, status: str, digest_hash: str, **extra) -> dict:
    data = {"schema_version": 1, "status": status, "digest_hash": digest_hash,
            "updated_at": datetime.now(timezone.utc).isoformat(), **extra}
    path = generation_path(ws, ref_id)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return data


def _home(ws) -> str:
    from kairo.refs import global_home_path, serve_root_of
    return "" if ws.root.resolve() == global_home_path(serve_root_of(ws)).resolve() else ws.root.name


def _ref_record(ws, ref_id: str):
    from kairo.refs import RefRecord
    return RefRecord(home=_home(ws), id=ref_id, title="", source_class="",
                     dir=ws.references_dir() / ref_id)


def _generated(ws, ref_id: str) -> list[dict]:
    from kairo.notes import show_ref_notes
    return [it for it in show_ref_notes(_ref_record(ws, ref_id))["items"]
            if it["type"] == "generated"]


def eligibility(ws, ref_id: str, state=None) -> tuple[str, str]:
    from kairo.timeline import is_fold_class
    if not is_fold_class(ws, ws.read_manifest(ref_id).source_class):
        return "corpus", "基线材料不生成 note"
    ps = (state or ws.read_state()).products.get(f"references/{ref_id}/digest.md")
    if ps is not None and ps.status == "blocked":
        return "digest-blocked", ps.reason or "digest blocked"
    path = ws.references_dir() / ref_id / "digest.md"
    if not path.is_file() or not path.read_text().strip():
        return "no-digest", "尚无有效 digest"
    try:
        generated = _generated(ws, ref_id)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        from kairo.rules import safe_provider_summary
        return "failed", "notes 无法读取：" + safe_provider_summary(exc)
    if generated:
        return "already-generated", "已有自动 note，保留"
    return "ready", ""


def note_stale(ws, ref_id: str, state=None) -> bool:
    status, _ = eligibility(ws, ref_id, state)
    if status == "already-generated":
        return read_generation(ws, ref_id)["status"] in {"running", "failed"}
    if status != "ready":
        return False
    digest_hash = hashlib.sha256((ws.references_dir() / ref_id / "digest.md").read_bytes()).hexdigest()
    prior = read_generation(ws, ref_id)
    if prior.get("code") == "state-unreadable":
        return False  # 损坏状态必须显式只补，不把未知 hash 当成新 digest。
    return prior.get("status") != "failed" or prior.get("digest_hash") != digest_hash


def ensure_generated_note(ws, ref_id: str, *, state=None, retry_failed: bool = False) -> dict:
    """独占生成锁后重新核对，模型等待不占人工 notes 的锁。"""
    from kairo.notes import append_generated_note_to_ref
    from kairo.rules import _run_agent, safe_provider_summary
    folder = ws.references_dir() / ref_id
    with (folder / "generated-note.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        status, reason = eligibility(ws, ref_id, state)
        if status == "already-generated" and read_generation(ws, ref_id)["status"] in {"running", "failed"}:
            digest_hash = hashlib.sha256((folder / "digest.md").read_bytes()).hexdigest()
            return _write_generation(ws, ref_id, "succeeded", digest_hash,
                                     note_id=_generated(ws, ref_id)[0]["stable_id"], reason="", recovered=True)
        if status != "ready":
            return {"status": status, "reason": reason}
        digest_bytes = (folder / "digest.md").read_bytes()
        digest = digest_bytes.decode("utf-8")
        digest_hash = hashlib.sha256(digest_bytes).hexdigest()
        prior = read_generation(ws, ref_id)
        if not retry_failed and (prior.get("code") == "state-unreadable"
                                 or (prior["status"] == "failed"
                                     and prior.get("digest_hash") == digest_hash)):
            return prior
        _write_generation(ws, ref_id, "running", digest_hash, provider="grok", reason="")
        try:
            raw = _run_agent(select_note_provider(), _PERSONA, digest, _ARTIFACT,
                             timeout_cap=resolve_note_timeout_cap())
            body = prepared_body(raw)
            if body is None:
                raise ValueError("note 正文为空、超过 800 个字符、没有 Markdown 结构，或同级列表超过 6 条")
            result = append_generated_note_to_ref(_ref_record(ws, ref_id), content=body)
            return _write_generation(ws, ref_id, "succeeded", digest_hash,
                                     provider="grok", note_id=result["stable_id"], reason="")
        except Exception as exc:
            reason = safe_provider_summary(exc)
            if "timeout" in reason.lower():
                reason += f"；机器 note 上限 {resolve_note_timeout_cap()} 秒"
            return _write_generation(ws, ref_id, "failed", digest_hash,
                                     provider="grok", reason=reason)


def digest_for_generated_note(ws, ref_id: str):
    from kairo.refs import member_sources
    local = ws.references_dir() / ref_id / "digest.md"
    if ref_id in ws.list_reference_ids() and local.is_file():
        return "ok", local, _home(ws)
    matches = [(source_ws, rec) for source_ws, rid, rec in member_sources(ws) if rid == ref_id]
    if len(matches) != 1:
        return "absent", None, ""
    source_ws, rec = matches[0]
    path = source_ws.references_dir() / ref_id / "digest.md"
    return ("ok", path, rec.home) if path.is_file() else ("absent", None, "")


def maybe_append_generated_note(ws, ref_id: str) -> str:
    """兼容单条调用；处理 actual home，已存在不重复追加。"""
    from kairo.refs import resolve_open, serve_root_of
    status, _, home = digest_for_generated_note(ws, ref_id)
    if status != "ok":
        return "absent"
    actual, _ = resolve_open(serve_root_of(ws), home, ref_id)
    result = ensure_generated_note(actual, ref_id)
    return {"succeeded": "written", "failed": "failed"}.get(result["status"], "absent")


def topic_note_rows(ws) -> list[dict]:
    from kairo.refs import member_sources
    rows = []
    for source_ws, rid, rec in member_sources(ws):
        status, reason = eligibility(source_ws, rid)
        rows.append({"home": rec.home, "ref_id": rid, "title": rec.title,
                     "status": status, "reason": reason,
                     "generation": read_generation(source_ws, rid)})
    return rows


def failed_notes(ws, ref_id=None) -> list[dict]:
    return [row for row in topic_note_rows(ws)
            if (ref_id is None or row["ref_id"] == ref_id)
            and (row["status"] == "failed" or (row["status"] == "ready"
                 and row["generation"]["status"] == "failed"))]
