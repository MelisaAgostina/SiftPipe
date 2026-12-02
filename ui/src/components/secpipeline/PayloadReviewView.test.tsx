import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";

vi.mock("@/lib/queries", () => ({
  useActiveTarget: vi.fn(),
  usePipelineStatus: vi.fn(),
  useB5: vi.fn(),
  useValidatedPayloads: vi.fn(),
  useValidatePayloads: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import {
  useActiveTarget,
  usePipelineStatus,
  useB5,
  useValidatedPayloads,
  useValidatePayloads,
} from "@/lib/queries";
import { toast } from "sonner";
import { PayloadReviewView } from "./PayloadReviewView";

function loadedQuery<T>(data: T) {
  return { data, isLoading: false, isError: false, error: null };
}

function group(overrides: Record<string, unknown> = {}) {
  return {
    target: "post_textbox",
    target_desc: "Post message textbox",
    rationale: "Reflected XSS candidate",
    payloads: ["<script>alert(1)</script>"],
    owasp_category: "A03",
    cwe_id: "CWE-79",
    page_url: "http://localhost:8065/town-square",
    field_name: "post_textbox",
    ...overrides,
  };
}

const validateMutate = vi.fn();
const onValidated = vi.fn();

describe("PayloadReviewView", () => {
  beforeEach(() => {
    validateMutate.mockClear();
    onValidated.mockClear();
    vi.mocked(toast.success).mockClear();
    vi.mocked(toast.error).mockClear();
    vi.mocked(useValidatePayloads).mockReturnValue({
      mutate: validateMutate,
      isPending: false,
    } as never);
    vi.mocked(useActiveTarget).mockReturnValue(
      loadedQuery({ name: "naviq", display_name: "NaViQ" }) as never,
    );
  });

  function setup(waiting: boolean, b5Payloads = [group()]) {
    vi.mocked(usePipelineStatus).mockReturnValue(
      loadedQuery({ waiting_for_human: waiting }) as never,
    );
    vi.mocked(useB5).mockReturnValue(loadedQuery({ payloads: b5Payloads }) as never);
    vi.mocked(useValidatedPayloads).mockReturnValue(
      loadedQuery({ payloads: [], comment: null }) as never,
    );

    return render(<PayloadReviewView onValidated={onValidated} />);
  }

  it("shows the no-payloads-yet message before B5 has produced anything", () => {
    vi.mocked(usePipelineStatus).mockReturnValue(loadedQuery({ waiting_for_human: true }) as never);
    vi.mocked(useB5).mockReturnValue(loadedQuery({ payloads: [] }) as never);
    vi.mocked(useValidatedPayloads).mockReturnValue(
      loadedQuery({ payloads: [], comment: null }) as never,
    );

    render(<PayloadReviewView onValidated={onValidated} />);

    expect(screen.getByText(/no payloads generated yet/i)).toBeInTheDocument();
  });

  it("shows one checkbox per payload, plus a group shortcut, while waiting for human review", () => {
    setup(true, [group({ payloads: ["p0", "p1", "p2"] })]);

    expect(screen.getByText(/paused, waiting for review/i)).toBeInTheDocument();
    // Names the active target (mocked as NaViQ here), not a hardcoded "Mattermost".
    expect(screen.getByText(/payloads to run against naviq/i)).toBeInTheDocument();
    // 1 group shortcut + 3 payload checkboxes.
    expect(screen.getAllByRole("checkbox")).toHaveLength(4);
    expect(screen.getByRole("checkbox", { name: "p1" })).toBeInTheDocument();
    expect(screen.getByText("0 of 3 selected")).toBeInTheDocument();
  });

  it("shows the already-validated summary once the pipeline has moved past B6", () => {
    vi.mocked(usePipelineStatus).mockReturnValue(
      loadedQuery({ waiting_for_human: false }) as never,
    );
    vi.mocked(useB5).mockReturnValue(loadedQuery({ payloads: [group()] }) as never);
    vi.mocked(useValidatedPayloads).mockReturnValue(
      loadedQuery({ payloads: [group()], comment: "looked safe to run" }) as never,
    );

    render(<PayloadReviewView onValidated={onValidated} />);

    expect(screen.getByText(/already validated — 1 target\(s\) approved/i)).toBeInTheDocument();
    expect(screen.getByText(/looked safe to run/i)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  });

  it("disables the submit button until at least one payload is selected", () => {
    setup(true);

    expect(screen.getByRole("button", { name: /validate 0 payload/i })).toBeDisabled();

    fireEvent.click(screen.getByRole("checkbox", { name: "<script>alert(1)</script>" }));

    expect(screen.getByRole("button", { name: /validate 1 payload/i })).toBeEnabled();
  });

  it("approving one payload submits only that payload, not the rest of its group", () => {
    setup(true, [group({ payloads: ["p0", "p1", "p2", "p3", "p4"] })]);

    fireEvent.click(screen.getByRole("checkbox", { name: "p1" }));
    expect(screen.getByText("1 of 5 selected")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /validate 1 payload/i }));

    const [body] = validateMutate.mock.calls[0];
    expect(body.approved).toEqual([{ group: 0, payload: 1 }]);
  });

  it("the group checkbox selects and clears every payload of that group only", () => {
    setup(true, [
      group({ payloads: ["a0", "a1"] }),
      group({ target_desc: "Other", payloads: ["b0"] }),
    ]);

    const [firstGroup] = screen.getAllByRole("checkbox", { name: /select all payloads/i });
    fireEvent.click(firstGroup);
    expect(screen.getByText("2 of 3 selected")).toBeInTheDocument();

    fireEvent.click(firstGroup);
    expect(screen.getByText("0 of 3 selected")).toBeInTheDocument();
  });

  it("the group checkbox looks different when only some of its payloads are selected", () => {
    setup(true, [group({ payloads: ["a0", "a1", "a2"] })]);
    const groupBox = screen.getByRole("checkbox", { name: /select all payloads/i });

    fireEvent.click(screen.getByRole("checkbox", { name: "a1" }));
    expect(groupBox).toHaveAttribute("aria-checked", "mixed");
    expect(groupBox.querySelector(".lucide-minus")).not.toBeNull();
    expect(groupBox.querySelector(".lucide-check")).toBeNull();

    fireEvent.click(screen.getByRole("checkbox", { name: "a0" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "a2" }));
    expect(groupBox).toHaveAttribute("aria-checked", "true");
    expect(groupBox.querySelector(".lucide-check")).not.toBeNull();
    expect(groupBox.querySelector(".lucide-minus")).toBeNull();
  });

  it("marks a group with no payloads as unselectable and says why", () => {
    setup(true, [group({ payloads: [] })]);

    expect(screen.getByText(/no payloads \(generation failed\)/i)).toBeInTheDocument();
    expect(screen.getByRole("checkbox")).toBeDisabled();
  });

  it("select-all selects every payload and ignores groups with none", () => {
    setup(true, [group({ payloads: ["a0", "a1"] }), group({ target: "search_box", payloads: [] })]);

    fireEvent.click(screen.getByRole("button", { name: /^select all$/i }));

    expect(screen.getByText("2 of 2 selected")).toBeInTheDocument();
  });

  it("deselect-all clears the current selection", () => {
    setup(true);
    fireEvent.click(screen.getByRole("checkbox", { name: "<script>alert(1)</script>" }));
    expect(screen.getByText("1 of 1 selected")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /deselect all/i }));

    expect(screen.getByText("0 of 1 selected")).toBeInTheDocument();
  });

  it("submits the sorted selected payloads and comment, then resets on success", () => {
    setup(true, [
      group({ payloads: ["a0", "a1"] }),
      group({ target: "second", payloads: ["b0", "b1"] }),
    ]);

    // Select in scrambled order, to prove the submitted pairs get sorted.
    fireEvent.click(screen.getByRole("checkbox", { name: "b1" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "a0" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "b0" }));
    fireEvent.change(screen.getByPlaceholderText(/notes about this validation/i), {
      target: { value: "looks fine" },
    });

    fireEvent.click(screen.getByRole("button", { name: /validate 3 payload/i }));

    expect(validateMutate).toHaveBeenCalledTimes(1);
    const [body, callbacks] = validateMutate.mock.calls[0];
    expect(body).toEqual({
      approved: [
        { group: 0, payload: 0 },
        { group: 1, payload: 0 },
        { group: 1, payload: 1 },
      ],
      comment: "looks fine",
    });
    expect(body).not.toHaveProperty("approved_indices");

    callbacks.onSuccess();
    expect(toast.success).toHaveBeenCalled();
    expect(onValidated).toHaveBeenCalledTimes(1);
  });

  it("shows an error toast with the backend's detail message when validation fails", () => {
    setup(true);
    fireEvent.click(screen.getByRole("checkbox", { name: "<script>alert(1)</script>" }));
    fireEvent.click(screen.getByRole("button", { name: /validate 1 payload/i }));

    const [, callbacks] = validateMutate.mock.calls[0];
    callbacks.onError({ detail: "B5 output missing" });

    expect(toast.error).toHaveBeenCalledWith("Could not validate: B5 output missing");
  });

  it("disables every interactive control while a submission is in flight", () => {
    vi.mocked(useValidatePayloads).mockReturnValue({
      mutate: validateMutate,
      isPending: true,
    } as never);
    setup(true);

    for (const box of screen.getAllByRole("checkbox")) expect(box).toBeDisabled();
    expect(screen.getByRole("button", { name: /^select all$/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /deselect all/i })).toBeDisabled();
    expect(screen.getByPlaceholderText(/notes about this validation/i)).toBeDisabled();
  });

  describe("safety filter notice", () => {
    const filtered = { count: 2, categories: { sql_destructive: 1, os_destructive: 1 } };

    it("tells the reviewer how many payloads were removed and why, never showing their text", () => {
      setup(true, [group({ payloads: ["kept-one"], filtered })]);

      const notice = screen.getByRole("note");
      expect(notice).toHaveTextContent(/2 payload\(s\) removed by the safety filter/i);
      expect(notice).toHaveTextContent(/destructive SQL: 1/i);
      expect(notice).toHaveTextContent(/destructive OS command: 1/i);
      // States the limit of the filter rather than overclaiming.
      expect(notice).toHaveTextContent(/known destructive patterns/i);
      expect(notice).toHaveTextContent(/not all harmful payloads/i);
    });

    it("sums removals across groups in one notice and marks the affected group", () => {
      setup(true, [
        group({ payloads: ["a"], filtered: { count: 1, categories: { sql_destructive: 1 } } }),
        group({
          target_desc: "Other",
          payloads: ["b"],
          filtered: { count: 3, categories: { os_destructive: 3 } },
        }),
      ]);

      expect(screen.getByRole("note")).toHaveTextContent(/4 payload\(s\) removed/i);
      expect(screen.getByText(/1 removed by the safety filter/i)).toBeInTheDocument();
      expect(screen.getByText(/3 removed by the safety filter/i)).toBeInTheDocument();
    });

    it("says so when every payload of a group was removed, instead of 'generation failed'", () => {
      setup(true, [group({ payloads: [], filtered })]);

      expect(
        screen.getByText(/all generated payloads were removed by the safety filter/i),
      ).toBeInTheDocument();
      expect(screen.queryByText(/generation failed/i)).not.toBeInTheDocument();
      expect(screen.getByRole("checkbox")).toBeDisabled();
    });

    it("shows no notice when nothing was filtered (old B5 files have no such field)", () => {
      setup(true);

      expect(screen.queryByRole("note")).not.toBeInTheDocument();
    });
  });
});
