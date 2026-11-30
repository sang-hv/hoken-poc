"""Các step của khu A. Mỗi handler: đọc theo khoá docId+page+step, ghi đè kết quả, trả về step tiếp theo.

Live log chỉ ghi mã + tham số (id, trang, số đếm, điểm, lý do) — không ghi nội dung tài liệu.
"""

from __future__ import annotations

import json
import re

from app.domain.models import Chunk, ChunkStatus, DocStatus, PageStatus
from app.ports import ChatMessage, IndexDoc
from app.services import ai_cache
from app.services import pipeline as pl
from app.services.config_service import NotConfigured
from app.services.jobs import Next, StepCtx, StepSkipped, register
from app.steps import rules, spots
from app.steps.common import crop_png, k_page, k_source, render_page_png, single_page_pdf
from app.steps.parser import analyze_page, parser_available


def _page(ctx: StepCtx):
    p = ctx.c.repo.get_page(ctx.job.doc_id, ctx.job.page)
    if p is None:
        raise StepSkipped("page_not_found")
    return p


# ================================================================== 1. Docling
@register("docling", "docling")
def docling_step(ctx: StepCtx) -> list[Next]:
    c, n = ctx.c, ctx.job.page
    p = _page(ctx)
    p.status = PageStatus.docling
    c.repo.save_page(p)
    pdf = c.blob.get(k_source(p.doc_id))
    png, size = render_page_png(pdf, n, ctx.options.docling.images_scale)
    c.blob.put(k_page(p.doc_id, n, "image.png"), png, "image/png")
    if not parser_available():
        ctx.emit("parser.unavailable", "warn", parser="docling")
    a = analyze_page(pdf, n, ctx.options.docling)
    c.blob.put(k_page(p.doc_id, n, "docling.md"), a.markdown.encode(), "text/markdown")
    c.blob.put(
        k_page(p.doc_id, n, "docling.json"),
        json.dumps(
            {"engine": a.engine, "image_size": size, "elements": a.elements, "text_cells": a.text_cells}
        ).encode(),
        "application/json",
    )
    p.engine, p.scores, p.features = a.engine, a.scores, a.features
    p.status, p.error, p.cu_status = PageStatus.routed, "", ""
    c.repo.save_page(p)
    ctx.emit(
        "docling.done",
        engine=a.engine,
        low_grade=a.scores.low_grade,
        low=a.scores.low_score,
        parse=a.scores.parse_score,
        tables=a.features.n_tables,
        figures=a.features.n_figures,
        removed=sum(a.features.removed.values()),
    )
    return [Next("route", n)]


# ================================================================== 2. Định tuyến
@register("route", "light")
def route_step(ctx: StepCtx) -> list[Next]:
    c, n = ctx.c, ctx.job.page
    p = _page(ctx)
    route, reasons = rules.decide_route(p, ctx.options.routing)
    p.route, p.route_reasons = route, reasons
    if route == "hard" and ctx.options.cu.enabled:
        p.status = PageStatus.cu
        c.repo.save_page(p)
        ctx.emit("route.decided", route=route, reasons=reasons)
        return [Next("cu", n)]
    p.status, p.cu_status = PageStatus.ready, ("" if route == "easy" else "skipped")
    c.repo.save_page(p)
    ctx.emit("route.decided", route=route, reasons=reasons)
    pl.maybe_stitch(c, p.doc_id)
    pl.refresh_doc(c, p.doc_id)
    return []


# ================================================================== 3. Content Understanding + vision
VISION_PURPOSE = "figure.v2"  # đổi khi đổi cách gọi / cách làm sạch → không dùng lại kết quả cũ trong cache
VISION_MAX_TOKENS = 8000  # rộng tay; kết quả kẹt vòng lặp đã bị clean_vision_output chặn


def _vision_figures(ctx: StepCtx, doc_id: str, n: int, llm, cu_raw: dict | None) -> list[str]:
    """Mô tả bằng AI các hình thật (sơ đồ, ảnh) mà CU chỉ để là hình. Bỏ qua hình mà CU đã đọc được nhiều chữ bên
    trong (form / bảng scan bị nhận nhầm thành hình); kết quả AI rỗng hoặc kẹt vòng lặp thì bỏ, không chèn vào trang."""
    meta = json.loads(ctx.c.blob.get(k_page(doc_id, n, "docling.json")))
    png = ctx.c.blob.get(k_page(doc_id, n, "image.png"))
    out = []
    for el in meta.get("elements", []):
        if el.get("label") != "picture" or el.get("removed") or el.get("area", 0) < ctx.options.routing.figure_min_area:
            continue
        ctx.check_cancelled()
        fig = el.get("figure", len(out))
        is_text, cover = spots.figure_is_text(cu_raw, el["bbox"])
        if is_text:
            ctx.emit("vision.skipped", figure=fig, cover=round(cover * 100))
            continue
        img = crop_png(png, el["bbox"])
        res, cached = ai_cache.chat(
            ctx.c,
            doc_id,
            llm,
            [ChatMessage("system", ctx.options.cu.vision_prompt), ChatMessage("user", "Convert this figure.", [img])],
            purpose=VISION_PURPOSE,
            tier="vision",
            max_tokens=VISION_MAX_TOKENS,
        )
        text, reject = rules.clean_vision_output(res.text)
        if reject:
            ctx.emit("vision.rejected", "warn", figure=fig, reason=reject)
            continue
        out.append(f"<!-- figure:{fig} -->\n{text}")
        ctx.emit("vision.figure", figure=fig, tokens=res.usage.get("completion_tokens", 0), cached=int(cached))
    return out


@register("cu", "ai")
def cu_step(ctx: StepCtx) -> list[Next]:
    c, n = ctx.c, ctx.job.page
    p = _page(ctx)
    try:
        cu = ctx.adapter("cu")
    except NotConfigured:
        p.status, p.cu_status = PageStatus.ready, "skipped"
        c.repo.save_page(p)
        ctx.emit("cu.not_configured", "warn")
        pl.maybe_stitch(c, p.doc_id)
        pl.refresh_doc(c, p.doc_id)
        return []
    # Cache theo trang (+ endpoint / analyzer / api-version): Retry trang lỗi, chạy lại trang không phải trả CU lần nữa
    key = ai_cache.layout_key(p.doc_id, n, cu)
    hit = ai_cache.get_layout(c, key)
    if hit:
        cu_md, cu_raw = hit["markdown"], hit["raw"]
        ctx.emit("cu.cached")
    else:
        ctx.emit("cu.started")
        pdf = c.blob.get(k_source(p.doc_id))
        result = cu.analyze(single_page_pdf(pdf, n), "application/pdf")
        del pdf  # PDF nguồn có thể hàng trăm MB — không giữ trong lúc chờ mô tả hình
        cu_md, cu_raw = result.markdown, result.raw
        ai_cache.put_layout(c, key, cu_md, cu_raw)
    md = rules.fix_cu_markdown(cu_md).strip()
    if ctx.options.cu.figure_vision and p.features.n_figures:
        try:
            figs = _vision_figures(ctx, p.doc_id, n, ctx.adapter("llm_ocr"), cu_raw)
            if figs:
                md += "\n\n" + "\n\n".join(figs)
        except NotConfigured:
            ctx.emit("vision.not_configured", "warn")
    c.blob.put(k_page(p.doc_id, n, "cu.md"), (md + "\n").encode(), "text/markdown")
    c.blob.put(k_page(p.doc_id, n, "cu.json"), json.dumps(cu_raw).encode(), "application/json")
    p.status, p.cu_status = PageStatus.ready, "done"
    c.repo.save_page(p)
    ctx.emit("cu.done", chars=len(md))
    pl.maybe_stitch(c, p.doc_id)
    pl.refresh_doc(c, p.doc_id)
    return []


# ================================================================== 4. Nối trang
@register("stitch", "light")
def stitch_step(ctx: StepCtx) -> list[Next]:
    c, doc = ctx.c, ctx.doc
    pages = c.repo.list_pages(doc.id)
    sources: dict[int, str] = {}
    for p in pages:
        if p.status in (PageStatus.review, PageStatus.approved) and p.current_version:
            sources[p.page] = pl.page_markdown(c, p)
            continue
        name = "cu.md" if p.cu_status == "done" else "docling.md"
        key = k_page(doc.id, p.page, name)
        sources[p.page] = c.blob.get(key).decode() if c.blob.exists(key) else ""
    res = rules.stitch_pages(sources, ctx.options.stitch)
    updated = 0
    for p in pages:
        p.continues_next = res.continues_next.get(p.page, False)
        p.table_continues_next = res.table_continues_next.get(p.page, False)
        if p.status == PageStatus.ready:
            c.blob.put(k_page(doc.id, p.page, "stitched.md"), res.texts[p.page].encode(), "text/markdown")
            p = pl.save_version(c, p, res.texts[p.page], "stitched", "system")
            p.status = PageStatus.review
            updated += 1
        c.repo.save_page(p)
    ctx.emit(
        "stitch.done",
        pages=updated,
        headers_removed=sum(res.removed.values()),
        joins=sum(res.continues_next.values()),
        table_joins=sum(res.table_continues_next.values()),
    )
    pl.refresh_doc(c, doc.id, DocStatus.ocr_review)
    pl.refresh_doc(c, doc.id)
    if doc.auto_review:  # review.mode auto / warn: chạy tiếp luồng tự động (warn có thể dừng ở bước review)
        return [Next("auto_review")]
    return []


# ================================================================== 4b. Tự duyệt (chỉ tài liệu auto_review — UI v2)
@register("auto_review", "ai")
def auto_review_step(ctx: StepCtx) -> list[Next]:
    """Dựng phần tử + điểm yếu (inspect), duyệt mọi trang với người duyệt "auto", rồi xếp job chunk.
    review.mode auto: điểm yếu không chặn luồng (người xử lý sau ở 検査). warn: còn điểm yếu (hoặc không chấm được)
    → dừng ở OCR レビュー (review_hold = "ocr") chờ người review / 「すべて承認」."""
    c, doc = ctx.c, ctx.doc
    if not doc.auto_review:
        raise StepSkipped("not_auto_review")
    from app.services import inspect

    try:
        inspect.prepare_document(c, doc.id)
    except Exception as e:  # noqa: BLE001 — chấm chất lượng lỗi không được chặn tài liệu
        ctx.emit("auto.prepare_failed", "warn", error=type(e).__name__)
    ctx.check_cancelled()
    if pl.review_mode(doc) == "warn":
        q = inspect.doc_quality(c, doc.id)
        open_n = q["weak_open"] if q else None
        if open_n is None or open_n > 0:
            pl.hold_for_review(c, doc.id, "ocr", open_n or 0)
            return []
    pl.auto_approve_pages(c, doc.id)
    pl.start_chunking(c, doc.id, pl.AUTO)
    return []


# ================================================================== Review: LLM chạy lại theo prompt
@register("rerun", "ai", max_attempts=2)
def rerun_step(ctx: StepCtx) -> list[Next]:
    c, n = ctx.c, ctx.job.page
    p = _page(ctx)
    try:
        llm = ctx.adapter("llm_ocr")
    except NotConfigured as e:
        raise StepSkipped("llm_not_configured") from e
    png = c.blob.get(k_page(p.doc_id, n, "image.png"))
    current = pl.page_markdown(c, p)
    instruction = ctx.job.params.get("prompt") or "Fix OCR errors."
    res = llm.chat(
        [
            ChatMessage("system", ctx.options.review.rerun_prompt),
            ChatMessage("user", f"Instruction from reviewer:\n{instruction}\n\nCurrent Markdown:\n{current}", [png]),
        ],
        tier="vision",
        max_tokens=8000,
    )
    text = re.sub(r"^```(?:markdown|md)?\s*|\s*```$", "", res.text.strip())
    p = c.repo.get_page(p.doc_id, n)
    pl.save_version(c, p, text + "\n", "llm", ctx.job.created_by, note="rerun")
    ctx.emit("rerun.done", v=p.current_version, tokens=res.usage.get("completion_tokens", 0))
    pl.refresh_doc(c, p.doc_id)
    return []


# ================================================================== 5. Agentic chunking
def _llm_spans(ctx: StepCtx, llm, sec: rules.Section) -> tuple[list[rules.ChunkSpan], int, dict]:
    opts = ctx.options.chunk
    numbered = "\n".join(f"{i}: {ln.text}" for i, ln in enumerate(sec.lines))
    feedback = ""
    best: tuple[list[rules.ChunkSpan], dict] | None = None
    for rnd in range(1, opts.max_rounds + 1):
        ctx.check_cancelled()
        user = (
            f"Section item code: {sec.item_code or '(none)'}\nTarget chunk size: about {opts.max_chars} "
            f"characters.\nLines 0..{len(sec.lines) - 1}:\n{numbered}"
        )
        if feedback:
            user += f"\n\nYour previous answer broke these rules, fix them:\n{feedback}"
        res = llm.chat([ChatMessage("system", opts.prompt), ChatMessage("user", user)], json_mode=True)
        try:
            data = json.loads(res.text)
            spans = [
                rules.ChunkSpan(
                    int(x["start"]),
                    int(x["end"]),
                    str(x.get("item_code") or sec.item_code),
                    str(x.get("title") or sec.title)[:120],
                )
                for x in data.get("chunks", [])
            ]
        except (ValueError, KeyError, TypeError, AttributeError):
            spans = []
        v = rules.validate_spans(sec.lines, spans, opts)
        hard = rules.hard_violations(v)
        ctx.emit(
            "chunk.round",
            item_code=sec.item_code,
            round=rnd,
            chunks=len(spans),
            violations=hard,
            codes=sorted({x for codes in v.values() for x in codes}),
        )
        if best is None or hard < rules.hard_violations(best[1]):
            best = (spans, v)
        if hard == 0:
            return spans, rnd, v
        feedback = "; ".join(f"chunk {i}: {', '.join(codes)}" if i >= 0 else ", ".join(codes) for i, codes in v.items())
    spans, v = best if best else ([], {-1: ["no_chunks"]})
    if -1 in v or not spans:
        spans = rules.deterministic_spans(sec, opts)
        v = rules.validate_spans(sec.lines, spans, opts)
        ctx.emit("chunk.fallback", "warn", item_code=sec.item_code)
    return spans, opts.max_rounds, v


def _llm_confidence(llm, text: str) -> float | None:
    prompt = (
        "Rate from 0 to 1 how well this chunk of a Japanese dental insurance document stands alone for "
        "retrieval: it names its item code, keeps conditions with exceptions, and is not cut mid-sentence "
        'or mid-table. Return JSON {"score": number}.'
    )
    try:
        res = llm.chat(
            [ChatMessage("system", prompt), ChatMessage("user", text[:6000])],
            json_mode=True,
            tier="mini",
            max_tokens=50,
        )
        return max(0.0, min(1.0, float(json.loads(res.text)["score"])))
    except Exception:  # noqa: BLE001 — điểm phụ, lỗi thì bỏ qua
        return None


@register("chunk", "ai", max_attempts=2)
def chunk_step(ctx: StepCtx) -> list[Next]:
    """Cắt chunk. Job có `params.pages` (trang sách vừa sửa ở 検査) và chunk cũ đều có khoá mục → chỉ chunk lại các
    mục dính tới trang đó, giữ nguyên chunk khác (kể cả chunk người đã sửa / gộp / tách). Còn lại: chunk lại toàn bộ."""
    c, doc, opts = ctx.c, ctx.doc, ctx.options.chunk
    pages = sorted(c.repo.list_pages(doc.id), key=lambda p: p.page)
    texts = [(p.book_page, pl.page_markdown(c, p), p.continues_next, p.table_continues_next) for p in pages]
    lines = rules.assemble_lines(texts)
    sections = rules.rough_sections(lines, opts)
    keys = rules.section_keys(sections)
    ctx.emit("chunk.rough", sections=len(sections), lines=len(lines))

    changed = {int(x) for x in (ctx.job.params.get("pages") or [])}
    existing = c.repo.list_chunks(doc.id) if changed else []
    plan = (
        rules.partial_plan(
            keys,
            [{ln.page for ln in sec.lines} for sec in sections],
            changed,
            [(x.sections, x.page_from, x.page_to) for x in existing],
        )
        if existing
        else None
    )
    redo, keep = (set(keys), []) if plan is None else (plan[0], [x for i, x in enumerate(existing) if i not in plan[1]])

    llm = None
    if opts.llm_refine or opts.llm_confidence:
        try:
            llm = ctx.adapter("llm_chunk")
        except NotConfigured:
            ctx.emit("chunk.llm_not_configured", "warn")
    order = {k: i for i, k in enumerate(keys)}
    items: list[tuple[tuple[int, int, int], Chunk]] = [((min(order[k] for k in x.sections), 0, x.seq), x) for x in keep]
    for si, (sec, key) in enumerate(zip(sections, keys, strict=True)):
        if key not in redo:
            continue
        ctx.check_cancelled()
        if llm and opts.llm_refine and len(sec.lines) <= 400:
            spans, rounds, v = _llm_spans(ctx, llm, sec)
        else:
            spans, rounds = rules.deterministic_spans(sec, opts), 0
            v = rules.validate_spans(sec.lines, spans, opts)
        section_level = v.get(-1, [])
        for i, s in enumerate(spans):
            text = rules.span_text(sec.lines, s)
            if not text:
                continue
            viol = sorted(set(v.get(i, []) + section_level))
            rs = rules.rule_score(viol)
            ls = _llm_confidence(llm, text) if (llm and opts.llm_confidence) else None
            ch = Chunk(
                id="",
                doc_id=doc.id,
                seq=0,
                item_code=s.item_code,
                title=s.title,
                text=text,
                page_from=sec.lines[s.start].page,
                page_to=sec.lines[s.end].page,
                rule_score=rs,
                llm_score=ls,
                confidence=round(rs if ls is None else (rs + ls) / 2, 3),
                violations=viol,
                rounds=rounds,
                sections=[key],
            )
            items.append(((si, 1, i), ch))
        ctx.emit(
            "chunk.section",
            item_code=sec.item_code,
            chunks=len(spans),
            rounds=rounds,
            violations=sum(len(x) for x in v.values()),
        )
    items.sort(key=lambda t: t[0])
    used = {x.id for x in keep}
    nxt = max((int(i[1:]) for i in used if i[1:].isdigit()), default=0) + 1
    chunks: list[Chunk] = []
    for n, (_k, ch) in enumerate(items, start=1):
        ch.seq = n
        if not ch.id:
            ch.id, nxt = f"c{nxt:05d}", nxt + 1
        chunks.append(ch)
    c.repo.replace_chunks(doc.id, chunks)
    if plan is not None:
        ctx.emit("chunk.partial", sections=len(redo), kept=len(keep), pages=len(changed))
    ctx.emit("chunk.done", chunks=len(chunks), low_confidence=sum(1 for x in chunks if x.confidence < 0.7))
    pl.refresh_doc(c, doc.id, DocStatus.chunk_review)
    if doc.auto_review:
        # warn: lần chunk đầu (không phải chunk lại sau khi sửa) có chunk cần xem → dừng ở チャンクレビュー
        th = pl.chunk_flag_threshold(c)
        flagged = [x for x in chunks if pl.chunk_flagged(x, th)]
        if pl.review_mode(doc) == "warn" and not changed and flagged:
            pl.hold_for_review(c, doc.id, "chunk", len(flagged))
            return []
        pl.auto_start_index(c, doc.id)
    return []


# ================================================================== 6. Embedding + index
@register("index", "ai")
def index_step(ctx: StepCtx) -> list[Next]:
    c, doc = ctx.c, ctx.doc
    try:
        embedder, search = ctx.adapter("embedding"), ctx.adapter("search")
    except NotConfigured as e:
        raise StepSkipped(f"{e.component}_not_configured") from e
    chunks = [x for x in c.repo.list_chunks(doc.id) if x.status != ChunkStatus.draft]
    search.ensure(embedder.dims)
    search.delete_doc(doc.id)
    batch = max(1, ctx.options.index.embed_batch)
    done = 0
    for i in range(0, len(chunks), batch):
        ctx.check_cancelled()
        part = chunks[i : i + batch]
        vecs = embedder.embed([f"{x.item_code} {x.title}\n{x.text}" for x in part])
        search.upsert(
            [
                IndexDoc(
                    id=f"{doc.id}-{x.id}",
                    doc_id=doc.id,
                    doc_name=doc.name,
                    item_code=x.item_code,
                    title=x.title,
                    page_from=x.page_from,
                    page_to=x.page_to,
                    content=x.text,
                    vector=v,
                    enabled=doc.enabled,
                )
                for x, v in zip(part, vecs, strict=True)
            ]
        )
        done += len(part)
        ctx.emit("index.progress", done=done, total=len(chunks))
    for x in chunks:
        x.status = ChunkStatus.indexed
        c.repo.save_chunk(x)
    ctx.emit("index.done", chunks=len(chunks), dims=embedder.dims)
    pl.refresh_doc(c, doc.id, DocStatus.indexed)
    if doc.auto_review:  # người sửa phần tử trong lúc chunk/index đang chạy → chạy lại với nội dung mới
        from app.services import inspect

        inspect.run_pending_reindex(c, doc.id)
    return []
