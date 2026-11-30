"""Spot chữ đáng ngờ của CU, cache dịch vụ AI, AI kiểm tra spot."""

from __future__ import annotations

import json

from app.adapters.memory import FakeLayout, ScriptedLLM
from app.domain.options import QualityOptions
from app.ports import ChatMessage
from app.services import ai_cache
from app.services import pipeline as pl
from app.steps import rules
from app.steps import spots as S
from tests.test_pipeline import drain

W, H = 100.0, 100.0


def _src(x0, y0, x1, y1) -> str:
    return f"D(1,{x0},{y0},{x1},{y0},{x1},{y1},{x0},{y1})"


def cu_raw(lines: list[list[tuple[str, float]]], figures: list[tuple[float, float, float, float]] = ()) -> dict:
    """Kết quả CU giả: mỗi dòng ở y = 10·(i+1), mỗi chữ rộng 10 đơn vị theo thứ tự."""
    words, out_lines, md, off = [], [], "", 0
    for i, ws in enumerate(lines):
        y = 10 * (i + 1)
        start = off
        for j, (text, conf) in enumerate(ws):
            words.append(
                {"content": text, "confidence": conf, "span": {"offset": off, "length": len(text)},
                 "source": _src(10 * j, y, 10 * j + 9, y + 4)}
            )  # fmt: skip
            md += text
            off += len(text)
        out_lines.append(
            {"content": "".join(t for t, _ in ws), "span": {"offset": start, "length": off - start},
             "source": _src(0, y, 10 * len(ws) - 1, y + 4)}
        )  # fmt: skip
        md += "\n"
        off += 1
    figs = [{"source": _src(*f)} for f in figures]
    page = {"width": W, "height": H, "words": words, "lines": out_lines}
    return {"result": {"contents": [{"markdown": md, "pages": [page], "figures": figs}]}}


def ref_line(text: str, i: int, n_words: int) -> list[tuple[str, list[float]]]:
    """Nguồn đối chiếu (lớp text / ô OCR) cho dòng i: một ô phủ cả dòng."""
    y = 10 * (i + 1)
    return [(text, [0.0, y / H, (10 * n_words - 1) / W, (y + 4) / H])]


def test_spot_reasons_low_charset_mismatch():
    raw = cu_raw(
        [
            [("☐", 0.42), ("腔機能", 0.99)],  # 口 → ☐: đã tự sửa thành 口 trước khi so → chỉ còn "confidence thấp"
            [("宇和", 0.99), ("岛", 0.97), ("市", 0.99)],  # chữ giản thể
            [("医療", 0.99), ("圈", 0.99)],  # chữ dị thể (vẫn thuộc cp932)
            [("問題", 0.99), ("なし", 0.99)],  # đúng
            [("咀嚼", 0.99), ("機熊", 0.97)],  # 能 → 熊: khác lớp text
        ]
    )
    ref = ref_line("口腔機能", 0, 2) + ref_line("問題なし", 3, 2) + ref_line("咀嚼機能", 4, 2)
    spots = S.find_spots(raw, ref, weak_below=0.8)
    by = {s["text"]: s for s in spots}
    assert set(by) == {"口", "岛", "圈", "機熊"}
    assert by["口"]["reasons"] == ["low"] and by["口"]["line"] == "口腔機能"  # dòng cũng đã sửa ☐
    assert by["機熊"]["reasons"] == ["mismatch"] and by["機熊"]["ref"] == "咀嚼機能"
    assert by["岛"]["reasons"] == ["charset"] and by["岛"]["chars"] == "岛"
    assert by["圈"]["chars"] == "圈"
    assert all(len(s["line_bbox"]) == 4 for s in spots)
    # spot mạnh (mismatch / charset) đứng trước
    assert [bool({"mismatch", "charset"} & set(s["reasons"])) for s in spots] == [True, True, True, False]


def test_spot_mismatch_needs_reliable_reference_and_ignores_punctuation():
    raw = cu_raw([[("咀嚼能力検査", 0.99)], [("算定", 0.99), ("不可.", 0.99)]])
    # nguồn đối chiếu chỉ phủ một phần dòng (độ dài lệch nhiều) → không kết luận
    assert S.find_spots(raw, ref_line("咀嚼", 0, 1), weak_below=0.8) == []
    # khác nhau chỉ ở dấu câu / độ rộng chữ → không phải lệch
    assert S.find_spots(raw, ref_line("算定不可．", 1, 2), weak_below=0.8) == []
    # không có nguồn đối chiếu → chỉ xét confidence / bảng mã
    assert S.find_spots(raw, None, weak_below=0.8) == []


def test_spot_merges_adjacent_words_and_skips_figures():
    raw = cu_raw([[("a", 0.3), ("b", 0.4), ("c", 0.99), ("d", 0.2)], [("図", 0.1)]], figures=[(0, 18, 30, 26)])
    spots = S.find_spots(raw, None, weak_below=0.8)
    assert [s["text"] for s in spots] == ["d", "ab"] or [s["text"] for s in spots] == ["ab", "d"]
    assert all(s["text"] != "図" for s in spots)  # chữ trong hình bị bỏ


def test_weak_flags_from_spots():
    q = QualityOptions()
    el = {"label": "text", "bbox": [0, 0, 1, 1], "text": "x", "confidence": 0.95}
    S.attach([el], [
        {"bbox": [0.1, 0.1, 0.2, 0.2], "text": "☐", "reasons": ["low", "mismatch"], "chars": "", "confidence": 0.4},
        {"bbox": [0.3, 0.3, 0.4, 0.4], "text": "岛", "reasons": ["charset"], "chars": "岛", "confidence": 0.97},
        {"bbox": [0.5, 0.5, 0.6, 0.6], "text": "の", "reasons": ["low"], "chars": "", "confidence": 0.7},
    ])  # fmt: skip
    codes = {f["code"]: f.get("detail") for f in rules.element_weak_flags(el, q)}
    assert codes == {"engine_mismatch": "1", "suspect_char": "岛"}  # spot chỉ confidence thấp: không hiện cho người
    for s in el["spots"]:
        s["status"] = "verified"
    assert rules.element_weak_flags(el, q) == []


def test_ai_cache_chat_hits_and_lives_under_document(container):
    c = container
    llm = ScriptedLLM(lambda m, tier, j: '{"text": "口"}')
    msgs = [ChatMessage("system", "s"), ChatMessage("user", "u", [b"png-1"])]
    r1, hit1 = ai_cache.chat(c, "d1", llm, msgs, purpose="spot.v1", tier="vision", json_mode=True)
    r2, hit2 = ai_cache.chat(c, "d1", llm, msgs, purpose="spot.v1", tier="vision", json_mode=True)
    assert (hit1, hit2) == (False, True) and r1.text == r2.text and len(llm.calls) == 1
    assert r2.usage["completion_tokens"] == 0
    # ảnh khác / mục đích (phiên bản prompt) khác → khoá khác
    ai_cache.chat(c, "d1", llm, [msgs[0], ChatMessage("user", "u", [b"png-2"])], purpose="spot.v1", tier="vision")
    ai_cache.chat(c, "d1", llm, msgs, purpose="spot.v2", tier="vision", json_mode=True)
    assert len(llm.calls) == 3

    # định danh adapter không chứa secret
    class Fake:
        endpoint, deployments, api_key, headers = "https://x", {"vision": "gpt-4o"}, "SECRET", {"api-key": "SECRET"}

    assert "SECRET" not in ai_cache.identity(Fake())


def test_cu_result_cached_per_page_and_removed_with_document(container, sample_pdf):
    c = container
    fake = FakeLayout("M015-2 CAD/CAM crown\n")
    c.config.overrides["cu"] = fake
    doc = pl.create_document(c, data=sample_pdf, filename="s.pdf", name="S", kind="akahon", book_page_start=1,
                             page_from=1, page_to=1, actor="u1")  # fmt: skip
    drain(c)
    assert fake.calls == 1
    pl.reprocess_page(c, doc.id, 1, "u1")  # vd 「失敗を再試行」: chạy lại cả trang
    drain(c)
    assert fake.calls == 1  # không trả CU lần hai
    assert any(e.code == "cu.cached" for e in c.repo.recent_events(doc.id, 1000))
    key = ai_cache.layout_key(doc.id, 1, fake)
    assert c.blob.exists(key)
    pl.delete_document(c, doc.id, "u1")
    assert not c.blob.exists(key)


def _spot_el(text: str, line: str = "口腔機能の低下", word: str = "機熊") -> tuple[dict, dict]:
    """Phần tử có một spot; `line` là dòng CU (đã qua fix_cu_markdown) chứa chữ đáng ngờ `word`."""
    s = {"id": "s1", "status": "open", "bbox": [0.1, 0.1, 0.2, 0.12], "line_bbox": [0.05, 0.1, 0.6, 0.12],
         "text": word, "line": line, "ref": "", "reasons": ["mismatch"], "chars": "", "confidence": 0.9}  # fmt: skip
    return {"id": "e1", "label": "table", "bbox": [0, 0, 1, 1], "text": text, "confidence": 0.9, "spots": [s]}, s


def _png() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (400, 600), "white").save(buf, format="PNG")
    return buf.getvalue()


def _answer(items: list[tuple[str, float]]) -> str:
    return json.dumps({"items": [{"i": i, "text": tx, "confidence": cf} for i, (tx, cf) in enumerate(items, 1)]})


def test_check_spot_batch_outcomes(container):
    """AI đọc lại cả DÒNG chứa spot; so với dòng CU."""
    from app.services import inspect

    c, png = container, _png()
    line = "咀嚼機熊検査"
    fixed_e, fixed_s = _spot_el(f"<td>{line}</td>", line)
    twice_e, twice_s = _spot_el(f"<td>{line}</td><td>{line}</td>", line)  # dòng xuất hiện 2 lần → không tự sửa
    same_e, same_s = _spot_el(f"<td>{line}</td>", line)
    unsure_e, unsure_s = _spot_el(f"<td>{line}</td>", line)
    far_e, far_s = _spot_el(f"<td>{line}</td>", line)  # AI đọc một dòng khác hẳn (nhầm vùng) → không tự sửa
    skipped_e, skipped_s = _spot_el(f"<td>{line}</td>", line)
    # mỗi phần tử khác id → mỗi spot là một dòng riêng (6 ảnh); mục 6 bị bỏ sót
    for i, (e, _s) in enumerate([(fixed_e, 0), (twice_e, 0), (same_e, 0), (unsure_e, 0), (far_e, 0), (skipped_e, 0)]):
        e["id"] = f"e{i}"
    reply = _answer([("咀嚼機能検査", 0.95), ("咀嚼機能検査", 0.95), ("咀嚼 機熊 検査", 0.9), ("咀嚼機能検査", 0.5),
                     ("算定不可", 0.95)])  # fmt: skip
    llm = ScriptedLLM(lambda m, tier, j: reply)
    items = [(fixed_e, fixed_s), (twice_e, twice_s), (same_e, same_s), (unsure_e, unsure_s), (far_e, far_s),
             (skipped_e, skipped_s)]  # fmt: skip
    outcomes, cached = inspect._check_spot_batch(c, "d", llm, png, items)
    assert outcomes == ["fixed", "unresolved", "verified", "unresolved", "unresolved", None] and cached is False
    assert len(llm.calls) == 1 and llm.calls[0]["n_images"] == 6  # một lần gọi, mỗi dòng một ảnh
    assert fixed_e["text"] == "<td>咀嚼機能検査</td>" and fixed_s["status"] == "fixed" and fixed_e["reread_from"] == 0.9
    assert twice_s["status"] == "open" and twice_s["vlm"] == "咀嚼機能検査" and line in twice_e["text"]
    assert same_s["status"] == "verified" and unsure_s["status"] == "open" and far_e["text"] == f"<td>{line}</td>"
    assert skipped_s["status"] == "open" and "vlm" not in skipped_s  # chưa kiểm tra → lần sau thử lại

    # nhiều spot cùng một dòng → chỉ gửi một ảnh
    e, s1 = _spot_el(f"<td>{line}</td>", line)
    s2 = {**s1, "id": "s2", "text": "咀"}
    e["spots"].append(s2)
    llm2 = ScriptedLLM(lambda m, tier, j: _answer([(line, 0.9)]))
    outcomes, _ = inspect._check_spot_batch(c, "d2", llm2, png, [(e, s1), (e, s2)])
    assert outcomes == ["verified", "verified"] and llm2.calls[0]["n_images"] == 1

    # cùng lô → lấy từ cache, không gọi AI lần hai
    again = [_spot_el(f"<td>{line}</td>", line) for _ in range(6)]
    for i, (e, _s) in enumerate(again):
        e["id"] = f"e{i}"
    _, cached = inspect._check_spot_batch(c, "d", llm, png, again)
    assert cached is True and len(llm.calls) == 1

    # trả lời hỏng → không sửa gì, mọi mục coi như chưa kiểm tra
    bad = ScriptedLLM(lambda m, tier, j: "not json")
    e, s = _spot_el(f"<td>{line}</td>", line)
    assert inspect._check_spot_batch(c, "d9", bad, png, [(e, s)])[0] == [None]
    assert e["text"] == f"<td>{line}</td>" and s["status"] == "open"


def test_auto_fix_page_checks_all_spots_in_batches(container, sample_pdf, monkeypatch):
    from app.services import inspect

    c = container
    doc = pl.create_document(c, data=sample_pdf, filename="s.pdf", name="S", kind="akahon", book_page_start=1,
                             page_from=1, page_to=1, actor="u1")  # fmt: skip
    drain(c)
    p = c.repo.list_pages(doc.id)[0]
    monkeypatch.setattr(inspect, "_page_png", lambda *a: _png())
    el = {"id": "e1", "order": 1, "label": "text", "bbox": [0, 0, 1, 1], "text": "x", "confidence": 0.95,
          "source": "cu", "status": "", "spots": []}  # fmt: skip
    for k in range(23):
        el["spots"].append({"id": f"s{k}", "status": "open", "bbox": [0.1, 0.01 * k, 0.2, 0.01 * k + 0.008],
                            "text": f"字{k}", "line": f"字{k}", "ref": "", "reasons": ["low"], "chars": "",
                            "confidence": 0.5 + k / 100})  # fmt: skip

    def responder(messages, tier, json_mode):
        texts = [ln.split("OCR reading A: ")[1].split(" |")[0] for ln in messages[-1].text.split("\n")]
        return _answer([(tx, 0.9) for tx in texts])  # AI đọc giống CU → verified

    llm = ScriptedLLM(responder)
    state = {"elements": [el], "md_version": p.current_version}
    stats: dict[str, int] = {}
    inspect._auto_fix_page(c, c.repo.get_doc(doc.id), p, state, llm, inspect._opts(c).quality, stats)
    assert len(llm.calls) == 3  # 23 spot / lô 10 → 3 lần gọi (gọi từng spot sẽ là 23)
    assert stats == {"verified": 23} and all(s["status"] == "verified" for s in el["spots"])


def test_spot_png_is_small(container):
    import io

    from PIL import Image

    from app.services import inspect

    crop = inspect._spot_png(_png(), [0.1, 0.1, 0.3, 0.105])
    img = Image.open(io.BytesIO(crop))
    assert img.height == inspect.SPOT_MIN_PX and img.width <= 1024


def test_spots_json_roundtrip():
    raw = cu_raw([[("☐", 0.42), ("腔", 0.99)]])
    spots = S.find_spots(raw, ref_line("口腔", 0, 2), weak_below=0.8)
    assert json.loads(json.dumps(spots, ensure_ascii=False)) == spots


def test_mismatch_skipped_when_reference_already_in_final_text():
    """CU tách ☐ thành ô check riêng nên dòng chữ thiếu 口; văn bản cuối đã sửa thành 口腔 → không coi là lệch."""
    raw = cu_raw([[("腔機能の", 0.99), ("低下", 0.99)]])
    ref = ref_line("口腔機能の低下", 0, 2)
    assert S.find_spots(raw, ref)[0]["reasons"] == ["mismatch"]
    assert S.find_spots(raw, ref, markdown="<td>口腔機能の低下</td>") == []


def test_line_verified_by_text_only_when_ai_adds_missing_chars(container):
    """君護師 (đúng: 看護師): chữ 看護師 có ở chỗ khác trong phần tử không được làm AI 'xác nhận' dòng sai."""
    from app.services import inspect

    e, _ = _spot_el("<td>看護師</td><td>君護師</td>", "君護師", "君")
    # không được "xác nhận đúng"; dòng ngắn khác 1/3 số chữ (< 70 % giống) → để người duyệt, không tự sửa
    assert inspect._apply_line(e, "君護師", "看護師", 0.95) == "unresolved" and "君護師" in e["text"]
    e, _ = _spot_el("<td>口腔機能の低下</td>", "腔機能の低下", "腔")  # văn bản đã sửa sẵn thành 口腔
    assert inspect._apply_line(e, "腔機能の低下", "口腔機能の低下", 0.95) == "verified"
    assert e["text"] == "<td>口腔機能の低下</td>"  # không thành 口口腔


def test_line_fix_rejected_when_ai_reads_into_next_line(container):
    """Ô bảng nhiều dòng: AI đọc lấn sang dòng dưới → dòng dài hơn hẳn → không tự sửa (tránh nhân đôi chữ)."""
    from app.services import inspect

    line = "伊那市，駒ケ根市，辰野町，箕輪町，飯島"
    e, _ = _spot_el(f"<td>{line}<br>町，南箕輪村，中川村，宮田村</td>", line, "飯島")
    assert inspect._apply_line(e, line, line + "町，南箕輪村，中川村，宮田村", 0.95) == "unresolved"
    assert e["text"].count("南箕輪村") == 1


def test_box_read_as_kou_counts_as_verified(container):
    """CU tách 口 thành ô check ☐ riêng; văn bản đã sửa thành 口腔. AI đọc vùng ☐ ra '□腔' (ký hiệu □) → đúng."""
    from app.services import inspect

    e, _ = _spot_el("<td>口腔機能の低下</td>", "☐", "☐")
    assert inspect._apply_line(e, "☐", "□腔", 0.9) == "verified" and e["text"] == "<td>口腔機能の低下</td>"


def test_symbol_swap_fix_in_numeric_context(container):
    """Bảng tính điểm: CU đọc dấu nhân × thành x. AI đọc '4×' → sửa mọi ô '4x' trùng y hệt, không đụng '14x5'…"""
    from app.services import inspect

    e, _ = _spot_el("<td>4x</td><td>4x</td><td>14x5</td><td>十日町</td>", "4x", "4x")
    assert inspect._apply_line(e, "4x", "4×", 0.95) == "fixed"
    assert e["text"] == "<td>4×</td><td>4×</td><td>14x5</td><td>十日町</td>" and e["reread_from"] == 0.9
    # chữ 十 đứng một mình (không có số) → không thay hàng loạt (có thể là chữ Hán thật)
    e, _ = _spot_el("<td>十</td><td>十日町</td>", "十", "十")
    assert inspect._apply_line(e, "十", "+", 0.95) == "unresolved" and "十日町" in e["text"]
    # đổi cả chữ số (1X → 8×) không phải chỉ đổi ký hiệu → để người xem
    e, _ = _spot_el("<td>1X</td>", "1X", "1X")
    assert inspect._apply_line(e, "1X", "8×", 0.95) == "unresolved"


def test_attach_prefers_element_containing_the_line():
    """Khung hình phủ lên bảng: spot thuộc bảng (phần tử có chứa dòng chữ), không thuộc hình."""
    pic = {"id": "e1", "label": "picture", "bbox": [0, 0, 1, 1], "text": "<!-- figure:0 -->"}
    tbl = {"id": "e2", "label": "table", "bbox": [0.1, 0.1, 0.9, 0.9], "text": "<td>HRBr 4068x</td>"}
    S.attach([pic, tbl], [{"bbox": [0.4, 0.4, 0.5, 0.45], "text": "4068x", "line": "4068x", "reasons": ["low"],
                           "chars": "", "confidence": 0.05}])  # fmt: skip
    assert "spots" not in pic and tbl["spots"][0]["text"] == "4068x"


def test_apply_line_verifies_when_markdown_already_reads_ai_text():
    """Chữ từng từ của CU sai (■物価,) nhưng Markdown đã đúng (・物価，) → verified, không sửa văn bản."""
    from app.services import inspect

    e = {"text": "・物価，人件費等以外の各科改定率"}
    assert (
        inspect._apply_line(e, "■物価,人件費等以外の各科改定率", "・物価，人件費等以外の各科改定率", 0.95) == "verified"
    )
    assert e["text"] == "・物価，人件費等以外の各科改定率" and "reread_from" not in e


def test_figure_is_text_when_cu_read_dense_text_inside():
    """Form scan cả trang bị nhận là hình: bên trong CU đã đọc nhiều dòng chữ → không gửi AI mô tả."""
    raw = cu_raw([[("診療報酬", 0.99), ("明細書", 0.99)]] * 8)
    is_text, cover = S.figure_is_text(raw, [0.0, 0.05, 0.25, 0.95])
    assert is_text and cover >= S.FIGURE_TEXT_COVER
    # hình thật (vùng trống, không có dòng chữ CU) → vẫn mô tả
    assert S.figure_is_text(raw, [0.7, 0.05, 0.99, 0.95]) == (False, 0.0)
    # chữ CU tự xếp vào hình của CU (chữ trong ảnh) không tính
    raw_fig = cu_raw([[("診療報酬", 0.99), ("明細書", 0.99)]] * 8, figures=[(0, 5, 25, 95)])
    assert S.figure_is_text(raw_fig, [0.0, 0.05, 0.25, 0.95])[0] is False


def test_clean_vision_output_strips_lead_and_rejects_loops():
    text, why = rules.clean_vision_output(
        "以下に、画像から読み取った内容をMarkdown形式で出力します。\n\n"
        "| 区分 | 点数 |\n| :--- | :--- |\n| 初診 | 246 |\n\n以上です。"
    )
    assert why is None and text == "| 区分 | 点数 |\n| :--- | :--- |\n| 初診 | 246 |"
    assert rules.clean_vision_output("Here is the diagram:\n```mermaid\ngraph TD; A-->B\n```")[0].startswith(
        "```mermaid"
    )
    loop = "| 再診 | 59 × 時間外65 × " + "乳・深夜530 × " * 30 + "|"
    assert rules.clean_vision_output(loop) == ("", "repetition")
    assert rules.clean_vision_output("以下に出力します。\n") == ("", "empty")
    # bảng rộng nhiều cột / nhiều ô 0 không phải vòng lặp
    wide = "| " + " | ".join(f"c{i}" for i in range(12)) + " |\n|" + " :--- |" * 12 + "\n|" + " 0 |" * 12
    assert rules.clean_vision_output(wide)[1] is None


def test_cu_elements_drop_docling_picture_that_is_text():
    """Docling nhận cả form scan là hình: không giữ khung hình đó (nếu giữ, mọi chữ CU bị gom vào một phần tử)."""
    from app.steps import elements as E

    raw = cu_raw([[("診療報酬", 0.99), ("明細書", 0.99)]] * 8)
    page_pic = {"elements": [{"label": "picture", "bbox": [0.0, 0.05, 0.25, 0.95], "figure": 0}]}
    els = E.from_cu(raw, page_pic)
    assert all(e["label"] != "picture" for e in els) and els
    real_pic = {"elements": [{"label": "picture", "bbox": [0.5, 0.05, 0.99, 0.95], "figure": 0}]}
    assert [e["label"] for e in E.from_cu(raw, real_pic)].count("picture") == 1
