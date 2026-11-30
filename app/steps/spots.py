"""Điểm nghi ngờ (spot) mức chữ trong output Content Understanding — thuần, không I/O.

Phần tử (đoạn / bảng) là đơn vị ⚠ trên màn 検査 nhưng quá thô: một chữ sai làm cả bảng bị gắn cờ và người duyệt
phải đọc lại cả bảng (benchmark 11 trang: 74 % chữ nằm trong phần tử có ⚠). Spot khoanh đúng vài chữ đáng ngờ
để người duyệt / AI chỉ cần nhìn một dòng nhỏ.

Một chữ (word) của CU thành spot khi có ít nhất một lý do:
  - `low`: confidence của chữ < `weak_below` (mặc định LOW_BELOW = 0.9; chỉ để AI kiểm tra)
  - `charset`: có chữ Hán ngoài bảng mã tiếng Nhật cp932 (gần như luôn là chữ giản thể: 岛, 值) hoặc chữ dị thể
    OCR hay nhầm (圈 → 圏)
  - `mismatch`: khác nguồn đối chiếu ở cùng vị trí — lớp text của PDF số (chính xác) hoặc ô OCR của Docling (trang
    scan). Không có nguồn đối chiếu đủ tin (thiếu chữ, độ dài lệch nhiều) thì không kết luận.
Các chữ liền nhau cùng dòng được gộp thành một spot.
"""

from __future__ import annotations

import difflib
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from app.steps.rules import KOU_FOLLOWERS, fix_cu_markdown, parse_cu_source

# Chữ dị thể / phồn thể OCR hay đọc nhầm trong văn bản hành chính hiện đại (→ dạng đúng thường gặp).
# Chỉ dùng để gắn cờ, không tự sửa (tên riêng có thể dùng dạng cũ thật).
VARIANTS = {
    "圈": "圏", "曾": "曽", "舍": "舎", "黑": "黒", "德": "徳", "惠": "恵", "鄉": "郷", "淚": "涙", "步": "歩",
    "冰": "氷", "眞": "真", "揭": "掲", "淸": "清", "俱": "倶", "靑": "青", "條": "条", "與": "与", "獸": "獣",
}  # fmt: skip
# Khác biệt chỉ ở dấu câu / ký hiệu trang trí: không coi là lệch nguồn
IGNORE = set("|-,.:;()[]{}<>/\\'\"!?・、。，．「」『』【】《》〈〉（）~～ー-—–―‐−")
_SYMBOL = {"•": "・", "·": "・", "∙": "・", "‧": "・", "☐": "□", "☒": "■"}  # chấm giữa: CU "·", lớp text "・"
_CIRCLED = {
    chr(b + i): str(i + 1) for b, n in ((0x2460, 20), (0x2776, 10), (0x2780, 10), (0x278A, 10)) for i in range(n)
}
# Ngưỡng confidence chữ cho spot `low` (chỉ để AI kiểm tra, không hiện cho người). Cao hơn quality.weak_confidence
# (0.8, ngưỡng ⚠ cấp phần tử): benchmark 11 trang — 0.8 bắt 88 %, 0.9 bắt 95 % chữ sai của CU.
LOW_BELOW = 0.9
REF_RATIO = (0.7, 1.4)  # độ dài chữ nguồn đối chiếu / chữ CU trong cùng khung — ngoài khoảng này: không đủ bằng chứng
LINE_PAD = 0.004  # nới khung dòng khi tìm chữ đối chiếu (toạ độ 0..1)
MAX_SPOTS = 600  # mỗi trang: chặn trên dung lượng elements.json (spot mạnh trước, rồi confidence thấp)


@dataclass
class Word:
    text: str
    bbox: list[float]
    conf: float | None


@dataclass
class Line:
    text: str
    bbox: list[float]
    words: list[Word] = field(default_factory=list)


def _box(points: list[float], w: float, h: float) -> list[float]:
    xs, ys = points[0::2], points[1::2]
    return [round(min(1.0, max(0.0, v)), 4) for v in (min(xs) / w, min(ys) / h, max(xs) / w, max(ys) / h)]


def _item_box(item: dict, w: float, h: float) -> list[float] | None:
    polys = [pts for _pg, pts in parse_cu_source(item.get("source", ""))]
    return _box(polys[0], w, h) if polys else None


def _center_in(inner: list[float], outer: list[float], pad: float = 0.0) -> bool:
    cx, cy = (inner[0] + inner[2]) / 2, (inner[1] + inner[3]) / 2
    return outer[0] - pad <= cx <= outer[2] + pad and outer[1] - pad <= cy <= outer[3] + pad


def _union(boxes: list[list[float]]) -> list[float]:
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _span(item: dict) -> tuple[int, int] | None:
    sp = item.get("span") or (item.get("spans") or [None])[0]
    if isinstance(sp, dict) and "offset" in sp and "length" in sp:
        return int(sp["offset"]), int(sp["length"])
    return None


def cu_lines(raw: dict[str, Any] | None) -> list[Line]:
    """Dòng chữ của CU (trang đầu của kết quả một trang), mỗi dòng kèm các word. Bỏ dòng nằm trong hình
    (chữ trong ảnh chụp không có nguồn đối chiếu và không đi vào văn bản chính)."""
    contents = ((raw or {}).get("result") or {}).get("contents") or []
    if not contents:
        return []
    content = contents[0]
    pg = (content.get("pages") or [{}])[0]
    w, h = float(pg.get("width") or 0), float(pg.get("height") or 0)
    if w <= 0 or h <= 0:
        return []
    figures = [b for b in (_item_box(f, w, h) for f in content.get("figures") or []) if b]
    words = []
    for wd in pg.get("words") or []:
        box, sp = _item_box(wd, w, h), _span(wd)
        if box and sp:
            conf = wd.get("confidence")
            words.append((sp[0], Word(str(wd.get("content", "")), box, None if conf is None else float(conf))))
    words.sort(key=lambda x: x[0])
    out = []
    for ln in pg.get("lines") or []:
        box, sp = _item_box(ln, w, h), _span(ln)
        if not box or not sp or any(_center_in(box, f) for f in figures):
            continue
        lo, hi = sp[0], sp[0] + sp[1]
        ws = _fix_words([wd for off, wd in words if lo <= off < hi])
        if ws:
            out.append(Line(fix_cu_markdown(str(ln.get("content", ""))), box, ws))
    return out


# Hình (Docling) mà bên trong CU đã đọc được nhiều chữ = thực chất là form / bảng scan bị nhận nhầm thành hình
# (cả trang 診療報酬明細書) → không gửi AI mô tả: AI sẽ chép lại cả trang (trùng chữ CU, dễ kẹt vòng lặp).
FIGURE_TEXT_COVER = 0.15  # tỉ lệ diện tích dòng chữ CU / diện tích hình
FIGURE_TEXT_CHARS = 400  # hoặc số chữ CU trong hình


def figure_text_cover(raw: dict[str, Any] | None, bbox: list[float]) -> tuple[float, int]:
    """(tỉ lệ diện tích dòng chữ CU nằm trong hình, số chữ) — dòng CU tự xếp vào hình của CU không được tính."""
    x0, y0, x1, y1 = bbox
    area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if area <= 0:
        return 0.0, 0
    covered, chars = 0.0, 0
    for ln in cu_lines(raw):
        if _center_in(ln.bbox, bbox):
            b = ln.bbox
            covered += max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
            chars += len(ln.text.strip())
    return min(1.0, covered / area), chars


def figure_is_text(raw: dict[str, Any] | None, bbox: list[float]) -> tuple[bool, float]:
    cover, chars = figure_text_cover(raw, bbox)
    return cover >= FIGURE_TEXT_COVER or chars >= FIGURE_TEXT_CHARS, cover


def _fix_words(ws: list[Word]) -> list[Word]:
    """Sửa ☐ → 口 ở mức chữ, giống rules.fix_cu_markdown ở mức markdown (☐ + 腔… → 口腔…, ☐ + 口… → 口…), để
    lỗi đã tự sửa trong văn bản không còn bị coi là chữ đáng ngờ."""
    out: list[Word] = []
    for i, wd in enumerate(ws):
        text = fix_cu_markdown(wd.text)
        if text.strip() == "☐" and i + 1 < len(ws):
            nxt = ws[i + 1].text.lstrip()
            if nxt.startswith("口"):
                continue
            if nxt[:1] and nxt[0] in KOU_FOLLOWERS:
                text = "口"
        out.append(Word(text, wd.bbox, wd.conf))
    return out


def _norm_char(ch: str) -> str:
    ch = _CIRCLED.get(ch) or _SYMBOL.get(ch, ch)
    s = unicodedata.normalize("NFKC", ch)
    return "".join(c for c in s if not c.isspace() and c not in IGNORE and unicodedata.category(c) != "Cc")


def norm(text: str) -> str:
    return "".join(_norm_char(ch) for ch in text)


def suspect_chars(text: str) -> str:
    """Chữ Hán ngoài cp932 hoặc chữ dị thể trong VARIANTS."""
    out = []
    for ch in text:
        if ch in VARIANTS:
            out.append(ch)
        elif "㐀" <= ch <= "鿿" or "豈" <= ch <= "﫿":
            try:
                ch.encode("cp932")
            except UnicodeEncodeError:
                out.append(ch)
    return "".join(out)


def reference_text(ref: list[tuple[str, list[float]]], box: list[float]) -> str:
    """Chữ đối chiếu nằm trong khung dòng, theo thứ tự đọc (ngang: trái → phải, dọc: trên → dưới)."""
    inside = [(t, b) for t, b in ref if _center_in(b, box, LINE_PAD)]
    vertical = (box[3] - box[1]) > 2 * (box[2] - box[0])
    inside.sort(key=lambda tb: (tb[1][1], tb[1][0]) if vertical else (tb[1][0], tb[1][1]))
    return "".join(t for t, _ in inside)


def _mismatched_words(line: Line, ref_norm: str) -> list[int]:
    """Chỉ số word của dòng có ký tự khác nguồn đối chiếu (đã chuẩn hoá, bỏ dấu câu)."""
    owner: list[int] = []
    chars: list[str] = []
    for i, wd in enumerate(line.words):
        for ch in norm(wd.text):
            chars.append(ch)
            owner.append(i)
    cu = "".join(chars)
    if not cu or not ref_norm:
        return []
    ratio = len(ref_norm) / len(cu)
    if not (REF_RATIO[0] <= ratio <= REF_RATIO[1]):
        return []
    bad: set[int] = set()
    for op, i1, i2, _j1, _j2 in difflib.SequenceMatcher(None, cu, ref_norm, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        if i2 > i1:
            bad.update(owner[i1:i2])
        elif owner:  # CU thiếu chữ (insert): gắn cho chữ đứng trước chỗ thiếu
            bad.add(owner[min(max(i1 - 1, 0), len(owner) - 1)])
    return sorted(bad)


def find_spots(
    cu_raw: dict[str, Any] | None,
    ref: list[tuple[str, list[float]]] | None,
    *,
    weak_below: float = LOW_BELOW,
    markdown: str = "",
) -> list[dict]:
    """Spot của một trang. `ref`: (chữ, bbox 0..1) của nguồn đối chiếu — None/rỗng thì bỏ qua lý do mismatch.
    `markdown`: văn bản cuối của trang (đã qua fix_cu_markdown) — chữ nguồn đối chiếu đã có trong đó thì không
    coi là lệch (vd CU tách ☐ thành ô check riêng nên dòng chữ thiếu 口, nhưng văn bản đã sửa thành 口腔)."""
    md_norm = norm(markdown) if markdown else ""
    spots: list[dict] = []
    for line in cu_lines(cu_raw):
        reasons: list[set[str]] = [set() for _ in line.words]
        for i, wd in enumerate(line.words):
            if wd.conf is not None and wd.conf < weak_below:
                reasons[i].add("low")
            if suspect_chars(wd.text):
                reasons[i].add("charset")
        ref_line = reference_text(ref, line.bbox) if ref else ""
        ref_norm = norm(ref_line)
        if not (md_norm and len(ref_norm) >= 3 and ref_norm in md_norm):
            for i in _mismatched_words(line, ref_norm):
                reasons[i].add("mismatch")
        run: list[int] = []
        for i in range(len(line.words) + 1):
            if i < len(line.words) and reasons[i]:
                run.append(i)
                continue
            if run:
                ws = [line.words[j] for j in run]
                confs = [wd.conf for wd in ws if wd.conf is not None]
                spots.append(
                    {
                        "bbox": [round(v, 4) for v in _union([wd.bbox for wd in ws])],
                        "text": "".join(wd.text for wd in ws),
                        "line": line.text,
                        "line_bbox": [round(v, 4) for v in line.bbox],
                        "ref": ref_line if any("mismatch" in reasons[j] for j in run) else "",
                        "reasons": sorted(set().union(*(reasons[j] for j in run))),
                        "chars": suspect_chars("".join(wd.text for wd in ws)),
                        "confidence": round(min(confs), 3) if confs else None,
                    }
                )
                run = []
    strong = {"mismatch", "charset"}
    spots.sort(key=lambda s: (not strong & set(s["reasons"]), s["confidence"] if s["confidence"] is not None else 1))
    return spots[:MAX_SPOTS]


def attach(elements: list[dict], spots: list[dict]) -> None:
    """Gắn mỗi spot vào phần tử chứa tâm của nó (`element["spots"]`, id s1..). Nhiều phần tử chồng nhau (vd khung
    hình phủ lên bảng) → ưu tiên phần tử có chứa dòng chữ của spot, rồi phần tử nhỏ nhất.
    Spot ngoài mọi phần tử bị bỏ."""
    for e in elements:
        e.pop("spots", None)
    norms = {id(e): norm(e.get("text") or e.get("raw_text") or "") for e in elements}

    def area(e: dict) -> float:
        b = e["bbox"]
        return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])

    n = 0
    for s in spots:
        cands = [e for e in elements if e.get("bbox") and _center_in(s["bbox"], e["bbox"], 0.005)]
        if not cands:
            continue
        key = norm(s.get("line") or s["text"])
        owner = min(cands, key=lambda e: (not (key and key in norms[id(e)]), area(e)))
        n += 1
        owner.setdefault("spots", []).append({"id": f"s{n}", "status": "open", **s})


def open_spots(el: dict) -> list[dict]:
    return [s for s in el.get("spots") or [] if s.get("status") == "open"]
