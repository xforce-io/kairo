"""web console 路由(APIRouter):dashboard / workspace / 产物预览 / 写操作 / step。"""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
from html import escape
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlencode, quote as urlquote, urlsplit, parse_qs

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)

from kairo.engine import (
    ProseError,
    can_generate_prose,
    delete_reference,
    prose_precheck,
    ref_product_blocks,
    workspace_run_plan,
)
from kairo.engine import accept as engine_accept
from kairo.listen_read import pair_audio_transcripts, parse_units
from kairo.web.image_preview import render_image_preview
from kairo.ref_progress import ProgressEntry, append_progress, read_progress
from kairo.review import (
    ReviewError,
    collect_digests,
    generate_review_body,
    is_journal_item,
    occupied_span,
    prepare_range,
    resolve_review_workspace,
    write_review_reference,
)
from kairo.timeline import (
    MAX_RANGE_DAYS,
    TimelineQueryError,
    cell_href,
    effective_added_at,
    effective_occurred,
    collapse_artifacts,
    filter_by_tags,
    filter_range,
    format_range_label,
    group_by_occurred,
    is_fold_class,
    month_cells,
    parse_calendar_date,
    project_progress_dates,
    range_day_count,
    resolve_timeline_query,
    scan_timeline,
    shift_month_day,
    week_bounds,
)
from kairo.web.discovery import activity_label, scan_topic_identities, scan_workspaces
from kairo.web.pins import read_pins, toggle_pin
from kairo.web.i18n import SUPPORTED, resolve_lang, translator
from kairo.web.public import (
    PublicationWriteError,
    public_bounds,
    set_reference_public,
)
from kairo.generated_note import normalize_emphasis_colons
from kairo.web.render import preview_datasource_html, render_markdown
from kairo.web.tasks import classify_task, stream_events
from kairo.models import State
from kairo.rules import effective_compose_block_reason
from kairo.workspace import (
    AddError,
    Workspace,
    WorkspaceNotFound,
    delete_workspace,
)

router = APIRouter()


def _t(request: Request):
    """请求语言 → translator t(key)。"""
    return translator(resolve_lang(request))


def _is_public_read(request: Request) -> bool:
    return bool(getattr(request.app.state, "public_read", False))


def _public_bounds(
    request: Request,
) -> tuple[set[str], set[tuple[str, str]], set[tuple[str, str]]] | None:
    return public_bounds(Path(request.app.state.root))


def _deny_unpublished() -> None:
    raise HTTPException(status_code=404)


def _require_public_ref(request: Request, slug: str, ref_id: str) -> None:
    if not _is_public_read(request):
        return
    bounds = _public_bounds(request)
    if bounds is None or (slug, ref_id) not in bounds[2]:
        _deny_unpublished()


def _require_public_target(request: Request, slug: str, path: str) -> None:
    if not _is_public_read(request):
        return
    bounds = _public_bounds(request)
    if bounds is None or (slug, path) not in bounds[1]:
        _deny_unpublished()


def _is_public_ref(request: Request, slug: str, ref_id: str) -> bool:
    bounds = _public_bounds(request)
    if bounds is None:
        return False
    return (slug, ref_id) in bounds[2]


def _render(request: Request, name: str, ctx: dict) -> HTMLResponse:
    """统一渲染:注入 lang + t。所有 TemplateResponse 走这里。"""
    lang = resolve_lang(request)
    ctx = {
        "nav_active": "",
        **ctx,
        "clock_label": _clock_label,
        "lang": lang,
        "t": translator(lang),
        "public_read": _is_public_read(request),
    }
    resp = request.app.state.templates.TemplateResponse(request, name, ctx)
    if _is_public_read(request):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _knowledge_error_text(request: Request, raw: str) -> str:
    """知识域错误在 Web 边界按稳定类别本地化，绝不把中文异常原文带入英文页。"""
    value = str(raw)
    if any(token in value for token in ("合并未选择", "未选择目标")):
        key = "knowledge.error_merge_target_required"
    elif any(token in value for token in ("YAML", "无法解析", "严格", "时间", "content_hash")):
        key = "knowledge.error_invalid_document"
    elif "scope" in value or "范围" in value:
        key = "knowledge.error_scope"
    elif any(token in value for token in ("name 不能为空", "title 不能为空")):
        key = "knowledge.error_title_required"
    elif any(token in value for token in ("title 重复", "规范标题", "规范化", "alias", "别名", "冲突")):
        key = "knowledge.error_duplicate_name"
    elif "候选" in value and any(token in value for token in ("不可", "不存在", "状态")):
        key = "knowledge.error_candidate_state"
    elif any(token in value for token in ("保存", "写入", "迁移", "transaction")):
        key = "knowledge.error_save"
    else:
        key = "knowledge.error_unknown"
    return _t(request)(key)


def _open(request: Request, slug: str) -> Workspace:
    t = _t(request)
    if _is_public_read(request):
        bounds = _public_bounds(request)
        if bounds is None or slug not in bounds[0]:
            raise HTTPException(status_code=404, detail=t("err.ws_not_found"))
    try:
        return Workspace.open(Path(request.app.state.root) / slug)
    except WorkspaceNotFound:
        raise HTTPException(status_code=404, detail=t("err.ws_not_found"))


def _safe_doc(ws: Workspace, relpath: str, t) -> Path:
    """把 workspace 相对路径解析为 .md 绝对路径;越界/非 md/不存在 → 404。"""
    target = (ws.root / relpath).resolve()
    root = ws.root.resolve()
    if root not in target.parents or target.suffix != ".md" or not target.is_file():
        raise HTTPException(status_code=404, detail=t("err.doc_not_found"))
    return target


def _preview_html(ws: Workspace, location: str, slug: str | None = None, t=None) -> str | None:
    """把 workspace 内的 .md 渲染成 HTML;越界/缺失 → None(右栏给提示,不报错)。"""
    if t is None:
        t = lambda k: k
    try:
        return render_markdown(_safe_doc(ws, location, t).read_text(), slug=slug)
    except HTTPException:
        return None


# 可内联预览的文本后缀(.md 走 markdown,其余按纯文本保留换行)
_TEXT_SUFFIXES = {".md", ".markdown", ".txt", ".text", ".vtt", ".srt", ".log"}


def _form_path(ws: Workspace, location: str) -> Path:
    """form.location 解析为绝对路径:相对 → ws 内;绝对 → 原样(均为 manifest 登记的可信路径)。"""
    p = Path(location)
    return p if p.is_absolute() else ws.root / location


def _is_text_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in _TEXT_SUFFIXES


# 可内联预览的图片后缀(附件:点击在阅读区显示原图)
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic"}


def _is_image_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in _IMAGE_SUFFIXES


_HTML_SUFFIXES = {".html", ".htm"}
_HTML_PREVIEW_POLICY = (
    "sandbox allow-scripts; frame-ancestors 'self'; default-src 'none'; "
    "script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; font-src data:; base-uri 'none'; form-action 'none'"
)


def _is_html_previewable(ws: Workspace, path: Path) -> bool:
    return (
        path.suffix.lower() in _HTML_SUFFIXES
        and path.is_file()
        and path.resolve().is_relative_to(ws.root.resolve())
    )


def _html_preview_frame(src: str, name: str) -> str:
    return (
        '<link rel="stylesheet" href="/static/html_preview.css">'
        f'<iframe class="doc-html-preview" title="{escape(name)}" src="{escape(src)}" '
        'sandbox="allow-scripts" referrerpolicy="no-referrer"></iframe>'
    )


def _open_local_path(path: Path, t) -> None:
    """用本机默认应用打开文件(本地 console;路径须已由 manifest 解析出)。"""
    path = path.resolve()
    if not path.is_file():
        raise HTTPException(status_code=404, detail=t("err.file_not_found"))
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)], start_new_session=True)
    elif sys.platform.startswith("linux"):
        subprocess.Popen(["xdg-open", str(path)], start_new_session=True)
    elif sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        raise HTTPException(status_code=501, detail=t("err.open_os_unsupported"))


def _manifest_form_path(ws: Workspace, ref_id: str, key: str, t) -> Path:
    """从 manifest 解析 form 绝对路径(digest 或 forms[i]);key 非法 → 404。"""
    if key == "digest":
        p = (ws.references_dir() / ref_id / "digest.md").resolve()
        if not p.is_file():
            raise HTTPException(status_code=404, detail=t("err.form_not_found"))
        return p
    man = ws.read_manifest(ref_id)
    try:
        idx = int(key)
    except ValueError:
        raise HTTPException(status_code=404, detail=t("err.form_not_found"))
    if not 0 <= idx < len(man.forms):
        raise HTTPException(status_code=404, detail=t("err.form_not_found"))
    return _form_path(ws, man.forms[idx].location).resolve()


def _render_doc(path: Path, *, slug: str | None = None, ref_home: str | None = None) -> str:
    """.md → markdown;其余文本 → 保留换行的 <pre>(转义)。勿用于图片。"""
    text = path.read_text(errors="replace")
    if path.suffix.lower() in (".md", ".markdown"):
        return render_markdown(text, slug=slug, ref_home=ref_home)
    return f'<pre class="doc-plain">{escape(text)}</pre>'


def _render_transcript(path: Path, *, slug: str | None = None, ref_home: str | None = None) -> str:
    """将带时间戳的原始 ASR 分段展示；无时间戳时保留原有 Markdown 呈现。"""
    units = parse_units(path.read_text(errors="replace"))
    if not any(unit.start is not None for unit in units):
        return _render_doc(path, slug=slug, ref_home=ref_home)
    parts = ['<div class="doc-transcript">']
    for unit in units:
        text = escape(unit.text)
        if unit.start is None:
            parts.append(f'<p class="transcript-untimed">{text}</p>')
        else:
            parts.append(
                f'<section class="transcript-unit"><time>{_clock(unit.start)}</time>'
                f'<p>{text}</p></section>'
            )
    return "".join(parts) + "</div>"


def _image_preview_html(src: str, name: str, t) -> str:
    """Topic 阅读区与全局 Ref 预览共用的图片预览片段。"""
    return render_image_preview(
        src,
        name,
        {
            "toolbar": t("img.toolbar"),
            "zoom_in": t("img.zoom_in"),
            "zoom_out": t("img.zoom_out"),
            "fit": t("img.fit"),
        },
    )


def _form_preview_html(
    ws: Workspace, slug: str, ref_id: str, form: dict, *,
    file_src: str | None = None, ref_home: str | None = None, t=None,
) -> str | None:
    """按 form 类型生成预览 HTML:图片走预览控件,文本走 markdown/pre。"""
    if t is None:
        t = lambda key: key
    path = _form_path(ws, form["location"])
    if form.get("html_preview") and file_src is not None:
        return _html_preview_frame(file_src, path.name)
    if _is_image_file(path):
        src = file_src or f"/w/{quote(slug)}/ref/{quote(ref_id)}/file/{quote(form['key'])}"
        return _image_preview_html(src, path.name, t)
    if _is_text_file(path):
        return (
            _render_transcript(path, slug=slug, ref_home=ref_home)
            if form["role"] == "transcript"
            else _render_doc(path, slug=slug, ref_home=ref_home)
        )
    return None

def _clock(sec: float) -> str:
    m = int(sec // 60)
    s = sec - 60 * m
    if float(s).is_integer():
        return f"{m}:{int(s):02d}"
    return f"{m}:{s:04.1f}"


def _num_attr(n: float | None) -> str:
    if n is None:
        return ""
    return str(int(n)) if float(n).is_integer() else str(n)


def _form_index(man, form, t=None) -> str:
    for i, f in enumerate(man.forms):
        if f is form:
            return str(i)
    msg = t("err.form_not_found") if t else "err.form_not_found"
    raise HTTPException(status_code=404, detail=msg)


def _listen_read_html(
    request: Request,
    ws,
    slug: str,
    ref_id: str,
    man,
    audio_form,
    *,
    audio_src: str | None = None,
    form_url_base: str | None = None,
    form_url_query: str = "",
    hx_target: str = "#reader",
) -> str:
    """Render listen-read UI for audio form.
    
    Args:
        audio_src: explicit audio file URL (if None, builds /w/{slug}/ref/.../file/{key})
        form_url_base: base URL for switcher links (if None, uses /w/{slug}/ref/{ref_id}/form)
        form_url_query: query string for switcher links (e.g. "home=slug"), appended after key
        hx_target: HTMX target selector for switcher links (default: #reader)
    """
    t = _t(request)
    pairs = pair_audio_transcripts(man.forms)
    pair = next((p for p in pairs if p.audio is audio_form), None)
    audio_key = _form_index(man, audio_form)
    if audio_src is None:
        audio_src = f"/w/{quote(slug)}/ref/{quote(ref_id)}/file/{quote(audio_key)}"
    if form_url_base is None:
        form_url_base = f"/w/{quote(slug)}/ref/{quote(ref_id)}/form"
    units = []
    if pair and pair.linked and pair.transcript:
        path = _form_path(ws, pair.transcript.location)
        if path.is_file():
            parsed = parse_units(path.read_text(errors="replace"), duration=None)
            units = [
                {
                    "text": u.text,
                    "start_attr": _num_attr(u.start),
                    "end_attr": _num_attr(u.end),
                    "label": _clock(u.start) if u.start is not None else "",
                    "timed": u.start is not None,
                }
                for u in parsed
            ]
    switcher = []
    linked = [p for p in pairs if p.linked]
    if len(linked) > 1:
        switcher = [
            {
                "key": _form_index(man, p.audio),
                "label": Path(p.audio.location).name or _form_index(man, p.audio),
            }
            for p in linked
        ]
    lang = resolve_lang(request)
    return request.app.state.templates.get_template("_listen_read.html").render(
        {
            "slug": slug,
            "ref_id": ref_id,
            "audio_key": audio_key,
            "audio_src": audio_src,
            "form_url_base": form_url_base,
            "form_url_query": form_url_query,
            "hx_target": hx_target,
            "units": units,
            "switcher": switcher,
            "t": t,
            "lang": lang,
        }
    )





def _target_states(ws: Workspace):
    """各 target 的 (path, status) —— 给左栏状态点。"""
    state = ws.read_state()
    out = []
    for t in ws.constitution.live_targets():
        ts = state.targets.get(t.path)
        status = ts.status if ts else "missing"
        out.append({"path": t.path, "status": status})
    return out


@router.get("/healthz")
def healthz(request: Request) -> JSONResponse:
    headers = {}
    if _is_public_read(request):
        headers["Cache-Control"] = "no-store"
    return JSONResponse({"ok": True}, headers=headers)


def _dash_filter(raw: str | None) -> str:
    val = (raw or "").strip()
    return val if val in ("attention", "blocked") else ""


def _dash_groups(items, pins: list[str], q: str, filt: str):
    qn = (q or "").strip()
    needle = qn.casefold()

    def ok(s) -> bool:
        if needle and needle not in s.topic.casefold() and needle not in s.slug.casefold():
            return False
        if filt == "attention":
            return s.stale_count > 0 or s.blocked_count > 0
        if filt == "blocked":
            return s.blocked_count > 0
        return True

    matched = [s for s in items if ok(s)]
    by_slug = {s.slug: s for s in matched}
    journals = [s for s in matched if getattr(s, "journal", False)]
    pinned = [by_slug[p] for p in pins if p in by_slug]
    pinned_set = {s.slug for s in pinned}
    if pinned:
        # 总结跟置顶同一行,但不写入 pinned.yaml,针脚仍按用户置顶集合。
        pinned = pinned + [j for j in journals if j.slug not in pinned_set]
        pinned_set = {s.slug for s in pinned}
        rest = [s for s in matched if s.slug not in pinned_set]
        rest.sort(key=lambda s: (-s.last_activity.timestamp(), s.slug))
    else:
        rest = [s for s in matched if not getattr(s, "journal", False)]
        rest.sort(key=lambda s: (-s.last_activity.timestamp(), s.slug))
        rest = journals + rest
    return pinned, rest, qn


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    q: str | None = None,
    filter: str | None = None,
) -> HTMLResponse:
    t = _t(request)
    root = request.app.state.root
    from kairo.refs import RefError, list_all_refs, topic_members

    catalog = list_all_refs(root)
    items = scan_workspaces(root, catalog=catalog)
    if _is_public_read(request):
        bounds = _public_bounds(request)
        if bounds is None:
            items = []
        else:
            items = [s for s in items if s.slug in bounds[0]]
    filt = _dash_filter(filter)
    pin_list = read_pins(root)
    pinned, rest, qn = _dash_groups(items, pin_list, q or "", filt)
    now = datetime.datetime.now().astimezone()

    for s in (*pinned, *rest):
        s.when = activity_label(
            s.last_activity,
            now=now,
            today=t("dash.today"),
            yesterday=t("dash.yesterday"),
        )
        try:
            s.member_count = len(topic_members(root, s.slug, catalog=catalog))
        except RefError:
            # 损坏的包含规则不应让首页不可用；沿用本 Topic 的本地资料数。
            s.member_count = s.ref_count
    match_n = len(pinned) + len(rest)
    return _render(
        request,
        "dashboard.html",
        {
            "root": str(root),
            "nav_active": "workspaces",
            "pinned": pinned,
            "pin_slugs": set(pin_list),
            "rest": rest,
            "q": qn,
            "filter": filt,
            "total_n": len(items),
            "match_n": match_n,
            "attention_n": sum(1 for s in items if s.stale_count or s.blocked_count),
            "blocked_n": sum(1 for s in items if s.blocked_count),
            "show_sections": bool(pinned) and bool(rest),
            "has_query": bool(qn or filt),
        },
    )


@router.post("/workspaces/{slug}/pin")
def pin_workspace(
    request: Request,
    slug: str,
    q: str = Form(""),
    filter: str = Form(""),
) -> HTMLResponse:
    t = _t(request)
    root = Path(request.app.state.root)
    known = {s.slug for s in scan_topic_identities(root)}
    if slug not in known:
        raise HTTPException(status_code=404, detail=t("err.ws_not_found"))
    toggle_pin(root, slug, known)
    params: dict[str, str] = {}
    qn = (q or "").strip()
    filt = _dash_filter(filter)
    if qn:
        params["q"] = qn
    if filt:
        params["filter"] = filt
    dest = "/" if not params else "/?" + urlencode(params)
    if request.headers.get("hx-request"):
        return HTMLResponse("", headers={"HX-Redirect": dest})
    return RedirectResponse(dest, status_code=303)


@router.get("/timeline", response_class=HTMLResponse)
def timeline_view(
    request: Request,
    month: str | None = None,
    day: str | None = None,
    mode: str | None = None,
    unknown: str | None = None,
    start: str | None = Query(None, alias="from"),
    end: str | None = Query(None, alias="to"),
    tag: list[str] | None = Query(None),
) -> HTMLResponse:
    t = _t(request)
    try:
        q = resolve_timeline_query(
            month=month,
            day=day,
            mode=mode,
            unknown=unknown,
            start=start,
            end=end,
        )
    except TimelineQueryError:
        raise HTTPException(status_code=400, detail=t("tl.bad_query")) from None
    root = Path(request.app.state.root)
    occurred_items = scan_timeline(root, include_progress=True)
    from kairo.refs import list_tags
    tag_filters = []
    for raw in tag or []:
        tag_filters.extend(part for part in str(raw).split() if part)
    if tag_filters:
        occurred_items = filter_by_tags(occurred_items, tag_filters)
    items = project_progress_dates(occurred_items)
    presented = collapse_artifacts(items)
    unknown_items = [it for it in presented if it.occurred_at is None]
    counts: dict[str, int] = {}
    for it in presented:
        if it.occurred_at is not None:
            key = it.occurred_at.isoformat()
            counts[key] = counts.get(key, 0) + 1
    range_on = q.start is not None and q.end is not None
    r0, r1 = (q.start, q.end) if range_on else (q.day, q.day)
    cells = []
    weeks = []
    month_days = month_cells(q.month.year, q.month.month)
    for i, d in enumerate(month_days):
        n = counts.get(d.isoformat(), 0)
        in_range = q.view == "calendar" and r0 <= d <= r1
        edge = in_range and (d == r0 or d == r1)
        cell = {
            "date": d,
            "iso": d.isoformat(),
            "num": d.day,
            "mute": d.month != q.month.month,
            "today": d == datetime.date.today(),
            "on": (not range_on or r0 == r1) and q.view == "calendar" and d == q.day,
            "in": in_range and not edge and range_on and r0 != r1,
            "edge": edge and range_on and r0 != r1,
            "dots": min(n, 3),
            "href": cell_href(q, d),
        }
        cells.append(cell)
        if i % 7 == 0:
            w0, w1 = week_bounds(d)
            weeks.append(
                {
                    "from": w0.isoformat(),
                    "to": w1.isoformat(),
                    "href": f"/timeline?from={w0.isoformat()}&to={w1.isoformat()}",
                    "days": [],
                }
            )
        weeks[-1]["days"].append(cell)
    if range_on:
        day_items = collapse_artifacts(
            [
                it
                for it in filter_range(items, q.start, q.end)
                if not is_journal_item(it, request.app.state.root)
            ]
        )
    else:
        day_items = [it for it in presented if it.occurred_at == q.day]
    from kairo.view_run import annotate_undigested, count_visible_undigested

    if q.view == "calendar":
        day_items = annotate_undigested(request.app.state.root, day_items)
    visible_undigested = (
        count_visible_undigested(day_items) if q.view == "calendar" else 0
    )
    range_groups: list[dict] = []
    if range_on and r0 != r1:
        buckets: dict[str, list] = {}
        order: list[str] = []
        for it in day_items:
            key = it.occurred_at.isoformat() if it.occurred_at else ""
            if key not in buckets:
                buckets[key] = []
                order.append(key)
            buckets[key].append(it)
        range_groups = [{"key": k, "entries": buckets[k]} for k in order]
    from kairo.refs import timeline_digest_path

    span = range_day_count(r0, r1) if range_on else 1
    too_long = span > MAX_RANGE_DAYS
    review_refs = []
    if range_on and not too_long:
        review_refs = [
            it
            for it in filter_range(occurred_items, r0, r1)
            if it.kind == "ref" and not is_journal_item(it, root)
        ]
    digest_n = sum(
        timeline_digest_path(root, it.workspace, it.id).is_file() for it in review_refs
    )
    recent_groups = (
        [
            {"key": g["key"], "entries": collapse_artifacts(g["entries"])}
            for g in group_by_occurred(items)
        ]
        if q.view == "recent"
        else []
    )
    view_run_html = ""
    view_run_busy = False
    if q.view == "calendar" and getattr(request.app.state, "view_run", None) is not None:
        view_run_html = _timeline_run_fragment(request)
        view_run_busy = not request.app.state.view_run.snapshot().finished
    lang = resolve_lang(request)
    if lang == "zh":
        month_label = f"{q.month.year}年{q.month.month}月"
    else:
        month_label = q.month.strftime("%B %Y")
    prev_d = shift_month_day(q.day, -1)
    next_d = shift_month_day(q.day, 1)
    timeline_back = request.url.path
    if request.url.query:
        timeline_back += "?" + request.url.query
    return _render(
        request,
        "timeline.html",
        {
            "nav_active": "timeline",
            "view": q.view,
            "q": q,
            "month_label": month_label,
            "weekdays": t("tl.weekday").split(),
            "cells": cells,
            "weeks": weeks,
            "day_items": day_items,
            "unknown_items": unknown_items,
            "unknown_n": len(unknown_items),
            "recent_groups": recent_groups,
            "prev_day": prev_d.isoformat(),
            "next_day": next_d.isoformat(),
            "day_iso": q.day.isoformat(),
            "month_iso": q.month.strftime("%Y-%m"),
            "range_on": range_on and r0 != r1,
            "range_from": r0.isoformat(),
            "range_to": r1.isoformat(),
            "range_label": format_range_label(r0, r1, zh=(lang == "zh")),
            "range_groups": range_groups,
            "digest_n": digest_n,
            "no_digest_n": len(review_refs) - digest_n,
            "too_long": too_long,
            "max_range_days": MAX_RANGE_DAYS,
            "tag_filters": tag_filters,
            "tag_catalog": list_tags(_serve(request)),
            "timeline_back": timeline_back,
            "visible_undigested": visible_undigested,
            "preview_qs": _view_run_qs(r0, r1, tag_filters),
            "view_run_html": view_run_html,
            "view_run_busy": view_run_busy,
        },
    )


def _with_run_open_oob(request: Request, html: str, *, disabled: bool) -> str:
    session = getattr(request.app.state, "view_run", None)
    if session is None:
        return html
    snap = session.snapshot()
    qs = _view_run_qs(snap.start, snap.end, list(snap.tags))
    t = _t(request)
    disabled_attr = " disabled" if disabled else ""
    oob = (
        f'<div id="tl-run-open-wrap" hx-swap-oob="true">'
        f'<button type="button" class="btn" id="tl-run-open"{disabled_attr} '
        f'hx-get="/timeline/run-preview?{qs}" hx-target="#tl-run-dlg-body" '
        f'hx-swap="innerHTML" '
        f"onclick=\"document.getElementById('tl-run-dlg').showModal()\">"
        f"{t('tl.run_btn')}</button></div>"
    )
    return html + oob


def _view_run_qs(start, end, tag_filters: list[str]) -> str:
    params: list[tuple[str, str]] = []
    if start != end:
        params.append(("from", start.isoformat()))
        params.append(("to", end.isoformat()))
    else:
        params.append(("day", start.isoformat()))
    for tag in tag_filters:
        params.append(("tag", tag))
    return urlencode(params)


def _parse_view_run_range(
    day: str | None, start: str | None, end: str | None
):
    day_s = (day or "").strip() or None
    start_s = (start or "").strip() or None
    end_s = (end or "").strip() or None
    if day_s and (start_s or end_s):
        raise TimelineQueryError("day and range exclusive")
    if start_s or end_s:
        if not start_s or not end_s:
            raise TimelineQueryError("range needs from and to")
        a = parse_calendar_date(start_s)
        b = parse_calendar_date(end_s)
        if a is None or b is None:
            raise TimelineQueryError("illegal day")
        if a > b:
            a, b = b, a
        return a, b
    if not day_s:
        raise TimelineQueryError("need day or range")
    parsed = parse_calendar_date(day_s)
    if parsed is None:
        raise TimelineQueryError("illegal day")
    return parsed, parsed


@router.get("/timeline/run-preview")
def timeline_run_preview(
    request: Request,
    day: str | None = None,
    start: str | None = Query(None, alias="from"),
    end: str | None = Query(None, alias="to"),
    tag: list[str] | None = Query(None),
):
    t = _t(request)
    if _is_public_read(request):
        raise HTTPException(status_code=403, detail=t("tl.run_forbidden"))
    try:
        a, b = _parse_view_run_range(day, start, end)
    except TimelineQueryError:
        raise HTTPException(status_code=400, detail=t("tl.bad_query")) from None
    tag_filters = []
    for raw in tag or []:
        tag_filters.extend(part for part in str(raw).split() if part)
    from kairo.view_run import plan_view_run

    plan = plan_view_run(
        request.app.state.root, a, b, tags=tag_filters or None, by_progress=True
    )
    hx = (request.headers.get("hx-request") or "").lower() == "true"
    accept = request.headers.get("accept") or ""
    if hx or ("text/html" in accept and "application/json" not in accept):
        return _render(
            request,
            "_timeline_run_preview.html",
            {"plan": plan, "tag_filters": tag_filters},
        )
    return JSONResponse(plan.as_json())


def _view_run_wrap(request: Request, snap) -> dict:
    t = _t(request)
    index_label = None
    if snap.topic_n > 0 and snap.current_slug:
        index_label = t("tl.run_index").format(i=snap.index + 1, n=snap.topic_n)
    return {
        "elapsed_from": snap.started_at,
        "headline": snap.current_title or None,
        "index_label": index_label,
    }


def _timeline_run_fragment(request: Request) -> str:
    session = getattr(request.app.state, "view_run", None)
    if session is None:
        return ""
    snap = session.snapshot()
    if snap.finished:
        return _render(
            request, "_timeline_run_summary.html", {"snap": snap}
        ).body.decode()
    if snap.current_slug and snap.current_task_id:
        task = request.app.state.registry.get(snap.current_task_id)
        if task is not None and task.slug == snap.current_slug:
            from kairo.engine import pending
            from kairo.web.tasks import render_health_html, render_progress_html

            t = _t(request)
            wrap = _view_run_wrap(request, snap)
            try:
                ws = Workspace.open(Path(request.app.state.root) / snap.current_slug)
            except WorkspaceNotFound:
                ws = None

            def _pending():
                return pending(ws)

            progress_html = render_progress_html(
                task,
                t,
                pending_fn=_pending
                if ws is not None and task.job_kind == "reconcile"
                else None,
                title_fn=(
                    (lambda item: _title_for_work_item(ws, item))
                    if ws is not None
                    else None
                ),
                **wrap,
            )
            health_html = render_health_html(t) if task.transport_seen else ""
            if task.done:
                return _with_run_open_oob(
                    request,
                    _render(request, "_timeline_run_wait.html", {}).body.decode(),
                    disabled=True,
                )
            return _with_run_open_oob(
                request,
                _render(
                    request,
                    "_timeline_run.html",
                    {
                        "slug": snap.current_slug,
                        "task_id": snap.current_task_id,
                        "progress_html": progress_html,
                        "health_html": health_html,
                    },
                ).body.decode(),
                disabled=True,
            )
    return _with_run_open_oob(
        request,
        _render(request, "_timeline_run_wait.html", {}).body.decode(),
        disabled=True,
    )


@router.post("/timeline/run", response_class=HTMLResponse)
def timeline_run(
    request: Request,
    day: str = Form(""),
    start: str = Form("", alias="from"),
    end: str = Form("", alias="to"),
    tag: list[str] = Form([]),
) -> HTMLResponse:
    t = _t(request)
    if _is_public_read(request):
        raise HTTPException(status_code=403, detail=t("tl.run_forbidden"))
    try:
        a, b = _parse_view_run_range(day or None, start or None, end or None)
    except TimelineQueryError:
        raise HTTPException(status_code=400, detail=t("tl.bad_query")) from None
    tag_filters: list[str] = []
    for raw in tag or []:
        tag_filters.extend(part for part in str(raw).split() if part)
    from kairo.view_run import ViewRunSession, plan_view_run
    from kairo.web.view_run_exec import start_view_run_pump

    plan = plan_view_run(
        request.app.state.root, a, b, tags=tag_filters or None, by_progress=True
    )
    if plan.topic_count == 0:
        raise HTTPException(status_code=400, detail=t("tl.run_empty"))
    with request.app.state.view_run_lock:
        current = request.app.state.view_run
        live = current is not None and not current.snapshot().finished
        if live:
            if not current.matches(a, b, tag_filters):
                raise HTTPException(status_code=400, detail=t("tl.run_mismatch"))
            session = current
        else:
            session = ViewRunSession.from_plan(plan, tag_filters)
            request.app.state.view_run = session
            start_view_run_pump(request.app, session)
    session.ready.wait(timeout=15)
    return HTMLResponse(_timeline_run_fragment(request))


@router.get("/timeline/run-status", response_class=HTMLResponse)
def timeline_run_status(request: Request) -> HTMLResponse:
    t = _t(request)
    if _is_public_read(request):
        raise HTTPException(status_code=403, detail=t("tl.run_forbidden"))
    return HTMLResponse(_timeline_run_fragment(request))


@router.post("/timeline/review")
def timeline_review(
    request: Request,
    start: str = Form("", alias="from"),
    end: str = Form("", alias="to"),
    workspace: str = Form(""),
):
    t = _t(request)
    a = parse_calendar_date(start)
    b = parse_calendar_date(end)
    if a is None or b is None:
        raise HTTPException(status_code=400, detail=t("tl.bad_date"))
    if a > b:
        a, b = b, a
    root = Path(request.app.state.root)
    slug = workspace.strip()
    items = scan_timeline(root)
    try:
        found = prepare_range(items, a, b, root=root)
        with_d, without = collect_digests(root, found)
        body = generate_review_body(
            with_d,
            without,
            artifact_dir=root / ".kairo" / "review-work",
        )
        ws = resolve_review_workspace(root, slug)
        occ = occupied_span([it for it, _ in with_d]) or (a, b)
        rid = write_review_reference(ws, occ[0], occ[1], body, occurred=b)
    except WorkspaceNotFound:
        raise HTTPException(status_code=404, detail=t("err.ws_not_found"))
    except ReviewError as e:
        key = {
            "range-too-long": "tl.review_too_long",
            "empty-range": "tl.empty_range",
            "no-digest": "tl.review_no_digest",
            "empty": "tl.review_failed",
        }.get(str(e), "tl.review_failed")
        raise HTTPException(status_code=400, detail=t(key).format(n=MAX_RANGE_DAYS)) from e
    dest = "/w/" + quote(ws.root.name) + "?ref=" + quote(rid)
    return RedirectResponse(dest, status_code=303)


@router.get("/set-lang/{code}")
def set_lang(request: Request, code: str) -> RedirectResponse:
    nxt = request.headers.get("referer") or "/"
    resp = RedirectResponse(nxt, status_code=303)
    if code in SUPPORTED:
        resp.set_cookie("lang", code, max_age=31_536_000, samesite="lax")
    return resp


@router.post("/workspaces", response_class=HTMLResponse)
def create_workspace(request: Request, topic: str = Form(""), confirm_tag: str = Form("")) -> HTMLResponse:
    t = _t(request)
    root = Path(request.app.state.root)
    topic = topic.strip()
    if not topic:
        raise HTTPException(status_code=400, detail=t("err.topic_empty"))
    if len(topic) > 64:
        raise HTTPException(status_code=400, detail=t("err.topic_too_long"))
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in topic):
        raise HTTPException(status_code=400, detail=t("err.topic_control"))
    if "/" in topic or "\\" in topic or topic.startswith(".") or topic in (".", ".."):
        raise HTTPException(status_code=400, detail=t("err.topic_illegal"))
    dest = (root / topic).resolve()
    if dest.parent != root.resolve():
        raise HTTPException(status_code=400, detail=t("err.topic_invalid"))
    if dest.exists():
        raise HTTPException(status_code=400, detail=t("err.topic_exists").format(topic=topic))
    from kairo.refs import RefError, create_topic_with_tag

    try:
        create_topic_with_tag(root, topic, confirm_tag=confirm_tag == "1")
    except RefError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=t("topic.create_failed")) from exc
    return HTMLResponse("", headers={"HX-Redirect": "/w/" + quote(topic)})


@router.post("/workspaces/{slug}/delete", response_class=HTMLResponse)
def delete_workspace_view(
    request: Request,
    slug: str,
    confirm_name: str = Form(""),
) -> HTMLResponse:
    """首页删除 Topic；确认使用用户可见的 Topic 名，而非实现目录名。"""
    t = _t(request)
    try:
        topic_name = Workspace.open(Path(request.app.state.root) / slug).constitution.topic
    except WorkspaceNotFound:
        raise HTTPException(status_code=404, detail=t("err.ws_not_found")) from None
    if confirm_name.strip() != topic_name:
        raise HTTPException(status_code=400, detail=t("err.ws_confirm_mismatch"))
    if request.app.state.registry.is_running(slug):
        raise HTTPException(status_code=409, detail=t("err.ws_busy"))
    try:
        delete_workspace(request.app.state.root, slug)
    except WorkspaceNotFound:
        raise HTTPException(status_code=404, detail=t("err.ws_not_found")) from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return HTMLResponse("", headers={"HX-Redirect": "/"})


def _topic_ref_nav(slug: str, home: str, ref_id: str, serve: Path | None = None, *, record=None) -> dict[str, str]:
    """逐 Ref 选择 notes 或主预览；href 仍是主题页上的参考选中。"""
    base = f"/w/{quote(slug, safe='')}"
    query = f"home={quote(home or 'global', safe='')}" if home != slug else ""
    notes = _notes_tower(serve, ref_id, home, record=record) if serve is not None else {"ok": False}
    has_notes = not notes["ok"] or notes.get("count", 0) > 0
    hx_query = (f"{query}&panel=notes" if query else "panel=notes") if has_notes else query
    return {
        "href": f"{base}?ref={quote(ref_id, safe='')}" + (f"&{query}" if query else ""),
        "hx": f"{base}/ref/{quote(ref_id, safe='')}" + (f"?{hx_query}" if hx_query else ""),
    }


def _topic_ref_home(
    slug: str,
    home: str | None,
    *,
    ref_id: str | None = None,
    members=None,
) -> str | None:
    from kairo.refs import resolve_topic_ref_home

    return resolve_topic_ref_home(slug, home, ref_id, members)


def _open_topic_ref(
    request: Request, slug: str, ref_id: str, home: str | None
) -> tuple[Workspace, str]:
    """Resolve only a current member, with publication checked against its real identity."""
    from kairo.refs import RefError, resolve_open, topic_members

    _open(request, slug)
    t = _t(request)
    try:
        members = topic_members(_serve(request), slug)
        source = _topic_ref_home(slug, home, ref_id=ref_id, members=members)
        if source is None or not any(r.home == source and r.id == ref_id for r in members):
            raise HTTPException(status_code=404, detail=t("err.reference_not_found"))
        _require_public_ref(request, source, ref_id)
        ws, _ = resolve_open(_serve(request), source, ref_id)
        return ws, source
    except (RefError, OSError, ValueError):
        raise HTTPException(status_code=404, detail=t("err.reference_not_found")) from None


def _split_refs(ws: Workspace, serve: Path | None = None, catalog=None):
    """参考分两层:stream(观测,进『参考』组)/ corpus(基线,单独置底)。成员走包含规则。"""
    streams, corpus = [], []
    if serve is not None:
        from kairo.refs import RefError, topic_members

        try:
            from kairo.refs import resolve_open

            for rec in topic_members(serve, ws.root.name, catalog=catalog):
                nav = _topic_ref_nav(ws.root.name, rec.home, rec.id, serve, record=rec)
                try:
                    ref_ws, ref_id = resolve_open(serve, rec.home, rec.id)
                    man = ref_ws.read_manifest(ref_id)
                    occurred_at, _ = effective_occurred(ref_id, man.occurred_at)
                except (RefError, OSError, ValueError):
                    occurred_at = None
                item = {
                    "id": rec.id,
                    "title": rec.title,
                    "home": rec.home,
                    "href": nav["href"],
                    "hx": nav["hx"],
                    "occurred_at": occurred_at,
                }
                (corpus if rec.source_class == "corpus" else streams).append(item)
            return streams, corpus
        except RefError:
            pass
    from kairo.refs import RefRecord
    for ref_id in ws.list_reference_ids():
        man = ws.read_manifest(ref_id)
        record = RefRecord(home=ws.root.name, id=ref_id, title=man.title,
                           source_class=man.source_class, dir=ws.references_dir() / ref_id)
        nav = _topic_ref_nav(ws.root.name, ws.root.name, ref_id, serve or ws.root.parent, record=record)
        occurred_at, _ = effective_occurred(ref_id, man.occurred_at)
        hx = nav["hx"] or ""
        item = {
            "id": ref_id,
            "title": man.title,
            "home": ws.root.name,
            "href": nav["href"],
            "hx": hx,
            "occurred_at": occurred_at,
        }
        (corpus if man.source_class == "corpus" else streams).append(item)
    return streams, corpus


def _occurred_ref_groups(refs: list[dict]) -> tuple[list[dict], list[dict]]:
    """把 References 内的 Ref 按有效发生日分组；同日沿用既有稳定顺序。"""
    known = [ref for ref in refs if ref["occurred_at"] is not None]
    unknown = [ref for ref in refs if ref["occurred_at"] is None]
    known.sort(key=lambda ref: ref["occurred_at"], reverse=True)

    groups: list[dict] = []
    for ref in known:
        day = ref["occurred_at"]
        if not groups or groups[-1]["day"] != day:
            groups.append({"day": day, "refs": []})
        groups[-1]["refs"].append(ref)
    return groups, unknown


def _processing_context(ws: Workspace, slug: str, plan: dict) -> dict:
    from kairo.refs import ref_nav, resolve_open

    affected = []
    for item in plan["blocked_refs"]:
        nav = ref_nav(item["home"], item["ref_id"])
        try:
            source, rid = resolve_open(ws.root.parent, item["home"], item["ref_id"])
            title = source.read_manifest(rid).title
        except (OSError, ValueError):
            title = item["ref_id"]
        affected.append({"title": title, "href": nav["href"], "retryable": item["retryable"]})
    for item in plan["blocked_targets"]:
        affected.append({"title": item["path"], "href": f"/w/{quote(slug)}?{urlencode({'target': item['path']})}", "retryable": item["retryable"]})
    return {"processing_affected": affected, "processing_pending": plan["pending_count"]}


def _run_button_ctx(request: Request, ws: Workspace, slug: str, catalog=None) -> dict:
    """#75 主按钮文案与是否可点。"""
    t = _t(request)
    running = request.app.state.registry.is_running(slug)
    plan = workspace_run_plan(ws, catalog=catalog)
    mode = plan["mode"]
    context = _processing_context(ws, slug, plan)
    if running:
        return {
            **context,
            "run_mode": "running",
            "run_label": t("run.running"),
            "run_disabled": True,
            "run_pending": plan["pending_count"],
            "run_blocked": plan["blocked_count"],
        }
    labels = {
        "clean": t("run.clean"),
        "run": t("run.run"),
        "retry": t("run.retry").format(n=plan["retryable_blocked_count"]),
        "run_and_retry": t("run.run_and_retry").format(
            n=plan["retryable_blocked_count"]
        ),
        "attention": t("run.attention"),
    }
    return {
        **context,
        "run_mode": mode,
        "run_label": labels[mode],
        "run_disabled": mode in ("clean", "attention"),
        "run_pending": plan["pending_count"],
        "run_blocked": plan["blocked_count"],
    }


@router.get("/topics/{slug}", response_class=RedirectResponse)
def topic_alias(request: Request, slug: str) -> RedirectResponse:
    query = ("?" + str(request.url.query)) if request.url.query else ""
    return RedirectResponse("/w/" + quote(slug) + query, status_code=303)


def _global_ref_primary_body(ws: Workspace, rid: str, man, t) -> tuple[str, str]:
    """全局 Ref 主栏:digest → transcript → source_text。返回 (节名, html)。"""
    digest = ws.references_dir() / rid / "digest.md"
    if digest.is_file():
        return t("ref.digest"), render_markdown(
            digest.read_text(encoding="utf-8"), slug=ws.root.name
        )
    forms = _ref_forms(ws, rid, man, t)
    for role, heading_key in (
        ("transcript", "role.transcript"),
        ("source_text", "role.source_text"),
    ):
        form = next((f for f in forms if f["role"] == role and f["previewable"]), None)
        if not form:
            continue
        html = _form_preview_html(ws, ws.root.name, rid, form, t=t)
        if html:
            return t(heading_key), html
    return t("ref.digest"), ""


def _notes_home(home: str) -> str:
    return "global" if not home or home == "global" else home


def _notes_tower(serve, ref_id: str, home: str, *, render_body: bool = False, record=None) -> dict:
    from kairo.notes import NOTE_TYPES, NotesError, _resolve_rec, show_ref_notes

    try:
        rec = record if record is not None else _resolve_rec(serve, ref_id, _notes_home(home))
        data = show_ref_notes(rec)
        items = list(data.get("items") or [])
        for it in items:
            it["note_id"] = _note_id_of(it)
            if render_body:
                it["body_html"] = render_markdown(
                    normalize_emphasis_colons(it.get("content") or ""),
                    slug=home if home and home != "global" else None,
                )
        from kairo.generated_note import read_generation_path
        generation = read_generation_path(rec.dir / "generated-note.json")
        if any(it["type"] == "generated" for it in items):
            generation = {**generation, "status": "succeeded", "reason": ""}
        return {"ok": True, "items": items, "count": int(data.get("count") or 0), "types": NOTE_TYPES,
                "generation": generation}
    except (NotesError, ValueError, OSError, KeyError, TypeError) as exc:
        return {"ok": False, "error": "notes 无法读取", "code": getattr(exc, "code", "read-failed"), "items": [], "count": 0, "types": NOTE_TYPES}


def _mark_preview_pin(serve, ref_id: str, home: str, notes: dict) -> None:
    """只给 Topic notes 预览标出展开项和有效置顶。不写置顶文件。"""
    from kairo.notes import NotesError, choose_expanded_note_id, read_note_pin

    if not notes.get("ok"):
        return

    try:
        pin_id = read_note_pin(serve, ref_id=ref_id, home=_notes_home(home))
    except NotesError:
        pin_id = None
    ids = [it["note_id"] for it in notes["items"]]
    expanded = choose_expanded_note_id(ids, pin_id)
    pinned = pin_id if pin_id in ids else None
    for it in notes["items"]:
        it["expanded"] = it["note_id"] == expanded
        it["pinned"] = it["note_id"] == pinned


def _note_id_of(item: dict) -> str:
    sid = item.get("stable_id") or ""
    return sid.rsplit("/", 1)[-1] if "/" in sid else sid


@router.get("/refs/{ref_id}", response_class=HTMLResponse)
def global_ref_view(
    request: Request, ref_id: str, home: str = "", back: str = "", note_err: str = "", note_deleted: bool = False
) -> HTMLResponse:
    return _render_ref_detail(request, ref_id, home, back, note_err, note_deleted)


def _render_ref_detail(
    request: Request,
    ref_id: str,
    home: str,
    back: str,
    note_err: str = "",
    note_deleted: bool = False,
    *,
    progress_input: tuple[str, str, str] | None = None,
) -> HTMLResponse:
    from kairo.refs import (
        RefError,
        is_locked_home_tag,
        list_tags,
        ref_tags,
        related_topics_for_ref,
        resolve_open,
    )

    t = _t(request)
    home = "" if home == "global" else home
    try:
        ws, rid = resolve_open(_serve(request), home, ref_id)
    except RefError:
        raise HTTPException(status_code=404, detail=t("err.reference_not_found"))
    _require_public_ref(request, home, rid)
    man = ws.read_manifest(rid)
    serve = _serve(request)
    tags = ref_tags(serve, home, rid)
    related_topics = related_topics_for_ref(serve, home, rid)
    if _is_public_read(request):
        bounds = _public_bounds(request)
        public_slugs = bounds[0] if bounds is not None else set()
        related_topics = [topic for topic in related_topics if topic["slug"] in public_slugs]
    t = _t(request)
    occ, _occ_src = effective_occurred(rid, man.occurred_at)
    occurred_display = (
        t("tl.occurred_on").format(d=occ.isoformat()) if occ is not None else t("ref.occurred_unknown")
    )
    forms = [
        f for f in _ref_forms(ws, rid, man, t, allow_html=not _is_public_read(request))
        if f["role"] != "digest"
    ]
    primary_heading, primary_html = _global_ref_primary_body(ws, rid, man, t)
    locked_tags = [tag for tag in tags if is_locked_home_tag(serve, home, rid, tag)]
    project_back = bool(re.fullmatch(r"/projects/prj-[a-zA-Z0-9-]+(?:\?[^\r\n#]*)?", back)) and not _is_public_read(request)
    back_url = back if project_back or back == "/timeline" or back.startswith("/timeline?") else "/timeline"
    notes = _notes_tower(serve, rid, home, render_body=True)
    progress_read_error = False
    try:
        progress = read_progress(ws.references_dir() / rid)
    except (OSError, ValueError):
        progress = []
        progress_read_error = True
    progress_day, progress_content, progress_error = progress_input or (
        datetime.date.today().isoformat(), "", "",
    )
    return _render(
        request,
        "global_ref.html",
        {
            "nav_active": "projects" if project_back else "timeline",
            "title": man.title or rid,
            "ref_id": rid,
            "tags": tags,
            "locked_tags": locked_tags,
            "tag_catalog": list_tags(serve),
            "home": home,
            "related_topics": related_topics,
            "occurred_display": occurred_display,
            "progress": progress,
            "progress_read_error": progress_read_error,
            "progress_day": progress_day,
            "progress_content": progress_content,
            "progress_error": progress_error,
            "primary_heading": primary_heading,
            "primary_html": primary_html,
            "forms": forms,
            "back_url": back_url,
            "back_label": t("art.back") if project_back else t("ref.back_timeline"),
            "notes": notes,
            "notes_deleted": note_deleted,
            "notes_error": t("notes.empty_body")
            if note_err == "empty"
            else t("notes.invalid_type")
            if note_err == "type"
            else t("notes.submit_error")
            if note_err
            else "",
        },
    )


def _ref_query(home: str, back: str) -> str:
    parts = []
    if home:
        parts.append("home=" + quote(home))
    if back:
        parts.append("back=" + quote(back, safe="/"))
    return ("?" + "&".join(parts)) if parts else ""


@router.post("/refs/{ref_id}/progress")
def ref_progress_add_view(
    request: Request,
    ref_id: str,
    home: str = Form(""),
    back: str = Form(""),
    day: str = Form(""),
    content: str = Form(""),
) -> HTMLResponse:
    _console_only(request)
    from kairo.refs import RefError, resolve_open

    t = _t(request)
    home = "" if home == "global" else home
    try:
        ws, rid = resolve_open(_serve(request), home, ref_id)
    except RefError:
        raise HTTPException(status_code=404, detail=t("err.reference_not_found")) from None

    parsed = parse_calendar_date(day)
    if parsed is None:
        error, status = t("tl.bad_date"), 400
    elif not content.strip():
        error, status = t("progress.empty_body"), 400
    else:
        try:
            append_progress(ws.references_dir() / rid, ProgressEntry(parsed, content.strip()))
        except (OSError, ValueError):
            error, status = t("progress.save_error"), 500
        else:
            return RedirectResponse(
                f"/refs/{quote(rid)}{_ref_query(home, back)}#progress",
                status_code=303,
            )

    response = _render_ref_detail(
        request, rid, home, back, progress_input=(day, content, error)
    )
    response.status_code = status
    return response


@router.post("/refs/{ref_id}/notes")
async def global_ref_note_add_view(
    request: Request,
    ref_id: str,
) -> HTMLResponse:
    _console_only(request)
    from kairo.notes import NotesError, add_note

    form = await request.form()
    home = str(form.get("home") or "")
    home = "" if home == "global" else home
    back = str(form.get("back") or "")
    content = str(form.get("content") or "")
    note_type = str(form.get("type") or "") or None
    try:
        add_note(
            _serve(request),
            ref_id=ref_id,
            content=content,
            note_type=note_type,
            home=_notes_home(home),
        )
    except NotesError as exc:
        if exc.code == "invalid_request" and "正文" in str(exc):
            code = "empty"
        elif exc.code == "invalid_request" and "类型" in str(exc):
            code = "type"
        else:
            code = "fail"
        suffix = _ref_query(home, back)
        join = "&" if suffix else "?"
        return RedirectResponse(
            f"/refs/{quote(ref_id)}{suffix}{join}note_err={code}#notes",
            status_code=303,
        )
    suffix = _ref_query(home, back)
    return RedirectResponse(f"/refs/{quote(ref_id)}{suffix}#notes", status_code=303)


@router.get("/refs/{ref_id}/notes/{note_id}", response_class=HTMLResponse)
def global_note_view(
    request: Request, ref_id: str, note_id: str, home: str = "", back: str = "", delete_error: bool = False
) -> HTMLResponse:
    from kairo.notes import NotesError, show_notes, stable_id_for
    from kairo.refs import RefError, resolve_open

    t = _t(request)
    home = "" if home == "global" else home
    try:
        ws, rid = resolve_open(_serve(request), home, ref_id)
    except RefError:
        raise HTTPException(status_code=404, detail=t("err.reference_not_found"))
    _require_public_ref(request, home, rid)
    sid = stable_id_for(home, rid, note_id)
    try:
        item = show_notes(_serve(request), stable_id=sid)
    except NotesError:
        raise HTTPException(status_code=404, detail=t("notes.missing"))
    html = render_markdown(
        normalize_emphasis_colons(item.get("content") or ""), slug=ws.root.name
    )
    suffix = _ref_query(home, back)
    return _render(
        request,
        "global_note.html",
        {
            "nav_active": "timeline",
            "title": (item.get("excerpt") or note_id),
            "ref_id": rid,
            "home": home,
            "item": item,
            "note_id": note_id,
            "delete_error": delete_error,
            "body_html": html,
            "back_url": f"/refs/{quote(rid)}{suffix}#notes",
        },
    )


@router.post("/refs/{ref_id}/notes/{note_id}/delete")
async def global_note_delete_view(request: Request, ref_id: str, note_id: str):
    _console_only(request)
    from kairo.notes import NotesError, delete_note, stable_id_for

    form = await request.form()
    home = str(form.get("home") or "global")
    if form.get("confirmed") != "yes":
        raise HTTPException(status_code=400, detail=_t(request)("notes.delete_confirm"))
    suffix = _ref_query("" if home == "global" else home, "")
    join = "&" if suffix else "?"
    try:
        delete_note(_serve(request), stable_id=stable_id_for("" if home == "global" else home, ref_id, note_id))
    except NotesError as exc:
        raise HTTPException(status_code=404 if exc.code == "not_found" else 400, detail=_t(request)("notes.missing"))
    except (OSError, ValueError):
        return RedirectResponse(
            f"/refs/{quote(ref_id, safe='')}/notes/{quote(note_id, safe='')}{suffix}{join}delete_error=true",
            status_code=303,
        )
    return RedirectResponse(
        f"/refs/{quote(ref_id, safe='')}{suffix}{join}note_deleted=true#notes", status_code=303
    )


def _named_ref(request: Request, ref_id: str, home: str) -> tuple[Workspace, str, str]:
    from kairo.refs import RefError, resolve_open

    t = _t(request)
    home = "" if home == "global" else home
    try:
        ws, rid = resolve_open(_serve(request), home, ref_id)
    except RefError:
        raise HTTPException(status_code=404, detail=t("err.reference_not_found")) from None
    _require_public_ref(request, home, rid)
    return ws, rid, home


@router.get("/refs/{ref_id}/form/{key}", response_class=HTMLResponse)
def global_ref_form_view(
    request: Request, ref_id: str, key: str, home: str = ""
) -> HTMLResponse:
    """Ref 页来源形态预览。渲染与 workspace `/w/.../form/{key}` 同一管线。"""
    ws, rid, home = _named_ref(request, ref_id, home)
    qhome = quote(home or "global", safe="")
    file_src = f"/refs/{quote(rid, safe='')}/file/{quote(key, safe='')}?home={qhome}"
    return _form_preview_response(
        request,
        ws,
        rid,
        key,
        file_src=file_src,
        render_slug=ws.root.name,
        listen_slug=None,
        home=home,
    )


@router.get("/refs/{ref_id}/file/{key}")
def global_ref_file(request: Request, ref_id: str, key: str, home: str = "") -> FileResponse:
    ws, rid, _home = _named_ref(request, ref_id, home)
    t = _t(request)
    return _form_file_response(request, ws, rid, key, t)


@router.get("/w/{slug}", response_class=HTMLResponse)
def workspace_view(
    request: Request,
    slug: str,
    ref: str | None = None,
    task_id: str | None = None,
    target: str | None = None,
    home: str | None = None,
) -> HTMLResponse:
    ws = _open(request, slug)
    tr = _t(request)
    from kairo.refs import include_tags_of, list_all_refs, list_tags

    serve = Path(request.app.state.root)
    catalog = list_all_refs(serve)
    streams, corpus = _split_refs(ws, serve, catalog=catalog)
    targets = _target_states(ws)
    if _is_public_read(request):
        bounds = _public_bounds(request)
        if bounds is None:
            raise HTTPException(status_code=404)
        _, pub_targets, pub_refs = bounds
        streams = [r for r in streams if (r["home"], r["id"]) in pub_refs]
        corpus = [r for r in corpus if (r["home"], r["id"]) in pub_refs]
        targets = [t for t in targets if (slug, t["path"]) in pub_targets]
    stream_groups, unknown_streams = _occurred_ref_groups(streams)
    registry = request.app.state.registry
    running = registry.current(slug)
    requested_task = registry.get(task_id) if task_id else None
    if requested_task is not None and requested_task.slug != slug:
        requested_task = None
    shown_task = running or requested_task
    listed = streams + corpus
    select_home = _topic_ref_home(slug, home, ref_id=ref, members=listed)
    selected = next(
        (r for r in listed if r["id"] == ref and r["home"] == select_home), None
    )
    select_ref = selected["id"] if selected else None
    select_target = None
    target_meta = None
    reader_notice = "reader.ref_unavailable" if ref is not None and selected is None else None
    if ref is None:
        declared = {item["path"] for item in targets}
        choices = [target] if target is not None else sorted(
            [item["path"] for item in targets], key=lambda path: path != "understanding.md"
        )
        for path in choices:
            if path not in declared:
                continue
            try:
                _safe_doc(ws, path, tr)
                target_meta = _target_meta_vars(request, ws, slug, path, include_reader=False)
            except (HTTPException, OSError, UnicodeError):
                continue
            select_target = path
            break
        if select_target is None:
            reader_notice = "reader.target_unavailable" if target is not None else "reader.no_conclusion"
    return _render(
        request,
        "workspace.html",
        {
            "slug": slug,
            "topic": ws.constitution.topic,
            "tag_catalog": list_tags(_serve(request)),
            "include_tags": include_tags_of(ws) or [],
            "targets": targets,
            "streams": streams,
            "stream_groups": stream_groups,
            "unknown_streams": unknown_streams,
            "corpus": corpus,
            "select_ref": select_ref,
            "select_home": select_home,
            "select_ref_hx": selected["hx"] if selected else None,
            "select_target": select_target,
            "target_meta": target_meta,
            "reader_notice": reader_notice,
            "run_task_id": shown_task.task_id if shown_task else None,
            **(
                _step_template_vars(request, ws, slug, shown_task)
                if shown_task is not None
                else {}
            ),
            **_run_button_ctx(request, ws, slug, catalog=catalog),
            "glossary_todo_n": _glossary_todo_n(ws, serve),
            "knowledge_drift_n": _knowledge_drift_n(ws, serve),
        },
    )


@router.post("/w/{slug}/include-tags", response_class=HTMLResponse)
def workspace_include_tags(
    request: Request,
    slug: str,
    tag: list[str] = Form([]),
) -> HTMLResponse:
    """Topic 只保存对 Settings 词表的引用；成员在展示与加工时重算。"""
    _console_only(request)
    from kairo.refs import RefError, set_include_tags

    try:
        set_include_tags(_serve(request), slug, tag)
    except RefError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return HTMLResponse("", headers={"HX-Redirect": "/w/" + quote(slug)})


@router.post("/refs/{ref_id}/tags", response_class=RedirectResponse)
def global_ref_tag_add_view(
    request: Request,
    ref_id: str,
    tag: str = Form(""),
    home: str = Form(""),
    back: str = Form(""),
) -> RedirectResponse:
    _console_only(request)
    from kairo.refs import RefError, add_tag

    home = "" if home == "global" else home
    try:
        add_tag(_serve(request), home=home, ref_id=ref_id, tag=tag)
    except RefError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    suffix = f"?home={quote(home)}" if home else ""
    if back.startswith("/timeline"):
        suffix += ("&" if suffix else "?") + "back=" + quote(back, safe="/")
    return RedirectResponse(f"/refs/{quote(ref_id)}{suffix}", status_code=303)


@router.post("/refs/{ref_id}/tags/{tag}/delete", response_class=RedirectResponse)
def global_ref_tag_delete_view(
    request: Request,
    ref_id: str,
    tag: str,
    home: str = Form(""),
    back: str = Form(""),
) -> RedirectResponse:
    _console_only(request)
    from kairo.refs import RefError, remove_tag

    home = "" if home == "global" else home
    try:
        remove_tag(_serve(request), home=home, ref_id=ref_id, tag=tag)
    except RefError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    suffix = f"?home={quote(home)}" if home else ""
    if back.startswith("/timeline"):
        suffix += ("&" if suffix else "?") + "back=" + quote(back, safe="/")
    return RedirectResponse(f"/refs/{quote(ref_id)}{suffix}", status_code=303)


@router.post("/refs/{ref_id}/attach")
def global_ref_attach_view(
    request: Request,
    ref_id: str,
    path: str = Form(None),
    files: list[UploadFile] = File(None),
    home: str = Form(""),
    back: str = Form(""),
) -> RedirectResponse:
    """Append forms on the independent Ref page; write the Ref's own home (#357)."""
    _console_only(request)
    ws, rid, home = _named_ref(request, ref_id, home)
    t = _t(request)
    _attach_forms(ws, rid, path, files, t)
    suffix = f"?home={quote(home)}" if home else ""
    if back.startswith("/timeline"):
        suffix += ("&" if suffix else "?") + "back=" + quote(back, safe="/")
    return RedirectResponse(f"/refs/{quote(rid)}{suffix}", status_code=303)


@router.get("/w/{slug}/doc", response_class=HTMLResponse)
def doc_view(request: Request, slug: str, path: str) -> HTMLResponse:
    ws = _open(request, slug)
    _require_public_target(request, slug, path)
    tr = _t(request)
    target = _safe_doc(ws, path, tr)
    exportable = path in {t.path for t in ws.constitution.targets}
    return _render(
        request,
        "_doc.html",
        {
            "title": path,
            "html": render_markdown(target.read_text(), slug=slug),
            "exportable": exportable,
        },
    )


def _role_label(role: str, t) -> str:
    key = f"role.{role}"
    label = t(key)
    return label if label != key else role


def _ref_forms(ws: Workspace, ref_id: str, man, t, *, allow_html: bool = False) -> list[dict]:
    """form 列表(标注可预览 + 预览 key + 人读标签)。digest 是这条 reference 的目的产物,
    置顶以示主次;其余形态(音频/转写/附件等)按 manifest 顺序随后。"""
    forms = []
    if (ws.references_dir() / ref_id / "digest.md").is_file():
        dig = ws.references_dir() / ref_id / "digest.md"
        forms.append(
            {
                "role": "digest",
                "role_label": _role_label("digest", t),
                "location": f"references/{ref_id}/digest.md",
                "filename": dig.name,
                "ext": dig.suffix.lstrip(".").upper() or "MD",
                "previewable": True,
                "openable": False,
                "key": "digest",
            }
        )
    for i, f in enumerate(man.forms):
        p = _form_path(ws, f.location)
        html_preview = allow_html and _is_html_previewable(ws, p)
        previewable = (
            html_preview
            or _is_text_file(p)
            or _is_image_file(p)
            or (f.role == "audio" and p.is_file())
        )
        name = p.name if p.name else f.location
        forms.append(
            {
                "role": f.role,
                "role_label": _role_label(f.role, t),
                "location": f.location,
                "filename": name,
                "ext": (p.suffix.lstrip(".").upper() if p.suffix else "FILE"),
                "previewable": previewable,
                "html_preview": html_preview,
                "openable": (not previewable) and p.is_file(),
                "key": str(i),
            }
        )
    return forms



@router.get("/w/{slug}/ref/{ref_id}", response_class=HTMLResponse)
def ref_view(
    request: Request,
    slug: str,
    ref_id: str,
    home: str | None = None,
    panel: str | None = None,
) -> HTMLResponse:
    """右栏元信息 + (OOB)中间预览。panel=notes 时中间区是 notes 预览，否则仍是摘要主预览。"""
    _open(request, slug)
    try:
        ws, source = _open_topic_ref(request, slug, ref_id, home)
    except HTTPException as exc:
        if exc.status_code != 404 or (
            _is_public_read(request) and request.headers.get("HX-Request") != "true"
        ):
            raise
        response = _render(request, "_ref_unavailable.html", {"slug": slug})
        if _is_public_read(request):
            response.status_code = 404
            response.headers["X-Kairo-Ref-Unavailable"] = "1"
        return response
    form_base = f"/w/{quote(slug, safe='')}/ref/{quote(ref_id, safe='')}"
    form_query = f"?home={quote(source or 'global', safe='')}" if source != slug else ""
    share_path = f"/w/{quote(slug, safe='')}?ref={quote(ref_id, safe='')}" + (
        f"&{form_query[1:]}" if form_query else ""
    )
    t = _t(request)
    man = ws.read_manifest(ref_id)
    forms = _ref_forms(ws, ref_id, man, t, allow_html=not _is_public_read(request))
    # 优先正文形态;避免尚无 transcript 时默认把 PNG 当文本打开
    primary = (
        next((f for f in forms if f["role"] == "digest" and f["previewable"]), None)
        or next((f for f in forms if f["role"] == "transcript" and f["previewable"]), None)
        or next((f for f in forms if f["role"] == "source_text" and f["previewable"]), None)
        or next((f for f in forms if f["role"] == "prose" and f["previewable"]), None)
        or next((f for f in forms if f["role"] == "attachment" and f["previewable"]), None)
        or next((f for f in forms if f["previewable"] and f["role"] != "audio"), None)
    )
    sc = ws.constitution.source_classes.get(man.source_class)
    preview_title = f"{man.title} · {primary['role_label']}" if primary else ""
    preview_html = (
        _form_preview_html(
            ws, slug, ref_id, primary,
            ref_home=source or "global",
            file_src=f"{form_base}/file/{quote(primary['key'], safe='')}{form_query}",
            t=t,
        ) if primary else None
    )
    open_form = next((f for f in forms if f.get("openable")), None) if primary is None else None
    is_corpus = sc is not None and not sc.fold
    # #88:无可预览时基线 document → 空态卡片;目录树等仍通用 empty_hint
    if primary is None and is_corpus and any(f["role"] == "document" for f in forms):
        empty_hint = t("ref.empty_hint_corpus")
        empty_card = True
    else:
        empty_hint = t("ref.empty_hint")
        empty_card = False
    occ, occ_src = effective_occurred(ref_id, man.occurred_at)
    man_path = ws.references_dir() / ref_id / "manifest.yaml"
    added_dt = effective_added_at(man.added_at, man_path)
    can_edit_time = is_fold_class(ws, man.source_class)
    blocks = ref_product_blocks(ws, ref_id)
    # 基线干净指针无 blocked 时隐藏「重新处理」(避免假故障感);stream 或 blocked 仍显示
    show_retry = bool(blocks) or not is_corpus
    notes_tower = _notes_tower(_serve(request), ref_id, source)
    show_notes_reader = panel == "notes"
    notes_reader: dict = {}
    if show_notes_reader:
        notes = _notes_tower(_serve(request), ref_id, source, render_body=True)
        _mark_preview_pin(_serve(request), ref_id, source, notes)
        notes_reader = {
            "notes_title": f"{man.title} · {t('notes.section')}",
            "home": source or "global",
            "notes": notes,
            "notes_error": "",
            "can_write": not _is_public_read(request),
        }
    return _render(
        request,
        "_ref_meta.html",
        {
            "slug": slug,
            "ref_id": ref_id,
            "ref_read_only": source != slug,
            "share_path": share_path,
            "manage_href": f"/refs/{quote(ref_id, safe='')}?home={quote(source or 'global', safe='')}",
            "form_base": form_base,
            "form_query": form_query,
            "title": man.title,
            "label": sc.label if sc else man.source_class,
            "hint": sc.hint if sc else "",
            "forms": forms,
            "preview_key": primary["key"] if primary else "",
            "preview_title": preview_title,
            "preview_html": preview_html,
            # 主预览是 digest 时,OOB 画布与 target 同款可导出 PDF
            "exportable": bool(primary and primary["role"] == "digest"),
            "empty_hint": empty_hint,
            "empty_card": empty_card,
            "open_form": open_form,
            "can_generate_prose": can_generate_prose(ws, ref_id),
            "blocks": blocks,
            "show_retry": show_retry,
            "can_edit_time": can_edit_time,
            "occurred_iso": occ.isoformat() if occ else "",
            "occurred_src": occ_src,
            "added_display": added_dt.astimezone().strftime("%Y-%m-%d %H:%M"),
            "is_public": _is_public_ref(request, source, ref_id),
            "note_generation": notes_tower.get("generation", {}),
            "notes_count": notes_tower["count"] if notes_tower["ok"] else 0,
            "notes_excerpt": (notes_tower["items"][-1]["excerpt"] if notes_tower["ok"] and notes_tower["items"] else ""),
            "notes_href": f"/refs/{quote(ref_id, safe='')}?home={quote(source or 'global', safe='')}#notes",
            "show_notes_reader": show_notes_reader,
            **notes_reader,
        },
    )


@router.post("/w/{slug}/ref/{ref_id}/public", response_class=HTMLResponse)
def ref_public_view(
    request: Request,
    slug: str,
    ref_id: str,
    public: str = Form(""),
) -> HTMLResponse:
    if _is_public_read(request):
        raise HTTPException(status_code=404)
    ws = _open(request, slug)
    t = _t(request)
    if ref_id not in ws.list_reference_ids():
        raise HTTPException(status_code=404, detail=t("err.reference_not_found"))
    want = (public or "").strip() in {"1", "true", "on"}
    try:
        set_reference_public(Path(request.app.state.root), ws, ref_id, public=want)
    except PublicationWriteError as exc:
        key = "ref.lock_failed"
        status = 409 if exc.code in {"corrupt", "invalid"} else 400
        raise HTTPException(status_code=status, detail=_t(request)(key)) from exc
    return ref_view(request, slug, ref_id)


@router.post("/w/{slug}/ref/{ref_id}/occurred", response_class=HTMLResponse)
def ref_occurred_view(
    request: Request,
    slug: str,
    ref_id: str,
    occurred_at: str = Form(""),
) -> HTMLResponse:
    ws = _open(request, slug)
    t = _t(request)
    if ref_id not in ws.list_reference_ids():
        raise HTTPException(status_code=404, detail=t("err.reference_not_found"))
    raw = (occurred_at or "").strip()
    try:
        if not raw:
            ws.set_occurred(ref_id, None)
        else:
            parsed = parse_calendar_date(raw)
            if parsed is None:
                raise HTTPException(status_code=400, detail=t("tl.bad_date"))
            ws.set_occurred(ref_id, parsed)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return ref_view(request, slug, ref_id)


def _resolve_ref_form(ws: Workspace, ref_id: str, key: str, t):
    man = ws.read_manifest(ref_id)
    if key == "digest":
        return man, ws.references_dir() / ref_id / "digest.md", "digest", None
    try:
        idx = int(key)
    except ValueError:
        raise HTTPException(status_code=404, detail=t("err.form_not_found")) from None
    if not 0 <= idx < len(man.forms):
        raise HTTPException(status_code=404, detail=t("err.form_not_found"))
    form = man.forms[idx]
    return man, _form_path(ws, form.location), form.role, form


def _form_preview_response(
    request: Request,
    ws: Workspace,
    ref_id: str,
    key: str,
    *,
    file_src: str,
    render_slug: str,
    listen_slug: str | None = None,
    home: str = "",
    topic_home: str | None = None,
) -> HTMLResponse:
    """workspace 与全局 Ref 页共用的形态预览 HTML。
    
    Args:
        listen_slug: workspace slug for /w/{slug}/... URLs (None for global refs)
        home: home parameter for global ref URLs (empty for workspace refs)
    """
    t = _t(request)
    man, path, role, form = _resolve_ref_form(ws, ref_id, key, t)
    title = f"{man.title} · {_role_label(role, t)}"
    if role == "audio" and form is not None and path.is_file():
        if listen_slug:
            html = _listen_read_html(
                request, ws, listen_slug, ref_id, man, form,
                audio_src=file_src,
                form_url_query=f"home={quote(topic_home, safe='')}" if topic_home is not None else "",
            )
        else:
            qhome = quote(home or "global", safe="")
            qref = quote(ref_id, safe="")
            form_url_base = f"/refs/{qref}/form"
            form_url_query = f"home={qhome}" if home else ""
            html = _listen_read_html(
                request,
                ws,
                render_slug,
                ref_id,
                man,
                form,
                audio_src=file_src,
                form_url_base=form_url_base,
                form_url_query=form_url_query,
                hx_target="#form-preview",
            )
        return _render(
            request,
            "_doc.html",
            {
                "title": title,
                "html": html,
            },
        )
    if _is_image_file(path):
        return _render(
            request,
            "_doc.html",
            {"title": title, "html": _image_preview_html(file_src, path.name, t)},
        )
    if _is_html_previewable(ws, path):
        _console_only(request)
        return _render(
            request,
            "_doc.html",
            {"title": title, "html": _html_preview_frame(file_src, path.name)},
        )
    if not _is_text_file(path):
        raise HTTPException(status_code=404, detail="not previewable")
    return _render(
        request,
        "_doc.html",
        {
            "title": title,
            "html": (
                _render_transcript(path, slug=render_slug, ref_home=topic_home)
                if role == "transcript"
                else _render_doc(path, slug=render_slug, ref_home=topic_home)
            ),
            "exportable": key == "digest",
        },
    )


def _form_file_response(request: Request, ws: Workspace, ref_id: str, key: str, t) -> FileResponse:
    if key == "digest":
        raise HTTPException(status_code=404, detail=t("err.form_not_found"))
    _, registered, _, _ = _resolve_ref_form(ws, ref_id, key, t)
    path = registered.resolve()
    if ws.root.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail=t("err.file_not_found"))
    if registered.suffix.lower() in _HTML_SUFFIXES or path.suffix.lower() in _HTML_SUFFIXES:
        _console_only(request)
        return FileResponse(
            path,
            media_type="text/html",
            headers={
                "Content-Security-Policy": _HTML_PREVIEW_POLICY,
                "X-Content-Type-Options": "nosniff",
                "X-DNS-Prefetch-Control": "off",
                "Referrer-Policy": "no-referrer",
            },
        )
    return FileResponse(path)


def _notes_reader_page(
    request: Request,
    slug: str,
    ref_id: str,
    home: str | None,
    *,
    notes_error: str = "",
) -> HTMLResponse:
    ws, source = _open_topic_ref(request, slug, ref_id, home)
    t = _t(request)
    man = ws.read_manifest(ref_id)
    notes = _notes_tower(_serve(request), ref_id, source, render_body=True)
    _mark_preview_pin(_serve(request), ref_id, source, notes)
    query = f"?home={quote(source or 'global', safe='')}" if source != slug else ""
    return _render(
        request,
        "_notes_reader.html",
        {
            "title": f"{man.title} · {t('notes.section')}",
            "slug": slug,
            "ref_id": ref_id,
            "home": source or "global",
            "form_query": query,
            "notes": notes,
            "notes_error": notes_error,
            "can_write": not _is_public_read(request),
        },
    )


@router.get("/w/{slug}/ref/{ref_id}/notes", response_class=HTMLResponse)
def ref_notes_preview_view(
    request: Request, slug: str, ref_id: str, home: str | None = None
) -> HTMLResponse:
    return _notes_reader_page(request, slug, ref_id, home)


@router.post("/w/{slug}/ref/{ref_id}/notes", response_class=HTMLResponse)
async def ref_notes_add_view(
    request: Request, slug: str, ref_id: str, home: str | None = None
) -> HTMLResponse:
    _console_only(request)
    from kairo.notes import NotesError, add_note

    t = _t(request)
    _ws, source = _open_topic_ref(request, slug, ref_id, home)
    form = await request.form()
    content = str(form.get("content") or "")
    note_type = str(form.get("type") or "") or None
    err = ""
    try:
        add_note(
            _serve(request),
            ref_id=ref_id,
            content=content,
            note_type=note_type,
            home=_notes_home(source),
        )
    except NotesError as exc:
        if exc.code == "invalid_request" and "正文" in str(exc):
            err = t("notes.empty_body")
        elif exc.code == "invalid_request" and "类型" in str(exc):
            err = t("notes.invalid_type")
        else:
            err = t("notes.submit_error")
    return _notes_reader_page(request, slug, ref_id, home, notes_error=err)


@router.post("/w/{slug}/ref/{ref_id}/notes/{note_id}/pin", response_class=HTMLResponse)
def ref_notes_pin_view(
    request: Request, slug: str, ref_id: str, note_id: str, home: str | None = None
) -> HTMLResponse:
    _console_only(request)
    from kairo.notes import NotesError, pin_note

    t = _t(request)
    _ws, source = _open_topic_ref(request, slug, ref_id, home)
    try:
        pin_note(
            _serve(request),
            ref_id=ref_id,
            note_id=note_id,
            home=_notes_home(source),
        )
    except NotesError as exc:
        err = t("notes.pin_missing") if exc.code == "not_found" else t("notes.submit_error")
        return _notes_reader_page(request, slug, ref_id, home, notes_error=err)
    return _notes_reader_page(request, slug, ref_id, home)


@router.get("/w/{slug}/ref/{ref_id}/form/{key}", response_class=HTMLResponse)
def ref_form_view(
    request: Request, slug: str, ref_id: str, key: str, home: str | None = None
) -> HTMLResponse:
    """预览某 form 正文。路径由服务端从 manifest 解析(可信),客户端只给受校验的 ref_id + key。"""
    ws, source = _open_topic_ref(request, slug, ref_id, home)
    query = f"?home={quote(source or 'global', safe='')}" if source != slug else ""
    file_src = f"/w/{quote(slug, safe='')}/ref/{quote(ref_id, safe='')}/file/{quote(key, safe='')}{query}"
    return _form_preview_response(
        request,
        ws,
        ref_id,
        key,
        file_src=file_src,
        render_slug=slug,
        listen_slug=slug,
        topic_home=source or "global",
    )


@router.get("/w/{slug}/ref/{ref_id}/file/{key}")
def ref_form_file(
    request: Request, slug: str, ref_id: str, key: str, home: str | None = None
) -> FileResponse:
    """直供某 form 的原始文件字节(图片预览用)。路径由服务端从 manifest 解析(可信),
    再校验落在 workspace 内,杜绝越界。"""
    ws, _ = _open_topic_ref(request, slug, ref_id, home)
    t = _t(request)
    return _form_file_response(request, ws, ref_id, key, t)


@router.post("/w/{slug}/ref/{ref_id}/form/{key}/open")
def ref_form_open(
    request: Request,
    slug: str,
    ref_id: str,
    key: str,
    home: str | None = None,
) -> JSONResponse:
    """#88:用系统默认应用打开 form 路径(本地 console;路径仅来自 manifest)。

    `home` 与预览路由一致：Topic 里的全局 Ref 靠它解析到 global-home，
    否则只查 workspace 内 Ref 会把 global 成员误判为不存在。
    """
    ws, _ = _open_topic_ref(request, slug, ref_id, home)
    t = _t(request)
    path = _manifest_form_path(ws, ref_id, key, t)
    _open_local_path(path, t)
    return JSONResponse({"ok": True, "path": str(path)})


def _target_meta_vars(
    request: Request, ws: Workspace, slug: str, path: str, *, include_reader: bool
) -> dict:
    ts = ws.read_state().targets.get(path)
    status = ts.status if ts else "missing"
    has_doc = (ws.root / path).is_file()
    diag = ts.diagnostic if ts else None
    plan = workspace_run_plan(ws)
    processing_state = ("status.incomplete" if plan["blocked_count"] or plan["pending_count"]
                        else "status.current" if ts and ts.status == "ok" and has_doc
                        else "status.unknown")
    return {
        "processing_state": processing_state,
        "slug": slug,
        "path": path,
        "status": status,
        "reason": effective_compose_block_reason(ws, path, ts),
        "diagnostic_summary": diag.summary if diag else None,
        "diagnostic_stage": diag.stage if diag else None,
        "diagnostic_provider": diag.provider if diag else None,
        "has_doc": has_doc,
        "can_regen": has_doc or (ts is not None and ts.status == "blocked"),
        "regen_confirm": _t(request)(
            "target.regen_confirm" if has_doc else "target.regen_confirm_empty"
        ),
        "preview_title": path,
        "preview_html": _preview_html(ws, path, slug) if has_doc else None,
        "exportable": True,
        "empty_hint": _t(request)("target.empty_hint"),
        "include_reader": include_reader,
    }


@router.get("/w/{slug}/target", response_class=HTMLResponse)
def target_view(request: Request, slug: str, path: str) -> HTMLResponse:
    """右栏产物元信息(状态/blocked 原因) + (OOB)中间预览正文。"""
    ws = _open(request, slug)
    tr = _t(request)
    if path not in {t.path for t in ws.constitution.targets}:
        raise HTTPException(status_code=404, detail=tr("err.target_not_found"))
    _require_public_target(request, slug, path)
    if (ws.root / path).is_file():
        _safe_doc(ws, path, tr)
    response = _render(
        request,
        "_target_meta.html",
        _target_meta_vars(request, ws, slug, path, include_reader=True),
    )
    response.headers["HX-Push-Url"] = f"/w/{quote(slug)}?{urlencode({'target': path})}"
    return response


def _refs_fragment(request: Request, ws: Workspace, slug: str) -> HTMLResponse:
    # 仅 stream:该片段唯一的注入点是参考组的上传表单;corpus 自成一组,不混入
    streams, _ = _split_refs(ws, Path(request.app.state.root))
    stream_groups, unknown_streams = _occurred_ref_groups(streams)
    return _render(
        request,
        "_refs_list.html",
        {
            "slug": slug,
            "stream_groups": stream_groups,
            "unknown_streams": unknown_streams,
            "select_ref": None,
        },
    )


def _save_upload_to(dest_dir: Path, upload: UploadFile) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / Path(upload.filename or "upload.bin").name
    dest.write_bytes(upload.file.read())
    return dest


def _attach_forms(
    ws: Workspace,
    ref_id: str,
    path: str | None,
    files: list[UploadFile] | None,
    t,
) -> None:
    """Copy path/uploads into the Ref directory and append forms. 404/400 on bad input."""
    if ref_id not in ws.list_reference_ids():
        raise HTTPException(status_code=404, detail=t("err.reference_not_found"))
    ref_dir = ws.references_dir() / ref_id
    uploads = [f for f in (files or []) if f.filename]
    try:
        if uploads:
            srcs = [_save_upload_to(ref_dir, f) for f in uploads]
            ws.add(srcs, ref_id=ref_id)
        elif path:
            ws.add([Path(path)], ref_id=ref_id, copy=True)
        else:
            raise HTTPException(status_code=400, detail="need file or path")
    except AddError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _save_upload(ws: Workspace, upload: UploadFile) -> Path:
    return _save_upload_to(ws.root / ".kairo" / "uploads", upload)


@router.post("/w/{slug}/ref", response_class=HTMLResponse)
def add_ref(
    request: Request,
    slug: str,
    path: str = Form(None),
    file: UploadFile = File(None),
    # 表单字段名仍为 copy;参数名避开 pydantic BaseModel.copy 阴影
    copy_flag: Annotated[str | None, Form(alias="copy")] = None,
) -> HTMLResponse:
    """统一摄入:路径(+可选 copy)或浏览器文件(必物化到 uploads)。"""
    ws = _open(request, slug)
    # 空 file 域(合并表单)视为未上传
    has_file = file is not None and bool(file.filename)
    try:
        if has_file:
            src = _save_upload(ws, file)  # 浏览器无稳定 path → 必 copy
            added_id = ws.add([src])
        elif path:
            # checkbox 未勾选时字段缺失;勾选时常为 "1" / "on"
            do_copy = bool(copy_flag) and str(copy_flag).lower() not in (
                "0",
                "false",
                "off",
            )
            added_id = ws.add([Path(path)], copy=do_copy)
        else:
            raise HTTPException(status_code=400, detail="need file or path")
    except AddError as e:
        raise HTTPException(status_code=400, detail=str(e))
    resp = _refs_fragment(request, ws, slug)
    t = _t(request)
    btn = _run_button_ctx(request, ws, slug)
    result = _render(
        request,
        "_ref_add_result.html",
        {
            "slug": slug,
            "added_id": added_id,
            "needs_processing": btn["run_pending"] > 0,
        },
    )
    oob = _run_status_oob(request, ws, slug, t)
    resp = HTMLResponse(resp.body + result.body + oob.encode())
    return _with_running_add_toast(request, slug, resp)


def _with_running_add_toast(
    request: Request, slug: str, resp: HTMLResponse
) -> HTMLResponse:
    """#75 方案松:运行中仍可添加,但 toast 说明下次运行才处理。"""
    if request.app.state.registry.is_running(slug):
        msg = _t(request)("run.add_while_running")
        resp.headers["HX-Trigger"] = json.dumps({"kairoToast": msg})
    return resp


@router.post("/w/{slug}/ref/{ref_id}/attach", response_class=HTMLResponse)
def attach_to_ref(
    request: Request,
    slug: str,
    ref_id: str,
    path: str = Form(None),
    files: list[UploadFile] = File(None),
) -> HTMLResponse:
    ws = _open(request, slug)
    t = _t(request)
    _attach_forms(ws, ref_id, path, files, t)
    return ref_view(request, slug, ref_id)


@router.post("/w/{slug}/ref/{ref_id}/title", response_class=HTMLResponse)
def rename_ref(
    request: Request, slug: str, ref_id: str, title: str = Form(...)
) -> HTMLResponse:
    """重命名一条 reference 的展示名。title 仅供人读,不动 id/目录/产物溯源。"""
    ws = _open(request, slug)
    t = _t(request)
    if ref_id not in ws.list_reference_ids():
        raise HTTPException(status_code=404, detail=t("err.reference_not_found"))
    try:
        ws.set_title(ref_id, title)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 复用 ref 详情渲染,刷新右栏元信息(含新标题)
    return ref_view(request, slug, ref_id)


def _entry_rows(entries) -> list[dict]:
    return [
        {
            "name": e.name,
            "note": e.note,
            "aka": ", ".join(e.aka),
            "tags": ", ".join(e.tags),
        }
        for e in entries
    ]


def _parse_aka(aka: str) -> list[str]:
    return [p.strip() for p in aka.replace("，", ",").split(",") if p.strip()]


def _parse_tags(tags: str) -> list[str]:
    return [p.strip() for p in tags.replace("，", ",").split(",") if p.strip()]


def _knowledge_drift_ref_title(workspace: Workspace | None, ref_id: str) -> str:
    if workspace is None:
        return ref_id
    try:
        man = workspace.read_manifest(ref_id)
    except (OSError, ValueError):
        return ref_id
    title = (man.title or "").strip() or ref_id
    day = (man.occurred_at or "")[:10]
    if day:
        return f"{title} · {day}"
    return title


def _knowledge_drift_rows(workspace: Workspace, serve_root: Path, *, slug: str = "") -> list[dict[str, str]]:
    """只列真受影响的产物（#372）：匹配过的条目变了，或新条目在其正文命中。"""
    from kairo.knowledge_drift import drift_rows

    ws_href = f"/w/{quote(slug)}" if slug else ""
    rows: list[dict[str, str]] = []
    for row in drift_rows(workspace, serve_root):
        if row.kind == "live":
            title, href = row.path, ws_href
        else:
            title = _knowledge_drift_ref_title(workspace, row.target)
            href = f"{ws_href}?ref={quote(row.target)}" if ws_href else ""
        rows.append(
            {
                "path": row.path,
                "target": row.target,
                "kind": row.kind,
                "title": title,
                "href": href,
                "changed": "、".join(row.changed),
                "new": "、".join(row.new),
            }
        )
    return rows


def _knowledge_drift_n(ws: Workspace, serve_root: Path) -> int:
    try:
        return len(_knowledge_drift_rows(ws, serve_root, slug=ws.root.name))
    except ValueError:
        return 0


def _glossary_todo_n(ws: Workspace, serve_root: Path) -> int:
    try:
        from kairo.knowledge_review import todo_count as knowledge_todo_count

        knowledge_todos = knowledge_todo_count(ws.root)
        knowledge_todos += len(_knowledge_drift_rows(ws, serve_root, slug=ws.root.name))
        return knowledge_todos
    except ValueError:
        return 1


def _knowledge_run_boundary(ws: Workspace) -> dict:
    """纯数据快照：必须在 reg.start 前取得，避免极速子进程先写完。"""
    try:
        from kairo.knowledge_review import load_review

        review = load_review(ws.root)
        state = ws.read_state()
        return {
            "candidates": frozenset(candidate.id for candidate in review.candidates),
            "errors": frozenset(review.extract_errors),
            "error_versions": dict(review.extract_error_versions),
            "products": {
            key: value.knowledge_generation for key, value in state.products.items()
            },
            "targets": {
            key: value.knowledge_generation for key, value in state.targets.items()
            },
        }
    except Exception:
        return {}


def _apply_knowledge_run_boundary(task, boundary: dict) -> None:
    task.knowledge_before_candidates = boundary.get("candidates", frozenset())
    task.knowledge_before_errors = boundary.get("errors", frozenset())
    task.knowledge_before_error_versions = boundary.get("error_versions", {})
    task.knowledge_before_products = boundary.get("products", {})
    task.knowledge_before_targets = boundary.get("targets", {})


def _workspace_glossary_ctx(
    request: Request,
    ws: Workspace,
    slug: str,
    *,
    error: str | None = None,
    error_scope: str | None = None,
    form: dict | None = None,
) -> dict:
    from kairo.glossary import GlossaryError, load_workspace_glossary, workspace_effective

    t = _t(request)
    load_failed = False
    local = []
    pending: list = []
    candidates: list = []
    extract_errors: dict = {}
    try:
        workspace_effective(ws.root, serve_root=Path(request.app.state.root))
        local = _entry_rows(load_workspace_glossary(ws.root))
        from kairo.workspace import restep_target_for

        pending = [
            {"key": k, "target": restep_target_for(k)}
            for k in ws.glossary_pending(serve_root=Path(request.app.state.root))
        ]
        from kairo.glossary_review import load_review, open_candidates

        review = load_review(ws.root)
        candidates = [c.model_dump() for c in open_candidates(ws.root)]
        for candidate in candidates:
            candidate["status_label"] = t(
                f"glossary.status_{candidate['status']}"
            )
        extract_errors = review.extract_errors
    except GlossaryError as e:
        load_failed = True
        error = error or str(e)
    form = form or {}
    return {
        "slug": slug,
        "local_entries": local,
        "local_count": len(local),
        "error": error,
        "error_scope": error_scope,
        "load_failed": load_failed,
        "form_name": form.get("name", ""),
        "form_note": form.get("note", ""),
        "form_aka": form.get("aka", ""),
        "form_tags": form.get("tags", ""),
        "pending": pending,
        "candidates": candidates if not load_failed else [],
        "extract_errors": extract_errors if not load_failed else {},
    }


def _glossary_fragment(
    request: Request,
    ws: Workspace,
    slug: str,
    *,
    error: str | None = None,
    error_scope: str | None = None,
    form: dict | None = None,
) -> HTMLResponse:
    """写失败留在统一页表单；成功 303 到可刷新的 GET。"""
    if error:
        return _root_glossary_page(
            request,
            selected_slug=slug,
            ws_error=error,
            ws_error_scope=error_scope,
            ws_form=form,
        )
    return RedirectResponse(
        url=f"/glossary?workspace={quote(slug)}", status_code=303
    )


@router.get("/w/{slug}/glossary")
def glossary_view(request: Request, slug: str):
    """旧右栏入口转到统一维护页。"""
    _open(request, slug)
    try:
        from kairo.knowledge import load_global

        load_global(Path(request.app.state.root))
    except ValueError as exc:
        return _knowledge_page(request, selected_slug=slug, error=str(exc))
    return RedirectResponse(
        url=f"/knowledge?workspace={quote(slug)}", status_code=303
    )


@router.post("/w/{slug}/glossary", response_class=HTMLResponse)
def glossary_add(
    request: Request,
    slug: str,
    name: str = Form(...),
    note: str = Form(""),
    aka: str = Form(""),
    tags: str = Form(""),
    scope: str = Form("workspace"),
) -> HTMLResponse:
    """兼容 POST：写入唯一 KnowledgeStore。"""
    if not name.strip():
        return _knowledge_page(request, selected_slug=slug, error="name 不能为空")
    if scope.strip() != "workspace":
        return _knowledge_page(request, selected_slug=slug, error=f"{name}（{note}）未保存：未知 scope {scope!r}，workspace 知识只能写本层")
    return knowledge_workspace_add(request, slug, title=name, description=note, aliases=aka, tags=tags)


@router.post("/w/{slug}/glossary/{index}/delete", response_class=HTMLResponse)
def glossary_delete(
    request: Request,
    slug: str,
    index: int,
    scope: str = Form("workspace"),
) -> HTMLResponse:
    ws = _open(request, slug)
    try:
        from kairo.knowledge import KnowledgeError, migrate_workspace, save_workspace

        if scope.strip() != "workspace":
            raise KnowledgeError(f"未知 scope {scope!r}，workspace 知识只能写本层")
        document = migrate_workspace(ws.root)
        document.entries.pop(index)
        save_workspace(ws.root, document)
    except (KnowledgeError, IndexError) as e:
        return _knowledge_page(request, selected_slug=slug, error=str(e))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/glossary/candidates/{cid}/accept", response_class=HTMLResponse)
def glossary_candidate_accept(request: Request, slug: str, cid: str) -> HTMLResponse:
    try:
        from kairo.knowledge_review import accept_workspace

        accept_workspace(_open(request, slug).root, cid)
    except (ValueError, OSError) as e:
        return _knowledge_page(request, selected_slug=slug, error=str(e))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/glossary/candidates/{cid}/merge", response_class=HTMLResponse)
def glossary_candidate_merge(
    request: Request, slug: str, cid: str, existing_name: str = Form(...)
) -> HTMLResponse:
    try:
        from kairo.knowledge import load_workspace
        from kairo.knowledge_review import merge_workspace

        root = _open(request, slug).root
        document, _ = load_workspace(root)
        target = next((entry.id for entry in document.entries if entry.title == existing_name), "")
        merge_workspace(root, cid, target)
    except (ValueError, OSError) as e:
        return _knowledge_page(request, selected_slug=slug, error=str(e))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/glossary/candidates/{cid}/ignore", response_class=HTMLResponse)
def glossary_candidate_ignore(request: Request, slug: str, cid: str) -> HTMLResponse:
    try:
        from kairo.knowledge_review import ignore

        ignore(_open(request, slug).root, cid)
    except (ValueError, OSError) as e:
        return _knowledge_page(request, selected_slug=slug, error=str(e))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/glossary/candidates/{cid}/promote", response_class=HTMLResponse)
def glossary_candidate_promote(request: Request, slug: str, cid: str) -> HTMLResponse:
    try:
        from kairo.knowledge import KnowledgeError
        from kairo.knowledge_review import accept_workspace, load_review, promote_entry

        root = _open(request, slug).root
        candidate = next((item for item in load_review(root).candidates if item.id == cid or item.legacy_id == cid), None)
        if candidate is None:
            raise KnowledgeError(f"知识候选不存在:{cid}")
        # root_rejected 已有本地 ke-* authority；旧 gc URL 不能再走一次 accept。
        if candidate.status == "rejected_global" and candidate.entry_id:
            promote_entry(root, candidate.entry_id)
        elif candidate.status == "pending":
            promote_entry(root, accept_workspace(root, cid).id)
        else:
            raise KnowledgeError(f"候选不可提升:{candidate.status}")
    except (ValueError, OSError) as e:
        return _knowledge_page(request, selected_slug=slug, error=str(e))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/ref/{ref_id}/glossary-extract", response_class=HTMLResponse)
def glossary_extract_retry(request: Request, slug: str, ref_id: str) -> HTMLResponse:
    from kairo.glossary import GlossaryError
    from kairo.glossary_review import extract_after_digest
    from kairo.provider import select_provider

    ws = _open(request, slug)
    path = ws.root / "references" / ref_id / "digest.md"
    try:
        if not path.is_file():
            raise GlossaryError(f"digest 不存在:{ref_id}")
        extract_after_digest(ws, ref_id, path.read_text(), provider=select_provider())
    except GlossaryError as e:
        return _glossary_fragment(request, ws, slug, error=str(e))
    return _glossary_fragment(request, ws, slug)


def _root_glossary_page(
    request: Request,
    *,
    error: str | None = None,
    form: dict | None = None,
    success: bool = False,
    selected_slug: str | None = None,
    ws_error: str | None = None,
    ws_error_scope: str | None = None,
    ws_form: dict | None = None,
) -> HTMLResponse:
    from kairo.glossary import (
        GlossaryError,
        load_glossary_file,
        load_workspace_glossary,
        machine_migration_hint,
        root_glossary_path,
    )
    serve = Path(request.app.state.root)
    form = form or {}
    load_failed = False
    entries = []
    impact = []
    promotions = []
    scanned = []
    try:
        scanned = list(scan_topic_identities(serve))
        slugs = {s.slug for s in scanned}
        query_ws = (selected_slug or request.query_params.get("workspace") or "").strip()
        selected_slug = query_ws if query_ws in slugs else None
        entries = load_glossary_file(root_glossary_path(serve))
        names = {e.name for e in entries}
        cand = (form.get("name") or "").strip()
        if cand:
            names.add(cand)
        for s in scanned:
            local = load_workspace_glossary(serve / s.slug)
            local_names = [e.name for e in local]
            ov = [n for n in local_names if n in names]
            try:
                todo_n = _glossary_todo_n(_open(request, s.slug), serve)
            except HTTPException:
                todo_n = 0
            impact.append(
                {
                    "slug": s.slug,
                    "overrides": ov,
                    "override_n": len(ov),
                    "local_names": local_names,
                    "todo_n": todo_n,
                }
            )
        from kairo.glossary_review import STATUS_PENDING_ROOT, load_review

        promotions = []
        for s in scanned:
            for c in load_review(serve / s.slug).candidates:
                if c.status == STATUS_PENDING_ROOT:
                    row = c.model_dump()
                    row["slug"] = s.slug
                    promotions.append(row)
    except GlossaryError as e:
        load_failed = True
        error = error or str(e)
        selected_slug = None
    ctx = {
        "nav_active": "glossary",
        "entries": _entry_rows(entries),
        "count": len(entries),
        "impact": impact,
        "ws_n": len(impact),
        "override_ws_n": sum(1 for i in impact if i["override_n"]),
        "machine_hint": machine_migration_hint(),
        "error": error,
        "success": success,
        "load_failed": load_failed,
        "shared_form_name": form.get("name", ""),
        "shared_form_note": form.get("note", ""),
        "shared_form_aka": form.get("aka", ""),
        "shared_form_tags": form.get("tags", ""),
        "form_name": "",
        "form_note": "",
        "form_aka": "",
        "form_tags": "",
        "promotions": promotions,
        "selected_slug": selected_slug,
        "slug": selected_slug or "",
        "local_entries": [],
        "local_count": 0,
        "pending": [],
        "candidates": [],
        "extract_errors": {},
        "error_scope": ws_error_scope,
        "ws_panel_error": None,
    }
    if selected_slug and not load_failed:
        ws_ctx = _workspace_glossary_ctx(
            request,
            _open(request, selected_slug),
            selected_slug,
            error=ws_error,
            error_scope=ws_error_scope,
            form=ws_form,
        )
        root_error = ctx["error"]
        ctx.update(ws_ctx)
        ctx["ws_panel_error"] = ws_ctx.get("error")
        ctx["error"] = root_error
    elif ws_error:
        ctx["error"] = ctx["error"] or ws_error
    return _render(request, "root_glossary.html", ctx)


@router.get("/glossary", response_class=HTMLResponse)
def root_glossary_view(request: Request):
    """旧书签始终进入唯一知识入口；读取时自动迁移 legacy 真名册。"""
    query = request.url.query
    return RedirectResponse(f"/knowledge{('?' + query) if query else ''}", status_code=303)


@router.post("/glossary", response_class=HTMLResponse)
def root_glossary_add(
    request: Request,
    name: str = Form(...),
    note: str = Form(""),
    aka: str = Form(""),
    tags: str = Form(""),
    workspace: str = Form(""),
) -> HTMLResponse:
    """兼容 POST：公共 glossary 写入 global KnowledgeStore。"""
    return knowledge_global_add(request, title=name, description=note, aliases=aka, tags=tags, workspace=workspace)


@router.post("/glossary/{index}/delete", response_class=HTMLResponse)
def root_glossary_delete(
    request: Request, index: int, workspace: str = Form("")
) -> HTMLResponse:
    from kairo.knowledge import KnowledgeError, migrate_global, save_global

    serve = Path(request.app.state.root)
    try:
        document = migrate_global(serve)
        document.entries.pop(index)
        save_global(serve, document)
    except (KnowledgeError, IndexError) as e:
        return _knowledge_page(request, selected_slug=workspace or None, error=str(e))
    return _knowledge_page(request, selected_slug=workspace or None, success=True)


@router.post("/glossary/candidates/{slug}/{cid}/accept", response_class=HTMLResponse)
def root_candidate_accept(
    request: Request, slug: str, cid: str, workspace: str = Form("")
) -> HTMLResponse:
    try:
        from kairo.knowledge_review import accept_global

        accept_global(Path(request.app.state.root), _open(request, slug).root, cid)
    except (ValueError, OSError) as e:
        return _knowledge_page(request, selected_slug=slug, error=str(e))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/glossary/candidates/{slug}/{cid}/merge", response_class=HTMLResponse)
def root_candidate_merge(
    request: Request,
    slug: str,
    cid: str,
    existing_name: str = Form(...),
    workspace: str = Form(""),
) -> HTMLResponse:
    try:
        from kairo.knowledge import load_global
        from kairo.knowledge_review import merge_global

        serve = Path(request.app.state.root)
        target = next((entry.id for entry in load_global(serve)[0].entries if entry.title == existing_name), "")
        merge_global(serve, _open(request, slug).root, cid, target)
    except (ValueError, OSError) as e:
        return _knowledge_page(request, selected_slug=workspace or slug, error=str(e))
    return _knowledge_page(request, selected_slug=workspace or slug, success=True)


@router.post("/glossary/candidates/{slug}/{cid}/reject", response_class=HTMLResponse)
def root_candidate_reject(
    request: Request,
    slug: str,
    cid: str,
    reason: str = Form(""),
    workspace: str = Form(""),
) -> HTMLResponse:
    try:
        from kairo.knowledge_review import reject_global

        reject_global(_open(request, slug).root, cid, reason)
    except (ValueError, OSError) as e:
        return _knowledge_page(request, selected_slug=workspace or slug, error=str(e))
    return _knowledge_page(request, selected_slug=workspace or slug, success=True)


# #182 统一知识页。旧 /glossary 保留为兼容维护入口；新的写入和候选闭环只走此页。
def _knowledge_page(
    request: Request, *, selected_slug: str | None = None, error: str | None = None, success: bool = False
) -> HTMLResponse:
    from kairo.knowledge import KnowledgeError, load_global, load_workspace
    from kairo.knowledge_review import invalidate_stale

    serve = Path(request.app.state.root)
    slugs = [item.slug for item in scan_topic_identities(serve)]
    selected = selected_slug or request.query_params.get("workspace")
    selected = selected if selected in slugs else None
    filter_text = (request.query_params.get("filter") or "").strip().lower()
    global_entries = []
    local_entries = []
    candidates = []
    sighted: list[dict] = []
    extract_errors: list[dict[str, str]] = []
    promotions = []
    drift: list[dict[str, str]] = []
    try:
        global_entries = load_global(serve)[0].entries
        for entry in global_entries:
            for source in entry.sources:
                source.__dict__["available"] = bool(source.workspace_slug) and (serve / source.workspace_slug / source.path).is_file()
        if filter_text:
            global_entries = [entry for entry in global_entries if filter_text in " ".join([entry.title, entry.description, entry.status, *entry.tags, *(source.path for source in entry.sources)]).lower()]
        for slug in slugs:
            review = invalidate_stale(serve / slug)
            promotion_entries = {entry.id: entry for entry in load_workspace(serve / slug)[0].entries}
            for candidate in review.candidates:
                if candidate.status == "pending_global":
                    row = candidate.model_dump()
                    row["slug"] = slug
                    # promotion 必须显示当前 entry_id 对应的完整可审字段，候选快照只是兼容回退。
                    entry = promotion_entries.get(candidate.entry_id)
                    if entry is not None:
                        row.update({
                            "title": entry.title,
                            "description": entry.description,
                            "tags": entry.tags,
                            "aliases": [alias.model_dump() for alias in entry.aliases],
                            "sources": [
                                {**source.model_dump(), "available": (serve / slug / source.path).is_file()}
                                for source in entry.sources
                            ],
                        })
                    else:
                        row["sources"] = [
                            {**source.model_dump(), "available": (serve / slug / source.path).is_file()}
                            for source in candidate.sources
                        ]
                    if not filter_text or filter_text in " ".join([candidate.title, candidate.description, candidate.status, *candidate.tags, candidate.path]).lower():
                        promotions.append(row)
        if selected:
            local_entries = load_workspace(serve / selected)[0].entries
            if filter_text:
                local_entries = [entry for entry in local_entries if filter_text in " ".join([entry.title, entry.description, entry.status, *entry.tags, *(source.path for source in entry.sources)]).lower()]
            workspace = _open(request, selected)
            drift.extend(_knowledge_drift_rows(workspace, serve, slug=selected))
            review = invalidate_stale(serve / selected)
            for candidate in review.candidates:
                if candidate.status not in {"pending", "pending_global", "rejected_global", "sighted"}:
                    continue
                row = candidate.model_dump()
                row["available"] = (serve / selected / candidate.path).is_file()
                row["sources"] = [
                    {
                        **source.model_dump(),
                        "available": (serve / selected / source.path).is_file(),
                    }
                    for source in candidate.sources
                ]
                if candidate.suggestion:
                    targets = {entry.id: entry.title for entry in [*local_entries, *global_entries]}
                    parts = []
                    for term, value in candidate.suggestion.items():
                        if not str(value).startswith("merge:"):
                            continue
                        title = targets.get(str(value).removeprefix("merge:"), "")
                        if title:
                            parts.append(f"{term} → {title}")
                    row["suggestion_text"] = "；".join(parts)
                haystack = " ".join([
                    candidate.title, candidate.description, candidate.status,
                    candidate.path, *candidate.tags,
                ]).lower()
                if not filter_text or filter_text in haystack:
                    (sighted if candidate.status == "sighted" else candidates).append(row)
            extract_errors = [
                {
                    "key": key,
                    "message": message,
                    "source_kind": review.extract_error_meta.get(key, {}).get("source_kind", key.split(":", 1)[0]),
                    "path": review.extract_error_meta.get(key, {}).get("path", key.split(":", 1)[1] if ":" in key else key),
                    "version": review.extract_error_meta.get(key, {}).get("version", str(review.extract_error_versions.get(key, 0))),
                }
                for key, message in review.extract_errors.items()
            ]
            for entry in local_entries:
                for source in entry.sources:
                    # 模型允许额外显示字段；不写回存储。
                    source.__dict__["available"] = (serve / selected / source.path).is_file()
    except KnowledgeError as exc:
        error = error or str(exc)
    if error:
        error = _knowledge_error_text(request, error)
    if filter_text:
        drift = [row for row in drift if filter_text in " ".join(str(value) for value in row.values()).lower()]
        extract_errors = [row for row in extract_errors if filter_text in " ".join(str(value) for value in row.values()).lower()]
    queue_keys = ["candidates", "sighted", "drift", "errors", "local", "global"] if selected else ["global"]
    queue = request.query_params.get("queue", queue_keys[0])
    if queue not in queue_keys:
        queue = queue_keys[0]
    queue_counts = {"candidates": len(candidates), "sighted": len(sighted), "drift": len(drift), "errors": len(extract_errors),
                    "local": len(local_entries), "global": len(global_entries) + len(promotions)}
    return _render(
        request,
        "knowledge.html",
        {
            "knowledge_queue": queue,
            "queue_keys": queue_keys,
            "queue_order": [queue, *(key for key in queue_keys if key != queue)],
            "queue_counts": queue_counts,
            "nav_active": "knowledge",
            "root": str(serve),
            "slugs": slugs,
            "selected_slug": selected,
            "global_entries": global_entries,
            "local_entries": local_entries,
            "candidates": candidates,
            "candidate_open_count": len(candidates),
            "sighted_candidates": sighted,
            "promotions": promotions,
            "extract_errors": extract_errors,
            "knowledge_drift": drift,
            "knowledge_filter": filter_text,
            "error": error,
            "success": success,
        },
    )


@router.get("/knowledge", response_class=HTMLResponse)
def knowledge_view(request: Request) -> HTMLResponse:
    return _knowledge_page(request)


def _knowledge_aliases(raw: str):
    from kairo.knowledge import KnowledgeAlias

    return [KnowledgeAlias(value=value) for value in _parse_aka(raw)]


@router.post("/knowledge/global", response_class=HTMLResponse)
def knowledge_global_add(
    request: Request,
    title: str = Form(...),
    description: str = Form(""),
    aliases: str = Form(""),
    tags: str = Form(""),
    workspace: str = Form(""),
) -> HTMLResponse:
    from kairo.knowledge import KnowledgeError, load_global, new_entry, save_global, validate_entries

    serve = Path(request.app.state.root)
    try:
        document, _ = load_global(serve)
        entry = new_entry(title=title, scope="global", aliases=_knowledge_aliases(aliases), description=description, tags=_parse_tags(tags))
        validate_entries([*document.entries, entry], scope="global")
        document.entries.append(entry)
        save_global(serve, document)
    except (KnowledgeError, ValueError) as exc:
        return _knowledge_page(request, selected_slug=workspace or None, error=f"{title}（{description}）未保存：{exc}")
    return _knowledge_page(request, selected_slug=workspace or None, success=True)


@router.post("/w/{slug}/knowledge", response_class=HTMLResponse)
def knowledge_workspace_add(
    request: Request, slug: str, title: str = Form(...), description: str = Form(""), aliases: str = Form(""), tags: str = Form("")
) -> HTMLResponse:
    from kairo.knowledge import KnowledgeError, load_workspace, new_entry, save_workspace, validate_entries

    ws = _open(request, slug)
    try:
        document, _ = load_workspace(ws.root)
        entry = new_entry(title=title, scope="workspace", aliases=_knowledge_aliases(aliases), description=description, tags=_parse_tags(tags))
        validate_entries([*document.entries, entry], scope="workspace")
        document.entries.append(entry)
        save_workspace(ws.root, document)
    except (KnowledgeError, ValueError) as exc:
        return _knowledge_page(request, selected_slug=slug, error=str(exc))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/knowledge/{entry_id}/obsolete", response_class=HTMLResponse)
def knowledge_obsolete(request: Request, slug: str, entry_id: str) -> HTMLResponse:
    from kairo.knowledge import KnowledgeError
    from kairo.knowledge_review import set_obsolete

    try:
        set_obsolete(_open(request, slug).root, entry_id)
    except KnowledgeError as exc:
        return _knowledge_page(request, selected_slug=slug, error=str(exc))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/knowledge/{entry_id}/promote", response_class=HTMLResponse)
def knowledge_entry_promote(request: Request, slug: str, entry_id: str) -> HTMLResponse:
    from kairo.knowledge import KnowledgeError
    from kairo.knowledge_review import promote_entry

    try:
        promote_entry(_open(request, slug).root, entry_id)
    except KnowledgeError as exc:
        return _knowledge_page(request, selected_slug=slug, error=str(exc))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/knowledge/recompute-drift", response_class=HTMLResponse)
def start_recompute_drift(request: Request, slug: str) -> HTMLResponse:
    """#372:只重算基于旧知识的产物;复用单 workspace 串行任务与 SSE 进度。"""
    ws = _open(request, slug)
    reg = request.app.state.registry
    existing = reg.current(slug)
    if existing is not None:
        return _step_response(request, ws, slug, existing)
    argv = [sys.executable, "-m", "kairo", "re-step", "--knowledge-drift"]
    try:
        boundary = _knowledge_run_boundary(ws)
        task = reg.start(slug, ws.root, argv, job_kind="reconcile")
        _apply_knowledge_run_boundary(task, boundary)
    except RuntimeError:
        task = reg.current(slug)
        if task is None:
            raise
    return _step_response(request, ws, slug, task)


@router.post("/w/{slug}/knowledge/extract", response_class=HTMLResponse)
def knowledge_extract_retry_early(request: Request, slug: str, path: str = Form(...), source_kind: str = Form("")) -> HTMLResponse:
    """静态路由必须先于 `{entry_id}`，否则 FastAPI 会把 extract 当条目 id。"""
    return _knowledge_extract_retry_impl(request, slug, path, source_kind=source_kind)


@router.post("/w/{slug}/knowledge/{entry_id}", response_class=HTMLResponse)
def knowledge_update(
    request: Request, slug: str, entry_id: str, title: str = Form(...), description: str = Form(""), aliases: str = Form(""), tags: str = Form("")
) -> HTMLResponse:
    from kairo.knowledge import KnowledgeError
    from kairo.knowledge_review import update_workspace_entry

    try:
        update_workspace_entry(_open(request, slug).root, entry_id, title=title, description=description, aliases=_knowledge_aliases(aliases), tags=_parse_tags(tags))
    except KnowledgeError as exc:
        return _knowledge_page(request, selected_slug=slug, error=str(exc))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/knowledge/candidates/{candidate_id}/{action}", response_class=HTMLResponse)
def knowledge_candidate_action(request: Request, slug: str, candidate_id: str, action: str, entry_id: str = Form("")) -> HTMLResponse:
    from kairo.knowledge import KnowledgeError
    from kairo.knowledge_review import accept_workspace, ignore, merge_workspace

    try:
        root = _open(request, slug).root
        if action == "accept":
            accept_workspace(root, candidate_id)
        elif action == "ignore":
            ignore(root, candidate_id)
        elif action == "merge":
            target_id = (entry_id or "").strip()
            if not target_id:
                raise KnowledgeError("合并未选择目标")
            merge_workspace(root, candidate_id, target_id)
        else:
            raise KnowledgeError(f"未知候选动作:{action}")
    except KnowledgeError as exc:
        return _knowledge_page(request, selected_slug=slug, error=str(exc))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/knowledge/candidates/{candidate_id}", response_class=HTMLResponse)
def knowledge_candidate_update(request: Request, slug: str, candidate_id: str, title: str = Form(...), description: str = Form(""), aliases: str = Form(""), tags: str = Form("")) -> HTMLResponse:
    from kairo.knowledge import KnowledgeError
    from kairo.knowledge_review import update_candidate

    try:
        update_candidate(_open(request, slug).root, candidate_id, title=title, description=description, aliases=_knowledge_aliases(aliases), tags=_parse_tags(tags))
    except KnowledgeError as exc:
        return _knowledge_page(request, selected_slug=slug, error=str(exc))
    return _knowledge_page(request, selected_slug=slug, success=True)


def _knowledge_extract_retry_impl(request: Request, slug: str, path: str, *, source_kind: str = "") -> HTMLResponse:
    """仅重试已完成产物的候选提取，不重跑 Digest/Compose。"""
    from kairo.knowledge import KnowledgeError
    from kairo.knowledge_review import extract_after_success
    from kairo.provider import select_provider

    ws = _open(request, slug)
    try:
        candidate_path = Path(path)
        allowed_digest = len(candidate_path.parts) == 3 and candidate_path.parts[0] == "references" and candidate_path.name == "digest.md"
        if candidate_path.is_absolute() or ".." in candidate_path.parts or not (path == "understanding.md" or allowed_digest):
            raise KnowledgeError("候选提取 path 非法")
        source = ws.root / candidate_path
        if not source.is_file():
            raise KnowledgeError("候选提取来源不存在")
        from kairo.knowledge_review import load_review

        review = load_review(ws.root)
        from kairo.knowledge_review import extract_error_meta
        if not source_kind:
            candidates = [meta.get("source_kind", key.split(":", 1)[0]) for key, meta in review.extract_error_meta.items() if meta.get("path", key.split(":", 1)[1] if ":" in key else key) == path]
            source_kind = candidates[0] if len(set(candidates)) == 1 else ("compose" if path == "understanding.md" else "digest")
        meta = extract_error_meta(review, source_kind, path)
        if not meta:
            raise KnowledgeError("候选提取错误不存在或来源类型不匹配")
        extract_after_success(ws.root, Path(request.app.state.root), source_kind=source_kind, path=path, text=source.read_text(encoding="utf-8"), provider=select_provider())
    except (KnowledgeError, OSError) as exc:
        return _knowledge_page(request, selected_slug=slug, error=str(exc))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/knowledge/candidates/{slug}/{candidate_id}/{action}", response_class=HTMLResponse)
def knowledge_global_action(
    request: Request, slug: str, candidate_id: str, action: str, reason: str = Form(""), entry_id: str = Form("")
) -> HTMLResponse:
    from kairo.knowledge import KnowledgeError
    from kairo.knowledge_review import accept_global, merge_global, reject_global

    try:
        root = _open(request, slug).root
        if action == "accept":
            accept_global(Path(request.app.state.root), root, candidate_id)
        elif action == "merge":
            target_id = (entry_id or "").strip()
            if not target_id:
                raise KnowledgeError("合并未选择目标")
            merge_global(Path(request.app.state.root), root, candidate_id, target_id)
        elif action == "reject":
            reject_global(root, candidate_id, reason)
        else:
            raise KnowledgeError(f"未知公共审核动作:{action}")
    except KnowledgeError as exc:
        return _knowledge_page(request, selected_slug=slug, error=str(exc))
    return _knowledge_page(request, selected_slug=slug, success=True)


@router.post("/w/{slug}/corpus", response_class=HTMLResponse)
def add_corpus(request: Request, slug: str, path: str = Form(...)) -> HTMLResponse:
    ws = _open(request, slug)
    try:
        ws.add([Path(path)], source_class="corpus")
    except AddError as e:
        raise HTTPException(status_code=400, detail=str(e))
    headers = {"HX-Refresh": "true"}
    if request.app.state.registry.is_running(slug):
        headers["HX-Trigger"] = json.dumps(
            {"kairoToast": _t(request)("run.add_while_running")}
        )
    return HTMLResponse("", headers=headers)


@router.post("/w/{slug}/accept", response_class=HTMLResponse)
def accept_doc(request: Request, slug: str, doc: str = Form(...)) -> HTMLResponse:
    ws = _open(request, slug)
    engine_accept(ws, doc)
    state = ws.read_state()
    ts = state.targets.get(doc)
    status = ts.status if ts else "missing"
    return HTMLResponse(f'<span class="dot {status}"></span>{doc}: {status}')


def _title_for_work_item(ws: Workspace, item) -> str:
    key = getattr(item, "key", "") or ""
    parts = key.replace("\\", "/").split("/")
    if len(parts) >= 2 and parts[0] == "references":
        ref_id = parts[1]
        try:
            title = ws.read_manifest(ref_id).title
            if title:
                return title
        except Exception:
            pass
        return ref_id
    return key.rsplit("/", 1)[-1] or key


def _step_template_vars(request: Request, ws: Workspace, slug: str, task) -> dict:
    """#157:首屏即人话进度(+已锁存则健康),不等 SSE。"""
    from kairo.engine import pending
    from kairo.web.tasks import render_health_html, render_progress_html

    t = _t(request)

    def _pending():
        return pending(ws)

    progress_html = render_progress_html(
        task,
        t,
        pending_fn=_pending if task.job_kind == "reconcile" else None,
        title_fn=lambda item: _title_for_work_item(ws, item),
    )
    health_html = render_health_html(t) if task.transport_seen else ""
    return {
        "slug": slug,
        "task_id": task.task_id,
        "progress_html": progress_html,
        "health_html": health_html,
    }


def _step_response(
    request: Request, ws: Workspace, slug: str, task
) -> HTMLResponse:
    """HTMX 得运行片段；完整导航回工作区壳并附着同一任务。"""
    if not request.headers.get("hx-request"):
        return RedirectResponse(
            "/w/" + quote(slug) + "?task_id=" + quote(task.task_id),
            status_code=303,
        )
    step = _render(
        request, "_step.html", _step_template_vars(request, ws, slug, task)
    ).body.decode()
    t = _t(request)
    btn = _run_button_ctx(request, ws, slug)
    oob = (
        f'<div id="run-btn-wrap" hx-swap-oob="true">'
        f"{_run_button_html(slug, btn, t)}</div>"
    )
    return HTMLResponse(step + oob)


@router.post("/w/{slug}/step", response_class=HTMLResponse)
def start_step(request: Request, slug: str, target: str = Form(None)) -> HTMLResponse:
    """兼容旧入口:有 target 时 re-step 文档/ref;无 target 时改走 run(含自动重试 blocked)。

    #114:已有运行中任务则附着同一 task_id,不新开 job;响应 OOB 刷新主按钮。
    """
    ws = _open(request, slug)
    reg = request.app.state.registry
    existing = reg.current(slug)
    if existing is not None:
        # target 与当前 job 类型可能不同,仍附着——串行锁下不能并行第二 job
        return _step_response(request, ws, slug, existing)
    if target:
        argv = [sys.executable, "-m", "kairo", "re-step", target]
    else:
        # #75:无 target 的「推进」= run(自动清 blocked)
        plan = workspace_run_plan(ws)
        if plan["mode"] == "clean":
            if not request.headers.get("hx-request"):
                return RedirectResponse("/w/" + quote(slug), status_code=303)
            return HTMLResponse(
                f'<p class="muted run-summary">{_t(request)("run.clean_msg")}</p>'
            )
        argv = [sys.executable, "-m", "kairo.workspace_run"]
    try:
        # 必须在子进程实际工作前建立边界，避免历史候选被说成本次产出。
        boundary = _knowledge_run_boundary(ws)
        task = reg.start(slug, ws.root, argv, job_kind="reconcile")
        _apply_knowledge_run_boundary(task, boundary)
    except RuntimeError:
        # 竞态:判断 is_running 与 start 之间被抢占 → 附着
        task = reg.current(slug)
        if task is None:
            raise
    return _step_response(request, ws, slug, task)



@router.post("/w/{slug}/run", response_class=HTMLResponse)
def start_run(request: Request, slug: str) -> HTMLResponse:
    """#75 主按钮:推进工作区(有 blocked 则自动重试)。"""
    return start_step(request, slug, target=None)


@router.get("/w/{slug}/run-summary", response_class=HTMLResponse)
def run_summary(request: Request, slug: str, task_id: str | None = None) -> HTMLResponse:
    """运行结束后的结果条。#97:任务终态优先于 workspace plan;失败/取消不渲染成功结论。"""
    ws = _open(request, slug)
    t = _t(request)
    reg = request.app.state.registry
    task = reg.get(task_id) if task_id else None
    # task id 是全局 registry key；不得被另一 workspace 借用来读取诊断或运行结论。
    if task is not None and task.slug != slug:
        task = None
    result = classify_task(task if task_id else None)
    # 无 task_id 或任务已回收 → missing;未结束 → running。二者均非成功。
    if result.kind in ("missing", "running"):
        title_key = "run.task_missing" if result.kind == "missing" else "run.task_pending"
        lines = [
            f'<p class="run-summary-title run-summary-warn">{t(title_key)}</p>',
            f'<p class="muted">{t("run.task_missing_hint")}</p>',
        ]
    elif result.kind == "failed":
        lines = [
            f'<p class="run-summary-title run-summary-error">{t("run.failed")}</p>',
        ]
        if result.exit_code is not None:
            lines.append(
                f'<p class="run-summary-meta">{t("run.exit_code").format(code=result.exit_code)}</p>'
            )
        summary = result.message or t("run.failed_no_detail")
        lines.append(
            f'<p class="run-summary-error-detail">{escape(summary)}</p>'
        )
        plan = workspace_run_plan(ws)
        hint = "run.failed_attention_hint" if any(
            not item["retryable"] for item in plan["blocked_targets"]
        ) or any(not item["retryable"] for item in plan["blocked_refs"]) else "run.failed_retry_hint"
        lines.append(f'<p class="muted">{t(hint)}</p>')
    elif result.kind == "cancelled":
        lines = [
            f'<p class="run-summary-title run-summary-cancel">{t("run.cancelled")}</p>',
            f'<p class="muted">{t("run.cancelled_hint")}</p>',
        ]
    else:
        # succeeded: 才用 plan 描述收敛结果
        plan = workspace_run_plan(ws)
        lines = [f'<p class="run-summary-title">{t("run.done")}</p>']
        if plan["blocked_count"]:
            lines.append(
                f'<p class="run-summary-fail">{t("run.still_blocked").format(n=plan["blocked_count"])}</p>'
            )
            lines.append('<ul class="ref-block-list">')
            for item in plan["blocked_refs"]:
                parts = []
                for b in item["blocks"]:
                    bit = b["reason"]
                    if b.get("stage"):
                        bit = f"{bit} (stage={b['stage']})"
                    if b.get("provider"):
                        bit = f"{bit} (provider={b['provider']})"
                    if b.get("summary"):
                        bit = f"{bit} — {b['summary']}"
                    parts.append(bit)
                reasons = ", ".join(parts)
                rid = item["ref_id"]
                lines.append(
                    f"<li><code>{escape(rid)}</code> · {escape(reasons)}</li>"
                )
            for item in plan.get("blocked_targets") or []:
                bit = item.get("reason") or "blocked"
                if item.get("stage"):
                    bit = f"{bit} (stage={item['stage']})"
                if item.get("provider"):
                    bit = f"{bit} (provider={item['provider']})"
                if item.get("summary"):
                    bit = f"{bit} — {item['summary']}"
                lines.append(
                    f"<li><code>{escape(item['path'])}</code> · {escape(bit)}</li>"
                )
            lines.append("</ul>")
        else:
            lines.append(f'<p class="muted">{t("run.done_ok")}</p>')
        lines.extend(_knowledge_run_summary_lines(ws, slug, task, t))
    # 任务结束后释放运行锁;OOB 刷新主按钮、活 target 圆点与元信息(#180)
    lines.append(_run_status_oob(request, ws, slug, t))
    return HTMLResponse("".join(lines))


def _knowledge_run_summary_lines(ws: Workspace, slug: str, task, t) -> list[str]:
    """只读取 task 启动边界之后的产物和审核记录，绝不把历史 pending 伪装成本轮。"""
    if task is None:
        return [f'<p class="run-summary-meta">{escape(t("knowledge.run_not_available"))}</p>']
    try:
        from kairo.knowledge_review import load_review

        review = load_review(ws.root)
        candidates = [
            candidate
            for candidate in review.candidates
            if candidate.id not in task.knowledge_before_candidates
        ]
        errors = [
            path for path, version in review.extract_error_versions.items()
            if version != task.knowledge_before_error_versions.get(path, 0)
        ]
        state = ws.read_state()
        changed_products = [
            value for key, value in state.products.items()
            if value.knowledge_generation
            and value.knowledge_generation != task.knowledge_before_products.get(key)
        ]
        changed_targets = [
            value for key, value in state.targets.items()
            if value.knowledge_generation
            and value.knowledge_generation != task.knowledge_before_targets.get(key)
        ]
        diagnostics = [
            value.knowledge_diagnostic
            for value in [*changed_products, *changed_targets]
            if value.knowledge_diagnostic is not None
        ]
        unavailable = [item for item in diagnostics if not item.available]
        matched = sum(len(item.matched_entry_ids) for item in diagnostics)
        ambiguity = sum(item.ambiguities for item in diagnostics)
        truncated = sum(item.truncated for item in diagnostics)
        skipped = sum(item.skipped for item in diagnostics)
        digest_candidates = sum(item.source_kind == "digest" for item in candidates)
        compose_candidates = sum(item.source_kind == "compose" for item in candidates)
        lines: list[str] = []
        if candidates:
            lines.append(
                f'<p class="run-summary-meta"><a href="/knowledge?workspace={quote(slug)}">'
                f'{escape(t("knowledge.run_candidates").format(digest=digest_candidates, compose=compose_candidates))}</a></p>'
            )
        if unavailable:
            lines.append(
                f'<p class="run-summary-meta run-summary-error">{escape(t("knowledge.run_unavailable").format(n=len(unavailable)))}</p>'
            )
        elif diagnostics:
            lines.append(
                f'<p class="run-summary-meta">{escape(t("knowledge.run_match_stats").format(matched=matched, ambiguity=ambiguity, truncated=truncated, skipped=skipped))}</p>'
            )
        if errors:
            # error 内容可能来自 provider；结果区只泄露数量和安全入口。
            lines.append(
                f'<p class="run-summary-meta"><a href="/knowledge?workspace={quote(slug)}">{escape(t("knowledge.run_extract_errors").format(n=len(errors)))}</a></p>'
            )
        if not candidates and not diagnostics and not errors:
            lines.append(f'<p class="run-summary-meta">{escape(t("knowledge.run_empty"))}</p>')
        return lines
    except Exception:
        return [f'<p class="run-summary-meta">{escape(t("knowledge.run_not_available"))}</p>']


def _run_status_oob(request: Request, ws: Workspace, slug: str, t) -> str:
    """run-summary 后把 ACTIONS / 左栏圆点 / METADATA 换成当前 state。"""
    btn = _run_button_ctx(request, ws, slug)
    current = parse_qs(urlsplit(request.headers.get("HX-Current-URL", "")).query, keep_blank_values=True)
    live = [item.path for item in ws.constitution.live_targets()]
    selected = current.get("target", ["understanding.md" if "understanding.md" in live else next(iter(live), "")])[0]
    if "ref" in current or selected not in live:
        selected = None
    nav = _render(
        request,
        "_targets_list.html",
        {"slug": slug, "targets": _target_states(ws), "select_target": selected},
    ).body.decode()
    processing = _render(request, "_processing_status.html", btn).body.decode()
    parts = [
        f'<div id="processing-status" hx-swap-oob="true">{processing}</div>',
        '<div id="run-btn-wrap" hx-swap-oob="true">'
        + _run_button_html(slug, btn, t)
        + "</div>",
        f'<div id="targets-list" hx-swap-oob="true">{nav}</div>',
    ]
    if selected:
        path = selected
        meta = _render(
            request,
            "_target_meta.html",
            _target_meta_vars(request, ws, slug, path, include_reader=False),
        ).body.decode()
        parts.append(f'<div id="meta" hx-swap-oob="true">{meta}</div>')
    return "".join(parts)


def _run_button_html(slug: str, btn: dict, t) -> str:
    disabled = " disabled" if btn["run_disabled"] else ""
    cls = "btn btn-ghost" if btn["run_mode"] in ("clean", "running") else "btn btn-step"
    if btn["run_disabled"]:
        button = (
            f'<button type="button" class="{cls}"{disabled} '
            f'id="run-btn">{escape(btn["run_label"])}</button>'
        )
    else:
        button = (
            f'<button type="button" class="{cls}" id="run-btn" '
            f'hx-post="/w/{quote(slug)}/run" hx-target="#step-area" '
            f'hx-swap="innerHTML">{escape(btn["run_label"])}</button>'
        )
    if btn["run_blocked"]:
        button += (
            '<span class="run-blocked-total">'
            + escape(t("run.blocked_total").format(n=btn["run_blocked"]))
            + "</span>"
        )
    return button


@router.post("/w/{slug}/ref/{ref_id}/retry", response_class=HTMLResponse)
def retry_ref(request: Request, slug: str, ref_id: str) -> HTMLResponse:
    """#73:重新处理参考(清 blocked/派生产物后 step);走子进程 retry-ref。

    #114:运行中则附着当前 task。
    """
    ws = _open(request, slug)
    t = _t(request)
    if ref_id not in ws.list_reference_ids():
        raise HTTPException(status_code=404, detail=t("err.reference_not_found"))
    reg = request.app.state.registry
    existing = reg.current(slug)
    if existing is not None:
        return _step_response(request, ws, slug, existing)
    argv = [sys.executable, "-m", "kairo", "retry-ref", ref_id]
    try:
        boundary = _knowledge_run_boundary(ws)
        task = reg.start(slug, ws.root, argv, job_kind="reconcile")
        _apply_knowledge_run_boundary(task, boundary)
    except RuntimeError:
        task = reg.current(slug)
        if task is None:
            raise
    return _step_response(request, ws, slug, task)




@router.post("/w/{slug}/ref/{ref_id}/delete", response_class=HTMLResponse)
def delete_ref(
    request: Request,
    slug: str,
    ref_id: str,
    recompose: str = Form("0"),
) -> HTMLResponse:
    """#77:删除参考。默认保留产物正文;可选立即整篇 re-step。"""
    ws = _open(request, slug)
    t = _t(request)
    if ref_id not in ws.list_reference_ids():
        raise HTTPException(status_code=404, detail=t("err.reference_not_found"))
    reg = request.app.state.registry
    want_recompose = recompose in ("1", "true", "on", "yes")
    if want_recompose and reg.is_running(slug):
        raise HTTPException(status_code=409, detail=_t(request)("step.busy"))
    try:
        delete_reference(ws, ref_id, recompose=False)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if want_recompose:
        argv = [sys.executable, "-m", "kairo", "re-step"]
        boundary = _knowledge_run_boundary(ws)
        task = reg.start(slug, ws.root, argv, job_kind="reconcile")
        _apply_knowledge_run_boundary(task, boundary)
        # 进度进 step-area;列表/元信息/阅读区 OOB 清掉已删参考
        step = _render(
            request, "_step.html", _step_template_vars(request, ws, slug, task)
        ).body.decode()
        refs = _refs_fragment(request, ws, slug).body.decode()
        t = _t(request)
        btn = _run_button_ctx(request, ws, slug)
        oob = (
            f'<div id="refs-list" hx-swap-oob="true">{refs}</div>'
            f'<div id="meta" hx-swap-oob="true">'
            f'<p class="panel-hint">{escape(t("panel.hint"))}</p></div>'
            f'<main id="reader" class="pane-read" hx-swap-oob="true">'
            f'<p class="reader-empty">{escape(t("reader.empty"))}</p></main>'
            f'<div id="run-btn-wrap" hx-swap-oob="true">'
            f"{_run_button_html(slug, btn, t)}</div>"
        )
        return HTMLResponse(step + oob)
    return HTMLResponse("", headers={"HX-Redirect": "/w/" + quote(slug)})


@router.post("/w/{slug}/ref/{ref_id}/prose", response_class=HTMLResponse)
def start_prose(request: Request, slug: str, ref_id: str) -> HTMLResponse:
    """#60:单 ref 按需生成可读文稿;子进程 kairo prose,复用 step 任务区。

    #114:运行中则附着当前 task。
    """
    ws = _open(request, slug)
    t = _t(request)
    if ref_id not in ws.list_reference_ids():
        raise HTTPException(status_code=404, detail=t("err.reference_not_found"))
    try:
        prose_precheck(ws, ref_id)
    except ProseError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    reg = request.app.state.registry
    existing = reg.current(slug)
    if existing is not None:
        return _step_response(request, ws, slug, existing)
    argv = [sys.executable, "-m", "kairo", "prose", ref_id]
    try:
        title = ws.read_manifest(ref_id).title or ref_id
        boundary = _knowledge_run_boundary(ws)
        task = reg.start(
            slug, ws.root, argv, job_kind="prose", object_title=title
        )
        _apply_knowledge_run_boundary(task, boundary)
    except RuntimeError:
        task = reg.current(slug)
        if task is None:
            raise
    return _step_response(request, ws, slug, task)




@router.get("/w/{slug}/step/{task_id}/stream")
def step_stream(request: Request, slug: str, task_id: str) -> StreamingResponse:
    t = _t(request)
    task = request.app.state.registry.get(task_id)
    if task is None or task.slug != slug:
        raise HTTPException(status_code=404, detail=t("err.task_not_found"))
    ws = _open(request, slug)
    from kairo.engine import pending

    def _pending():
        return pending(ws)

    wrap = {}
    session = getattr(request.app.state, "view_run", None)
    if session is not None:
        snap = session.snapshot()
        if snap.current_task_id == task_id:
            wrap = _view_run_wrap(request, snap)
    return StreamingResponse(
        stream_events(
            task,
            t=t,
            pending_fn=_pending if task.job_kind == "reconcile" else None,
            title_fn=lambda item: _title_for_work_item(ws, item),
            **wrap,
        ),
        media_type="text/event-stream",
    )


@router.post("/w/{slug}/step/{task_id}/cancel", response_class=HTMLResponse)
def cancel_step(request: Request, slug: str, task_id: str) -> HTMLResponse:
    t = _t(request)
    task = request.app.state.registry.get(task_id)
    if task is None or task.slug != slug:
        raise HTTPException(status_code=404, detail=t("err.task_not_found"))
    session = getattr(request.app.state, "view_run", None)
    if session is not None and not task.done:
        session.note_cancel(task_id)
    ok = request.app.state.registry.cancel(task_id)
    if ok:
        # 只替换按钮，保留 SSE 与 done hook；终态摘要负责刷新主按钮和状态圆点。
        return HTMLResponse(f'<button class="btn btn-ghost" disabled>{t("step.canceling")}</button>')
    return HTMLResponse(f'<span class="muted">{t("step.cannot_cancel")}</span>')


def _console_only(request: Request) -> None:
    if _is_public_read(request):
        raise HTTPException(status_code=404)


def _api_error(exc: Exception, status: int = 400) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": str(exc), "code": getattr(exc, "code", None)},
        status_code=status,
    )


_PROJECT_HTTP = {
    "not_found": 404,
    "cache_missing": 404,
    "invalid_request": 400,
    "permission": 403,
    "run_closed": 409,
    "material_unavailable": 409,
    "read_failed": 502,
    "invalid_link": 400,
    "evidence_failed": 500,
    "material_too_large": 413,
    "unsupported_run": 400,
    "unsupported_schedule": 400,
    "provider_unsupported": 400,
    "empty_artifact": 400,
    "invalid_input_ref": 400,
    "datasource_unread": 400,
}


def _project_api_error(exc: Exception) -> JSONResponse:
    code = getattr(exc, "code", None) or "error"
    return JSONResponse(
        {"ok": False, "code": code, "error": str(exc)},
        status_code=_PROJECT_HTTP.get(code, 400),
    )


def _serve(request: Request) -> Path:
    return Path(request.app.state.root)


from kairo.time_display import clock_label as _clock_label


_RUN_REASON_KEYS = {
    "provider_failed": "proj.reason_provider",
    "provider_unsupported": "proj.reason_unsupported",
    "interrupted": "proj.reason_interrupted",
    "evidence_failed": "proj.reason_evidence",
    "invalid_input_ref": "proj.reason_input_ref",
    "invalid_input_location": "proj.reason_input_ref",
    "empty_artifact": "proj.reason_empty",
    "read_failed": "proj.reason_read",
    "datasource_unread": "proj.reason_ds_unread",
}

_PROJECT_ERROR_KEYS = {
    "unsupported_reader": "proj.err_unsupported_reader",
    "invalid_link": "proj.err_invalid_link",
    "permission": "proj.err_permission",
    "read_failed": "proj.err_read_failed",
}


def _project_error_code(exc: Exception) -> str:
    return getattr(exc, "code", None) or ""


def _project_error_text(request: Request, exc: Exception) -> str:
    """Map add/read ProjectError codes to Console copy. Never invent success."""
    code = _project_error_code(exc)
    key = _PROJECT_ERROR_KEYS.get(code)
    if not key:
        return str(exc)
    label = _t(request)(key)
    return f"{label} ({code})" if code else label


def run_reason_label(t, reason: str | None) -> str:
    if not reason:
        return ""
    key = _RUN_REASON_KEYS.get(reason)
    return t(key) if key else reason


def run_elapsed_label(
    started_at: str | None,
    finished_at: str | None = None,
    *,
    status: str | None = None,
    unknown: str = "",
) -> str:
    start = (started_at or "").strip()
    if not start:
        return ""
    start = start.replace("Z", "+00:00")
    try:
        begin = datetime.datetime.fromisoformat(start)
    except ValueError:
        return ""
    end_text = (finished_at or "").strip().replace("Z", "+00:00")
    if end_text:
        try:
            end = datetime.datetime.fromisoformat(end_text)
        except ValueError:
            if status != "running":
                return unknown
            end = datetime.datetime.now(datetime.timezone.utc)
    elif status == "running":
        end = datetime.datetime.now(datetime.timezone.utc)
    else:
        return unknown
    if begin.tzinfo is None:
        begin = begin.replace(tzinfo=datetime.timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=datetime.timezone.utc)
    seconds = max(0, int((end - begin).total_seconds()))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


@router.get("/projects", response_class=HTMLResponse)
def projects_page(request: Request, error: str | None = None) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import list_projects, list_runs
    from kairo.refs import project_member_refs

    serve = _serve(request)
    project_cards = []
    for project in list_projects(serve):
        runs = list_runs(serve, project.id)
        project_cards.append(
            {
                "project": project,
                "member_ref_count": len(project_member_refs(serve, project.topics)),
                "latest_run": runs[0] if runs else None,
            }
        )
    return _render(
        request,
        "projects.html",
        {
            "nav_active": "projects",
            "root": str(serve),
            "projects": project_cards,
            "error": error or "",
        },
    )


@router.post("/projects", response_class=HTMLResponse)
def projects_create(request: Request, name: str = Form(...)) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, create_project

    try:
        project = create_project(_serve(request), name)
    except ProjectError as e:
        return projects_page(request, error=str(e))
    return RedirectResponse(f"/projects/{project.id}", status_code=303)


@router.get("/projects/{project_id}", response_class=HTMLResponse)
def project_page(
    request: Request,
    project_id: str,
    error: str = "",
    notice: str = "",
    task_draft: dict | None = None,
    error_code: str = "",
) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, get_project, list_runs

    try:
        project = get_project(_serve(request), project_id)
    except ProjectError:
        raise HTTPException(status_code=404)
    from kairo.refs import project_member_refs

    serve = _serve(request)
    from kairo.project_materials import cache_status
    from kairo.projects import datasource_label

    available_topics = scan_topic_identities(serve)
    by_slug = {item.slug: item for item in available_topics}
    linked_topics = [by_slug[slug] for slug in project.topics if slug in by_slug]
    t = _t(request)
    runs = list_runs(serve, project_id)
    run_rows = []
    for run in runs:
        run_rows.append(
            {
                "run": run,
                "status_label": t(f"proj.run_{run.status}")
                if run.status in ("running", "succeeded", "failed")
                else run.status,
                "reason_label": run_reason_label(t, run.reason),
                "started_label": _clock_label(run.started_at or run.created_at),
            }
        )
    existing_tasks = {task.id for task in project.tasks}
    recent_rows = []
    seen_tasks: set[str] = set()
    for row in run_rows:
        run = row["run"]
        if run.status != "succeeded" or not run.artifact_path:
            continue
        if run.task_id not in existing_tasks or run.task_id in seen_tasks:
            continue
        seen_tasks.add(run.task_id)
        recent_rows.append(row)
    attention_rows = [
        row for index, row in enumerate(run_rows)
        if row["run"].status == "running"
        or (index == 0 and row["run"].status == "failed")
    ]
    ds_status = {}
    for ds in project.datasources:
        st = dict(cache_status(serve, project, ds))
        st.pop("content", None)
        st["fetched_label"] = _clock_label(st.get("fetched_at"))
        st["expires_label"] = _clock_label(st.get("expires_at"))
        ds_status[ds.id] = st
    return _render(
        request,
        "project.html",
        {
            "nav_active": "projects",
            "project": project,
            "available_workspaces": available_topics,
            "linked_topics": linked_topics,
            "member_refs": sorted(project_member_refs(serve, project.topics), key=lambda r: r.title.lower()),
            "runs": runs,
            "run_rows": run_rows,
            "recent_rows": recent_rows,
            "attention_rows": attention_rows,
            "ds_status": ds_status,
            "ds_labels": {ds.id: datasource_label(ds) for ds in project.datasources},
            "error": error,
            "error_code": error_code,
            "notice": notice,
            "task_draft": task_draft or {},
        },
    )


@router.post("/projects/{project_id}/edit")
def project_edit_form(request: Request, project_id: str, name: str = Form(...)) -> RedirectResponse:
    _console_only(request)
    from kairo.projects import ProjectError, edit_project

    try:
        edit_project(_serve(request), project_id, name=name)
    except ProjectError as e:
        return project_page(request, project_id, error=str(e))
    return RedirectResponse(f"/projects/{project_id}", status_code=303)


@router.post("/projects/{project_id}/workspaces")
async def project_link_form(request: Request, project_id: str) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, set_workspaces

    form = await request.form()
    slugs = [str(v) for v in form.getlist("workspaces")]
    try:
        set_workspaces(_serve(request), project_id, slugs)
    except ProjectError as e:
        return project_page(request, project_id, error=str(e))
    return RedirectResponse(f"/projects/{project_id}", status_code=303)


@router.post("/projects/{project_id}/workspaces/{slug}/unlink")
def project_unlink_form(request: Request, project_id: str, slug: str) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, unlink_workspace

    try:
        unlink_workspace(_serve(request), project_id, slug)
    except ProjectError as e:
        return project_page(request, project_id, error=str(e))
    return RedirectResponse(f"/projects/{project_id}", status_code=303)


@router.post("/projects/{project_id}/datasources")
def project_ds_add_form(
    request: Request,
    project_id: str,
    url: str = Form(...),
    purpose: str = Form(""),
    name: str = Form(""),
) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, add_datasource

    try:
        add_datasource(_serve(request), project_id, url=url, purpose=purpose, name=name)
    except ProjectError as e:
        return project_page(
            request,
            project_id,
            error=_project_error_text(request, e),
            error_code=_project_error_code(e),
        )
    return RedirectResponse(f"/projects/{project_id}", status_code=303)


@router.post("/projects/{project_id}/datasources/{ds_id}/edit")
def project_ds_edit_form(
    request: Request,
    project_id: str,
    ds_id: str,
    name: str = Form(""),
    purpose: str = Form(""),
) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, edit_datasource

    try:
        edit_datasource(_serve(request), project_id, ds_id, name=name, purpose=purpose)
    except ProjectError as e:
        return project_page(request, project_id, error=str(e))
    return RedirectResponse(f"/projects/{project_id}", status_code=303)


@router.post("/projects/{project_id}/datasources/{ds_id}/read")
def project_ds_read_form(
    request: Request,
    project_id: str,
    ds_id: str,
    refresh: str = Form(""),
) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, read_project_datasource
    from kairo.readers import ReadError

    try:
        read_project_datasource(
            _serve(request), project_id, ds_id, refresh=refresh in ("1", "true", "on")
        )
    except (ProjectError, ReadError) as e:
        return datasource_page(
            request,
            project_id,
            ds_id,
            error=_project_error_text(request, e),
            error_code=_project_error_code(e),
        )
    return RedirectResponse(f"/projects/{project_id}/datasources/{ds_id}", status_code=303)


@router.get("/projects/{project_id}/datasources/{ds_id}", response_class=HTMLResponse)
def datasource_page(
    request: Request, project_id: str, ds_id: str, error: str = "", error_code: str = ""
) -> HTMLResponse:
    _console_only(request)
    from kairo.project_materials import peek_datasource_content
    from kairo.projects import ProjectError, get_project

    try:
        project = get_project(_serve(request), project_id)
        try:
            payload = peek_datasource_content(_serve(request), project_id, ds_id)
            payload["fetched_label"] = _clock_label(payload.get("fetched_at"))
            payload["expires_label"] = _clock_label(payload.get("expires_at"))
        except ProjectError as e:
            if getattr(e, "code", None) != "cache_missing":
                raise
            payload = None
    except ProjectError:
        raise HTTPException(status_code=404)
    ds = next((item for item in project.datasources if item.id == ds_id), None)
    body_html = (
        preview_datasource_html(payload.get("content") or "", kind=ds.kind if ds else None)
        if payload
        else ""
    )
    return _render(
        request,
        "datasource.html",
        {
            "nav_active": "projects",
            "project": project,
            "ds_id": ds_id,
            "payload": payload,
            "body_html": body_html,
            "error": error,
            "error_code": error_code,
        },
    )


@router.post("/projects/{project_id}/datasources/{ds_id}/delete")
def project_ds_rm_form(request: Request, project_id: str, ds_id: str) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, remove_datasource

    try:
        remove_datasource(_serve(request), project_id, ds_id)
    except ProjectError as e:
        return project_page(request, project_id, error=str(e))
    return RedirectResponse(f"/projects/{project_id}", status_code=303)


@router.post("/projects/{project_id}/tasks")
def project_task_create_form(
    request: Request,
    project_id: str,
    name: str = Form(...),
    prompt: str = Form(""),
    datasource_id: str = Form(""),
    schedule: str = Form("once"),
) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, create_task

    try:
        kwargs: dict = {"name": name, "schedule": schedule}
        if (datasource_id or "").strip():
            kwargs["datasource_id"] = datasource_id
        else:
            kwargs["prompt"] = prompt
        create_task(_serve(request), project_id, **kwargs)
    except ProjectError as e:
        return project_page(
            request,
            project_id,
            error=str(e),
            task_draft={"name": name, "prompt": prompt, "schedule": schedule},
        )
    return RedirectResponse(f"/projects/{project_id}", status_code=303)


@router.get("/projects/{project_id}/tasks/{task_id}", response_class=HTMLResponse)
def task_page(
    request: Request,
    project_id: str,
    task_id: str,
    error: str = "",
    draft: dict | None = None,
) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, get_project

    try:
        project = get_project(_serve(request), project_id)
    except ProjectError:
        raise HTTPException(status_code=404)
    task = next((item for item in project.tasks if item.id == task_id), None)
    if task is None:
        raise HTTPException(status_code=404)
    return _render(
        request,
        "task.html",
        {
            "nav_active": "projects",
            "project": project,
            "task": task,
            "error": error,
            "draft": draft or {},
        },
    )


@router.post("/projects/{project_id}/tasks/{task_id}")
def task_edit_form(
    request: Request,
    project_id: str,
    task_id: str,
    name: str = Form(""),
    prompt: str = Form(""),
    schedule: str = Form(""),
    datasource_id: str = Form(""),
) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, edit_task, get_project

    try:
        project = get_project(_serve(request), project_id)
        task = next((item for item in project.tasks if item.id == task_id), None)
        if task is None:
            raise HTTPException(status_code=404)
        kwargs: dict = {"name": name}
        if task.mode == "agent":
            kwargs["prompt"] = prompt
        else:
            if schedule:
                kwargs["schedule"] = schedule
            if datasource_id:
                kwargs["datasource_id"] = datasource_id
        edit_task(_serve(request), project_id, task_id, **kwargs)
    except ProjectError as e:
        return task_page(
            request,
            project_id,
            task_id,
            error=str(e),
            draft={"name": name, "prompt": prompt, "schedule": schedule, "datasource_id": datasource_id},
        )
    return RedirectResponse(f"/projects/{project_id}/tasks/{task_id}", status_code=303)


def _unsaved_task_draft(task, *, name: str | None, prompt: str | None, datasource_id: str | None) -> dict | None:
    if name is None and prompt is None and datasource_id is None:
        return None
    posted_name = (name if name is not None else task.name) or ""
    posted_prompt = prompt if prompt is not None else (task.prompt or "")
    posted_ds = datasource_id if datasource_id is not None else (task.datasource_id or "")
    changed = posted_name.strip() != (task.name or "").strip()
    if task.mode == "agent" and prompt is not None:
        changed = changed or posted_prompt.strip() != (task.prompt or "").strip()
    if task.mode != "agent" and datasource_id is not None:
        changed = changed or posted_ds.strip() != (task.datasource_id or "").strip()
    if not changed:
        return None
    return {"name": posted_name, "prompt": posted_prompt, "datasource_id": posted_ds}


@router.post("/projects/{project_id}/tasks/{task_id}/run")
def project_task_run_form(
    request: Request,
    project_id: str,
    task_id: str,
    name: str | None = Form(None),
    prompt: str | None = Form(None),
    datasource_id: str | None = Form(None),
) -> HTMLResponse:
    _console_only(request)
    from kairo.projects import ProjectError, get_project, run_task

    try:
        project = get_project(_serve(request), project_id)
        task = next((t for t in project.tasks if t.id == task_id), None)
        if task is not None:
            draft = _unsaved_task_draft(task, name=name, prompt=prompt, datasource_id=datasource_id)
            if draft is not None:
                return task_page(
                    request,
                    project_id,
                    task_id,
                    error=_t(request)("proj.unsaved_run"),
                    draft=draft,
                )
        record = run_task(
            _serve(request),
            project_id,
            task_id,
            background=bool(task and task.mode == "agent"),
        )
    except ProjectError as e:
        return project_page(request, project_id, error=str(e))
    if record.status == "failed" and record.mode != "agent":
        return project_page(request, project_id, error=record.reason or "failed")
    return RedirectResponse(f"/projects/{project_id}/runs/{record.id}", status_code=303)


_INPUT_HREF_RE = re.compile(r'href=(["\'])input:([^"\']+)\1')


def rewrite_artifact_input_links(html: str, project_id: str, run_id: str, input_ids: set[str]) -> str:
    allowed = {iid for iid in input_ids if iid}

    def _replace(match: re.Match[str]) -> str:
        quote, citation = match.group(1), match.group(2)
        iid, separator, location = citation.partition("#")
        if iid not in allowed:
            return match.group(0)
        suffix = f"?lines={urlquote(location, safe='')}#input-location" if separator else ""
        return f"href={quote}/projects/{project_id}/runs/{run_id}/inputs/{iid}{suffix}{quote}"

    return _INPUT_HREF_RE.sub(_replace, html)


@router.get("/projects/{project_id}/runs/{run_id}", response_class=HTMLResponse)
def artifact_page(request: Request, project_id: str, run_id: str) -> HTMLResponse:
    _console_only(request)
    from kairo.project_materials import load_run_inputs
    from kairo.projects import ProjectError, get_project, read_artifact, reap_run

    try:
        project = get_project(_serve(request), project_id)
        run = reap_run(_serve(request), project_id, run_id)
        body = ""
        inputs: list = []
        if run.status == "succeeded":
            body = read_artifact(_serve(request), project_id, run_id)
            inputs = load_run_inputs(_serve(request), project_id, run_id)
    except ProjectError:
        raise HTTPException(status_code=404)
    t = _t(request)
    body_html = render_markdown(body) if body else ""
    if body_html and inputs:
        body_html = rewrite_artifact_input_links(
            body_html,
            project_id,
            run_id,
            {str(item.get("input_id") or "") for item in inputs},
        )
    return _render(
        request,
        "artifact.html",
        {
            "nav_active": "projects",
            "project": project,
            "run": run,
            "inputs": inputs,
            "body_html": body_html,
            "status_label": t(f"proj.run_{run.status}") if run.status in ("running", "succeeded", "failed") else run.status,
            "reason_label": run_reason_label(t, run.reason),
            "started_label": _clock_label(run.started_at or run.created_at),
            "elapsed_label": run_elapsed_label(
                run.started_at or run.created_at,
                run.finished_at,
                status=run.status,
                unknown=t("proj.elapsed_unknown"),
            ),
        },
    )


def _run_input_body_html(project, payload: dict) -> str:
    content = payload.get("content") or ""
    if payload.get("type") != "datasource":
        return render_markdown(content)
    source_id = str(payload.get("source_id") or "")
    ds_id = source_id.split(":", 1)[-1] if source_id.startswith("datasource:") else ""
    ds = next((item for item in project.datasources if item.id == ds_id), None)
    return preview_datasource_html(content, kind=ds.kind if ds else None)


def _input_location(content: str, location: str | None) -> dict:
    from kairo.input_citations import line_range

    lines = content.splitlines()
    selected = line_range(location, len(lines)) if location is not None else None
    rows = []
    if selected:
        start, end = selected
        rows = [{"number": i, "text": lines[i - 1], "selected": start <= i <= end}
                for i in range(max(1, start - 2), min(len(lines), end + 2) + 1)]
    return {"location_rows": rows, "location_state": "located" if selected else "invalid" if location is not None else "whole"}


@router.get("/projects/{project_id}/runs/{run_id}/inputs/{input_id}", response_class=HTMLResponse)
def run_input_page(request: Request, project_id: str, run_id: str, input_id: str) -> HTMLResponse:
    _console_only(request)
    from kairo.project_materials import read_run_input
    from kairo.projects import ProjectError, get_project, reap_run

    try:
        project = get_project(_serve(request), project_id)
        run = reap_run(_serve(request), project_id, run_id)
        payload = read_run_input(_serve(request), project_id, run_id, input_id)
    except ProjectError:
        raise HTTPException(status_code=404)
    return _render(
        request,
        "run_input.html",
        {
            "nav_active": "projects",
            "project": project,
            "run": run,
            "payload": payload,
            "body_html": _run_input_body_html(project, payload),
            **_input_location(payload.get("content") or "", request.query_params.get("lines")),
        },
    )


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, error: str = "", notice: str = "") -> HTMLResponse:
    _console_only(request)
    from kairo.refs import list_tag_records
    from kairo.settings import as_public_dict

    return _render(
        request,
        "settings.html",
        {
            "nav_active": "settings",
            "settings": as_public_dict(),
            "tags": list_tag_records(_serve(request)),
            "error": error,
            "notice": notice,
        },
    )


@router.post("/settings")
def settings_set_form(request: Request, path: str = Form(...), value: str = Form(...)) -> HTMLResponse:
    _console_only(request)
    from kairo.settings import SettingsError, set_dotted

    try:
        set_dotted(path, value)
    except SettingsError as e:
        return settings_page(request, error=str(e))
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/tags")
def settings_tag_create(request: Request, name: str = Form(...)) -> HTMLResponse:
    _console_only(request)
    from kairo.refs import RefError, create_tag

    try:
        create_tag(_serve(request), name)
    except RefError as exc:
        return settings_page(request, error=str(exc))
    return RedirectResponse("/settings#tags", status_code=303)


@router.post("/settings/tags/{tag}/delete")
def settings_tag_delete(request: Request, tag: str) -> HTMLResponse:
    _console_only(request)
    from kairo.refs import RefError, delete_tag

    try:
        delete_tag(_serve(request), tag)
    except RefError as exc:
        return settings_page(request, error=str(exc))
    return RedirectResponse("/settings#tags", status_code=303)


@router.get("/api/refs")
def api_refs_list(request: Request) -> JSONResponse:
    _console_only(request)
    from kairo.refs import list_all_refs

    refs = [
        {
            "home": r.home,
            "id": r.id,
            "key": r.key,
            "title": r.title,
            "tags": r.tags,
            "source_class": r.source_class,
            "digest": str(r.digest_path) if r.digest_path else None,
        }
        for r in list_all_refs(_serve(request))
    ]
    return JSONResponse({"ok": True, "refs": refs})


@router.get("/api/tags")
def api_tags_list(request: Request) -> JSONResponse:
    _console_only(request)
    from kairo.refs import list_tag_records

    return JSONResponse({"ok": True, "tags": list_tag_records(_serve(request))})


@router.post("/api/tags")
async def api_tags_create(request: Request) -> JSONResponse:
    _console_only(request)
    from kairo.refs import RefError, create_tag, tag_usages

    body = await request.json()
    try:
        name = create_tag(_serve(request), body.get("name") or "")
        record = tag_usages(_serve(request), name)
    except RefError as exc:
        return _api_error(exc)
    return JSONResponse({"ok": True, "tag": record}, status_code=201)


@router.delete("/api/tags/{tag}")
def api_tags_delete(request: Request, tag: str) -> JSONResponse:
    _console_only(request)
    from kairo.refs import RefError, delete_tag

    try:
        delete_tag(_serve(request), tag)
    except RefError as exc:
        return _api_error(exc, 409)
    return JSONResponse({"ok": True})


@router.post("/api/refs")
async def api_refs_create(request: Request) -> JSONResponse:
    _console_only(request)
    from kairo.refs import add_global_ref
    from kairo.workspace import AddError

    body = await request.json()
    path = body.get("path") or ""
    try:
        rid = add_global_ref(_serve(request), [path], occurred_at=body.get("occurred_at"))
    except AddError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "id": rid, "home": ""})


@router.post("/api/refs/{ref_id}/tags")
async def api_ref_tag_add(request: Request, ref_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.refs import RefError, add_tag

    body = await request.json()
    try:
        tags = add_tag(
            _serve(request),
            home=body.get("home") or "",
            ref_id=ref_id,
            tag=body.get("tag") or "",
        )
    except RefError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "tags": tags})


@router.delete("/api/refs/{ref_id}/tags/{tag}")
def api_ref_tag_rm(request: Request, ref_id: str, tag: str, home: str = "") -> JSONResponse:
    _console_only(request)
    from kairo.refs import RefError, remove_tag

    try:
        tags = remove_tag(_serve(request), home=home, ref_id=ref_id, tag=tag)
    except RefError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "tags": tags})


@router.get("/api/topics/{slug}/include")
def api_topic_include_get(request: Request, slug: str) -> JSONResponse:
    _console_only(request)
    from kairo.refs import RefError, include_tags_of, open_topic, topic_members

    try:
        ws = open_topic(_serve(request), slug)
        members = topic_members(_serve(request), slug)
    except RefError as e:
        return _api_error(e, 404)
    return JSONResponse(
        {
            "ok": True,
            "include_tags": include_tags_of(ws),
            "members": [{"home": m.home, "id": m.id, "title": m.title} for m in members],
        }
    )


@router.put("/api/topics/{slug}/include")
async def api_topic_include_put(request: Request, slug: str) -> JSONResponse:
    _console_only(request)
    from kairo.refs import RefError, set_include_tags, topic_members

    body = await request.json()
    if "include_tags" not in body:
        return _api_error(RefError("include_tags 必填"))
    tags = body.get("include_tags")
    try:
        saved = set_include_tags(
            _serve(request),
            slug,
            None if tags is None else list(tags),
        )
        members = topic_members(_serve(request), slug)
    except RefError as e:
        return _api_error(e)
    return JSONResponse(
        {
            "ok": True,
            "include_tags": saved,
            "members": [{"home": m.home, "id": m.id, "title": m.title} for m in members],
        }
    )


@router.get("/api/projects")
def api_projects_list(request: Request) -> JSONResponse:
    _console_only(request)
    from kairo.projects import list_projects, project_to_dict

    return JSONResponse({"ok": True, "projects": [project_to_dict(p) for p in list_projects(_serve(request))]})


@router.post("/api/projects")
async def api_projects_create(request: Request) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, create_project, project_to_dict

    body = await request.json()
    try:
        project = create_project(_serve(request), body.get("name") or "")
    except ProjectError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "project": project_to_dict(project)})


@router.get("/api/projects/{project_id}")
def api_project_get(request: Request, project_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, get_project, list_runs, project_to_dict

    try:
        project = get_project(_serve(request), project_id)
    except ProjectError as e:
        return _api_error(e, 404)
    return JSONResponse(
        {
            "ok": True,
            "project": project_to_dict(project),
            "runs": [r.model_dump() for r in list_runs(_serve(request), project_id)],
        }
    )


@router.patch("/api/projects/{project_id}")
async def api_project_patch(request: Request, project_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, edit_project, project_to_dict

    body = await request.json()
    try:
        project = edit_project(_serve(request), project_id, name=body.get("name"))
    except ProjectError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "project": project_to_dict(project)})


@router.post("/api/projects/{project_id}/workspaces")
async def api_project_link(request: Request, project_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, link_workspace, project_to_dict, set_workspaces

    body = await request.json()
    slugs = body.get("workspaces")
    if slugs is None:
        slugs = body.get("topics")
    try:
        if isinstance(slugs, list):
            project = set_workspaces(_serve(request), project_id, [str(s) for s in slugs])
        else:
            project = link_workspace(_serve(request), project_id, body.get("slug") or "")
    except ProjectError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "project": project_to_dict(project)})


@router.delete("/api/projects/{project_id}/workspaces/{slug}")
def api_project_unlink(request: Request, project_id: str, slug: str) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, project_to_dict, unlink_workspace

    try:
        project = unlink_workspace(_serve(request), project_id, slug)
    except ProjectError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "project": project_to_dict(project)})


@router.post("/api/projects/{project_id}/topics")
async def api_project_link_topics(request: Request, project_id: str) -> JSONResponse:
    return await api_project_link(request, project_id)


@router.get("/api/settings")
def api_settings_get(request: Request) -> JSONResponse:
    _console_only(request)
    from kairo.settings import as_public_dict

    return JSONResponse({"ok": True, "settings": as_public_dict()})


@router.patch("/api/settings")
async def api_settings_patch(request: Request) -> JSONResponse:
    _console_only(request)
    from kairo.settings import SettingsError, as_public_dict, set_dotted

    body = await request.json()
    try:
        set_dotted(body.get("path") or "", body.get("value"))
    except SettingsError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "settings": as_public_dict()})


@router.post("/api/projects/{project_id}/datasources")
async def api_ds_add(request: Request, project_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, add_datasource

    body = await request.json()
    try:
        ds = add_datasource(
            _serve(request),
            project_id,
            url=body.get("url") or "",
            kind=body.get("kind") or None,
            purpose=body.get("purpose") or "",
            name=body.get("name") or "",
        )
    except ProjectError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "datasource": ds.model_dump()})


@router.post("/api/projects/{project_id}/datasources/{ds_id}/read")
async def api_ds_read(request: Request, project_id: str, ds_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, read_project_datasource
    from kairo.readers import ReadError

    refresh = False
    try:
        body = await request.json()
        if isinstance(body, dict):
            refresh = bool(body.get("refresh"))
    except Exception:
        refresh = False
    try:
        result = read_project_datasource(_serve(request), project_id, ds_id, refresh=refresh)
    except ReadError as e:
        return JSONResponse({"ok": False, "code": e.code, "error": str(e)}, status_code=400)
    except ProjectError as e:
        return _api_error(e)
    return JSONResponse(
        {
            "ok": True,
            "content": result.content,
            "source_id": result.source_id,
            "version": result.version,
            "fetched_at": result.fetched_at,
            "expires_at": result.expires_at,
            "state": result.state,
        }
    )


@router.get("/api/projects/{project_id}/datasources/{ds_id}/content")
def api_ds_content(request: Request, project_id: str, ds_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.project_materials import peek_datasource_content
    from kairo.projects import ProjectError

    try:
        payload = peek_datasource_content(_serve(request), project_id, ds_id)
    except ProjectError as e:
        return _project_api_error(e)
    return JSONResponse(payload)


@router.get("/api/projects/{project_id}/context")
def api_project_context(request: Request, project_id: str, run_id: str | None = None) -> JSONResponse:
    _console_only(request)
    from kairo.project_materials import list_context
    from kairo.projects import ProjectError

    try:
        payload = list_context(_serve(request), project_id, run_id=run_id)
    except ProjectError as e:
        return _project_api_error(e)
    return JSONResponse(payload)


@router.post("/api/projects/{project_id}/context/read")
async def api_project_context_read(request: Request, project_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.project_materials import read_material
    from kairo.projects import ProjectError
    from kairo.readers import ReadError

    body = await request.json()
    try:
        result = read_material(
            _serve(request),
            project_id,
            body.get("source_id") or "",
            run_id=body.get("run_id"),
            refresh=bool(body.get("refresh")),
        )
    except (ProjectError, ReadError) as e:
        return _project_api_error(e)
    return JSONResponse(
        {
            "ok": True,
            "source_id": result.source_id,
            "content": result.content,
            "version": result.version,
            "fetched_at": result.fetched_at,
            "expires_at": result.expires_at,
            "input_id": result.input_id,
        }
    )


@router.delete("/api/projects/{project_id}/datasources/{ds_id}")
def api_ds_rm(request: Request, project_id: str, ds_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, project_to_dict, remove_datasource

    try:
        project = remove_datasource(_serve(request), project_id, ds_id)
    except ProjectError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "project": project_to_dict(project)})


@router.post("/api/projects/{project_id}/tasks")
async def api_task_create(request: Request, project_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, create_task

    body = await request.json()
    prompt = body["prompt"] if "prompt" in body else None
    datasource_id = body.get("datasource_id") or None
    try:
        task = create_task(
            _serve(request),
            project_id,
            name=body.get("name") or "",
            datasource_id=datasource_id,
            prompt=prompt,
            schedule=body.get("schedule") or "once",
            interval_hours=body.get("interval_hours"),
        )
    except ProjectError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "task": task.model_dump()})


@router.patch("/api/projects/{project_id}/tasks/{task_id}")
async def api_task_edit(request: Request, project_id: str, task_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, edit_task

    body = await request.json()
    try:
        task = edit_task(
            _serve(request),
            project_id,
            task_id,
            name=body.get("name"),
            schedule=body.get("schedule"),
            enabled=body.get("enabled"),
            datasource_id=body.get("datasource_id"),
            prompt=body.get("prompt"),
        )
    except ProjectError as e:
        return _api_error(e)
    return JSONResponse({"ok": True, "task": task.model_dump()})


@router.post("/api/projects/{project_id}/tasks/{task_id}/run")
def api_task_run(request: Request, project_id: str, task_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.projects import ProjectError, get_project, run_task

    try:
        project = get_project(_serve(request), project_id)
        task = next((t for t in project.tasks if t.id == task_id), None)
        record = run_task(
            _serve(request),
            project_id,
            task_id,
            background=bool(task and task.mode == "agent"),
        )
    except ProjectError as e:
        return _api_error(e)
    status = 202 if record.mode == "agent" and record.status == "running" else 200
    return JSONResponse(
        {"ok": record.status != "failed" or record.mode == "agent", "run": record.model_dump()},
        status_code=status,
    )


@router.get("/api/projects/{project_id}/runs/{run_id}")
def api_run_get(request: Request, project_id: str, run_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.project_materials import load_run_inputs
    from kairo.projects import ProjectError, read_artifact, reap_run

    try:
        run = reap_run(_serve(request), project_id, run_id)
        artifact = None
        inputs: list = []
        if run.status == "succeeded":
            artifact = read_artifact(_serve(request), project_id, run_id)
            inputs = load_run_inputs(_serve(request), project_id, run_id)
    except ProjectError as e:
        return _api_error(e, 404)
    return JSONResponse({"ok": True, "run": run.model_dump(), "artifact": artifact, "inputs": inputs})


@router.get("/api/projects/{project_id}/runs/{run_id}/inputs/{input_id}")
def api_run_input(request: Request, project_id: str, run_id: str, input_id: str) -> JSONResponse:
    _console_only(request)
    from kairo.project_materials import read_run_input
    from kairo.projects import ProjectError

    try:
        payload = read_run_input(_serve(request), project_id, run_id, input_id)
    except ProjectError as e:
        return _project_api_error(e)
    return JSONResponse(payload)
