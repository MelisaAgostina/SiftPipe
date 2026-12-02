import { useMemo, useState } from "react";
import { toast } from "sonner";
import { Loader2 } from "lucide-react";
import {
  useActiveTarget,
  usePipelineStatus,
  useB5,
  useValidatedPayloads,
  useValidatePayloads,
} from "@/lib/queries";
import type { ApiError } from "@/lib/api";
import type { ApprovedPayloadRef, B5PayloadGroup } from "@/lib/types";
import { useLang } from "@/hooks/use-lang";
import type { Strings } from "@/lib/strings";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Textarea } from "@/components/ui/textarea";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Callout } from "./Callout";
import { QueryState } from "./QueryState";

export function PayloadReviewView({ onValidated }: { onValidated: () => void }) {
  const { t } = useLang();
  const { data: status } = usePipelineStatus();
  const b5Query = useB5();
  const validatedQuery = useValidatedPayloads();
  const validateMutation = useValidatePayloads();

  // Individually selected payloads, keyed "group:payload" (positions in the B5 file).
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [comment, setComment] = useState("");

  const waiting = status?.waiting_for_human ?? false;

  const toggle = (key: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  // Group checkbox = shortcut for "all payloads of this group": clears the group
  // if every one is already selected, otherwise selects them all. The request
  // still lists each payload individually.
  const toggleGroup = (groupIndex: number, size: number) => {
    setSelected((prev) => {
      const next = new Set(prev);
      const keys = Array.from({ length: size }, (_, p) => payloadKey(groupIndex, p));
      if (keys.every((k) => next.has(k))) keys.forEach((k) => next.delete(k));
      else keys.forEach((k) => next.add(k));
      return next;
    });
  };

  const submit = () => {
    validateMutation.mutate(
      { approved: toApprovedRefs(selected), comment },
      {
        onSuccess: () => {
          toast.success(t.payloadReviewView.validationSent);
          setSelected(new Set());
          setComment("");
          onValidated();
        },
        onError: (err) => {
          const detail =
            (err as ApiError)?.detail ??
            (err as Error)?.message ??
            t.payloadReviewView.unknownError;
          toast.error(t.payloadReviewView.couldNotValidate(detail));
        },
      },
    );
  };

  return (
    <div className="space-y-6">
      <QueryState
        query={b5Query}
        empty={(d) => d.payloads.length === 0}
        emptyMessage={t.payloadReviewView.noPayloadsYet}
      >
        {(b5) =>
          !waiting ? (
            <AlreadyPastB6 validatedQuery={validatedQuery} />
          ) : (
            <InteractiveReview
              payloads={b5.payloads}
              selected={selected}
              onToggle={toggle}
              onToggleGroup={toggleGroup}
              onSelectAll={() =>
                setSelected(
                  new Set(
                    b5.payloads.flatMap((g, gi) => g.payloads.map((_, pi) => payloadKey(gi, pi))),
                  ),
                )
              }
              onSelectNone={() => setSelected(new Set())}
              comment={comment}
              onCommentChange={setComment}
              onSubmit={submit}
              submitting={validateMutation.isPending}
            />
          )
        }
      </QueryState>
    </div>
  );
}

const payloadKey = (group: number, payload: number) => `${group}:${payload}`;

function toApprovedRefs(selected: Set<string>): ApprovedPayloadRef[] {
  return [...selected]
    .map((key) => {
      const [group, payload] = key.split(":").map(Number);
      return { group, payload };
    })
    .sort((a, b) => a.group - b.group || a.payload - b.payload);
}

function AlreadyPastB6({
  validatedQuery,
}: {
  validatedQuery: ReturnType<typeof useValidatedPayloads>;
}) {
  const { t } = useLang();
  return (
    <QueryState
      query={validatedQuery}
      empty={(d) => d.payloads.length === 0}
      emptyMessage={t.payloadReviewView.waitingForB6}
    >
      {(validated) => (
        <div className="space-y-3">
          <Callout>{t.payloadReviewView.alreadyValidated(validated.payloads.length)}</Callout>
          {validated.comment && (
            <div className="rounded border border-border bg-muted/40 px-3 py-2 text-xs text-foreground">
              <span className="font-semibold text-muted-foreground">
                {t.payloadReviewView.reviewerNotePrefix}
              </span>
              {validated.comment}
            </div>
          )}
          <div className="grid gap-3">
            {validated.payloads.map((g, i) => (
              <Card key={i}>
                <CardHeader>
                  <CardTitle className="text-sm">
                    {g.target_desc ?? g.target ?? t.common.unknownTarget}
                  </CardTitle>
                  <CardDescription>{g.rationale}</CardDescription>
                </CardHeader>
                <CardContent className="flex flex-wrap gap-2 pt-0">
                  {g.payloads.map((p, j) => (
                    <code key={j} className="rounded bg-muted px-2 py-1 text-xs">
                      {p}
                    </code>
                  ))}
                </CardContent>
              </Card>
            ))}
          </div>
        </div>
      )}
    </QueryState>
  );
}

function InteractiveReview({
  payloads,
  selected,
  onToggle,
  onToggleGroup,
  onSelectAll,
  onSelectNone,
  comment,
  onCommentChange,
  onSubmit,
  submitting,
}: {
  payloads: B5PayloadGroup[];
  selected: Set<string>;
  onToggle: (key: string) => void;
  onToggleGroup: (groupIndex: number, size: number) => void;
  onSelectAll: () => void;
  onSelectNone: () => void;
  comment: string;
  onCommentChange: (v: string) => void;
  onSubmit: () => void;
  submitting: boolean;
}) {
  const { t } = useLang();
  const { data: activeTarget } = useActiveTarget();
  const selectableCount = useMemo(
    () => payloads.reduce((n, g) => n + g.payloads.length, 0),
    [payloads],
  );
  // Removed-by-filter totals across all groups: counts and categories only.
  const removed = useMemo(() => {
    const categories: Record<string, number> = {};
    let count = 0;
    for (const g of payloads) {
      if (!g.filtered) continue;
      count += g.filtered.count;
      for (const [cat, n] of Object.entries(g.filtered.categories)) {
        categories[cat] = (categories[cat] ?? 0) + n;
      }
    }
    return { count, categories };
  }, [payloads]);

  return (
    <div className="space-y-4">
      <Callout>
        {t.payloadReviewView.pausedForReview(activeTarget?.display_name ?? t.common.theTarget)}
      </Callout>

      {removed.count > 0 && (
        <div
          role="note"
          className="rounded border border-border bg-muted/40 px-3 py-2 text-xs text-foreground"
        >
          <p>
            {t.payloadReviewView.filterNotice(
              removed.count,
              Object.entries(removed.categories)
                .map(([cat, n]) => `${t.payloadReviewView.filterCategories[cat] ?? cat}: ${n}`)
                .join(", "),
            )}
          </p>
          <p className="mt-1 text-muted-foreground">{t.payloadReviewView.filterNoticeLimit}</p>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-muted-foreground">
          {t.payloadReviewView.selectedCount(selected.size, selectableCount)}
        </p>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="outline"
            size="sm"
            className="px-2 text-xs"
            onClick={onSelectAll}
            disabled={submitting}
          >
            {t.payloadReviewView.selectAll}
          </Button>
          <Button
            variant="outline"
            size="sm"
            className="px-2 text-xs"
            onClick={onSelectNone}
            disabled={submitting}
          >
            {t.payloadReviewView.deselectAll}
          </Button>
        </div>
      </div>

      <div className="grid gap-3">
        {payloads.map((g, i) => {
          const disabled = g.payloads.length === 0;
          const groupTitle = g.target_desc ?? g.target ?? t.common.unknownTarget;
          const selectedInGroup = g.payloads.filter((_, j) =>
            selected.has(payloadKey(i, j)),
          ).length;
          const groupState: boolean | "indeterminate" =
            selectedInGroup === 0
              ? false
              : selectedInGroup === g.payloads.length
                ? true
                : "indeterminate";
          return (
            <Card key={i} className={disabled ? "opacity-60" : undefined}>
              <CardHeader className="flex flex-row items-start gap-3 space-y-0">
                <Checkbox
                  checked={groupState}
                  onCheckedChange={() => onToggleGroup(i, g.payloads.length)}
                  disabled={disabled || submitting}
                  aria-label={t.payloadReviewView.selectGroupLabel(groupTitle)}
                  className="mt-1"
                />
                <div className="min-w-0 flex-1">
                  <CardTitle className="text-sm">{groupTitle}</CardTitle>
                  <CardDescription>
                    {[g.owasp_category, g.cwe_id, g.field_name, g.page_url]
                      .filter(Boolean)
                      .join(" · ")}
                  </CardDescription>
                </div>
              </CardHeader>
              <CardContent className="space-y-2 pt-0">
                <p className="text-xs text-muted-foreground">{g.rationale}</p>
                {g.filtered && (
                  <p className="text-xs text-muted-foreground">
                    {t.payloadReviewView.groupRemovedChip(g.filtered.count)}
                  </p>
                )}
                <div className="flex flex-wrap gap-2">
                  {g.payloads.length === 0 ? (
                    <span className="text-xs italic text-muted-foreground">
                      {g.filtered
                        ? t.payloadReviewView.allRemovedByFilter
                        : t.payloadReviewView.noPayloadsGenerationFailed}
                    </span>
                  ) : (
                    g.payloads.map((p, j) => (
                      <label
                        key={j}
                        className="flex cursor-pointer items-center gap-2 rounded bg-muted px-2 py-1"
                      >
                        <Checkbox
                          checked={selected.has(payloadKey(i, j))}
                          onCheckedChange={() => onToggle(payloadKey(i, j))}
                          disabled={submitting}
                          aria-label={p}
                        />
                        <code className="text-xs">{p}</code>
                      </label>
                    ))
                  )}
                </div>
              </CardContent>
            </Card>
          );
        })}
      </div>

      <div className="space-y-2">
        <label className="text-xs font-semibold tracking-wider text-muted-foreground">
          {t.payloadReviewView.commentLabel}
        </label>
        <Textarea
          value={comment}
          onChange={(e) => onCommentChange(e.target.value)}
          placeholder={t.payloadReviewView.commentPlaceholder}
          disabled={submitting}
        />
      </div>

      <Button
        onClick={onSubmit}
        disabled={submitting || selected.size === 0}
        className="h-auto w-full whitespace-normal py-3 text-center leading-snug"
      >
        {submitting && <Loader2 className="h-4 w-4 shrink-0 animate-spin" />}
        {t.payloadReviewView.validateAndContinue(selected.size)}
      </Button>
    </div>
  );
}
