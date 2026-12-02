// Shape shared by en.ts and es.ts. A plain TypeScript interface (not
// `as const`) so both dictionaries type-check against the same keys/function
// signatures while each is free to hold its own language's literal values —
// `as const` on the object itself would freeze en.ts's strings as the only
// legal type, which es.ts could never satisfy.
import type { B4Status } from "@/lib/types";

export type PhaseId = "b3" | "b4" | "b5" | "b6" | "b7" | "b8" | "b9";
export type PrerequisiteId = "docker" | "repo" | "seed_data" | "llm_api" | "playwright";
export type TabStringId = "pipeline" | "revision" | "correlacion" | "history" | "logs";
export type RunStatusId = "running" | "completed" | "error" | "stopped" | "discarded";
export type EnvDotStateId = "inactive" | "preparing" | "ready" | "error";

export type Strings = {
  common: {
    unknown: string;
    unknownTarget: string;
    // Stand-in for a target's display name while GET /api/target hasn't answered yet.
    theTarget: string;
    cancel: string;
  };
  phaseLabels: Record<PhaseId, string>;
  tabLabels: Record<TabStringId, string>;
  prerequisiteLabels: Record<PrerequisiteId, string>;
  sidebar: {
    prerequisitesHeading: string;
    analysisPhasesHeading: string;
    targetRunning: (name: string) => string;
    freshReset: string;
    restoreExisting: string;
    noFreshResetTooltip: (name: string) => string;
    noFreshResetNotice: (name: string) => string;
    running: string;
    waitingForReview: string;
    pipelineCompleted: string;
    preparingEnvironment: string;
    prepareEnvironmentFirst: string;
    resetRequiredFirst: string;
    runAnalysis: string;
    resumeFrom: (phaseLabel: string) => string;
    resumeCaveat: string;
    stopAfterBlock: (phaseLabel: string) => string;
    stoppingAfterBlock: (phaseLabel: string) => string;
    discardAfterBlock: (phaseLabel: string) => string;
    discardingAfterBlock: (phaseLabel: string) => string;
    discardConfirmTitle: string;
    discardConfirmDescription: string;
    discardConfirmAction: string;
    resetEnvironmentFresh: string;
    prepareEnvironmentFresh: string;
    naviqFreshResetHint: string;
    genericFreshResetHint: string;
    errorPreparingEnvironment: (msg: string) => string;
    restoreReusingExisting: string;
    restoreNaviqNoEnv: string;
    restoreGenericNoEnv: string;
    errorLine: (msg: string) => string;
    longRunningPhaseHint: string;
    collapseSidebarAria: string;
    expandSidebarAria: string;
    toggleSectionAria: (heading: string, isOpen: boolean) => string;
    prerequisitesReadyAria: string;
    prerequisitesNotReadyAria: string;
  };
  topBar: {
    dotLabel: Record<EnvDotStateId, string>;
    switchDisabledTooltip: string;
    couldntSwitchTarget: string;
    loadingTarget: string;
    langToggleAria: string;
    logoutAria: string;
    loggedOutTitle: string;
    loggedOutDescription: string;
    logoutErrorTitle: string;
  };
  pipelineView: {
    liveHintRunning: (target: string) => string;
    liveHintFinished: string;
    emptyGuideCallout: string;
    b3EmptyMessage: string;
    b4EmptyMessage: string;
    b5EmptyMessage: string;
    b3SectionTitle: (scanned: number) => string;
    b4SectionTitle: string;
    b5SectionTitle: (targets: number) => string;
    b4StatusLabel: Record<B4Status, string>;
    b4SummaryLine: (forms: number, inputs: number, endpoints: number) => string;
  };
  correlationView: {
    emptyGuideCallout: string;
    b8EmptyMessage: string;
    b9EmptyMessage: string;
    b8SectionTitle: string;
    b9SectionTitle: string;
    b9AllFindingsTitle: string;
    statConfirmed: string;
    statFalsePositives: string;
    statTotalAnalyzed: string;
    statNotTested: string;
    hybridMatchNote: (matchTier: string) => string;
    filterClassificationLabel: string;
    filterSeverityLabel: string;
    filterConfidenceLabel: string;
    rankingTooltipAria: string;
    rankingTooltip: string;
  };
  findingRow: {
    screenshotAlt: string;
    videoUnsupported: string;
    downloadRecording: string;
    downloadRecordingSuffix: string;
    severityStatLabel: string;
    typeStatLabel: string;
    scoreStatLabel: string;
    confidenceStatLabel: string;
    matchRationaleToggle: string;
  };
  pastRunsView: {
    downloadReport: string;
    viewRawJson: string;
    reportButtonLabel: string;
    jsonButtonLabel: string;
    runLabel: (id: number, mode: string) => string;
    statusLabels: Record<RunStatusId, string>;
    allTargetsFilter: string;
    selectRunPrompt: string;
    noPastRuns: string;
    noBlockData: string;
    noFindingsToShow: string;
    trendHeading: string;
    trendHeadingClarifier: string;
    collapseAll: string;
    showAll: string;
    reviewerNoteHeading: string;
    b3SectionTitle: (scanned: number) => string;
    b4SectionTitle: string;
    b5SectionTitle: (targets: number) => string;
    b8SectionTitle: string;
    b9SectionTitle: string;
    noComparisonData: string;
    firstCompletedRun: string;
    neitherRunHadFindings: string;
    vsRun: (id: number) => string;
    newSinceRun: (id: number, count: number) => string;
    recurring: (count: number) => string;
    resolvedSinceRun: (id: number, count: number) => string;
    unverifiedSinceRun: (id: number, count: number) => string;
    unverifiedExplainer: string;
    archiveAction: string;
    unarchiveAction: string;
    deleteAction: string;
    archivedBadge: string;
    showArchived: (count: number) => string;
    hideArchived: (count: number) => string;
    deleteConfirmTitle: (id: number) => string;
    deleteConfirmDescription: string;
    deleteConfirmAction: string;
    runArchived: string;
    runUnarchived: string;
    runDeleted: string;
    runActionFailed: (detail: string) => string;
  };
  logsView: {
    emptyMessage: string;
  };
  payloadReviewView: {
    validationSent: string;
    couldNotValidate: (detail: string) => string;
    unknownError: string;
    noPayloadsYet: string;
    waitingForB6: string;
    alreadyValidated: (count: number) => string;
    reviewerNotePrefix: string;
    pausedForReview: (target: string) => string;
    selectedCount: (selected: number, total: number) => string;
    selectAll: string;
    deselectAll: string;
    noPayloadsGenerationFailed: string;
    commentLabel: string;
    commentPlaceholder: string;
    validateAndContinue: (count: number) => string;
    selectGroupLabel: (name: string) => string;
    filterNotice: (count: number, detail: string) => string;
    filterNoticeLimit: string;
    filterCategories: Record<string, string>;
    groupRemovedChip: (count: number) => string;
    allRemovedByFilter: string;
  };
  queryState: {
    loading: string;
    errorLoading: (detail: string) => string;
  };
  firstRunGuide: {
    heading: string;
    steps: [string, string, string];
  };
  secPipelineApp: {
    pipelineErrorToastTitle: string;
    environmentErrorToastTitle: string;
    guidedTour: string;
    pipelineFinishedToast: string;
  };
  landing: {
    heading: string;
    description: string;
    openPipeline: string;
    logIn: string;
  };
  unauthorized: {
    errorLabel: string;
    title: string;
    description: string;
    cta: string;
  };
  // The root route's two fallback screens (routes/__root.tsx): a render crash and an
  // unknown URL. Kept in the dictionaries so a Spanish visitor doesn't land on an
  // English-only page at exactly the moment something already went wrong.
  rootErrors: {
    errorTitle: string;
    errorDescription: string;
    tryAgain: string;
    notFoundTitle: string;
    notFoundDescription: string;
    goHome: string;
  };
  login: {
    title: string;
    subtitle: string;
    passwordPlaceholder: string;
    passwordAriaLabel: string;
    showPassword: string;
    hidePassword: string;
    checking: string;
    submit: string;
    successTitle: string;
    successSubtitle: (countdown: number) => string;
    errorTooManyAttempts: string;
    errorServer: string;
    errorWrongPassword: string;
    errorNetwork: string;
  };
  mappers: {
    formLabel: string;
    inputLabel: string;
    errorLlmLabel: string;
    formTitleConnector: (formName: string, method: string) => string;
    removedByFilterSuffix: (count: number) => string;
  };
  welcomeCard: {
    title: string;
    question: string;
    description: string;
    skip: string;
    start: string;
  };
  tour: {
    nextBtnText: string;
    prevBtnText: string;
    doneBtnText: string;
    progressText: string;
    targetPicker: { title: string; description: string };
    envReset: { title: string; description: string };
    runButton: { title: string; description: string };
    analysisPhases: { title: string; description: string };
    tabPipeline: { title: string; description: string };
    tabRevision: { title: string; description: string };
    tabCorrelacion: { title: string; description: string };
    tabHistory: { title: string; description: string };
    tabLogs: { title: string; description: string };
  };
};
