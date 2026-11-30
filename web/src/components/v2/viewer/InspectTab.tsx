import { useQueryClient } from "@tanstack/react-query";
import { ChevronLeft, ChevronRight, FileX2, RefreshCw } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";
import { useToastError } from "@/components/common";
import { Button, EmptyState, Skeleton, Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui";
import { ApiError, api } from "@/lib/api";
import { cn } from "@/lib/utils";
import { ElementDetail } from "./ElementDetail";
import { type ElementFilter, ElementList } from "./ElementList";
import { PageApproval } from "./PageApproval";
import { PageCanvas } from "./PageCanvas";
import { ChunksList, HistoryList, WeakList } from "./PanelLists";
import { type PageMark, PromptDialog, Thumbnails, ZoomControl } from "./parts";
import { QualityBar } from "./QualityBar";
import { GradeChip, type PanelTab, QueryError, spotTone, useElements, useQuality, useWeak, vk } from "./shared";
import { ResizeHandle, usePanZoom, usePanelWidth } from "./viewport";

const SPOTS_KEY = "hoken.inspect.spots"; // bật / tắt khung chữ đáng ngờ — chỉ là tiện ích của người xem

function readShowSpots(): boolean {
  try {
    return localStorage.getItem(SPOTS_KEY) !== "0";
  } catch {
    return true;
  }
}

const POLL_MS = 60_000;

// Panel phải (要素 / チャンク / 弱点 / 履歴): mặc định như cũ (22rem, màn ≥ 1280px 26rem); hẹp nhất 18rem để 4 tab
// vẫn đọc được; rộng nhất 45rem và không quá 55% màn (CSS) để ảnh trang còn đủ chỗ.
const PANEL = {
  key: "hoken.inspect.panelWidth",
  def: typeof window !== "undefined" && window.innerWidth >= 1280 ? 416 : 352,
  min: 288,
  max: 720,
};

/** 検査: thanh chất lượng, thumbnail có chấm hạng, ảnh trang + khung phần tử, panel 要素 / チャンク / 弱点 / 修正履歴. */
export function InspectTab({
  docId,
  total,
  first = 1,
  page,
  onPage,
  onOpenChunk,
  canEdit,
  zoom,
  onZoom,
}: {
  docId: string;
  total: number;
  first?: number;
  page: number;
  onPage: (p: number) => void;
  onOpenChunk: (id: string) => void;
  canEdit: boolean;
  zoom: number;
  onZoom: (z: number) => void;
}) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const toastError = useToastError();

  // Sau "弱点をAIで修正" / "このページを再読込": hỏi lại định kỳ một lúc để thấy kết quả chạy nền.
  const [pollUntil, setPollUntil] = useState(0);
  const polling = pollUntil > 0;
  useEffect(() => {
    if (!pollUntil) return;
    const id = window.setTimeout(() => setPollUntil(0), Math.max(0, pollUntil - Date.now()));
    return () => clearTimeout(id);
  }, [pollUntil]);
  const startPolling = () => setPollUntil(Date.now() + POLL_MS);

  const quality = useQuality(docId, polling);
  useWeak(docId, polling); // giữ danh sách điểm yếu mới khi đang chờ AI
  const elements = useElements(docId, page, polling);

  const [panel, setPanel] = useState<PanelTab>("elements");
  const [filter, setFilter] = useState<ElementFilter>("all");
  const [hovered, setHovered] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [selectedSpot, setSelectedSpot] = useState<string | null>(null);
  const [showSpots, setShowSpots] = useState(readShowSpots);
  const [pendingSelect, setPendingSelect] = useState<{ page: number; eid: string } | null>(null);
  const [rerunOpen, setRerunOpen] = useState(false);
  const pz = usePanZoom(zoom, onZoom);
  const panelWidth = usePanelWidth(PANEL);

  // Đổi trang → bỏ chọn, trừ khi đang nhảy tới một phần tử cụ thể (từ tab 弱点).
  useEffect(() => {
    setHovered(null);
    setSelectedSpot(null);
    if (pendingSelect && pendingSelect.page === page) {
      setSelected(pendingSelect.eid);
      setPendingSelect(null);
    } else setSelected(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page]);

  const openElement = (p: number, eid: string) => {
    setPanel("elements");
    if (p === page) setSelected(eid);
    else {
      setPendingSelect({ page: p, eid });
      onPage(p);
    }
  };

  const marks = useMemo(() => {
    const m: Record<number, PageMark> = {};
    for (const p of quality.data?.pages ?? []) m[p.page] = { grade: p.grade, weak_open: p.weak_open };
    return m;
  }, [quality.data]);

  const data = elements.data;
  const selectedEl = selected ? data?.elements.find((e) => e.id === selected) : undefined;
  const openSpots = useMemo(
    () => (data?.elements ?? []).reduce((n, e) => n + (e.spots ?? []).filter((s) => spotTone(s) === "danger" || spotTone(s) === "warning").length, 0),
    [data],
  );
  const toggleSpots = () => {
    const next = !showSpots;
    setShowSpots(next);
    try {
      localStorage.setItem(SPOTS_KEY, next ? "1" : "0");
    } catch {
      /* trình duyệt chặn lưu → chỉ đổi trong phiên này */
    }
  };
  const elementsMissing = elements.error instanceof ApiError && elements.error.status === 404;

  const rerunPage = async (prompt: string) => {
    try {
      await api.post(`/documents/${docId}/pages/${page}/rerun`, { prompt });
      toast.success(t("viewer.pageRerun.queued"));
      qc.invalidateQueries({ queryKey: vk.history(docId, page) });
      startPolling();
    } catch (e) {
      toastError(e);
      throw e;
    }
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <QualityBar
        docId={docId}
        quality={quality.data}
        loading={quality.isLoading}
        canEdit={canEdit}
        onGoPage={onPage}
        onShowWeak={() => {
          setPanel("weak");
          setSelected(null);
        }}
        onStartPolling={startPolling}
      />
      {quality.isError && !(quality.error instanceof ApiError && quality.error.status === 404) && (
        <div className="shrink-0 border-b border-border">
          <QueryError error={quality.error} onRetry={() => quality.refetch()} className="py-3" />
        </div>
      )}

      <div className="flex min-h-0 flex-1 flex-col md:flex-row">
        <Thumbnails docId={docId} total={total} first={first} current={page} onSelect={onPage} marks={marks} />

        <section className="relative flex min-h-[55vh] min-w-0 flex-1 flex-col bg-muted/40 md:min-h-0">
          {total > 0 && (
            <div className="pointer-events-none absolute right-5 top-3 z-30 flex justify-end" data-no-pan>
              <div className="pointer-events-auto" title={t("viewer.page.zoomHint")}>
                <ZoomControl zoom={zoom} onZoom={pz.zoomTo} />
              </div>
            </div>
          )}
          <div ref={pz.ref} className={cn("min-h-0 flex-1 overflow-auto px-6 py-6", pz.className)}>
            {total <= 0 ? (
              <EmptyState icon={<FileX2 />} title={t("viewer.page.none")} />
            ) : (
              <PageCanvas
                docId={docId}
                page={page}
                data={data}
                zoom={zoom}
                hovered={hovered}
                selected={selected}
                onHover={setHovered}
                onSelect={(id) => {
                  setPanel("elements");
                  setSelected(id);
                  setSelectedSpot(null);
                }}
                showSpots={showSpots}
                selectedSpot={selectedSpot}
                onSelectSpot={(eid, sid) => {
                  setPanel("elements");
                  setSelected(eid);
                  setSelectedSpot(sid);
                }}
              />
            )}
          </div>
          <div className="flex shrink-0 flex-wrap items-center gap-2 border-t border-border bg-card px-3 py-2">
            <div className="flex items-center gap-1">
              <Button
                variant="ghost"
                size="iconSm"
                disabled={page <= first}
                onClick={() => onPage(page - 1)}
                aria-label={t("viewer.page.prev")}
              >
                <ChevronLeft />
              </Button>
              <span className="min-w-24 text-center text-sm font-medium tabular-nums">
                {total > 0 ? t("viewer.page.of", { page: page - first + 1, total }) : "—"}
              </span>
              <Button
                variant="ghost"
                size="iconSm"
                disabled={page >= first + total - 1}
                onClick={() => onPage(page + 1)}
                aria-label={t("viewer.page.next")}
              >
                <ChevronRight />
              </Button>
            </div>
            {data ? (
              <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
                {t("viewer.quality.pageGrade")}
                <GradeChip grade={data.grade} score={data.score} />
              </span>
            ) : elements.isLoading ? (
              <Skeleton className="h-5 w-28" />
            ) : null}
            {total > 0 && <PageApproval docId={docId} page={page} onPage={onPage} canEdit={canEdit} />}
            {data && (data.elements ?? []).some((e) => (e.spots?.length ?? 0) > 0) && (
              <Button
                variant={showSpots ? "secondary" : "ghost"}
                size="sm"
                aria-pressed={showSpots}
                title={t("viewer.spot.toggleHint")}
                onClick={toggleSpots}
              >
                <span aria-hidden className={cn("size-2 rounded-full", openSpots ? "bg-danger" : "bg-muted-foreground")} />
                {t("viewer.spot.toggle")}
                {openSpots > 0 && <span className="tabular-nums text-muted-foreground">{t("viewer.spot.open", { n: openSpots })}</span>}
              </Button>
            )}
            <div className="flex-1" />
            <span className="hidden text-[11px] text-muted-foreground xl:inline">{t("viewer.page.keys")}</span>
            {canEdit && total > 0 && (
              <Button variant="outline" size="sm" onClick={() => setRerunOpen(true)}>
                <RefreshCw className={cn(polling && "animate-spin")} />
                {t("viewer.pageRerun.button")}
              </Button>
            )}
          </div>
        </section>

        <aside
          className="relative flex min-h-[60vh] w-full shrink-0 flex-col border-t border-border bg-card md:min-h-0 md:w-[var(--panel-w)] md:max-w-[55vw] md:border-l md:border-t-0"
          style={{ "--panel-w": `${panelWidth.width}px` } as React.CSSProperties}
        >
          <ResizeHandle edge="left" panel={panelWidth} label={t("viewer.resize.panel")} />
          <Tabs value={panel} onValueChange={(v) => setPanel(v as PanelTab)} className="flex min-h-0 flex-1 flex-col">
            <div className="shrink-0 border-b border-border px-3 py-2">
              <TabsList className="grid w-full grid-cols-4">
                {(["elements", "chunks", "weak", "history"] as PanelTab[]).map((k) => (
                  <TabsTrigger key={k} value={k} className="justify-center px-1.5 text-xs">
                    {t(`viewer.panel.${k}`)}
                    {k === "weak" && (quality.data?.weak_open ?? 0) > 0 && (
                      <span className="rounded-full bg-danger px-1.5 text-[10px] font-semibold leading-4 text-white tabular-nums">
                        {quality.data!.weak_open}
                      </span>
                    )}
                  </TabsTrigger>
                ))}
              </TabsList>
            </div>

            <TabsContent value="elements" className="flex min-h-0 flex-1 flex-col data-[state=inactive]:hidden">
              {elements.isLoading ? (
                <div className="space-y-2 p-4">
                  {Array.from({ length: 6 }, (_, i) => (
                    <Skeleton key={i} className="h-16" />
                  ))}
                </div>
              ) : elements.isError ? (
                elementsMissing ? (
                  <EmptyState title={t("viewer.state.processing")} hint={t("viewer.state.processingHint")} />
                ) : (
                  <QueryError error={elements.error} onRetry={() => elements.refetch()} />
                )
              ) : selected ? (
                <ElementDetail
                  docId={docId}
                  page={page}
                  el={selectedEl}
                  canEdit={canEdit}
                  onBack={() => {
                    setSelected(null);
                    setSelectedSpot(null);
                  }}
                  selectedSpot={selectedSpot}
                  onSelectSpot={(id) => {
                    setShowSpots(true);
                    setSelectedSpot(id);
                  }}
                />
              ) : (
                <ElementList
                  elements={data?.elements ?? []}
                  filter={filter}
                  onFilter={setFilter}
                  hovered={hovered}
                  onHover={setHovered}
                  onSelect={setSelected}
                />
              )}
            </TabsContent>
            <TabsContent value="chunks" className="min-h-0 flex-1 overflow-y-auto data-[state=inactive]:hidden">
              <ChunksList docId={docId} page={page} onOpen={onOpenChunk} />
            </TabsContent>
            <TabsContent value="weak" className="min-h-0 flex-1 overflow-y-auto data-[state=inactive]:hidden">
              <WeakList docId={docId} onOpen={openElement} />
            </TabsContent>
            <TabsContent value="history" className="min-h-0 flex-1 overflow-y-auto data-[state=inactive]:hidden">
              <HistoryList docId={docId} page={page} onOpen={(eid) => openElement(page, eid)} />
            </TabsContent>
          </Tabs>
        </aside>
      </div>

      <PromptDialog
        open={rerunOpen}
        onOpenChange={setRerunOpen}
        title={t("viewer.pageRerun.title")}
        description={t("viewer.pageRerun.desc")}
        onRun={rerunPage}
      />
    </div>
  );
}
