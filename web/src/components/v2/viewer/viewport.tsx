/** Tiện ích khung xem trang: kéo để cuộn (pan), Ctrl/⌘ + lăn chuột để zoom, và thanh kéo đổi độ rộng panel. */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { cn } from "@/lib/utils";
import { ZOOM_STEPS } from "./parts";

const DRAG_PX = 4; // dưới ngưỡng này vẫn là "bấm" (chọn phần tử / spot), không phải kéo

/** Gắn vào khung cuộn chứa ảnh trang:
 *  - giữ chuột trái và kéo → cuộn theo (bấm không kéo vẫn chọn được khung phần tử bên dưới);
 *  - Ctrl/⌘ + lăn chuột (hoặc chụm 2 ngón trên touchpad) → zoom theo bậc ZOOM_STEPS, giữ nguyên điểm dưới con trỏ;
 *  - zoom bằng nút → giữ nguyên điểm giữa khung. Cảm ứng dùng cuộn gốc của trình duyệt. */
export function usePanZoom(zoom: number, onZoom: (z: number) => void) {
  const ref = useRef<HTMLDivElement>(null);
  const [panning, setPanning] = useState(false);
  const anchor = useRef<{ x: number; y: number; rx: number; ry: number } | null>(null);
  const wheelAcc = useRef(0);
  const zoomRef = useRef(zoom);
  zoomRef.current = zoom;
  const onZoomRef = useRef(onZoom);
  onZoomRef.current = onZoom;

  const remember = useCallback((x: number, y: number) => {
    const el = ref.current;
    if (!el) return;
    anchor.current = {
      x,
      y,
      rx: (el.scrollLeft + x) / Math.max(1, el.scrollWidth),
      ry: (el.scrollTop + y) / Math.max(1, el.scrollHeight),
    };
  }, []);

  // Zoom đổi → cuộn sao cho điểm neo (con trỏ hoặc giữa khung) vẫn ở chỗ cũ.
  useLayoutEffect(() => {
    const el = ref.current;
    const a = anchor.current;
    anchor.current = null;
    if (!el || !a) return;
    el.scrollLeft = a.rx * el.scrollWidth - a.x;
    el.scrollTop = a.ry * el.scrollHeight - a.y;
  }, [zoom]);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;

    const onWheel = (e: WheelEvent) => {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      wheelAcc.current += e.deltaY;
      if (Math.abs(wheelAcc.current) < 40) return; // gom các sự kiện nhỏ của touchpad
      const dir = wheelAcc.current > 0 ? -1 : 1;
      wheelAcc.current = 0;
      const i = ZOOM_STEPS.indexOf(zoomRef.current);
      const next = ZOOM_STEPS[Math.min(ZOOM_STEPS.length - 1, Math.max(0, (i < 0 ? ZOOM_STEPS.indexOf(100) : i) + dir))];
      if (next === zoomRef.current) return;
      const r = el.getBoundingClientRect();
      remember(e.clientX - r.left, e.clientY - r.top);
      onZoomRef.current(next);
    };

    let start: { x: number; y: number; left: number; top: number; id: number } | null = null;
    let dragged = false;
    const onDown = (e: PointerEvent) => {
      if (e.pointerType !== "mouse" || e.button !== 0) return;
      if ((e.target as HTMLElement).closest("input, textarea, select, [contenteditable], [data-no-pan]")) return;
      start = { x: e.clientX, y: e.clientY, left: el.scrollLeft, top: el.scrollTop, id: e.pointerId };
      dragged = false;
    };
    const onMove = (e: PointerEvent) => {
      if (!start || e.pointerId !== start.id) return;
      const dx = e.clientX - start.x;
      const dy = e.clientY - start.y;
      if (!dragged) {
        if (Math.abs(dx) < DRAG_PX && Math.abs(dy) < DRAG_PX) return;
        dragged = true;
        setPanning(true);
        el.setPointerCapture(e.pointerId);
      }
      el.scrollLeft = start.left - dx;
      el.scrollTop = start.top - dy;
      e.preventDefault();
    };
    const onUp = (e: PointerEvent) => {
      if (!start || e.pointerId !== start.id) return;
      start = null;
      if (!dragged) return;
      setPanning(false);
      if (el.hasPointerCapture(e.pointerId)) el.releasePointerCapture(e.pointerId);
      // vừa kéo xong → nuốt cú click ngay sau để không chọn nhầm phần tử dưới con trỏ
      const swallow = (ev: MouseEvent) => {
        ev.stopPropagation();
        ev.preventDefault();
      };
      window.addEventListener("click", swallow, { capture: true, once: true });
      window.setTimeout(() => window.removeEventListener("click", swallow, { capture: true }), 0);
    };

    const noDrag = (e: DragEvent) => e.preventDefault(); // ảnh trang: không kéo ra ảnh "bóng" của trình duyệt
    el.addEventListener("dragstart", noDrag);
    el.addEventListener("wheel", onWheel, { passive: false });
    el.addEventListener("pointerdown", onDown);
    el.addEventListener("pointermove", onMove);
    el.addEventListener("pointerup", onUp);
    el.addEventListener("pointercancel", onUp);
    return () => {
      el.removeEventListener("dragstart", noDrag);
      el.removeEventListener("wheel", onWheel);
      el.removeEventListener("pointerdown", onDown);
      el.removeEventListener("pointermove", onMove);
      el.removeEventListener("pointerup", onUp);
      el.removeEventListener("pointercancel", onUp);
    };
  }, [remember]);

  /** Zoom bằng nút: neo giữa khung. */
  const zoomTo = useCallback(
    (z: number) => {
      const el = ref.current;
      if (el) remember(el.clientWidth / 2, el.clientHeight / 2);
      onZoomRef.current(z);
    },
    [remember],
  );

  return { ref, panning, zoomTo, className: cn("select-none", panning ? "cursor-grabbing" : "cursor-grab") };
}

type WidthSpec = { key: string; def: number; min: number; max: number };

function readWidth({ key, def, min, max }: WidthSpec): number {
  try {
    const v = Number(localStorage.getItem(key));
    if (Number.isFinite(v) && v > 0) return Math.min(max, Math.max(min, v));
  } catch {
    /* trình duyệt chặn lưu → dùng mặc định */
  }
  return def;
}

/** Độ rộng panel (px) nhớ theo người xem (localStorage) — chỉ là tiện ích hiển thị. */
export function usePanelWidth(spec: WidthSpec) {
  const [width, setWidthState] = useState(() => readWidth(spec));
  const setWidth = useCallback(
    (w: number) => {
      const v = Math.round(Math.min(spec.max, Math.max(spec.min, w)));
      setWidthState(v);
      try {
        localStorage.setItem(spec.key, String(v));
      } catch {
        /* bỏ qua */
      }
    },
    [spec.key, spec.min, spec.max],
  );
  const reset = useCallback(() => {
    setWidthState(spec.def);
    try {
      localStorage.removeItem(spec.key);
    } catch {
      /* bỏ qua */
    }
  }, [spec.key, spec.def]);
  return { width, setWidth, reset, min: spec.min, max: spec.max };
}

/** Thanh kéo đổi độ rộng, đặt trong panel (`relative`) ở cạnh `edge`. Kéo chuột, phím ←/→ (Shift = bước lớn),
 *  Home/End = nhỏ nhất/lớn nhất, bấm đúp = về mặc định. Chỉ hiện từ `md` (màn hẹp panel xếp dọc, rộng hết). */
export function ResizeHandle({
  edge,
  panel,
  label,
  className,
}: {
  edge: "left" | "right";
  panel: ReturnType<typeof usePanelWidth>;
  label: string;
  className?: string;
}) {
  const { t } = useTranslation();
  const [drag, setDrag] = useState(false);
  const sign = edge === "left" ? -1 : 1; // cạnh trái: kéo sang trái → rộng ra
  const onPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const startX = e.clientX;
    const startW = panel.width;
    const target = e.currentTarget;
    target.setPointerCapture(e.pointerId);
    setDrag(true);
    const move = (ev: PointerEvent) => panel.setWidth(startW + sign * (ev.clientX - startX));
    const up = () => {
      setDrag(false);
      target.removeEventListener("pointermove", move);
      target.removeEventListener("pointerup", up);
      target.removeEventListener("pointercancel", up);
      document.body.style.removeProperty("cursor");
    };
    document.body.style.cursor = "col-resize";
    target.addEventListener("pointermove", move);
    target.addEventListener("pointerup", up);
    target.addEventListener("pointercancel", up);
  };
  const onKeyDown = (e: React.KeyboardEvent) => {
    const step = e.shiftKey ? 64 : 16;
    if (e.key === "ArrowLeft") panel.setWidth(panel.width - sign * step);
    else if (e.key === "ArrowRight") panel.setWidth(panel.width + sign * step);
    else if (e.key === "Home") panel.setWidth(panel.min);
    else if (e.key === "End") panel.setWidth(panel.max);
    else return;
    e.preventDefault();
  };
  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      aria-valuenow={panel.width}
      aria-valuemin={panel.min}
      aria-valuemax={panel.max}
      tabIndex={0}
      title={t("viewer.resize.hint")}
      data-no-pan
      onPointerDown={onPointerDown}
      onDoubleClick={panel.reset}
      onKeyDown={onKeyDown}
      className={cn(
        "group absolute inset-y-0 z-30 hidden w-2 cursor-col-resize touch-none outline-none md:block",
        edge === "left" ? "-left-1" : "-right-1",
        className,
      )}
    >
      <span
        aria-hidden
        className={cn(
          "absolute inset-y-0 left-1/2 w-0.5 -translate-x-1/2 transition-colors",
          drag ? "bg-primary" : "bg-transparent group-hover:bg-primary/60 group-focus-visible:bg-primary",
        )}
      />
    </div>
  );
}
