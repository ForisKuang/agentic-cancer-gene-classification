const SIDEBAR_DEFAULT_WIDTH = 360;
const SIDEBAR_MIN_WIDTH = 280;
const SIDEBAR_MAX_WIDTH = 920;

const GRID_COLUMNS = [
  { key: "fusion",           label: "Gene/Fusion",   required: true,  type: "text",   width: 140 },
  { key: "tumor_type",       label: "Tumor Type",    required: false, type: "text",   width: 110 },
  { key: "five_exon",        label: "5′ Exon",       required: false, type: "number", width: 62 },
  { key: "three_exon",       label: "3′ Exon",       required: false, type: "number", width: 62 },
  { key: "five_genomic",     label: "5′ Genomic",    required: false, type: "text",   width: 100 },
  { key: "three_genomic",    label: "3′ Genomic",    required: false, type: "text",   width: 100 },
  { key: "five_transcript",  label: "5′ Transcript", required: false, type: "text",   width: 105 },
  { key: "three_transcript", label: "3′ Transcript", required: false, type: "text",   width: 105 },
];

const INPUT_EXAMPLES = {
  "alk-gene": {
    fusion: "ALK",
    tumor_type: "LUAD",
  },
  "braf-gene": {
    fusion: "BRAF",
    tumor_type: "melanoma",
  },
  "eml4-alk-fusion": {
    fusion: "EML4::ALK",
    tumor_type: "LUAD",
    five_exon: "13",
    three_exon: "20",
  },
  "bcr-abl1-fusion": {
    fusion: "BCR::ABL1",
    tumor_type: "CML",
  },
};

function emptyRow() {
  return GRID_COLUMNS.reduce((acc, col) => ({ ...acc, [col.key]: "" }), {});
}

const state = {
  isRunning: false,
  isBenchmarkRunning: false,
  currentResult: null,
  currentBenchmark: null,
  currentView: "annotate",
  resultsViewMode: "results",
  fusionEvidenceStatus: null,
  // run_id of the saved run opened from a link (or produced by a rerun),
  // which the Rerun controls rerun; null for fresh submissions.
  openedRunId: null,
  // Bumped whenever the displayed run changes or a new fusion-evidence job
  // starts; a fusion-evidence poll from an older generation is dropped so it
  // can't write into a newer result (see startFusionEvidenceJob).
  fusionEvidenceGeneration: 0,
  // fusionEvidenceKey of the card whose single-fusion re-run is in flight, and
  // the last re-run failure ({ key, runId, message }) shown inline on its card.
  // Both are dropped with the job when the run changes or another job starts.
  rerunningFusionEvidenceKey: null,
  fusionEvidenceRerunError: null,
  // Whether the signed-in viewer may change the current saved run (owner or
  // admin). Shared links are readable by peers, but only these users may
  // retry failed lookups onto the stored run.
  canModifyRun: false,
  // "running" while a failed-annotation or no-result retry job is in flight.
  annotationRetryStatus: null,
  // Like fusionEvidenceGeneration, for annotation retries: bumped when the
  // displayed run changes so a late retry status is dropped.
  annotationRetryGeneration: 0,
  // Row gene (normalized) -> why the last retry left that row unchanged,
  // e.g. "CD246 now resolves to LTK, not ALK; ALK was not updated".
  annotationRetryNotes: new Map(),
  annotationRetryKind: null,
  // The inputs this run was submitted with, so retries preserve tumor type
  // and breakpoint fields instead of guessing them from annotations.
  currentRunInputs: [],
  inputMode: "single",
  queue: [],
  batchRows: Array.from({ length: 5 }, emptyRow),
  auth: {
    enabled: false,
    authenticated: false,
    user: null,
    allowedDomains: [],
  },
  enrichmentByGene: new Map(),
  // run id -> gene -> Set of PMIDs the server confirmed as retracted for that run
  // (see knownRetractions). Kept for the session, so going back to a run keeps them.
  retractionsByRun: new Map(),
  // Bumped whenever a retraction is learned, so shownResult() derives again.
  retractionsVersion: 0,
  // job_id -> run_id: a job's progress renders and its completed result are one run.
  runAliases: new Map(),
  // Breakpoint fields from the most recent submission, keyed by the exact
  // fusion string as submitted (matches GeneAnnotation.fusions entries) —
  // needed by the on-demand /v1/fusion-context lookup, since breakpoint
  // context isn't persisted on the annotation result itself.
  lastInputsByFusion: {},
  // In-flight/completed /v1/fusion-context lookups, keyed by fusion string,
  // so re-expanding a disclosure (or expanding the other partner gene's
  // card for the same fusion) never re-fetches.
  fusionContextByFusion: {},
  // In-flight/completed /v1/fusion-partner-evidence lookups, keyed by
  // gene|tumorType|agnostic, so re-expanding a "Check fusion partner
  // precedent" disclosure never re-fetches.
  fusionPartnerEvidenceByKey: {},
  // In-flight/completed GET /v1/genes/{gene}/openevidence lookups, keyed by
  // gene|tumorType|fusion, so re-rendering the results list never re-fetches. This
  // sidecar is fetched independently of the core annotation result and
  // never blocks rendering the rest of the page (see renderOpenEvidenceCard).
  openEvidenceByGene: {},
  // Server-side settings.openevidence_enabled, learned from GET
  // /v1/dev/status on page load. Starts false (fail closed, matching the
  // server default) so no card renders and no fetch fires before that call
  // resolves — see loadDevStatus and renderOpenEvidenceCard.
  openevidenceEnabled: false,
};

const elements = {
  annotatePanel: document.querySelector("#annotate-panel"),
  benchmarkJudge: document.querySelector("#benchmark-judge"),
  benchmarkLocalBackend: document.querySelector("#benchmark-local-backend"),
  benchmarkMaxGenes: document.querySelector("#benchmark-max-genes"),
  benchmarkPanel: document.querySelector("#benchmark-panel"),
  clearResults: document.querySelector("#clear-results"),
  exportButton: document.querySelector("#export-button"),
  exportFormat: document.querySelector("#export-format"),
  shareRun: document.querySelector("#share-run"),
  rerunControls: document.querySelector("#rerun-controls"),
  rerunMode: document.querySelector("#rerun-mode"),
  rerunRun: document.querySelector("#rerun-run"),
  appShell: document.querySelector(".app-shell"),
  geneIndex: document.querySelector("#gene-index"),
  geneIndexPanel: document.querySelector("#gene-index-panel"),
  geneIndexFilter: document.querySelector("#gene-index-filter"),
  geneIndexFilterLabel: document.querySelector("#gene-index-filter-label"),
  geneIndexFilterClear: document.querySelector("#gene-index-filter-clear"),
  geneIndexFilterCount: document.querySelector("#gene-index-filter-count"),
  geneIndexNoMatches: document.querySelector("#gene-index-no-matches"),
  openFeedback: document.querySelector("#open-feedback"),
  closeFeedback: document.querySelector("#close-feedback"),
  feedbackModal: document.querySelector("#feedback-modal"),
  feedbackRunContext: document.querySelector("#feedback-run-context"),
  feedbackCategory: document.querySelector("#feedback-category"),
  feedbackGeneField: document.querySelector("#feedback-gene-field"),
  feedbackGene: document.querySelector("#feedback-gene"),
  feedbackMessage: document.querySelector("#feedback-message"),
  feedbackEmail: document.querySelector("#feedback-email"),
  feedbackOutput: document.querySelector("#feedback-output"),
  submitFeedback: document.querySelector("#submit-feedback"),
  messageBox: document.querySelector("#message-box"),
  navAnnotate: document.querySelector("#nav-annotate"),
  navBenchmark: document.querySelector("#nav-benchmark"),
  resultsWindow: document.querySelector("#results-window"),
  resultsViewTabs: document.querySelector("#results-view-tabs"),
  tabResultsView: document.querySelector("#tab-results-view"),
  tabFusionEvidenceView: document.querySelector("#tab-fusion-evidence-view"),
  tabNoResultView: document.querySelector("#tab-noresult-view"),
  runButton: document.querySelector("#run-button"),
  runBenchmarkButton: document.querySelector("#run-benchmark-button"),
  runSummary: document.querySelector("#run-summary"),
  sidebarResizer: document.querySelector("#sidebar-resizer"),
  workspaceTitle: document.querySelector("#workspace-title"),
  // auth elements
  userAuthBar: document.querySelector("#user-auth-bar"),
  userProfile: document.querySelector("#user-profile"),
  userAvatar: document.querySelector("#user-avatar"),
  userName: document.querySelector("#user-name"),
  userRole: document.querySelector("#user-role"),
  userEmail: document.querySelector("#user-email"),
  curatorRequestLink: document.querySelector("#curator-open"),
  adminUsersLink: document.querySelector("#admin-users-link"),
  signoutBtn: document.querySelector("#signout-btn"),
  userSignin: document.querySelector("#user-signin"),
  headerSigninBtn: document.querySelector("#header-signin-btn"),
  authGateModal: document.querySelector("#auth-gate-modal"),
  modalGoogleSigninBtn: document.querySelector("#modal-google-signin-btn"),
  modalSamlSigninBtn: document.querySelector("#modal-saml-signin-btn"),
  // mode tabs
  tabSingle: document.querySelector("#tab-single"),
  tabBatch: document.querySelector("#tab-batch"),
  singleMode: document.querySelector("#single-mode"),
  batchMode: document.querySelector("#batch-mode"),
  // single form
  singleFusion: document.querySelector("#single-fusion"),
  singleTumorType: document.querySelector("#single-tumor-type"),
  singleFiveExon: document.querySelector("#single-five-exon"),
  singleThreeExon: document.querySelector("#single-three-exon"),
  singleFiveGenomic: document.querySelector("#single-five-genomic"),
  singleThreeGenomic: document.querySelector("#single-three-genomic"),
  singleFiveTranscript: document.querySelector("#single-five-transcript"),
  singleThreeTranscript: document.querySelector("#single-three-transcript"),
  addFusionBtn: document.querySelector("#add-fusion-btn"),
  fusionQueue: document.querySelector("#fusion-queue"),
  queueCount: document.querySelector("#queue-count"),
  clearQueueBtn: document.querySelector("#clear-queue-btn"),
  queueList: document.querySelector("#queue-list"),
  // batch grid
  batchGridBody: document.querySelector("#batch-grid-body"),
  addRowBtn: document.querySelector("#add-row-btn"),
  batchHint: document.querySelector("#batch-hint"),
  batchUploadBtn: document.querySelector("#batch-upload-btn"),
  batchUploadInput: document.querySelector("#batch-upload-input"),
  // dev-mode annotation backend
  annotateBackendField: document.querySelector("#annotate-backend-field"),
  annotateLocalBackend: document.querySelector("#annotate-local-backend"),
  annotateMode: document.querySelector("#annotate-mode"),
  skipLiteratureOncokb: document.querySelector("#skip-literature-oncokb"),
};

const statusFields = [
  ["cancer_associated", "Cancer associated"],
  ["in_oncokb", "In OncoKB"],
];

const lazyAnnotationFields = new Set([
  "cancer_type_prevalence",
  "gene_class",
  "signaling_pathways",
]);

const editableFields = [
  ["cancer_association_rationale", "Rationale", "long"],
  ["gene_summary", "Gene summary", "long"],
  ["cancer_type_prevalence", "Cancer type prevalence", "long"],
  ["gene_class", "Gene class", "text"],
  ["signaling_pathways", "Signaling pathways", "long"],
  ["error", "Error", "text"],
];

// UI engagement tracker (tracking.js, docs/ui-events.md); a no-op when absent.
const UI_TRACK_NOOP = new Proxy({}, { get: () => () => {} });
function uiTrack() {
  return (typeof window !== "undefined" && window.ACGCTracking) || UI_TRACK_NOOP;
}

// Shared context for one annotation's card and everything inside it.
function geneTrackContext(annotation, surface, displayPosition) {
  const position = (shownResult()?.annotations || []).indexOf(annotation);
  return {
    surface, subject_kind: "gene", subject_id: annotation.gene, tab: state.resultsViewMode,
    position: position < 0 ? null : position, display_position: displayPosition,
    tumor_type_given: Boolean(tumorTypeForAnnotation(annotation)),
  };
}

// ---------------------------------------------------------------------------
// Sidebar resizing
// ---------------------------------------------------------------------------

function sidebarMaxWidth() {
  if (window.innerWidth <= 900) return SIDEBAR_DEFAULT_WIDTH;
  return Math.min(SIDEBAR_MAX_WIDTH, Math.max(SIDEBAR_MIN_WIDTH, window.innerWidth - 360));
}

function clampSidebarWidth(width) {
  return Math.min(sidebarMaxWidth(), Math.max(SIDEBAR_MIN_WIDTH, Math.round(width)));
}

function setSidebarWidth(width) {
  elements.appShell.style.setProperty("--sidebar-width", `${clampSidebarWidth(width)}px`);
}

function resetSidebarWidth() {
  elements.appShell.style.removeProperty("--sidebar-width");
}

function initSidebarResize() {
  const handle = elements.sidebarResizer;
  if (!handle) return;

  let startX = 0;
  let startWidth = SIDEBAR_DEFAULT_WIDTH;

  handle.addEventListener("pointerdown", (event) => {
    if (window.innerWidth <= 900) return;
    event.preventDefault();
    startX = event.clientX;
    startWidth = document.querySelector(".sidebar").getBoundingClientRect().width;
    document.body.classList.add("sidebar-resizing");
    handle.setPointerCapture(event.pointerId);
  });

  handle.addEventListener("pointermove", (event) => {
    if (!document.body.classList.contains("sidebar-resizing")) return;
    setSidebarWidth(startWidth + event.clientX - startX);
  });

  function stopResize(event) {
    if (!document.body.classList.contains("sidebar-resizing")) return;
    document.body.classList.remove("sidebar-resizing");
    if (handle.hasPointerCapture(event.pointerId)) {
      handle.releasePointerCapture(event.pointerId);
    }
  }

  handle.addEventListener("pointerup", stopResize);
  handle.addEventListener("pointercancel", stopResize);
  handle.addEventListener("dblclick", resetSidebarWidth);
  handle.addEventListener("keydown", (event) => {
    if (event.key === "Home") {
      event.preventDefault();
      resetSidebarWidth();
      return;
    }
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const delta = event.key === "ArrowRight" ? 24 : -24;
    const currentWidth = document.querySelector(".sidebar").getBoundingClientRect().width;
    setSidebarWidth(currentWidth + delta);
  });

  window.addEventListener("resize", () => {
    const inlineWidth = elements.appShell.style.getPropertyValue("--sidebar-width");
    if (!inlineWidth) return;
    setSidebarWidth(parseFloat(inlineWidth));
  });
}

// ---------------------------------------------------------------------------
// Authentication & SSO status
// ---------------------------------------------------------------------------

async function checkAuth() {
  try {
    const response = await fetch("/auth/me");
    if (!response.ok) return;
    const payload = await response.json();
    const couldCurate = canCurate();
    state.auth = payload;
    // can_curate gates the curator edit controls: re-render on any change,
    // and on losing it close the editors (drafts are kept in memory).
    applyCurationPermissionChange(couldCurate);

    if (!payload.auth_enabled) {
      if (elements.userAuthBar) elements.userAuthBar.classList.add("hidden");
      if (elements.authGateModal) elements.authGateModal.classList.add("hidden");
      return;
    }

    if (elements.userAuthBar) elements.userAuthBar.classList.remove("hidden");

    const returnUrl = encodeURIComponent(window.location.pathname + window.location.search);
    const loginPageHref = `/login?redirect_to=${returnUrl}`;
    if (elements.headerSigninBtn) elements.headerSigninBtn.href = loginPageHref;

    if (payload.authenticated && payload.user) {
      if (elements.userProfile) elements.userProfile.classList.remove("hidden");
      if (elements.userSignin) elements.userSignin.classList.add("hidden");
      if (elements.authGateModal) elements.authGateModal.classList.add("hidden");

      if (elements.userName) elements.userName.textContent = payload.user.name || payload.user.email;
      if (elements.userRole) {
        const role = payload.user.role || "curator";
        elements.userRole.textContent = role;
        elements.userRole.className = `user-role-badge role-${role.toLowerCase()}`;
      }
      if (elements.userEmail) elements.userEmail.textContent = payload.user.email;
      if (elements.curatorRequestLink) elements.curatorRequestLink.classList.toggle("hidden", payload.user.role !== "viewer");
      if (elements.adminUsersLink) elements.adminUsersLink.classList.toggle("hidden", payload.user.role !== "admin");

      if (elements.userAvatar) {
        if (payload.user.picture) {
          elements.userAvatar.innerHTML = `<img src="${payload.user.picture}" alt="" />`;
        } else {
          const initial = (payload.user.name || payload.user.email || "?").charAt(0).toUpperCase();
          elements.userAvatar.textContent = initial;
        }
      }

      if (elements.signoutBtn) {
        elements.signoutBtn.href = "/auth/logout";
      }
    } else {
      if (elements.userProfile) elements.userProfile.classList.add("hidden");
      if (elements.userSignin) elements.userSignin.classList.remove("hidden");
      if (elements.authGateModal) elements.authGateModal.classList.add("hidden");
      window.location.href = loginPageHref;
    }
  } catch (err) {
    console.warn("Auth status check failed", err);
  }
}

// ---------------------------------------------------------------------------
// App section switching
// ---------------------------------------------------------------------------

async function loadDevStatus() {
  try {
    const response = await fetch("/v1/dev/status");
    if (!response.ok) {
      elements.navBenchmark.classList.add("hidden");
      elements.annotateBackendField.classList.add("hidden");
      state.openevidenceEnabled = false;
      uiTrack().setEnabled(false);
      if (state.currentView === "benchmark") switchView("annotate");
      return;
    }
    const payload = await response.json();
    elements.navBenchmark.classList.toggle("hidden", !payload.enabled);
    elements.annotateBackendField.classList.toggle("hidden", !payload.enabled);
    uiTrack().setEnabled(payload.ui_events_enabled === true);
    const openevidenceEnabled = Boolean(payload.openevidence_enabled);
    state.openevidenceEnabled = openevidenceEnabled;
    // Startup fires loadDevStatus() and loadSharedRun() concurrently (see
    // bottom of file). If a shared run's results render first, they render
    // with the fail-closed default (openevidenceEnabled: false) and get no
    // OpenEvidence cards at all — nothing else re-triggers rendering for
    // those genes afterward. Re-render once here so a flag that resolves to
    // true after the fact still reconciles against whatever's already on
    // the page, instead of the sidecar silently never appearing for that
    // page load.
    if (openevidenceEnabled && state.currentResult) {
      renderAnnotationResult(state.currentResult);
    }
    if (!payload.enabled && state.currentView === "benchmark") switchView("annotate");
  } catch {
    elements.navBenchmark.classList.add("hidden");
    elements.annotateBackendField.classList.add("hidden");
    state.openevidenceEnabled = false;
    uiTrack().setEnabled(false);
    if (state.currentView === "benchmark") switchView("annotate");
  }
}

function switchView(view) {
  state.currentView = view;
  const isBenchmark = view === "benchmark";

  elements.navAnnotate.classList.toggle("active", !isBenchmark);
  elements.navBenchmark.classList.toggle("active", isBenchmark);
  elements.annotatePanel.classList.toggle("hidden", isBenchmark);
  elements.benchmarkPanel.classList.toggle("hidden", !isBenchmark);
  elements.workspaceTitle.textContent = isBenchmark ? "Benchmark" : "Results";
  elements.clearResults.classList.toggle("hidden", isBenchmark);
  elements.shareRun.classList.toggle("hidden", isBenchmark);
  elements.clearResults.disabled = isBenchmark || !state.currentResult;
  elements.shareRun.disabled = isBenchmark || !state.currentResult?.run_id;
  syncRerunControls();
  updateExportState();
  // The results panel is only hidden, so its cards stay connected — stop
  // their OpenEvidence polling explicitly. Coming back re-renders them.
  if (isBenchmark) cancelOpenEvidenceCardLoads();
  uiTrack().setActiveTab(isBenchmark ? "benchmark" : state.resultsViewMode);

  if (isBenchmark) {
    renderBenchmarkResult(state.currentBenchmark);
  } else if (state.currentResult) {
    renderAnnotationResult(state.currentResult);
  } else {
    renderEmptyState("No results yet", "Enter genes or fusions, then click Run to annotate.");
    elements.runSummary.textContent = "Run annotations to populate this review area.";
  }
}

// ---------------------------------------------------------------------------
// Input mode switching
// ---------------------------------------------------------------------------

function switchMode(mode) {
  state.inputMode = mode;
  elements.tabSingle.classList.toggle("active", mode === "single");
  elements.tabBatch.classList.toggle("active", mode === "batch");
  elements.singleMode.classList.toggle("hidden", mode !== "single");
  elements.batchMode.classList.toggle("hidden", mode !== "batch");
  document.body.classList.toggle("batch-active", mode === "batch");
}

// ---------------------------------------------------------------------------
// Single entry queue
// ---------------------------------------------------------------------------

function buildSingleItem() {
  const fusion = elements.singleFusion.value.trim();
  if (!fusion) return null;
  const item = { fusion };
  const tumorType = elements.singleTumorType.value.trim();
  if (tumorType) item.tumor_type = tumorType;
  const fiveExon = parseInt(elements.singleFiveExon.value, 10);
  if (!isNaN(fiveExon)) item.five_exon = fiveExon;
  const threeExon = parseInt(elements.singleThreeExon.value, 10);
  if (!isNaN(threeExon)) item.three_exon = threeExon;
  const fiveGenomic = elements.singleFiveGenomic.value.trim();
  if (fiveGenomic) item.five_genomic = fiveGenomic;
  const threeGenomic = elements.singleThreeGenomic.value.trim();
  if (threeGenomic) item.three_genomic = threeGenomic;
  const fiveTranscript = elements.singleFiveTranscript.value.trim();
  if (fiveTranscript) item.five_transcript = fiveTranscript;
  const threeTranscript = elements.singleThreeTranscript.value.trim();
  if (threeTranscript) item.three_transcript = threeTranscript;
  return item;
}

function addToQueue() {
  const item = buildSingleItem();
  if (!item) {
    setMessage("Enter a gene or fusion before adding to queue.", "error");
    return;
  }
  clearMessage();
  state.queue.push(item);
  clearSingleForm();
  renderQueue();
}

function clearSingleForm() {
  elements.singleFusion.value = "";
  elements.singleTumorType.value = "";
  elements.singleFiveExon.value = "";
  elements.singleThreeExon.value = "";
  elements.singleFiveGenomic.value = "";
  elements.singleThreeGenomic.value = "";
  elements.singleFiveTranscript.value = "";
  elements.singleThreeTranscript.value = "";
  elements.singleFusion.focus();
}

function removeFromQueue(index) {
  state.queue.splice(index, 1);
  renderQueue();
}

function clearQueue() {
  state.queue = [];
  renderQueue();
}

function clearResults() {
  invalidateFusionEvidenceJobs();
  invalidateEnrichments();
  invalidateAnnotationRetryJobs();
  resetFusionEvidenceSections();
  resetGeneIndexFilters();
  state.currentResult = null;
  state.resultsViewMode = "results";
  state.fusionEvidenceStatus = null;
  state.canModifyRun = false;
  state.currentRunInputs = [];
  updateExportState();
  elements.clearResults.disabled = true;
  elements.shareRun.disabled = true;
  state.openedRunId = null;
  syncRerunControls();
  elements.resultsViewTabs.classList.add("hidden");
  elements.tabFusionEvidenceView.classList.add("hidden");
  rebuildGeneIndex([]);
  renderEmptyState("No results yet", "Enter genes or fusions, then click Run to annotate.");
  clearMessage();
}

function populateSingleForm(example) {
  elements.singleFusion.value = example.fusion || "";
  elements.singleTumorType.value = example.tumor_type || "";
  elements.singleFiveExon.value = example.five_exon || "";
  elements.singleThreeExon.value = example.three_exon || "";
  elements.singleFiveGenomic.value = example.five_genomic || "";
  elements.singleThreeGenomic.value = example.three_genomic || "";
  elements.singleFiveTranscript.value = example.five_transcript || "";
  elements.singleThreeTranscript.value = example.three_transcript || "";
  elements.singleFusion.focus();
}

function nextAvailableBatchRowIndex() {
  const emptyIndex = state.batchRows.findIndex((row) =>
    GRID_COLUMNS.every((col) => !String(row[col.key] || "").trim())
  );
  if (emptyIndex !== -1) return emptyIndex;
  state.batchRows.push(emptyRow());
  return state.batchRows.length - 1;
}

function populateBatchRow(example) {
  const rowIndex = nextAvailableBatchRowIndex();
  const nextRow = emptyRow();
  GRID_COLUMNS.forEach((col) => {
    if (example[col.key] !== undefined) {
      nextRow[col.key] = String(example[col.key]);
    }
  });
  state.batchRows[rowIndex] = nextRow;
  renderGrid({ row: rowIndex, col: 0 });
}

function applyInputExample(exampleId, mode) {
  const example = INPUT_EXAMPLES[exampleId];
  if (!example) return;
  if (mode === "batch") {
    populateBatchRow(example);
    return;
  }
  populateSingleForm(example);
}

function renderQueue() {
  const count = state.queue.length;
  elements.fusionQueue.classList.toggle("hidden", count === 0);
  elements.queueCount.textContent = `${count} input${count === 1 ? "" : "s"} queued`;
  elements.queueList.replaceChildren();
  state.queue.forEach((item, i) => {
    const meta = [
      item.tumor_type || null,
      (item.five_exon !== undefined || item.three_exon !== undefined) ? "exon" : null,
      (item.five_genomic || item.three_genomic) ? "genomic" : null,
      (item.five_transcript || item.three_transcript) ? "transcript" : null,
    ].filter(Boolean);
    const li = document.createElement("li");
    li.className = "queue-item";
    li.innerHTML = `
      <span class="queue-fusion">${escapeHtml(item.fusion)}</span>
      ${meta.length ? `<span class="queue-meta">${escapeHtml(meta.join(" · "))}</span>` : ""}
      <button class="queue-remove" type="button" aria-label="Remove">×</button>
    `;
    li.querySelector(".queue-remove").addEventListener("click", () => removeFromQueue(i));
    elements.queueList.appendChild(li);
  });
}

// ---------------------------------------------------------------------------
// Batch spreadsheet grid
// ---------------------------------------------------------------------------

function renderGrid(focusAfter = null) {
  const focused = focusAfter ? null : document.activeElement;
  const focusRow = focusAfter ? String(focusAfter.row) : focused?.dataset?.row;
  const focusCol = focusAfter ? String(focusAfter.col) : focused?.dataset?.col;

  elements.batchGridBody.innerHTML = state.batchRows.map((row, rIdx) => `
    <tr>
      <td class="grid-rn">${rIdx + 1}</td>
      ${GRID_COLUMNS.map((col, cIdx) => `
        <td class="grid-cell${col.required ? " grid-cell-required" : ""}">
          <input
            type="${col.type}"
            value="${escapeAttr(row[col.key])}"
            data-row="${rIdx}"
            data-col="${cIdx}"
            data-key="${col.key}"
            ${col.type === "number" ? 'min="1"' : ""}
            placeholder="${col.required ? col.label : ""}"
          />
        </td>
      `).join("")}
      <td class="grid-del-cell">
        <button class="grid-del-btn" data-row="${rIdx}" type="button" aria-label="Remove row">×</button>
      </td>
    </tr>
  `).join("");

  if (focusRow !== undefined && focusCol !== undefined) {
    const target = elements.batchGridBody.querySelector(
      `[data-row="${focusRow}"][data-col="${focusCol}"]`
    );
    if (target) target.focus();
  }

  updateBatchHint();
}

function updateBatchHint() {
  const filled = state.batchRows.filter(r => r.fusion.trim()).length;
  elements.batchHint.textContent = filled
    ? `${filled} input${filled === 1 ? "" : "s"} ready.`
    : "";
}

function handleGridInput(event) {
  const { row, key } = event.target.dataset;
  if (row === undefined || key === undefined) return;
  state.batchRows[parseInt(row, 10)][key] = event.target.value;
  updateBatchHint();
}

function handleGridKeydown(event) {
  const { row, col } = event.target.dataset;
  if (row === undefined) return;
  const rIdx = parseInt(row, 10);
  const cIdx = parseInt(col, 10);

  if (event.key === "Enter") {
    event.preventDefault();
    const nextRow = rIdx + 1;
    if (nextRow >= state.batchRows.length) {
      state.batchRows.push(emptyRow());
      renderGrid({ row: nextRow, col: cIdx });
    } else {
      const target = elements.batchGridBody.querySelector(
        `[data-row="${nextRow}"][data-col="${cIdx}"]`
      );
      if (target) target.focus();
    }
    return;
  }

  if (event.key === "ArrowDown") {
    event.preventDefault();
    const target = elements.batchGridBody.querySelector(
      `[data-row="${rIdx + 1}"][data-col="${cIdx}"]`
    );
    if (target) target.focus();
    return;
  }

  if (event.key === "ArrowUp") {
    event.preventDefault();
    const target = elements.batchGridBody.querySelector(
      `[data-row="${rIdx - 1}"][data-col="${cIdx}"]`
    );
    if (target) target.focus();
  }
}

function handleGridPaste(event) {
  const text = (event.clipboardData || window.clipboardData).getData("text");
  if (!text) return;

  const lines = text.split(/\r?\n/).filter(Boolean);
  if (!lines.length) return;

  const hasTabs = lines[0].includes("\t");
  const isMultiCell = hasTabs || lines.length > 1;
  if (!isMultiCell) return; // let single-cell paste happen normally

  event.preventDefault();

  const sep = hasTabs ? "\t" : ",";
  const firstLineParts = lines[0].split(sep).map(v => v.trim().toLowerCase());

  // Detect header row: any part matches a known column key
  const isHeader = firstLineParts.some(v => GRID_COLUMNS.some(c => c.key === v));

  let colMap;   // paste-column index → GRID_COLUMNS key (or null)
  let dataFrom; // first line index of actual data

  if (isHeader) {
    colMap = firstLineParts.map(v => {
      const col = GRID_COLUMNS.find(c => c.key === v);
      return col ? col.key : null;
    });
    dataFrom = 1;
  } else {
    const focused = event.target;
    const startCol = focused?.dataset?.col !== undefined
      ? parseInt(focused.dataset.col, 10)
      : 0;
    colMap = GRID_COLUMNS.slice(startCol).map(c => c.key);
    dataFrom = 0;
  }

  const focused = event.target;
  const startRow = focused?.dataset?.row !== undefined
    ? parseInt(focused.dataset.row, 10)
    : 0;

  const dataLines = lines.slice(dataFrom);
  while (state.batchRows.length < startRow + dataLines.length) {
    state.batchRows.push(emptyRow());
  }

  dataLines.forEach((line, lineIdx) => {
    const cols = line.split(sep);
    const rowIdx = startRow + lineIdx;
    colMap.forEach((key, cIdx) => {
      if (!key) return;
      state.batchRows[rowIdx][key] = (cols[cIdx] || "").trim();
    });
  });

  renderGrid({ row: startRow, col: 0 });
}

function handleGridClick(event) {
  if (!event.target.classList.contains("grid-del-btn")) return;
  const rIdx = parseInt(event.target.dataset.row, 10);
  if (state.batchRows.length <= 1) {
    state.batchRows[0] = emptyRow();
    renderGrid();
    return;
  }
  state.batchRows.splice(rIdx, 1);
  renderGrid();
}

// A cell counts as a match for a GRID_COLUMNS entry if it equals that
// column's machine key (e.g. "tumor_type") OR its on-screen label (e.g.
// "Tumor Type"), letter/digit comparison only — so "5' Exon", "5′ Exon", and
// "5 Exon" all match "5′ Exon" the same way.
function normalizeHeaderCell(value) {
  return String(value || "").trim().toLowerCase().replace(/[^a-z0-9]/g, "");
}

const HEADER_ALIASES = new Map();
GRID_COLUMNS.forEach((col) => {
  HEADER_ALIASES.set(normalizeHeaderCell(col.key), col.key);
  HEADER_ALIASES.set(normalizeHeaderCell(col.label), col.key);
});

// Real gene/fusion identifiers (ALK, EML4::ALK, HLA-A, ...) never contain
// whitespace and are never this long. A parsed value that fails this is
// almost certainly not one — most likely an unrecognized header cell that
// fell through to positional parsing (see parseBatchFileText), or a wrong
// file (binary, wrong delimiter) landing in this column. Caught here so it
// doesn't get silently queued as a "gene" to annotate.
const PLAUSIBLE_FUSION_PATTERN = /^\S{1,120}$/;

// Parses uploaded TSV/CSV file text into grid rows. Tab-delimited when the
// first line contains a tab, else comma. A header row is recognized when at
// least one of its cells matches a known column (see HEADER_ALIASES); its
// unrecognized cells are reported back as ignoredColumns so a superset of
// fields degrades to "we only used the ones we needed" instead of silent
// misalignment. With no recognized header, columns are read positionally in
// the same order as the visible grid — the same fallback handleGridPaste
// uses, so a genuinely headerless file still loads.
function parseBatchFileText(text) {
  const lines = text.split(/\r?\n/).filter((line) => line.trim().length);
  if (!lines.length) {
    return { rows: [], headerDetected: false, ignoredColumns: [], missingRequiredColumn: false };
  }

  const hasTabs = lines[0].includes("\t");
  const sep = hasTabs ? "\t" : ",";
  const firstLineCells = lines[0].split(sep).map((v) => v.trim());
  const firstLineKeys = firstLineCells.map((v) => HEADER_ALIASES.get(normalizeHeaderCell(v)) || null);
  const headerDetected = firstLineKeys.some(Boolean);

  let colMap;
  let dataFrom;
  let ignoredColumns = [];
  if (headerDetected) {
    colMap = firstLineKeys;
    ignoredColumns = firstLineCells.filter((_, cIdx) => !firstLineKeys[cIdx]);
    dataFrom = 1;
  } else {
    colMap = GRID_COLUMNS.map((c) => c.key);
    dataFrom = 0;
  }

  const requiredKey = GRID_COLUMNS.find((c) => c.required).key;
  const missingRequiredColumn = headerDetected && !colMap.includes(requiredKey);

  const rows = lines.slice(dataFrom).map((line) => {
    const cols = line.split(sep);
    const row = emptyRow();
    colMap.forEach((key, cIdx) => {
      if (!key) return;
      row[key] = (cols[cIdx] || "").trim();
    });
    if (row.fusion && !PLAUSIBLE_FUSION_PATTERN.test(row.fusion)) row.fusion = "";
    return row;
  });

  return { rows, headerDetected, ignoredColumns, missingRequiredColumn };
}

function handleBatchFileUpload(event) {
  const file = event.target.files?.[0];
  event.target.value = ""; // allow re-selecting the same file later
  if (!file) return;

  const reader = new FileReader();
  reader.onload = () => {
    const { rows, headerDetected, ignoredColumns, missingRequiredColumn } =
      parseBatchFileText(String(reader.result || ""));
    const requiredLabel = GRID_COLUMNS.find((c) => c.required).label;

    if (missingRequiredColumn) {
      elements.batchHint.textContent =
        `${file.name}: no "${requiredLabel}" column found in the header — nothing loaded. ` +
        `Rename that column to "${requiredLabel}" (or "fusion") and re-upload.`;
      return;
    }

    const withFusion = rows.filter((row) => row.fusion.trim());
    if (!withFusion.length) {
      elements.batchHint.textContent = headerDetected
        ? `${file.name}: header recognized, but no row had a "${requiredLabel}" value.`
        : `No valid rows found in ${file.name}. If your columns aren't in the form's ` +
          `default order, add a header row naming them (e.g. "fusion, tumor_type").`;
      return;
    }

    state.batchRows = rows;
    renderGrid();

    const notes = [`Loaded ${withFusion.length} input${withFusion.length === 1 ? "" : "s"} from ${file.name}.`];
    if (!headerDetected) {
      notes.push(`No header row recognized — columns were read positionally, matching the grid's column order.`);
    }
    if (ignoredColumns.length) {
      notes.push(`Ignored unrecognized column${ignoredColumns.length === 1 ? "" : "s"}: ${ignoredColumns.join(", ")}.`);
    }
    const droppedCount = rows.length - withFusion.length;
    if (droppedCount > 0) {
      notes.push(`Skipped ${droppedCount} row${droppedCount === 1 ? "" : "s"} missing a valid "${requiredLabel}" value.`);
    }
    elements.batchHint.textContent = notes.join(" ");
  };
  reader.onerror = () => {
    elements.batchHint.textContent = `Could not read ${file.name}.`;
  };
  reader.readAsText(file);
}

function getGridData() {
  return state.batchRows
    .map(row => {
      const obj = {};
      GRID_COLUMNS.forEach(col => {
        const val = (row[col.key] || "").trim();
        if (!val) return;
        if (col.type === "number") {
          const n = parseInt(val, 10);
          if (!isNaN(n)) obj[col.key] = n;
        } else {
          obj[col.key] = val;
        }
      });
      return obj;
    })
    .filter(obj => Boolean(obj.fusion));
}

// ---------------------------------------------------------------------------
// Unified input parsing
// ---------------------------------------------------------------------------

function parseInputs() {
  if (state.inputMode === "batch") {
    return getGridData();
  }
  const pendingItem = buildSingleItem();
  if (pendingItem) {
    state.queue.push(pendingItem);
    clearSingleForm();
    renderQueue();
  }
  return [...state.queue];
}

// ---------------------------------------------------------------------------
// UI state helpers
// ---------------------------------------------------------------------------

function setMessage(message, type = "info") {
  elements.messageBox.textContent = message;
  elements.messageBox.className = `status-box ${type}`;
}

function clearMessage() {
  elements.messageBox.textContent = "";
  elements.messageBox.className = "status-box hidden";
}

function setRunning(isRunning) {
  state.isRunning = isRunning;
  elements.runButton.textContent = isRunning ? "Running..." : "Run";
  elements.runButton.disabled = isRunning;
  syncRerunControls();
  updateExportState();
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// Export locks, one predicate per export kind; updateExportState consults
// them on every call, so no caller (tab switch, format change, polling
// render) can unlock an export mid-job.
// An annotation run/rerun locks every export (as before GFO).
function annotationRunPending() {
  return Boolean(state.isRunning);
}

// A background fusion-evidence job, single-fusion re-run or retry locks only
// the fusion-evidence CSV/JSON export on the Fusion evidence tab, whose data
// is partial while it runs. Gene CSV/JSON/PDF are never locked by it, so a
// stalled job cannot block them.
function fusionEvidenceExportPending() {
  return state.fusionEvidenceStatus === "running";
}

// The file an annotation-result export of `format` would write right now:
// "fusion-csv" | "fusion-json" | "gene-csv" | "gene-json" | "gene-pdf" | null.
// The ONE rule shared by updateExportState (the lock) and exportSelectedFormat
// / exportCsv (the download), so the lock always applies to the file written.
// On the Fusion evidence tab with fusion rows, CSV writes fusion_evidence.csv
// and JSON the whole result with its fusion evidence; otherwise CSV/JSON/PDF
// are the gene exports, which need gene annotations.
function exportTarget(rawFormat) {
  // The format <select> always holds csv/json/pdf; anything else is read as
  // its default first option, JSON (as the lock treated it before).
  const format = ["csv", "json", "pdf"].includes(rawFormat) ? rawFormat : "json";
  const result = shownResult();
  if (!result) return null;
  const hasFusionRows = Boolean(result.fusion_evidence?.length);
  const hasGenes = Boolean(result.annotations?.length);
  const fusionTab = state.resultsViewMode === "fusion" && hasFusionRows;
  if (format === "csv") return fusionTab ? "fusion-csv" : hasGenes ? "gene-csv" : null;
  if (format === "json") return fusionTab ? "fusion-json" : hasGenes ? "gene-json" : null;
  return hasGenes ? "gene-pdf" : null;
}

function exportTargetLocked(target) {
  if (annotationRunPending()) return true;
  return String(target).startsWith("fusion-") && fusionEvidenceExportPending();
}

function updateExportState({ annotationExportDisabled = false } = {}) {
  const isBenchmark = state.currentView === "benchmark";
  const target = exportTarget(elements.exportFormat.value);
  const hasBenchmarkExport = Boolean(state.currentBenchmark);
  const csvOption = elements.exportFormat.querySelector('option[value="csv"]');

  csvOption.disabled = isBenchmark;
  if (isBenchmark && elements.exportFormat.value === "csv") {
    elements.exportFormat.value = "json";
  }

  elements.exportButton.disabled = isBenchmark
    ? !hasBenchmarkExport
    : annotationExportDisabled === true || !target || exportTargetLocked(target);
}

function renderLoadingState(message) {
  const wrap = document.createElement("div");
  wrap.className = "inline-loading";
  wrap.setAttribute("role", "status");

  const spinner = document.createElement("span");
  spinner.className = "inline-spinner";
  spinner.setAttribute("aria-hidden", "true");
  wrap.appendChild(spinner);

  const text = document.createElement("span");
  text.textContent = message;
  wrap.appendChild(text);

  return wrap;
}

function setBenchmarkRunning(isRunning) {
  state.isBenchmarkRunning = isRunning;
  elements.runBenchmarkButton.textContent = isRunning ? "Running..." : "Run Benchmark";
  elements.runBenchmarkButton.disabled = isRunning;
}

// ---------------------------------------------------------------------------
// Annotation run
// ---------------------------------------------------------------------------

async function runAnnotation() {
  const annotationInputs = parseInputs();
  if (!annotationInputs.length) {
    setMessage(
      state.inputMode === "single"
        ? "Add at least one gene or fusion to the queue before running."
        : "Enter at least one gene or fusion in the Gene/Fusion column before running.",
      "error"
    );
    return;
  }

  invalidateFusionEvidenceJobs();
  invalidateEnrichments();
  invalidateAnnotationRetryJobs();
  resetFusionEvidenceSections();
  resetGeneIndexFilters();
  state.currentRunInputs = annotationInputs.map((item) => ({ ...item }));

  // Collapse the expanded batch sidebar so results have room
  document.body.classList.remove("batch-active");

  annotationInputs.forEach((item) => {
    if (item.fusion) state.lastInputsByFusion[item.fusion] = item;
  });

  setRunning(true);
  updateExportState({ annotationExportDisabled: true });
  clearMessage();
  setMessage(`Submitting ${annotationInputs.length} input${annotationInputs.length === 1 ? "" : "s"} for annotation...`, "info");

  try {
    const localBackend = elements.annotateLocalBackend.value || undefined;
    const body = { fusions: annotationInputs, mode: elements.annotateMode.value || "full" };
    if (localBackend) body.local_backend = localBackend;
    if (elements.skipLiteratureOncokb.checked) {
      body.skip_literature_for_oncokb = true;
    }
    const response = await fetch("/v1/annotate/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });

    if (!response.ok) {
      let detail = response.statusText;
      const text = await response.text();
      try {
        const payload = JSON.parse(text);
        detail = payload.detail || detail;
      } catch {
        detail = text || detail;
      }
      throw new Error(detail || "Request failed");
    }

    const job = await response.json();
    // The opened saved run stays rerunnable until this run replaces it.
    await pollAnnotationJob(job.status_url, { onFirstStatus: () => { state.openedRunId = null; } });
    // This page started the run, so the signed-in user owns it.
    state.canModifyRun = true;
    startFusionEvidenceJob(annotationInputs, state.currentResult?.run_id).catch((error) => {
      state.fusionEvidenceStatus = "failed";
      setMessage(formatRunError(error.message), "error");
      if (state.currentResult) renderAnnotationResult(state.currentResult);
    });
    setMessage("Annotation complete. Review fields before exporting.", "info");
  } catch (error) {
    setMessage(formatRunError(error.message), "error");
  } finally {
    setRunning(false);
  }
}

// `onFirstStatus` runs just before the job's first status replaces the run on
// screen; until then that run stays as it is.
async function pollAnnotationJob(statusUrl, { onFirstStatus = () => {} } = {}) {
  let firstStatus = true;
  while (true) {
    const response = await fetch(statusUrl);
    if (!response.ok) {
      throw new Error(response.statusText || "Unable to load annotation job status");
    }
    const status = await response.json();
    if (status.status === "failed") {
      throw new Error(status.error || "Annotation job failed");
    }
    // Progress renders carry the job_id as run_id; the completed result has
    // the real run_id. Adopt it as the same OpenEvidence run before the
    // completed result is first rendered, so its timed-out/failed keys stay.
    if (status.result?.run_id) {
      adoptOpenEvidenceRunId(status.job_id, status.result.run_id);
      adoptRunId(status.job_id, status.result.run_id);
    }

    // Until now the previous run was still on screen and could be expanded.
    if (firstStatus) {
      invalidateEnrichments();
      onFirstStatus();
    }
    firstStatus = false;
    const partial = reconcileAnnotationResult(state.currentResult, status.result || {
      run_id: status.job_id,
      timestamp: "",
      fusions_processed: status.fusions_processed,
      genes_annotated: status.genes_total || status.genes_completed,
      annotations: status.annotations || [],
      // Completed genes' tumor context, so enrichment started mid-run gets the
      // right tumor-scoped curator override.
      annotation_tumor_types: status.annotation_tumor_types || {},
      fusion_evidence: state.currentResult?.fusion_evidence || [],
      timings_ms: status.timings_ms || {},
    });
    state.currentResult = partial;
    renderAnnotationResult(partial);
    updateExportState({ annotationExportDisabled: status.status !== "complete" });
    elements.shareRun.disabled = status.status !== "complete";

    if (status.status === "complete") {
      // A save/revert made while this job ran must survive its final result.
      state.currentResult = reconcileAnnotationResult(state.currentResult, status.result);
      renderAnnotationResult(state.currentResult);
      return state.currentResult;
    }

    const total = status.genes_total || "?";
    setMessage(`Annotation running: ${status.genes_completed}/${total} genes complete.`, "info");
    await sleep(1500);
  }
}

function isFusionInputValue(value) {
  return /::|--|\//.test(String(value || ""));
}

function fusionEvidenceInputs(inputs) {
  const seen = new Set();
  const fusionInputs = [];
  (inputs || []).forEach((item) => {
    if (!item?.fusion || !isFusionInputValue(item.fusion)) return;
    const tumorType = String(item.tumor_type || "").trim().toLowerCase();
    const key = `${item.fusion}||${tumorType}`;
    if (seen.has(key)) return;
    seen.add(key);
    fusionInputs.push(item);
  });
  return fusionInputs;
}

// Drops every in-flight fusion-evidence job (initial or retry). A tab left
// "running" by a dropped job is reset, so a new run never shows a stuck
// "Fusion evidence (0...)".
function invalidateFusionEvidenceJobs() {
  state.fusionEvidenceGeneration += 1;
  state.rerunningFusionEvidenceKey = null;
  state.fusionEvidenceRerunError = null;
  if (state.fusionEvidenceStatus === "running") state.fusionEvidenceStatus = null;
}

// Starts a fusion-evidence job's lifetime: older jobs become stale, and this
// one goes stale as soon as another starts or a different run is shown.
function claimFusionEvidenceJob(runId) {
  invalidateFusionEvidenceJobs();
  return { generation: state.fusionEvidenceGeneration, runId: runId || null };
}

// A background job for one run is stale once a newer job of its kind started
// (`generation` moved on) or a different run is shown.
function runJobIsStale(token, generation) {
  return (
    token.generation !== generation ||
    (token.runId !== null && state.currentResult?.run_id !== token.runId)
  );
}

function fusionEvidenceJobIsStale(token) {
  return runJobIsStale(token, state.fusionEvidenceGeneration);
}

function fusionEvidenceKey(item) {
  const submission = item?.input || item?.fusion || "";
  const tumorType = String(item?.tumor_type || "").trim().toLowerCase().replace(/\s+/g, " ");
  return `${submission}||${tumorType}`;
}

// A complete lookup: neither failed nor partial.
function fusionEvidenceSucceeded(item) {
  return item.retrieval_status !== "failed" && !item.partial;
}

// Same rule as the server's _merge_fusion_evidence: a failed or partial
// lookup never replaces an item that succeeded.
function mergeFusionEvidence(existing, incoming) {
  const replacements = new Map((incoming || []).map((item) => [fusionEvidenceKey(item), item]));
  const merged = [];
  const replaced = new Set();
  (existing || []).forEach((item) => {
    const key = fusionEvidenceKey(item);
    if (replacements.has(key)) {
      const next = replacements.get(key);
      merged.push(fusionEvidenceSucceeded(item) && !fusionEvidenceSucceeded(next) ? item : next);
      replaced.add(key);
    } else {
      merged.push(item);
    }
  });
  replacements.forEach((item, key) => {
    if (!replaced.has(key)) {
      merged.push(item);
      replaced.add(key);
    }
  });
  return merged;
}

function retryableFusionEvidence(items) {
  return (items || []).filter((item) => item.retrieval_status === "failed");
}

// Re-runs one card's fusion with force_refresh through the same job + merge
// path as retryFailedFusionEvidence. Only one fusion-evidence job runs at a
// time (every retry/re-run control is disabled while one is running), so a
// section retry and a single re-run can never overwrite each other.
async function rerunFusionEvidence(item) {
  if (!state.currentResult || !state.canModifyRun || state.fusionEvidenceStatus === "running") return;
  const key = fusionEvidenceKey(item);
  const token = claimFusionEvidenceJob(state.currentResult.run_id);
  state.rerunningFusionEvidenceKey = key;
  state.fusionEvidenceStatus = "running";
  uiTrack().event({
    type: "action", state: "retry", surface: "fusion_evidence", section: "fusion_card",
    subject_kind: "fusion", subject_id: item.fusion, tumor_type_given: Boolean(item.tumor_type),
  });
  renderAnnotationResult(state.currentResult);

  try {
    const response = await fetch("/v1/fusion-evidence/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        fusions: [{ fusion: item.input || item.fusion, tumor_type: item.tumor_type || undefined }],
        mode: elements.annotateMode.value || "full",
        run_id: state.currentResult.run_id || null,
        force_refresh: true,
      }),
    });
    if (fusionEvidenceJobIsStale(token)) return;
    if (!response.ok) {
      const body = await response.text();
      let detail = body || response.statusText;
      try { detail = JSON.parse(body).detail || detail; } catch { /* Plain-text error. */ }
      throw new Error(detail || "Fusion evidence re-run failed");
    }
    const job = await response.json();
    if (fusionEvidenceJobIsStale(token)) return;
    const evidence = await pollRetriedFusionEvidenceJob(job.status_url, token);
    if (evidence === null) return;
    // A complete job can still carry a failed or partial lookup for this
    // fusion. The merge keeps a card that had succeeded; a failed/partial
    // card may be replaced (failed by failed, failed or partial by partial).
    const rerun = evidence.find((entry) => fusionEvidenceKey(entry) === key);
    if (!rerun) throw new Error("The re-run returned no evidence for this fusion.");
    const previous = (state.currentResult.fusion_evidence || []).find((entry) => fusionEvidenceKey(entry) === key);
    state.currentResult = {
      ...state.currentResult,
      fusion_evidence: mergeFusionEvidence(state.currentResult.fusion_evidence || [], evidence),
    };
    state.fusionEvidenceStatus = "complete";
    state.rerunningFusionEvidenceKey = null;
    const keptPrevious = Boolean(previous) && fusionEvidenceSucceeded(previous) && !fusionEvidenceSucceeded(rerun);
    if (rerun.retrieval_status === "failed" || keptPrevious) {
      const reason = rerun.retrieval_status === "failed"
        ? rerun.interpretation || "PubMed lookup failed."
        : "PubMed lookup was incomplete (partial result).";
      state.fusionEvidenceRerunError = { key, runId: token.runId, message: `Re-run failed: ${reason}` };
      renderAnnotationResult(state.currentResult);
      clearMessage();
      return;
    }
    renderAnnotationResult(state.currentResult);
    setMessage(rerun.partial
      ? `Fusion evidence re-run for ${item.fusion} returned a partial lookup.`
      : `Fusion evidence re-run complete for ${item.fusion}.`, "info");
  } catch (error) {
    if (fusionEvidenceJobIsStale(token)) return;
    // Leave the card exactly as it was; the error is shown inline on it.
    state.fusionEvidenceStatus = "complete";
    state.rerunningFusionEvidenceKey = null;
    state.fusionEvidenceRerunError = {
      key, runId: token.runId, message: `Re-run failed: ${formatRunError(error.message)}`,
    };
    renderAnnotationResult(state.currentResult);
    clearMessage();
  }
}

async function retryFailedFusionEvidence() {
  if (!state.currentResult || !state.canModifyRun || state.fusionEvidenceStatus === "running") return;
  const failed = retryableFusionEvidence(state.currentResult.fusion_evidence);
  if (!failed.length) return;

  // Re-submit the same submitted fusion spelling (which can differ from the
  // resolved symbol) and tumor type that failed originally.
  const fusions = failed.map((item) => ({
    fusion: item.input || item.fusion,
    tumor_type: item.tumor_type || undefined,
  }));

  const token = claimFusionEvidenceJob(state.currentResult.run_id);
  state.fusionEvidenceStatus = "running";
  renderAnnotationResult(state.currentResult);

  try {
    const response = await fetch("/v1/fusion-evidence/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        fusions,
        mode: elements.annotateMode.value || "full",
        run_id: state.currentResult.run_id || null,
      }),
    });
    if (fusionEvidenceJobIsStale(token)) return;
    if (!response.ok) {
      let detail = response.statusText;
      const text = await response.text();
      try {
        const payload = JSON.parse(text);
        detail = payload.detail || detail;
      } catch {
        detail = text || detail;
      }
      throw new Error(detail || "Fusion evidence retry failed");
    }

    const job = await response.json();
    const retried = await pollRetriedFusionEvidenceJob(job.status_url, token);
    // Another run is shown (or another evidence job started): drop it.
    if (retried === null) return;
    // Apply only the fully completed retry, so a late poll failure can never
    // leave the viewer looking at a half-updated list.
    state.currentResult = {
      ...state.currentResult,
      fusion_evidence: mergeFusionEvidence(
        state.currentResult.fusion_evidence || [],
        retried,
      ),
    };
    state.fusionEvidenceStatus = "complete";
    renderAnnotationResult(state.currentResult);
    setMessage("Fusion evidence retry complete.", "info");
  } catch (error) {
    if (fusionEvidenceJobIsStale(token)) return;
    // Keep the original items exactly as they were: retry results are staged
    // until the job completes.
    state.fusionEvidenceStatus = "complete";
    renderAnnotationResult(state.currentResult);
    setMessage(formatRunError(error.message), "error");
  }
}

// Resolves to the retried evidence, or null once `token` is stale.
async function pollRetriedFusionEvidenceJob(statusUrl, token) {
  const stale = () => fusionEvidenceJobIsStale(token);
  let staged = [];
  while (true) {
    if (stale()) return null;
    const response = await fetch(statusUrl);
    if (stale()) return null;
    if (!response.ok) {
      throw new Error(response.statusText || "Unable to load fusion evidence job status");
    }
    const status = await response.json();
    if (stale()) return null;
    if (status.status === "failed") {
      throw new Error(status.error || "Fusion evidence job failed");
    }

    staged = status.fusion_evidence || staged;

    if (status.status === "complete") {
      return staged;
    }

    const total = status.fusions_total || "?";
    setMessage(`Retrying fusion evidence: ${status.fusions_completed}/${total} fusions complete.`, "info");
    await sleep(1500);
  }
}

// ---------------------------------------------------------------------------
// Failed-annotation / no-result retries
// ---------------------------------------------------------------------------

const TRANSIENT_ANNOTATION_ERROR_MARKERS = [
  "please retry",
  "try again",
  "synthesis error",
  "timed out",
  "timeout",
  "temporarily",
  "rate limit",
  "connection",
  "service unavailable",
  "lookup failed",
];
const DETERMINISTIC_ANNOTATION_ERROR_MARKERS = [
  "not a valid",
  "belongs to",
  "has no human",
  "is not a gene symbol",
  "unresolvable gene symbol",
  "correct the gene",
  "unannotated locus",
  "not supported",
];

function isTransientAnnotationError(message) {
  const text = String(message || "").trim().toLowerCase();
  if (!text) return false;
  if (TRANSIENT_ANNOTATION_ERROR_MARKERS.some((marker) => text.includes(marker))) return true;
  return !DETERMINISTIC_ANNOTATION_ERROR_MARKERS.some((marker) => text.includes(marker));
}

// Error rows the server can plausibly fix on a retry. Deterministic rejections
// (bad accession, mismatched transcript) are deliberately excluded.
function retryableErrorAnnotations(annotations) {
  return (annotations || []).filter(
    (annotation) => annotation.error && isTransientAnnotationError(annotation.error),
  );
}

// "No result" rows without an error are genes the pipeline could not ground.
// Re-check them with force_refresh, since a cached low-evidence result would
// just repeat itself.
// `annotations`: as shown (shownResult), so a gene whose last citation a learned
// retraction hid is included; the server strips it from the saved run too. Never
// a gene the server marks as not re-checkable (a curator's, even one whose
// curator left it no citations): the server would refuse it.
function recheckNoResultAnnotations(annotations) {
  return (annotations || []).filter((annotation) => isRetryEligible(annotation, "noresult") &&
    recheckAllowed(annotation));
}

// The server decides whether a gene may be re-checked at all: recheck_allowed is
// false where a curator owns its content (or that can't be ruled out), and it
// refuses such a re-check. A record from before that field was served is judged
// by the same rule: a curator's version is never re-checked.
function recheckAllowed(annotation) {
  if (annotation.recheck_allowed === false) return false;
  return annotation.recheck_allowed === true || !annotation.curated;
}

// Same normalization as the server's _normalized_retry_token.
function normalizedRetryToken(value) {
  return String(value || "").trim().toUpperCase().split(/\s+/).filter(Boolean).join(" ");
}

// The gene plus the submitted spellings it was resolved from, so a row stored
// under its raw input (an Ensembl ID whose lookup failed) is matched by the
// retried row for the symbol it resolves to.
function annotationMatchKeys(annotation) {
  const keys = new Set([normalizedRetryToken(annotation?.gene)]);
  (annotation?.resolved_inputs || []).forEach((resolution) => {
    keys.add(normalizedRetryToken(resolution.input));
  });
  keys.delete("");
  return keys;
}

// The tumor type a gene was annotated under: like the pipeline, the first
// non-empty tumor type, in submission order, among inputs naming the gene
// (as a gene, as a fusion partner, or by the spelling it was resolved from).
function retryTumorTypeFor(annotation, runInputs) {
  const keys = annotationMatchKeys(annotation);
  for (const item of runInputs || []) {
    const tumorType = String(item?.tumor_type || "").trim();
    if (!tumorType) continue;
    const spellings = [item.fusion, ...splitFusionGenes(String(item.fusion || ""))];
    if (spellings.some((spelling) => keys.has(normalizedRetryToken(spelling)))) return tumorType;
  }
  return null;
}

// A retry works on genes, never submissions: each selected row is sent as its
// own plain gene input, so a fusion's other partner (already good, or
// rejected permanently) is never re-annotated.
function retryInputsForAnnotations(annotations, runInputs) {
  const inputs = [];
  const seen = new Set();
  (annotations || []).forEach((annotation) => {
    const key = normalizedRetryToken(annotation.gene);
    if (!key || seen.has(key)) return;
    seen.add(key);
    const tumorType = retryTumorTypeFor(annotation, runInputs);
    inputs.push(tumorType ? { fusion: annotation.gene, tumor_type: tumorType } : { fusion: annotation.gene });
  });
  return inputs;
}

// How good an annotation is: an error < no result < a grounded result.
function annotationRank(annotation) {
  if (annotation?.error) return 0;
  if (annotation?.insufficient_evidence) return 1;
  return 2;
}

function isRetryEligible(annotation, kind) {
  return kind === "noresult"
    ? Boolean(annotation.insufficient_evidence && !annotation.error)
    : Boolean(annotation.error && isTransientAnnotationError(annotation.error));
}

// Mirrors the server's _merge_retried_annotations: only rows for the retried
// genes (`targets`) that are still eligible are written, and only by a result
// at least as good. Rows for any other gene are never touched, and results
// for genes the retry wasn't asked for are dropped, never appended.
// A row whose input never resolved to a gene (its `gene` is the raw
// submission) takes its first resolution; see the server's
// _row_has_gene_identity.
function rowHasGeneIdentity(row) {
  return !String(row?.error || "").toLowerCase().startsWith("unresolvable gene symbol");
}

// `mismatches` collects { rowGene, message } for target rows left unchanged:
// the retried input now resolves to a different gene, to none, or no usable
// result came back for it. Rows are judged as shown in `run`, the server's as
// stored without their retracted papers.
function mergeRetriedAnnotations(existing, incoming, targets, kind, mismatches = [], run = currentRunKey()) {
  const eligible = (row) => isRetryEligible(shownAnnotation(row, run), kind);
  const merged = [...(existing || [])];
  const updated = new Set();
  (incoming || []).forEach((annotation) => {
    const blank = !normalizedRetryToken(annotation.gene);
    let keys = new Set([...annotationMatchKeys(annotation)].filter((key) => targets.has(key)));
    // A blank result that names no spelling: a one-gene retry's.
    if (blank && !keys.size && targets.size === 1) keys = new Set(targets);
    const matches = [];
    merged.forEach((row, index) => {
      if (keys.has(normalizedRetryToken(row.gene)) && eligible(row)) matches.push(index);
    });
    if (!matches.length) return;
    const [first, ...rest] = matches;
    const rowGene = merged[first].gene;
    if (blank) {
      // Never written anywhere, not even as an unresolved row's first resolution.
      const spelling = (annotation.resolved_inputs || [])
        .map((resolution) => resolution.input)
        .find((input) => targets.has(normalizedRetryToken(input))) || rowGene;
      mismatches.push({ rowGene, message: `${spelling} did not resolve to a gene; not updated` });
      return;
    }
    if (
      normalizedRetryToken(annotation.gene) !== normalizedRetryToken(rowGene) &&
      rowHasGeneIdentity(merged[first])
    ) {
      mismatches.push({
        rowGene,
        message: `${rowGene} now resolves to ${annotation.gene}, not ${rowGene}; ${rowGene} was not updated`,
      });
      return;
    }
    if (annotationRank(annotation) < annotationRank(shownAnnotation(merged[first], run))) return;
    const resolvedInputs = mergedResolvedInputs(merged[first], annotation);
    merged[first] = resolvedInputs.length
      ? { ...annotation, resolved_inputs: resolvedInputs }
      : annotation;
    updated.add(normalizedRetryToken(rowGene));
    rest.reverse().forEach((index) => {
      if (annotationRank(shownAnnotation(merged[index], run)) <= annotationRank(annotation)) merged.splice(index, 1);
    });
  });
  // Every target row still waiting for a result says why it wasn't updated,
  // whatever the job returned (or didn't) for it — as the server reports.
  const reported = new Set(mismatches.map(({ rowGene }) => normalizedRetryToken(rowGene)));
  merged.forEach((row) => {
    const key = normalizedRetryToken(row.gene);
    if (!targets.has(key) || updated.has(key) || reported.has(key) || !eligible(row)) return;
    mismatches.push({
      rowGene: row.gene,
      message: `${row.gene}: no usable result was returned; not updated`,
    });
    reported.add(key);
  });
  return merged;
}

// The stored row's submitted spellings plus the retry's, one per input (as
// the server's _merged_resolved_inputs keeps them).
function mergedResolvedInputs(storedRow, incoming) {
  const byInput = new Map();
  [...(storedRow?.resolved_inputs || []), ...(incoming?.resolved_inputs || [])].forEach((resolution) => {
    byInput.set(normalizedRetryToken(resolution.input), resolution);
  });
  return [...byInput.values()];
}

// Drops in-flight annotation retries when the displayed run changes; like
// invalidateFusionEvidenceJobs, a late status for the old run is ignored.
function invalidateAnnotationRetryJobs() {
  state.annotationRetryGeneration += 1;
  state.annotationRetryNotes = new Map();
  state.annotationRetryStatus = null;
  state.annotationRetryKind = null;
}

function claimAnnotationRetryJob(runId) {
  invalidateAnnotationRetryJobs();
  return { generation: state.annotationRetryGeneration, runId: runId || null };
}

function annotationRetryJobIsStale(token) {
  return runJobIsStale(token, state.annotationRetryGeneration);
}

async function retryFailedAnnotations(kind) {
  if (!state.currentResult || !state.canModifyRun || state.annotationRetryStatus === "running") return;
  const shown = shownResult().annotations || [];
  const targets = kind === "noresult"
    ? recheckNoResultAnnotations(shown)
    : retryableErrorAnnotations(shown);
  const inputs = retryInputsForAnnotations(targets, state.currentRunInputs);
  const runId = state.currentResult.run_id;
  if (!inputs.length || !runId) return;

  const token = claimAnnotationRetryJob(runId);
  state.annotationRetryStatus = "running";
  state.annotationRetryKind = kind;
  renderAnnotationResult(state.currentResult);

  try {
    const response = await fetch(`/v1/runs/${encodeURIComponent(runId)}/retry`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // A cached no-result annotation would just repeat itself.
      body: JSON.stringify({
        kind: kind === "noresult" ? "no_result" : "errors",
        inputs,
        force_refresh: kind === "noresult",
      }),
    });
    if (annotationRetryJobIsStale(token)) return;
    if (!response.ok) {
      let detail = response.statusText;
      const text = await response.text();
      try {
        const payload = JSON.parse(text);
        detail = payload.detail || detail;
      } catch {
        detail = text || detail;
      }
      throw new Error(detail || "Annotation retry failed");
    }

    const job = await response.json();
    const retried = await pollRetriedAnnotationsJob(job.status_url, token);
    // Another run is shown (or another retry started): drop it.
    if (retried === null) return;
    // Apply only the fully completed retry, matching what the server saved.
    const mismatches = [];
    const merged = mergeRetriedAnnotations(
      state.currentResult.annotations || [],
      retried.annotations,
      new Set(inputs.map((item) => normalizedRetryToken(item.fusion))),
      kind,
      mismatches,
    );
    // The server's per-input outcome wins; a mismatch only the page saw
    // still explains why its row didn't change.
    const notes = new Map();
    mismatches.forEach(({ rowGene, message }) => notes.set(normalizedRetryToken(rowGene), message));
    retried.outcomes.forEach((outcome) => {
      if (outcome?.row_gene && outcome.message) {
        notes.set(normalizedRetryToken(outcome.row_gene), outcome.message);
      }
    });
    state.annotationRetryNotes = notes;
    // A retried gene's pending enrichment is about the row it just replaced.
    const unchanged = new Set(merged);
    (state.currentResult.annotations || []).forEach((annotation) => {
      if (!unchanged.has(annotation)) state.enrichmentByGene.delete(annotation.gene);
    });
    state.currentResult = {
      ...state.currentResult,
      annotations: merged,
      genes_annotated: merged.length,
    };
    state.annotationRetryStatus = null;
    state.annotationRetryKind = null;
    renderAnnotationResult(state.currentResult);
    const done = kind === "noresult" ? "No-result genes re-checked." : "Failed annotations retried.";
    setMessage(
      notes.size
        ? `${done} ${notes.size} gene${notes.size === 1 ? " was" : "s were"} not updated; see the No result tab.`
        : done,
      "info",
    );
  } catch (error) {
    if (annotationRetryJobIsStale(token)) return;
    // Nothing is merged until the job completes, so the old rows stay put.
    state.annotationRetryStatus = null;
    state.annotationRetryKind = null;
    renderAnnotationResult(state.currentResult);
    setMessage(formatRunError(error.message), "error");
  }
}

// Resolves to { annotations, outcomes } for the completed retry, or null once
// `token` is stale.
async function pollRetriedAnnotationsJob(statusUrl, token) {
  const stale = () => annotationRetryJobIsStale(token);
  while (true) {
    if (stale()) return null;
    const response = await fetch(statusUrl);
    if (stale()) return null;
    if (!response.ok) {
      throw new Error(response.statusText || "Unable to load annotation retry status");
    }
    const status = await response.json();
    if (stale()) return null;
    if (status.status === "failed") {
      throw new Error(status.error || "Annotation retry failed");
    }
    if (status.status === "complete") {
      return {
        annotations: status.result?.annotations || status.annotations || [],
        outcomes: status.retry_outcomes || [],
      };
    }

    const total = status.genes_total || "?";
    setMessage(
      `Retrying annotations: ${status.genes_completed}/${total} genes complete.`,
      "info",
    );
    await sleep(1500);
  }
}

// Resolves to the job's evidence, or null when the job went stale (another
// run was shown or another evidence job started) — stale progress and
// failures are dropped, never written into or reported on the newer result.
async function startFusionEvidenceJob(
  inputs, runId, mode = elements.annotateMode.value || "full", forceRefresh = false,
) {
  const fusions = fusionEvidenceInputs(inputs);
  if (!fusions.length || !state.currentResult) return null;

  const token = claimFusionEvidenceJob(runId);
  try {
    return await runFusionEvidenceJob(fusions, runId, mode, forceRefresh, token);
  } catch (error) {
    if (fusionEvidenceJobIsStale(token)) return null;
    throw error;
  }
}

async function runFusionEvidenceJob(fusions, runId, mode, forceRefresh, token) {
  state.fusionEvidenceStatus = "running";
  state.currentResult = {
    ...state.currentResult,
    fusion_evidence: state.currentResult.fusion_evidence || [],
  };
  renderAnnotationResult(state.currentResult);

  const response = await fetch("/v1/fusion-evidence/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      fusions,
      mode,
      run_id: runId || null,
      force_refresh: forceRefresh === true,
    }),
  });
  if (fusionEvidenceJobIsStale(token)) return null;
  if (!response.ok) {
    const text = await response.text();
    throw new Error(text || response.statusText || "Fusion evidence job failed");
  }

  const job = await response.json();
  return pollFusionEvidenceJob(job.status_url, token);
}

async function pollFusionEvidenceJob(
  statusUrl, token = { generation: state.fusionEvidenceGeneration, runId: null },
) {
  const stale = () => fusionEvidenceJobIsStale(token);
  while (true) {
    if (stale()) return null;
    const response = await fetch(statusUrl);
    if (stale()) return null;
    if (!response.ok) {
      throw new Error(response.statusText || "Unable to load fusion evidence job status");
    }
    const status = await response.json();
    if (stale()) return null;
    if (status.status === "failed") {
      throw new Error(status.error || "Fusion evidence job failed");
    }

    state.currentResult = {
      ...state.currentResult,
      fusion_evidence: reconcileFusionEvidence(state.currentResult?.fusion_evidence, status.fusion_evidence),
    };
    renderAnnotationResult(state.currentResult);

    if (status.status === "complete") {
      state.fusionEvidenceStatus = "complete";
      renderAnnotationResult(state.currentResult);
      setMessage("Fusion evidence retrieval complete.", "info");
      return status.fusion_evidence || [];
    }

    const total = status.fusions_total || "?";
    setMessage(`Fusion evidence running: ${status.fusions_completed}/${total} fusions complete.`, "info");
    await sleep(1500);
  }
}

// Enrichment adds to genes already shown; it never adds a gene. `polled` is the
// curated version on screen when the response was asked for (shownCuratedVersion).
// Both inputs and the output are records as kept in state, never shownResult()'s.
// `retracted`: the response's retracted_pmids ({ gene: [pmid] }).
function mergeAnnotations(existing, enriched, polled = null, retracted = {}) {
  const byGene = new Map((existing || []).map((annotation) => [annotation.gene, annotation]));
  (enriched || []).forEach((annotation) => {
    const previous = byGene.get(annotation.gene);
    if (!previous) return;
    const reported = new Set((retracted[annotation.gene] || []).map(String));
    annotation = completeCuratedPaperFields(previous, annotation, reported);
    if (previous.external_assessment) {
      const subject = geneCurationSubject(annotation);
      byGene.set(annotation.gene, curationRevertConfirmed(subject, previous, annotation, polled)
        ? restoredPipelineRecord(subject, previous, annotation)
        : fillReusedVerdict(previous, annotation, reported));
      return;
    }
    const merged = keepReportedCuratedPapers(
      previous, keepExternalEvidence(previous, { ...previous, ...annotation }, annotation),
      reported);
    const subject = geneCurationSubject(annotation);
    // A response that doesn't carry the curator's version on screen, or a newer
    // one, only adds what it was asked for: the curated content stays.
    if (curationResponseIsBehind(subject, previous, annotation, polled)) {
      byGene.set(annotation.gene, withCuratedKeys(subject, previous, merged));
      return;
    }
    // A response computed before a curator save here must not undo it.
    byGene.set(annotation.gene, reconcileCuratedRecord(subject, previous, merged));
  });
  return Array.from(byGene.values()).sort((a, b) => a.gene.localeCompare(b.gene));
}

// A partial response must not erase a curated field. A null precedent is
// authoritative only when the server reports every previous paper retracted.
function completeCuratedPaperFields(previous, incoming, retracted) {
  if (!previous.curated || !incoming.curated ||
      (previous.curation_version || 0) !== (incoming.curation_version || 0)) return incoming;
  const completed = { ...incoming };
  (previous.curated_fields || []).forEach((section) => {
    const field = CURATED_PAPER_FIELDS[section];
    if (!field || incoming[field] != null) return;
    const pmids = previous.clinical_actionability?.pmids || [];
    const confirmedEmpty = field === "clinical_actionability" && incoming[field] === null &&
      pmids.length > 0 && pmids.every((pmid) => retracted.has(String(pmid)));
    if (!confirmedEmpty) completed[field] = previous[field];
  });
  return completed;
}

// A reused OncoTagger verdict only gains the lazy fields still missing here;
// nothing shown is replaced. Retracted papers are left out by shownResult(), and a
// confirmed curator revert is handled before this (see mergeAnnotations).
function fillReusedVerdict(previous, incoming, retracted = new Set()) {
  const filled = { ...previous };
  const curated = new Set([...(previous.curated_fields || []), ...(incoming.curated_fields || [])]);
  ["supporting_quotes", "evidence_cards", ...lazyAnnotationFields].forEach((field) => {
    if (curated.has(field)) return;
    const missing = Array.isArray(filled[field]) ? !filled[field].length : !hasFieldValue(filled, field);
    if (missing && incoming[field] !== undefined) filled[field] = incoming[field];
  });
  if (previous.curated && incoming.curated &&
      (previous.curation_version || 0) === (incoming.curation_version || 0)) {
    (previous.curated_fields || []).forEach((section) => {
      const field = CURATED_PAPER_FIELDS[section];
      if (field && field in incoming) filled[field] = incoming[field];
    });
    return keepReportedCuratedPapers(previous, filled, retracted);
  }
  return filled;
}

// Run identity. A job's progress renders carry its job_id as run_id until its
// completed result brings the real run_id: one run, whose retractions carry over.
// A rerun or a new submission is a new job, so a different run. A result without
// an id has no identity: nothing is remembered for it, and an enrichment response
// is filtered only with its own retractions (see mergeAnnotations).
function canonicalRunId(id) {
  return id ? state.runAliases.get(id) || id : null;
}

function runKey(result) {
  return canonicalRunId(result?.run_id);
}

function currentRunKey() {
  return runKey(state.currentResult);
}

function adoptRunId(jobId, runId) {
  if (!jobId || !runId || jobId === runId) return;
  state.runAliases.set(jobId, runId);
  const learned = state.retractionsByRun.get(jobId);
  state.retractionsByRun.delete(jobId);
  learned?.forEach((pmids, gene) => rememberRetractions(runId, { [gene]: [...pmids] }));
}

// Adds confirmed retractions ({ gene: [pmid] }) to those known for `run`, the run
// they were learned for. They are never forgotten, and never apply to another run.
// True when one of them is new.
function rememberRetractions(run, byGene) {
  const key = canonicalRunId(run);
  if (!key || !byGene) return false;
  if (!state.retractionsByRun.has(key)) state.retractionsByRun.set(key, new Map());
  const genes = state.retractionsByRun.get(key);
  let added = false;
  Object.entries(byGene).forEach(([gene, pmids]) => {
    const known = genes.get(gene) || new Set();
    if ((pmids || []).every((pmid) => known.has(pmid))) return;
    genes.set(gene, new Set([...known, ...pmids]));
    added = true;
  });
  if (added) state.retractionsVersion += 1;
  return added;
}

function knownRetractions(run, gene) {
  return state.retractionsByRun.get(canonicalRunId(run))?.get(gene) || new Set();
}

// state.currentResult keeps each run's records as received and merged: nothing in
// state is ever filtered, and merges and reconciliation only read those records.
// What is shown, exported or prefilled in the curation editor is derived here
// only: the records without the papers confirmed retracted for their own run.
// A view is the record itself when it lists none, and is cached, so the same
// record keeps the same view until a retraction is learned for its run.
const shownAnnotationViews = new WeakMap();
const shownResultViews = new WeakMap();

function shownAnnotation(annotation, run) {
  const retracted = knownRetractions(run, annotation?.gene);
  if (!annotation || !retracted.size) return annotation;
  const key = `${canonicalRunId(run)}|${[...retracted].sort().join(",")}`;
  const cached = shownAnnotationViews.get(annotation);
  if (cached?.key === key) return cached.view;
  const view = withoutRetractedPapers(annotation, retracted);
  shownAnnotationViews.set(annotation, { key, view });
  return view;
}

function shownResult(result = state.currentResult) {
  if (!result) return result;
  const run = runKey(result);
  const cached = shownResultViews.get(result);
  if (cached && cached.run === run && cached.version === state.retractionsVersion) return cached.view;
  const annotations = (result.annotations || []).map((annotation) => shownAnnotation(annotation, run));
  const view = annotations.every((annotation, index) => annotation === result.annotations[index])
    ? result : { ...result, annotations };
  shownResultViews.set(result, { run, version: state.retractionsVersion, view });
  return view;
}

// The browser's strip_retracted_pmids_from_annotation (src/pipeline/result_sanitizer.py),
// plus what apply_override (src/pipeline/curation.py) does for curated content. A new
// field that lists papers belongs in both; tests/test_frontend_oncotagger_ui.py compares
// them. Returns `annotation` itself when it lists none of the `retracted` papers.
function withoutRetractedPapers(annotation, retracted) {
  if (!annotation || !retracted.size) return annotation;
  const gone = (pmid) => retracted.has(String(pmid));
  const next = { ...annotation };
  let changed = false;
  const keep = (target, field, isGone) => {
    if (!Array.isArray(target[field])) return;
    const left = target[field].filter((item) => !isGone(item));
    if (left.length === target[field].length) return;
    target[field] = left;
    changed = true;
  };
  const byPmid = (item) => gone(item.pmid);
  ["citations", "retrieved_pmids"].forEach((field) => keep(next, field, gone));
  ["supporting_quotes", "evidence_cards", "retrieval_ranking"].forEach((field) => keep(next, field, byPmid));

  if (annotation.clinical_actionability) {
    const actionability = { ...annotation.clinical_actionability };
    keep(actionability, "pmids", gone);
    // A score component rests on all its papers, so it goes with any of them.
    keep(actionability, "score_components", (component) => (component.pmids || []).some(gone));
    keep(actionability, "evidence", byPmid);
    // A curator's precedent is not shown once none of its papers is left.
    next.clinical_actionability = actionability.curated && !actionability.pmids?.length ? null : actionability;
  }

  ["external_assessment", "external_evidence"].forEach((field) => {
    if (!annotation[field]) return;
    const record = { ...annotation[field] };
    const obtained = uniqueValues([...(record.fetched_pmids || []), ...(record.papers || []).map((paper) => paper.pmid)]);
    ["fetched_pmids", "unused_pmids"].forEach((list) => keep(record, list, gone));
    keep(record, "papers", byPmid);
    if (Array.isArray(record.levels)) {
      record.levels = record.levels.map((item) => {
        const level = { ...item };
        keep(level, "supporting_ids", (source) => source.type === "pmid" && gone(source.id));
        return level;
      });
    }
    const dropped = obtained.filter(gone).map((pmid) => ({ pmid, reason: "retracted" }));
    if (dropped.length) record.dropped_pmids = [...(record.dropped_pmids || []), ...dropped];
    next[field] = record;
  });

  next.quality_flags = (annotation.quality_flags || [])
    .map((flag) => newerEvidenceFlagWithoutPapers(flag, retracted)).filter(Boolean);
  if (!changed && next.quality_flags.every((flag, index) => flag === annotation.quality_flags[index])
    && next.quality_flags.length === (annotation.quality_flags || []).length) return annotation;
  explainRetractions(annotation, next, gone);
  return next;
}

// Adds the flags the server adds for papers missing from `next`.
function explainRetractions(annotation, next, gone) {
  const flag = (code, label, detail) => {
    if (next.quality_flags.some((item) => item.code === code)) return;
    next.quality_flags.push({ code, label, severity: "critical", detail });
  };
  const cited = (annotation.citations || []).filter(gone).sort();
  if (cited.length) {
    flag("retracted_citations_removed", "Retracted citations removed", `Removed retracted PMID(s): ${cited.join(", ")}.`);
  }
  if (cited.length && !next.citations.length) {
    next.insufficient_evidence = true;
    flag("no_verified_citations", "No verified citations",
      "All previously cited PMIDs were removed by the retraction guard.");
  }
  // A curator made the call, so it is not undetermined.
  if (curatedCall(annotation) !== null) next.insufficient_evidence = false;
  const sections = new Set(annotation.curated_fields || []);
  const curated = uniqueValues([
    ...(sections.has("citations") ? annotation.citations || [] : []),
    ...["evidence_cards", "supporting_quotes"]
      .flatMap((field) => (sections.has(field) ? annotation[field] || [] : [])).map((item) => item.pmid),
    ...(sections.has("therapeutic_precedent") ? annotation.clinical_actionability?.pmids || [] : []),
  ]).filter(gone).sort();
  if (curated.length) {
    flag("curated_retracted_pmids_removed", "Retracted PMIDs removed from curated content",
      `Removed retracted PMID(s) from the curator's version: ${curated.join(", ")}.`);
  }
}

// This flag's text lists papers, which the card links. Only papers already known
// to be retracted are taken out of it. Null when none is left.
function newerEvidenceFlagWithoutPapers(flag, retracted) {
  if (flag.code !== "newer_pipeline_evidence") return flag;
  const pmids = curationNewerPmids(flag);
  const kept = pmids.filter((pmid) => !retracted.has(pmid));
  if (kept.length === pmids.length) return flag;
  return kept.length ? { ...flag, detail: flag.detail.replace(pmids.join(", "), kept.join(", ")) } : null;
}

// The paper lists of a curator's edit, by the section that sets them.
const CURATED_PAPER_FIELDS = {
  citations: "citations", evidence_cards: "evidence_cards", supporting_quotes: "supporting_quotes",
  therapeutic_precedent: "clinical_actionability",
};

// A curator's edit coming back (same version) is stored as the server sends it,
// except that a paper the server removed and reported retracted in this response
// is kept in the stored record: shownResult() leaves it out for this run only, and
// the edit can still be carried into another run (reconcileCuratedRecord) with
// every paper that run has not learned is retracted. Anything else the server
// removed stays removed, and anything it supplies is kept.
function keepReportedCuratedPapers(previous, merged, retracted) {
  const sameEdit = previous.curated && merged.curated &&
    (merged.curation_version || 0) === (previous.curation_version || 0);
  if (!sameEdit || !retracted.size) return merged;
  const kept = { ...merged };
  (previous.curated_fields || []).forEach((section) => {
    const field = CURATED_PAPER_FIELDS[section];
    if (!field) return;
    kept[field] = field === "clinical_actionability"
      ? precedentWithReported(previous[field], merged[field], retracted)
      : listWithReported(previous[field], merged[field], retracted, PAPERS_OF[field]);
  });
  return kept;
}

const pmidPapers = (pmid) => [String(pmid)];
const itemPapers = (item) => [String(item?.pmid)];
const componentPapers = (component) => (component?.pmids || []).map(String);
const PAPERS_OF = { citations: pmidPapers, evidence_cards: itemPapers, supporting_quotes: itemPapers };

// `server`'s list plus the items of `previous` it lacks whose papers are in
// `retracted`, in `previous`'s order where the two agree.
function listWithReported(previous, server, retracted, papersOf) {
  if (!Array.isArray(previous)) return server;
  const supplied = Array.isArray(server) ? server : [];
  const key = (item) => JSON.stringify(papersOf(item));
  const suppliedKeys = new Set(supplied.map(key));
  const restored = previous.filter((item) => !suppliedKeys.has(key(item)) &&
    papersOf(item).some((pmid) => retracted.has(pmid)));
  if (!restored.length) return server;
  const out = [];
  const used = new Set();
  previous.forEach((item) => {
    if (restored.includes(item)) {
      out.push(item);
      return;
    }
    const match = supplied.find((candidate) => !used.has(candidate) && key(candidate) === key(item));
    if (match) {
      out.push(match);
      used.add(match);
    }
  });
  supplied.forEach((item) => { if (!used.has(item)) out.push(item); });
  return out;
}

// The same rule for a curator's precedent, which the server drops once none of its
// papers is left.
function precedentWithReported(previous, server, retracted) {
  if (!previous) return server;
  const base = server || { ...previous, pmids: [], evidence: [], score_components: [] };
  const next = {
    ...base,
    pmids: listWithReported(previous.pmids, base.pmids, retracted, pmidPapers),
    evidence: listWithReported(previous.evidence, base.evidence, retracted, itemPapers),
    score_components: listWithReported(previous.score_components, base.score_components, retracted, componentPapers),
  };
  if (!server && !next.pmids?.length) return server;
  return ["pmids", "evidence", "score_components"].every((field) => next[field] === base[field]) ? server : next;
}

// An evidence-only gene's record and flag survive a response without them.
function keepExternalEvidence(previous, merged, incoming) {
  if (!previous.external_evidence || incoming.external_evidence) return merged;
  const flags = (previous.quality_flags || []).filter((flag) => flag.code === EXTERNAL_EVIDENCE_FLAG);
  return { ...merged, quality_flags: [...(merged.quality_flags || []), ...flags] };
}

function canEnrichAnnotation(annotation) {
  return annotation && !annotation.insufficient_evidence && annotation.gene;
}

// Opening another run, or retrying this gene, forgets the pending request: its
// response is about an annotation that is no longer shown, so it is dropped.
function invalidateEnrichments() {
  state.enrichmentByGene = new Map();
}

// A request belongs to the run on screen when it is made. Its response is stale
// whenever another run is shown, even if that run's job took the screen back
// without invalidating anything (a saved run opened while a job polls).
async function enrichAnnotationOnDemand(annotation, label = "details") {
  if (!canEnrichAnnotation(annotation)) return null;
  const { gene } = annotation;
  const run = currentRunKey();
  const sameRun = () => canonicalRunId(run) === currentRunKey();
  const pending = state.enrichmentByGene.get(gene);
  if (pending && canonicalRunId(pending.run) === currentRunKey()) return pending.promise;

  const request = { run };
  const stale = () => state.enrichmentByGene.get(gene) !== request || !sameRun();
  state.enrichmentByGene.set(gene, request);
  request.promise = submitAnnotationEnrichment(annotation, label, stale, run)
    .catch((error) => {
      if (stale()) return null;
      throw error;
    })
    .finally(() => {
      if (!stale()) state.enrichmentByGene.delete(gene);
    });
  return request.promise;
}

// Redraws the run on screen, and an open curation editor, after a retraction was
// learned for that run.
function showLearnedRetractions() {
  renderAnnotationResult(state.currentResult);
  const session = openCuratedSession();
  if (session) renderCurationStatus(session, curationById("curation-status"));
}

// Resolves to null, changing nothing, once `stale()`.
async function submitAnnotationEnrichment(annotation, label, stale = () => false, run = currentRunKey()) {
  const localBackend = elements.annotateLocalBackend.value || undefined;
  const body = { annotations: [annotation] };
  if (localBackend) body.local_backend = localBackend;
  // Lets the server apply this gene's tumor-scoped curator override to the result.
  const tumorTypes = state.currentResult?.annotation_tumor_types || {};
  if (tumorTypes[annotation.gene]) body.tumor_types = { [annotation.gene]: tumorTypes[annotation.gene] };
  // Lets the server find a curated OncoTagger verdict's pipeline version.
  if (annotation.external_assessment && state.currentResult?.run_id) body.run_id = state.currentResult.run_id;

  const response = await fetch("/v1/annotate/enrichment/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (stale()) return null;
  if (!response.ok) {
    let detail = response.statusText;
    const text = await response.text();
    try {
      const payload = JSON.parse(text);
      detail = payload.detail || detail;
    } catch {
      detail = text || detail;
    }
    throw new Error(detail || "Enrichment request failed");
  }

  const job = await response.json();
  const enriched = await pollAnnotationEnrichmentJob(job.status_url, annotation.gene, stale, run);
  if (stale()) return null;
  setMessage(`${annotation.gene} ${label} enriched.`, "info");
  return enriched;
}

// `run`: the run the request was made for, which its retractions are learned for
// even when another run is on screen by the time they arrive.
async function pollAnnotationEnrichmentJob(statusUrl, gene, stale = () => false, run = currentRunKey()) {
  while (true) {
    if (stale()) return null;
    const subject = geneCurationSubject({ gene });
    const polled = shownCuratedVersion(subject, findCurationRecord(subject));
    const response = await fetch(statusUrl);
    if (!response.ok) {
      if (stale()) return null;
      throw new Error(response.statusText || "Unable to load enrichment job status");
    }
    const status = await response.json();
    // A confirmed retraction counts for the run it was asked for, stale or not;
    // staleness only decides whether the annotations are merged.
    const learned = rememberRetractions(run, status.retracted_pmids);
    const shownRunLearned = learned && canonicalRunId(run) === currentRunKey();
    if (stale()) {
      if (shownRunLearned) showLearnedRetractions();
      return null;
    }
    if (status.status === "failed") {
      if (shownRunLearned) showLearnedRetractions();
      throw new Error(status.error || "Enrichment job failed");
    }

    const annotations = status.annotations || [];
    if (annotations.length) {
      state.currentResult = {
        ...state.currentResult,
        annotations: mergeAnnotations(state.currentResult?.annotations || [], annotations, polled, status.retracted_pmids || {}),
      };
    }

    if (shownRunLearned) showLearnedRetractions();
    else if (status.status === "complete") renderAnnotationResult(state.currentResult);
    if (status.status === "complete") {
      return annotations.find((annotation) => annotation.gene === gene) || annotations[0] || null;
    }

    setMessage(`Loading ${gene} enrichment...`, "info");
    await sleep(1500);
  }
}

function formatRunError(message) {
  if (String(message).includes("ONCOKB_API_TOKEN")) {
    return "OncoKB API token is required. Open Settings and configure your OncoKB token.";
  }
  return message;
}

// ---------------------------------------------------------------------------
// Sharing a run by link
// ---------------------------------------------------------------------------

async function copyShareLink() {
  const runId = state.currentResult?.run_id;
  if (!runId) return;

  const url = `${location.origin}${location.pathname}?run=${encodeURIComponent(runId)}`;
  try {
    await navigator.clipboard.writeText(url);
    setMessage(
      "Share link copied. It only works for peers who can reach the same Backend URL as you.",
      "info",
    );
  } catch {
    setMessage(`Couldn't copy automatically — copy this link: ${url}`, "error");
  }
}

// Every page load starts fresh (no auto-restore of a previous run) except
// for the one explicit case a curator asked for: opening a share link.
// Without this, a shared production URL would show whichever run last ran
// on that browser — possibly someone else's, possibly days old — instead
// of a clean landing page.
async function loadSharedRun() {
  const sharedRunId = new URLSearchParams(location.search).get("run");
  // Consumed before any request, so an interrupted load can't replay it later.
  const pendingRerun = takePendingRerun(sharedRunId);
  if (!sharedRunId) return;

  try {
    const response = await fetch(`/v1/annotate/${encodeURIComponent(sharedRunId)}`);
    if (!response.ok) {
      throw new Error(
        response.status === 404
          ? "This shared run wasn't found on the configured Backend URL."
          : response.statusText,
      );
    }
    const result = await response.json();
    // Shared links are readable by peers, but only the run's owner (or an
    // admin) may retry failed lookups back onto it. Fail closed if this check
    // can't be read, so other viewers never see an action they can't complete.
    state.currentRunInputs = [];
    try {
      const accessResponse = await fetch(`/v1/runs/${encodeURIComponent(sharedRunId)}/access`);
      state.canModifyRun = accessResponse.ok
        ? Boolean((await accessResponse.json()).can_modify)
        : false;
      if (state.canModifyRun) {
        const inputsResponse = await fetch(
          `/v1/runs/${encodeURIComponent(sharedRunId)}/inputs`,
        );
        state.currentRunInputs = inputsResponse.ok
          ? ((await inputsResponse.json()).inputs || [])
          : [];
      }
    } catch {
      state.canModifyRun = false;
      state.currentRunInputs = [];
    }
    // A run's fusion evidence job runs after the core annotation completes, so
    // it's normally persisted onto the run by the time anyone opens a share
    // link. Mark it complete up front so the tab shows immediately instead of
    // staying hidden (fusionEvidenceStatus otherwise defaults to not-running).
    if (result.fusion_evidence?.length) {
      state.fusionEvidenceStatus = "complete";
    }
    invalidateFusionEvidenceJobs();
    invalidateEnrichments();
    invalidateAnnotationRetryJobs();
    resetFusionEvidenceSections();
    resetGeneIndexFilters();
    // A run opened again keeps the retractions learned for it before (shownResult).
    state.currentResult = result;
    state.openedRunId = result.run_id || sharedRunId;
    renderAnnotationResult(state.currentResult);
    syncRerunControls();
    setMessage("Shared run restored.", "info");
  } catch (error) {
    setMessage(formatRunError(error.message), "error");
    return;
  }
  if (pendingRerun) await rerunSavedRun(sharedRunId, pendingRerun.forceRefresh);
}

// ---------------------------------------------------------------------------
// Rerunning a saved run
// ---------------------------------------------------------------------------

// The My runs page hands a Rerun click over in sessionStorage (never the URL,
// so a crafted link can't start a run), then opens the run here. Entries
// older than this are ignored (an interrupted navigation or a duplicated tab).
const PENDING_RERUN_KEY = "agcg.pendingRerun";
const PENDING_RERUN_MAX_AGE_MS = 60 * 1000;

function syncRerunControls() {
  const visible = Boolean(state.openedRunId) && state.currentView !== "benchmark";
  elements.rerunControls.classList.toggle("hidden", !visible);
  elements.rerunRun.disabled = !visible || state.isRunning;
  elements.rerunMode.disabled = !visible || state.isRunning;
}

function takePendingRerun(runId) {
  let pending = null;
  try {
    const raw = sessionStorage.getItem(PENDING_RERUN_KEY);
    if (raw === null) return null;
    sessionStorage.removeItem(PENDING_RERUN_KEY);
    pending = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!pending || !runId || pending.run_id !== runId) return null;
  const age = Date.now() - Number(pending.created_at);
  if (!(age >= 0 && age <= PENDING_RERUN_MAX_AGE_MS)) return null;
  return { forceRefresh: pending.force_refresh === true };
}

async function rerunSavedRun(runId, forceRefresh = false) {
  if (!runId || state.isRunning) return;
  setRunning(true);
  updateExportState({ annotationExportDisabled: true });
  clearMessage();
  setMessage(forceRefresh ? "Rerunning this run with refreshed results..." : "Rerunning this run...", "info");

  let replaced = false;
  try {
    const response = await fetch(`/v1/runs/${encodeURIComponent(runId)}/rerun`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force_refresh: forceRefresh }),
    });
    if (!response.ok) {
      let detail = response.statusText;
      const text = await response.text();
      try {
        detail = JSON.parse(text).detail || detail;
      } catch {
        detail = text || detail;
      }
      throw new Error(typeof detail === "string" && detail ? detail : "Rerun failed");
    }

    const job = await response.json();
    const inputs = job.fusions || [];
    // The opened run stays as it is until the rerun's first status replaces it.
    const result = await pollAnnotationJob(job.status_url, {
      onFirstStatus: () => {
        replaced = true;
        invalidateFusionEvidenceJobs();
        invalidateAnnotationRetryJobs();
        resetFusionEvidenceSections();
        resetGeneIndexFilters();
        inputs.forEach((item) => {
          if (item.fusion) state.lastInputsByFusion[item.fusion] = item;
        });
        state.currentRunInputs = inputs.map((item) => ({ ...item }));
        state.fusionEvidenceStatus = null;
        state.currentResult = null;
      },
    });
    state.openedRunId = result?.run_id || null;
    // The new run belongs to the caller, so (like a fresh submission) they
    // may retry its failed lookups without a GET /v1/runs/{id}/access check.
    state.canModifyRun = true;
    if (result?.run_id) {
      history.replaceState(null, "", `${location.pathname}?run=${encodeURIComponent(result.run_id)}`);
    }
    if (result?.fusion_evidence?.length) {
      // Run with include_fusion_evidence: evidence is already on the result.
      state.fusionEvidenceStatus = "complete";
      renderAnnotationResult(result);
    } else {
      startFusionEvidenceJob(inputs, result?.run_id, job.mode || "full", forceRefresh).catch((error) => {
        state.fusionEvidenceStatus = "failed";
        setMessage(formatRunError(error.message), "error");
        if (state.currentResult) renderAnnotationResult(state.currentResult);
      });
    }
    setMessage("Rerun complete. Review fields before exporting.", "info");
  } catch (error) {
    if (!replaced) {
      // Failed before the rerun's first status: the opened run is still shown intact.
      updateExportState();
      elements.shareRun.disabled = !state.currentResult?.run_id;
    }
    setMessage(formatRunError(error.message), "error");
  } finally {
    setRunning(false);
  }
}

// ---------------------------------------------------------------------------
// Benchmark run
// ---------------------------------------------------------------------------

async function runBenchmark() {
  const maxGenes = parseInt(elements.benchmarkMaxGenes.value, 10);
  const localBackend = elements.benchmarkLocalBackend.value;
  const payload = {
    no_judge: elements.benchmarkJudge.value !== "run",
  };
  if (!isNaN(maxGenes)) payload.max_genes = maxGenes;
  if (localBackend) payload.local_backend = localBackend;

  setBenchmarkRunning(true);
  clearMessage();
  setMessage("Running benchmark...", "info");

  try {
    const response = await fetch("/v1/dev/benchmark", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    if (!response.ok) {
      let detail = response.statusText;
      const text = await response.text();
      try {
        const errorPayload = JSON.parse(text);
        detail = errorPayload.detail || detail;
      } catch {
        detail = text || detail;
      }
      throw new Error(detail || "Benchmark failed");
    }

    const result = await response.json();
    state.currentBenchmark = result;
    renderBenchmarkResult(result);
    setMessage("Benchmark complete.", "info");
  } catch (error) {
    setMessage(error.message, "error");
  } finally {
    setBenchmarkRunning(false);
  }
}

// ---------------------------------------------------------------------------
// Gene index sidebar
// ---------------------------------------------------------------------------

let _geneObserver = null;
// Cards currently intersecting the viewport, as reported by _geneObserver.
let _geneVisibleCards = new Set();
// The rendered sidebar entries ({ btn, heading, haystack, label }) the
// filter box toggles; filtering never touches the result cards themselves.
let _geneIndexEntries = [];
let _geneIndexFilterTimer = null;
// Filter text per results tab. Survives redraws (polling re-renders the
// cards and sidebar every few seconds); reset only when a new run loads,
// results are cleared, or a shared run is opened — see resetGeneIndexFilters.
const _geneIndexFilters = { results: "", noresult: "", fusion: "" };
const GENE_INDEX_FILTER_DEBOUNCE_MS = 80;

function resetGeneIndexFilters() {
  Object.keys(_geneIndexFilters).forEach((mode) => { _geneIndexFilters[mode] = ""; });
  clearTimeout(_geneIndexFilterTimer);
  _geneIndexFilterTimer = null;
  syncGeneIndexFilterInput();
}

function geneIndexFilterMode() {
  return state.resultsViewMode in _geneIndexFilters ? state.resultsViewMode : "results";
}

// Lowercase and fold fusion separators ("::", "-", "/", whitespace) to one
// space, so "eml4 alk", "EML4-ALK" and "EML4::ALK" compare equal. Matching
// is plain substring search on the result — the query never becomes a regex.
function normalizeGeneIndexText(value) {
  return String(value ?? "").toLowerCase().replace(/[\s:/-]+/g, " ").trim();
}

function syncGeneIndexFilterInput() {
  const mode = geneIndexFilterMode();
  const value = _geneIndexFilters[mode];
  const label = mode === "fusion" ? "Filter fusions" : "Filter genes";
  // Only write when it differs so a redraw mid-typing keeps the caret.
  if (elements.geneIndexFilter.value !== value) elements.geneIndexFilter.value = value;
  elements.geneIndexFilter.placeholder = label;
  elements.geneIndexFilterLabel.textContent = label;
  elements.geneIndexFilterClear.hidden = !value;
}

function rebuildGeneIndex(entries) {
  if (_geneObserver) _geneObserver.disconnect();
  _geneObserver = null;
  _geneVisibleCards = new Set();
  _geneIndexEntries = [];
  elements.geneIndex.replaceChildren();
  elements.geneIndexPanel.classList.toggle("hidden", !entries || !entries.length);
  syncGeneIndexFilterInput();
  if (!entries || !entries.length) {
    applyGeneIndexFilter();
    return;
  }

  let previousSection;
  let heading = null;
  entries.forEach(({ targetId, label, count, section, searchTerms }) => {
    if (section && section !== previousSection) {
      heading = document.createElement("div");
      heading.className = "fusion-index-section";
      heading.textContent = section;
      elements.geneIndex.appendChild(heading);
    } else if (!section) {
      heading = null;
    }
    previousSection = section;
    const btn = document.createElement("button");
    btn.className = "gene-index-item";
    btn.title = label;
    btn.type = "button";
    btn.dataset.targetId = targetId;
    if (count === undefined) {
      btn.textContent = label;
    } else {
      btn.classList.add("fusion-index-item");
      const name = document.createElement("span");
      name.className = "fusion-index-name";
      name.textContent = label;
      const badge = document.createElement("span");
      badge.className = "fusion-index-count";
      badge.textContent = String(count);
      btn.appendChild(name);
      btn.appendChild(badge);
      btn.setAttribute("aria-label", `${label}, ${count} PMIDs`);
    }
    btn.addEventListener("click", () => {
      const card = document.getElementById(targetId);
      if (!card) return;
      uiTrack().event({
        type: "action", state: "jump", surface: "sidebar", section: "sidebar_entry",
        subject_kind: count === undefined ? "gene" : "fusion", subject_id: label,
      });
      const sectionContainer = card.closest(".fusion-evidence-section");
      const toggle = sectionContainer?.querySelector(".fusion-section-toggle");
      if (toggle?.getAttribute("aria-expanded") === "false") toggle.click();
      card.scrollIntoView({ behavior: "smooth", block: "start" });
      // Land keyboard and screen-reader users on the card they jumped to;
      // the smooth scroll above does the scrolling.
      if (card.getAttribute("tabindex") === null) card.setAttribute("tabindex", "-1");
      card.focus({ preventScroll: true });
    });
    elements.geneIndex.appendChild(btn);
    // One string per term, joined by a character the normalizer never emits,
    // so a query cannot match across two terms.
    const haystack = [label, ...(searchTerms || [])].map(normalizeGeneIndexText).join("\n");
    _geneIndexEntries.push({ btn, heading, haystack, label: normalizeGeneIndexText(label) });
  });

  applyGeneIndexFilter();
  observeGeneCards();
}

// Show only the sidebar entries matching the current tab's filter, hide
// section headings left without entries, and update the count / No matches.
function applyGeneIndexFilter() {
  const query = normalizeGeneIndexText(_geneIndexFilters[geneIndexFilterMode()]);
  const visibleHeadings = new Set();
  let shown = 0;
  _geneIndexEntries.forEach((entry) => {
    const match = !query || entry.haystack.includes(query);
    entry.btn.hidden = !match;
    if (match) {
      shown += 1;
      if (entry.heading) visibleHeadings.add(entry.heading);
    }
  });
  _geneIndexEntries.forEach(({ heading }) => {
    if (heading) heading.hidden = !visibleHeadings.has(heading);
  });
  updateGeneIndexActive();
  const filtering = Boolean(query) && _geneIndexEntries.length > 0;
  elements.geneIndexFilterCount.textContent = filtering ? `${shown} of ${_geneIndexEntries.length}` : "";
  elements.geneIndexNoMatches.hidden = !filtering || shown > 0;
  return shown;
}

function setGeneIndexFilter(value) {
  if (Boolean(_geneIndexFilters[geneIndexFilterMode()]) !== Boolean(value)) {
    // Only that the filter was used or cleared — never the query text.
    uiTrack().event({
      type: "action", state: value ? "filter_used" : "filter_cleared", surface: "sidebar",
      section: "sidebar_filter", item_id: geneIndexFilterMode(),
    });
  }
  _geneIndexFilters[geneIndexFilterMode()] = value;
  elements.geneIndexFilterClear.hidden = !value;
  clearTimeout(_geneIndexFilterTimer);
  _geneIndexFilterTimer = null;
}

function onGeneIndexFilterInput() {
  setGeneIndexFilter(elements.geneIndexFilter.value);
  _geneIndexFilterTimer = setTimeout(() => {
    _geneIndexFilterTimer = null;
    applyGeneIndexFilter();
  }, GENE_INDEX_FILTER_DEBOUNCE_MS);
}

function clearGeneIndexFilter() {
  elements.geneIndexFilter.value = "";
  setGeneIndexFilter("");
  applyGeneIndexFilter();
}

// Enter: jump to the first match — preferring an exact name, then a name
// containing the query, over a hit on a related term (e.g. "eml" finds EML4
// before ALK via EML4::ALK) — through the entry's own click handler, which
// also opens a collapsed fusion section. Escape: clear the filter.
function onGeneIndexFilterKeydown(event) {
  if (event.key === "Escape") {
    event.preventDefault();
    clearGeneIndexFilter();
    return;
  }
  if (event.key !== "Enter") return;
  event.preventDefault();
  setGeneIndexFilter(elements.geneIndexFilter.value);
  applyGeneIndexFilter();
  const query = normalizeGeneIndexText(elements.geneIndexFilter.value);
  const matches = _geneIndexEntries.filter((entry) => !entry.btn.hidden);
  const target = matches.find((entry) => entry.label === query)
    || matches.find((entry) => entry.label.includes(query))
    || matches[0];
  if (!target) return;
  target.btn.click();
  _geneIndexEntries.forEach(({ btn }) => btn.classList.toggle("active", btn === target.btn));
}

function bindGeneIndexFilter() {
  elements.geneIndexFilter.addEventListener("input", onGeneIndexFilterInput);
  elements.geneIndexFilter.addEventListener("keydown", onGeneIndexFilterKeydown);
  elements.geneIndexFilterClear.addEventListener("click", () => {
    clearGeneIndexFilter();
    elements.geneIndexFilter.focus();
  });
}

// Mark the sidebar entry of the topmost on-screen card active. While the
// filter hides entries, only cards whose entry is shown are candidates, so a
// hidden entry never holds the highlight; if none of the on-screen cards
// match, nothing is active.
function updateGeneIndexActive() {
  if (!_geneVisibleCards.size) {
    // Nothing on screen yet: keep the current highlight unless it was just
    // filtered out.
    _geneIndexEntries.forEach(({ btn }) => {
      if (btn.hidden) btn.classList.remove("active");
    });
    return;
  }
  const shownIds = new Set(_geneIndexEntries.filter(({ btn }) => !btn.hidden).map(({ btn }) => btn.dataset.targetId));
  const candidates = [..._geneVisibleCards].filter((card) => shownIds.has(card.id));
  const topCard = candidates.length
    ? candidates.reduce((a, b) => (a.getBoundingClientRect().top < b.getBoundingClientRect().top ? a : b))
    : null;
  _geneIndexEntries.forEach(({ btn }) => {
    btn.classList.toggle("active", Boolean(topCard) && btn.dataset.targetId === topCard.id);
  });
}

function observeGeneCards() {
  if (_geneObserver) _geneObserver.disconnect();
  const cards = elements.resultsWindow.querySelectorAll(".annotation-card[id]");
  if (!cards.length) return;

  const visibleCards = new Set();
  _geneVisibleCards = visibleCards;
  _geneObserver = new IntersectionObserver(
    (entries) => {
      // Observer batches contain only changed intersections. Keep the other
      // visible cards so a lower card entering cannot steal the active item.
      entries.forEach((entry) => {
        if (entry.isIntersecting) visibleCards.add(entry.target);
        else visibleCards.delete(entry.target);
      });
      updateGeneIndexActive();
    },
    {
      // Viewport intersections are also clipped by scrolling ancestors, so
      // this works across pane/page scrolling without re-picking on resize.
      root: null,
      threshold: 0.15,
    },
  );

  cards.forEach((card) => _geneObserver.observe(card));
}

// ---------------------------------------------------------------------------
// Results rendering
// ---------------------------------------------------------------------------

function renderEmptyState(title, body) {
  cancelOpenEvidenceCardLoads({ abort: false });
  const empty = document.createElement("div");
  empty.className = "empty-state";
  const heading = document.createElement("h3");
  heading.textContent = title;
  const message = document.createElement("p");
  message.textContent = body;
  empty.appendChild(heading);
  empty.appendChild(message);
  elements.resultsWindow.replaceChildren(empty);
  rebuildGeneIndex([]);
}

// ---------------------------------------------------------------------------
// Feedback
// ---------------------------------------------------------------------------

function setInstallOutput(title, body, type = "info") {
  elements.feedbackOutput.className = "install-output";
  elements.feedbackOutput.innerHTML = `
    <h3>${escapeHtml(title)}</h3>
    <p>${escapeHtml(body)}</p>
  `;
  elements.feedbackOutput.classList.toggle("error", type === "error");
  elements.feedbackOutput.classList.remove("hidden");
}

function showFeedbackModal() {
  elements.feedbackOutput.classList.add("hidden");
  elements.feedbackMessage.value = "";
  elements.feedbackCategory.value = "bug";

  const result = state.currentResult;
  const genes = (result?.annotations || []).map((a) => a.gene).filter(Boolean);

  if (result?.run_id) {
    elements.feedbackRunContext.textContent =
      `Attached: run ${result.run_id.slice(0, 8)} (${genes.length} gene${genes.length === 1 ? "" : "s"})`;
    elements.feedbackRunContext.classList.remove("hidden");
  } else {
    elements.feedbackRunContext.classList.add("hidden");
  }

  if (genes.length) {
    elements.feedbackGene.innerHTML = '<option value="">Not specific to a gene</option>';
    genes.forEach((gene) => {
      const option = document.createElement("option");
      option.value = gene;
      option.textContent = gene;
      elements.feedbackGene.appendChild(option);
    });
    elements.feedbackGeneField.classList.remove("hidden");
  } else {
    elements.feedbackGeneField.classList.add("hidden");
  }

  elements.feedbackModal.classList.remove("hidden");
  uiTrack().event({ type: "open", surface: "feedback", section: "feedback_modal" });
}

function hideFeedbackModal() {
  elements.feedbackModal.classList.add("hidden");
  uiTrack().event({ type: "close", surface: "feedback", section: "feedback_modal" });
}

function githubIssueUrl(title, body) {
  const url = new URL("https://github.com/oncokb/agentic-cancer-gene-classification/issues/new");
  url.searchParams.set("title", title);
  url.searchParams.set("body", body);
  return url.toString();
}

async function submitFeedbackForm() {
  const message = elements.feedbackMessage.value.trim();
  if (!message) {
    setInstallOutput("Message required", "Describe what's going on before submitting.", "error");
    return;
  }

  elements.submitFeedback.disabled = true;
  try {
    const response = await fetch("/v1/feedback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        category: elements.feedbackCategory.value,
        message,
        contact_email: elements.feedbackEmail.value.trim() || null,
        run_id: state.currentResult?.run_id || null,
        gene: elements.feedbackGene?.value || null,
        page_url: window.location.href,
      }),
    });
    if (!response.ok) {
      const text = await response.text();
      throw new Error(text || "Failed to submit feedback");
    }
    const payload = await response.json();
    uiTrack().event({ type: "action", state: "submit", surface: "feedback", section: "feedback_modal" });
    if (payload.issue_url) {
      setInstallOutput("Thanks!", `Your feedback was filed as a GitHub issue: ${payload.issue_url}`);
    } else if (payload.issue_title && payload.issue_body) {
      window.open(githubIssueUrl(payload.issue_title, payload.issue_body), "_blank", "noopener");
      setInstallOutput("Thanks!", "Your feedback was stored and a GitHub issue draft was opened.");
    } else {
      setInstallOutput("Thanks!", "Your feedback was submitted.");
    }
    elements.feedbackMessage.value = "";
    elements.feedbackEmail.value = "";
  } catch (error) {
    uiTrack().event({ type: "action", state: "submit_failed", surface: "feedback", section: "feedback_modal" });
    setInstallOutput("Couldn't submit feedback", error.message, "error");
  } finally {
    elements.submitFeedback.disabled = false;
  }
}

function switchResultsView(mode) {
  if (state.resultsViewMode === mode || !state.currentResult) return;
  state.resultsViewMode = mode;
  uiTrack().event({ type: "open", surface: "global", section: "tab", item_id: mode });
  uiTrack().setActiveTab(mode);
  // The Fusion evidence tab can enable export for fusion-only results.
  updateExportState();
  elements.tabResultsView.classList.toggle("active", mode === "results");
  elements.tabFusionEvidenceView.classList.toggle("active", mode === "fusion");
  elements.tabNoResultView.classList.toggle("active", mode === "noresult");

  const shown = shownResult();
  const allAnnotations = shown.annotations || [];
  const visibleAnnotations = allAnnotations.filter((a) => !a.insufficient_evidence);
  const hiddenAnnotations = allAnnotations.filter((a) => a.insufficient_evidence);
  applyResultsViewMode(visibleAnnotations, hiddenAnnotations, shown.fusion_evidence || []);
}

// `result` is a run's records as kept in state; what is drawn is shownResult(result).
function renderAnnotationResult(raw) {
  const result = shownResult(raw);
  syncOpenEvidenceRun(result.run_id);
  uiTrack().setRunScope(result.run_id);
  const allAnnotations = result.annotations || [];
  const visibleAnnotations = allAnnotations.filter((a) => !a.insufficient_evidence);
  const hiddenAnnotations = allAnnotations.filter((a) => a.insufficient_evidence);
  const fusionEvidence = result.fusion_evidence || [];
  const showFusionTab = fusionEvidence.length > 0 || state.fusionEvidenceStatus === "running";
  elements.clearResults.disabled = false;
  elements.shareRun.disabled = !result.run_id;

  const total = result.genes_annotated;
  const inputCount = result.fusions_processed || 0;
  elements.runSummary.textContent =
    `${total} gene${total === 1 ? "" : "s"} annotated from ` +
    `${inputCount} input${inputCount === 1 ? "" : "s"}.`;

  elements.tabResultsView.textContent = `Results (${visibleAnnotations.length})`;
  elements.tabFusionEvidenceView.textContent =
    state.fusionEvidenceStatus === "running"
      ? `Fusion evidence (${fusionEvidence.length}...)`
      : `Fusion evidence (${fusionEvidence.length})`;
  elements.tabNoResultView.textContent = `No result (${hiddenAnnotations.length})`;
  elements.tabFusionEvidenceView.classList.toggle("hidden", !showFusionTab);
  elements.resultsViewTabs.classList.toggle("hidden", hiddenAnnotations.length === 0 && !showFusionTab);

  const validModes = new Set(["results"]);
  if (showFusionTab) validModes.add("fusion");
  if (hiddenAnnotations.length) validModes.add("noresult");
  if (!validModes.has(state.resultsViewMode)) {
    state.resultsViewMode = visibleAnnotations.length > 0
      ? "results"
      : (showFusionTab ? "fusion" : "noresult");
  }
  uiTrack().setActiveTab(state.currentView === "annotate" ? state.resultsViewMode : state.currentView);
  // After the view mode is settled: export availability depends on the tab.
  updateExportState();
  elements.tabResultsView.classList.toggle("active", state.resultsViewMode === "results");
  elements.tabFusionEvidenceView.classList.toggle("active", state.resultsViewMode === "fusion");
  elements.tabNoResultView.classList.toggle("active", state.resultsViewMode === "noresult");

  if (!allAnnotations.length) {
    renderEmptyState(
      result.run_error ? "Run stopped" : "No results",
      [result.run_error || "No gene annotations were returned.", ...(result.warnings || [])].join(" "),
    );
    return;
  }

  applyResultsViewMode(visibleAnnotations, hiddenAnnotations, fusionEvidence);
}

function applyResultsViewMode(visibleAnnotations, hiddenAnnotations, fusionEvidence) {
  cancelOpenEvidenceCardLoads({ abort: false }); // the results list is about to be replaced; cards re-subscribe
  if (state.resultsViewMode === "noresult") {
    renderNoResultView(hiddenAnnotations);
    return;
  }
  if (state.resultsViewMode === "fusion") {
    renderFusionEvidenceView(fusionEvidence);
    return;
  }

  if (!visibleAnnotations.length) {
    renderEmptyState(
      "Insufficient evidence",
      "Every annotated gene had insufficient evidence, so no results are shown here. " +
        "See the \"No result\" tab above for details.",
    );
    return;
  }

  const list = document.createElement("div");
  list.className = "annotation-list";
  const curationBanner = renderCurationUnavailableBanner(state.currentResult);
  if (curationBanner) list.appendChild(curationBanner);

  visibleAnnotations.forEach((annotation, index) => {
    const card = document.createElement("article");
    card.className = "annotation-card";
    card.id = `gene-${annotation.gene}`;
    uiTrack().surfaced(card, { ...geneTrackContext(annotation, "results", index), section: "gene_card" });
    card.innerHTML = `
      <header>
        <div class="annotation-heading">
          <h3>${escapeHtml(annotation.gene)}</h3>
          <div class="subtle">${escapeHtml(annotation.fusions?.length ? formatList(annotation.fusions) : "Gene lookup")}</div>
        </div>
        <div class="annotation-card-meta">
          ${annotation.date_annotated ? `<span class="status-pill">${escapeHtml(annotation.date_annotated)}</span>` : ""}
          <div class="cache-badge-slot"></div>
        </div>
      </header>
      <div class="status-line-slot"></div>
      <div class="annotation-fields"></div>
    `;

    const submittedNote = renderSubmittedInputNote(annotation.resolved_inputs);
    if (submittedNote) card.querySelector(".annotation-heading").appendChild(submittedNote);
    const cacheBadge = renderCacheBadge(annotation);
    if (cacheBadge) card.querySelector(".cache-badge-slot").appendChild(cacheBadge);
    const external = renderExternalVerdict(annotation);
    card.querySelector(".status-line-slot").appendChild(renderStatusLine(annotation, external));
    external?.notes.forEach((note) => card.querySelector(".status-line-slot").appendChild(note));
    const curationPanel = renderCurationPanel(geneCurationSubject(annotation), annotation);
    if (curationPanel) card.querySelector(".status-line-slot").appendChild(curationPanel);

    const fields = card.querySelector(".annotation-fields");
    for (const [field, label, type] of editableFields) {
      if (field === "error" && !annotation.error) continue;
      if (lazyAnnotationFields.has(field)) {
        fields.appendChild(renderLazyField(annotation, field, label, type));
        continue;
      }
      const row = renderField(annotation, field, label, type);
      if (field === "cancer_association_rationale" || field === "gene_summary") {
        uiTrack().observe(row, { section: field === "gene_summary" ? "gene_summary" : "rationale" });
      }
      if (field === "cancer_association_rationale") {
        row.classList.add("field-row-highlight");
        fields.appendChild(row);
        const actionability = renderClinicalActionability(annotation);
        if (actionability) fields.appendChild(actionability);
        // Evidence for the rationale belongs right next to it, not buried
        // below the rest of the fields — also keeps the initial card
        // height down, since the quotes inside are collapsed by default.
        const evidence = renderSupportingEvidence(annotation);
        if (evidence) fields.appendChild(evidence);
        continue;
      }
      fields.appendChild(row);
    }

    const domainsSection = renderDomainsAndTreatments(annotation);
    if (domainsSection) fields.appendChild(domainsSection);

    list.appendChild(card);

    // Independent, non-blocking sidecar card — fetched asynchronously from
    // GET /v1/genes/{gene}/openevidence and never delays the core card
    // above. Omitted entirely (not shown broken/empty) when OpenEvidence is
    // disabled, gated out client-side (see renderOpenEvidenceCard), or the
    // lookup fails.
    const openEvidenceCard = renderOpenEvidenceCard(annotation, index);
    if (openEvidenceCard) list.appendChild(openEvidenceCard);
  });

  elements.resultsWindow.replaceChildren(list);
  rebuildGeneIndex(visibleAnnotations.map(geneIndexEntryForAnnotation));
}

function renderNoResultView(hiddenAnnotations) {
  if (!hiddenAnnotations.length) {
    renderEmptyState("No result", "Nothing to show here.");
    return;
  }

  // Reuses the same annotation-card/field-row-highlight visual language as
  // the Results tab (rather than a plain bulleted list) so this reads as
  // part of the same app, not a fallback debug view.
  const list = document.createElement("div");
  list.className = "annotation-list";

  const retryableErrors = retryableErrorAnnotations(hiddenAnnotations);
  const noResultGenes = recheckNoResultAnnotations(hiddenAnnotations);
  if (state.canModifyRun && (retryableErrors.length || noResultGenes.length)) {
    const actions = document.createElement("div");
    actions.className = "annotation-retry-actions";
    const running = state.annotationRetryStatus === "running";

    if (retryableErrors.length) {
      const retryErrors = document.createElement("button");
      retryErrors.type = "button";
      retryErrors.className = "retry-failed-annotations";
      retryErrors.textContent = running && state.annotationRetryKind === "errors"
        ? "Retrying..."
        : "Retry failed annotations";
      retryErrors.disabled = running;
      retryErrors.addEventListener("click", () => {
        retryFailedAnnotations("errors").catch(() => {});
      });
      actions.appendChild(retryErrors);
    }

    if (noResultGenes.length) {
      const recheck = document.createElement("button");
      recheck.type = "button";
      recheck.className = "recheck-no-result-genes";
      recheck.textContent = running && state.annotationRetryKind === "noresult"
        ? "Re-checking..."
        : "Re-check no-result genes";
      recheck.disabled = running;
      recheck.addEventListener("click", () => {
        retryFailedAnnotations("noresult").catch(() => {});
      });
      actions.appendChild(recheck);
    }

    list.appendChild(actions);
  }

  hiddenAnnotations.forEach((annotation, index) => {
    const isError = Boolean(annotation.error);
    const reason =
      annotation.error ||
      annotation.evidence_support_explanation ||
      "Insufficient evidence to support an annotation.";

    const card = document.createElement("article");
    card.className = "annotation-card";
    card.id = `gene-${annotation.gene}`;
    card.innerHTML = `
      <header>
        <div class="annotation-heading">
          <h3>${escapeHtml(annotation.gene)}</h3>
          <div class="subtle">${escapeHtml(annotation.fusions?.length ? formatList(annotation.fusions) : "Gene lookup")}</div>
        </div>
        <div class="annotation-card-meta">
          <span class="review-badge ${isError ? "quality-warning" : "low"}">
            ${isError ? "Error" : "Insufficient evidence"}
          </span>
        </div>
      </header>
    `;
    // A curator's version with no citations is still the curator's: say so. (An
    // OncoTagger verdict's card says whose call it is below.)
    const curationPanel = annotation.curated && !annotation.external_assessment
      ? renderCurationPanel(geneCurationSubject(annotation), annotation) : null;
    if (curationPanel) card.appendChild(curationPanel);
    // An OncoTagger verdict stands even when ACGC has no result of its own.
    const external = renderExternalVerdict(annotation);
    if (external) {
      const status = document.createElement("div");
      status.className = "status-line";
      if (annotation.external_assessment) {
        status.appendChild(renderStatusValue(annotation, "cancer_associated", "Cancer associated"));
      }
      external.tags.forEach((tag) => status.appendChild(tag));
      if (status.children.length) card.appendChild(status);
      external.notes.forEach((note) => card.appendChild(note));
    }
    const reasonRow = document.createElement("div");
    reasonRow.className = "field-row field-row-highlight";
    reasonRow.innerHTML = `
      <span class="field-row-label">Reason</span>
      <div class="field-row-value">${escapeHtml(reason)}</div>
    `;
    card.appendChild(reasonRow);
    const retryNote = state.annotationRetryNotes.get(normalizedRetryToken(annotation.gene));
    if (retryNote) {
      const noteRow = document.createElement("div");
      noteRow.className = "field-row annotation-retry-note";
      noteRow.innerHTML = `
        <span class="field-row-label">Retry</span>
        <div class="field-row-value">${escapeHtml(retryNote)}</div>
      `;
      card.appendChild(noteRow);
    }
    uiTrack().surfaced(card, { ...geneTrackContext(annotation, "no_result", index), section: "gene_card" });
    const submittedNote = renderSubmittedInputNote(annotation.resolved_inputs);
    if (submittedNote) card.querySelector(".annotation-heading").appendChild(submittedNote);
    // Curators can make the call for a gene the pipeline couldn't decide.
    const editCall = curationCallEditButton(geneCurationSubject(annotation), annotation);
    if (editCall) card.querySelector(".annotation-card-meta").appendChild(editCall);
    const summary = String(annotation.gene_summary || "").trim();
    if (summary) {
      const summaryRow = document.createElement("div");
      summaryRow.className = "field-row";
      summaryRow.innerHTML = `
        <span class="field-row-label">Interpreted gene summary</span>
        <div class="field-row-value">${escapeHtml(summary)}</div>
      `;
      uiTrack().observe(summaryRow, { section: "gene_summary" });
      card.appendChild(summaryRow);
    }
    const evidence = renderSupportingEvidence(annotation);
    if (evidence) card.appendChild(evidence);
    if (!isError) {
      const partnerPrecedent = renderFusionPartnerPrecedent(annotation);
      if (partnerPrecedent) card.appendChild(partnerPrecedent);
    }
    list.appendChild(card);
  });

  elements.resultsWindow.replaceChildren(list);
  rebuildGeneIndex(hiddenAnnotations.map(geneIndexEntryForAnnotation));
}

// Besides the symbol, a gene's sidebar entry is findable by the fusions it
// came from and by any submitted input the server rewrote to it (the
// "— from ENST…/NM_…" note on its card).
function geneIndexEntryForAnnotation(annotation) {
  const submitted = (annotation.resolved_inputs || [])
    .filter((entry) => entry && entry.input && entry.input !== entry.resolved)
    .map((entry) => entry.input);
  return {
    targetId: `gene-${annotation.gene}`,
    label: annotation.gene,
    searchTerms: [...(annotation.fusions || []), ...submitted],
  };
}

let _fusionSectionResultKey = null;
const _fusionSectionOpen = new Map();

function resetFusionEvidenceSections(resultKey = null) {
  _fusionSectionResultKey = resultKey;
  _fusionSectionOpen.clear();
}

function fusionEvidencePmidCount(item) {
  return item.retrieved_count || (item.pmids || []).length;
}

// "TP53 — from ENST00000269305" for each input the server rewrote (Ensembl
// IDs resolved to symbols), plus that input's warnings. Text only: these
// strings echo user input, so never go through innerHTML.
function renderSubmittedInputNote(resolutions) {
  const rows = (resolutions || []).filter(
    (entry) => entry && entry.input && (entry.input !== entry.resolved || (entry.warnings || []).length),
  );
  if (!rows.length) return null;
  const note = document.createElement("div");
  note.className = "subtle submitted-input-note";
  rows.forEach((entry) => {
    if (entry.input !== entry.resolved) {
      const line = document.createElement("div");
      line.textContent = `${entry.resolved} — from ${entry.input}`;
      note.appendChild(line);
    }
    (entry.warnings || []).forEach((warning) => {
      const line = document.createElement("div");
      line.className = "submitted-input-warning";
      line.textContent = warning;
      note.appendChild(line);
    });
  });
  return note;
}

function fusionEvidenceInputNote(item) {
  return renderSubmittedInputNote(item.input ? [{ input: item.input, resolved: item.fusion, warnings: [] }] : []);
}

function renderFusionEvidenceView(fusionEvidence) {
  const resultKey = state.currentResult?.run_id || state.currentResult;
  if (_fusionSectionResultKey !== resultKey) resetFusionEvidenceSections(resultKey);
  const items = fusionEvidence || [];
  if (!items.length) {
    renderEmptyState(
      state.fusionEvidenceStatus === "running" ? "Fusion evidence loading" : "No fusion evidence",
      state.fusionEvidenceStatus === "running"
        ? "Exact fusion-pair PubMed retrieval is running in the background."
        : "No fusion-level evidence has been retrieved for this run.",
    );
    return;
  }

  const list = document.createElement("div");
  list.className = "annotation-list fusion-evidence-list";
  const curationBanner = renderCurationUnavailableBanner(state.currentResult);
  if (curationBanner) list.appendChild(curationBanner);

  const indexEntries = [];
  fusionEvidenceSections(items).forEach(({ label, key, items: sectionItems, collapsed }) => {
    const section = document.createElement("section");
    section.className = "fusion-evidence-section";
    uiTrack().surfaced(section, {
      surface: "fusion_evidence", subject_kind: "none", tab: "fusion", section: "fusion_section", item_id: key,
    });
    const heading = appendFusionText(section, "h3", "fusion-section-heading");
    const toggle = appendFusionText(heading, "button", "fusion-section-toggle", `${label} (${sectionItems.length})`);
    toggle.type = "button";
    if (label === "Lookup failed" && state.canModifyRun) {
      const retry = appendFusionText(
        heading,
        "button",
        "retry-failed-fusions",
        state.fusionEvidenceStatus === "running" && !state.rerunningFusionEvidenceKey
          ? "Retrying..." : "Retry failed lookups",
      );
      retry.type = "button";
      retry.disabled = state.fusionEvidenceStatus === "running";
      retry.addEventListener("click", () => {
        retryFailedFusionEvidence().catch(() => {});
      });
    }
    const cards = document.createElement("div");
    cards.className = "annotation-list fusion-section-cards";
    cards.id = `fusion-section-${list.children.length}`;
    toggle.setAttribute("aria-controls", cards.id);
    const setOpen = (open) => {
      toggle.setAttribute("aria-expanded", String(open));
      cards.hidden = !open;
      _fusionSectionOpen.set(label, open);
    };
    setOpen(_fusionSectionOpen.get(label) ?? !collapsed);
    toggle.addEventListener("click", (event) => {
      setOpen(cards.hidden);
      uiTrack().toggled(section, !cards.hidden, event);
    });
    sectionItems.forEach((item) => {
      const card = renderFusionEvidenceCard(item);
      uiTrack().surfaced(card, {
        surface: "fusion_evidence", subject_kind: "fusion", subject_id: item.fusion, tab: "fusion",
        section: "fusion_card", position: items.indexOf(item), display_position: indexEntries.length,
        tumor_type_given: Boolean(item.tumor_type),
      });
      // Include an ordinal so distinct fusion spellings cannot collide after sanitizing.
      card.id = `fusion-${cssSafeId(item.fusion)}-${indexEntries.length}`;
      cards.appendChild(card);
      indexEntries.push({
        targetId: card.id, label: item.fusion, count: fusionEvidencePmidCount(item), section: label,
        searchTerms: item.input ? [item.input] : [],
      });
    });
    section.appendChild(cards);
    list.appendChild(section);
  });

  elements.resultsWindow.replaceChildren(list);
  rebuildGeneIndex(indexEntries);
}

function fusionEvidenceSections(items) {
  const sections = new Map();
  items.forEach((item) => {
    let label;
    let order;
    let key; // stable tracking id; the label can carry the tumor type
    if (item.retrieval_status === "skipped") {
      label = "Exact-pair search skipped";
      order = 3.5;
      key = "skipped";
    } else if (item.retrieval_status === "failed" || (item.partial && (!item.literature_scope || item.literature_scope === "no_literature"))) {
      label = "Lookup failed";
      order = 4;
      key = "failed";
    } else if (item.literature_scope === "no_literature") {
      label = "No literature found";
      order = 3;
      key = "no_literature";
    } else if (item.literature_scope === "requested_tumor" && item.tumor_type) {
      label = `Found in ${item.tumor_type}`;
      order = 0;
      key = "requested_tumor";
    } else if (item.literature_scope === "other_or_unspecified" && item.tumor_type) {
      label = "Found in other tumor types";
      order = 1;
      key = "other_tumor";
    } else if (item.literature_scope === "any_tumor") {
      label = "Literature found";
      order = 0;
      key = "any_tumor";
    } else if (item.literature_scope || (item.pmids || []).length || item.retrieved_count > 0) {
      label = "Literature found — not classified by tumor type";
      order = 2;
      key = "unclassified";
    } else {
      label = "No literature found";
      order = 3;
      key = "no_literature";
    }
    if (!sections.has(label)) {
      sections.set(label, { label, key, order, collapsed: label === "No literature found", items: [] });
    }
    sections.get(label).items.push(item);
  });
  return [...sections.values()].sort((a, b) => a.order - b.order);
}

function appendFusionText(parent, tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  if (text !== undefined) node.textContent = text;
  parent.appendChild(node);
  return node;
}

function renderFusionEvidenceCard(item) {
  const card = document.createElement("article");
  card.className = "annotation-card fusion-evidence-card";
  const pmids = item.pmids || [];
  const header = appendFusionText(card, "header", "fusion-section-card-header");
  const heading = appendFusionText(header, "div", "annotation-heading");
  appendFusionText(heading, "h4", "fusion-section-card-name", item.fusion);
  appendFusionText(heading, "div", "subtle", item.tumor_type || "Any tumor type");
  const inputNote = fusionEvidenceInputNote(item);
  if (inputNote) heading.appendChild(inputNote);
  const meta = appendFusionText(header, "div", "annotation-card-meta");
  const key = fusionEvidenceKey(item);
  if (state.canModifyRun && item.retrieval_status !== "skipped") {
    const rerunning = state.fusionEvidenceStatus === "running" && state.rerunningFusionEvidenceKey === key;
    const rerun = appendFusionText(meta, "button", "rerun-fusion-evidence", rerunning ? "Re-running..." : "Re-run");
    rerun.type = "button";
    rerun.title = "Re-run this fusion's evidence lookup, bypassing cached results";
    rerun.disabled = state.fusionEvidenceStatus === "running";
    if (rerunning) card.setAttribute("aria-busy", "true");
    rerun.addEventListener("click", () => { rerunFusionEvidence(item).catch(() => {}); });
  }
  const rerunError = state.fusionEvidenceRerunError;
  if (rerunError?.key === key && rerunError.runId === (state.currentResult?.run_id || null)) {
    const error = appendFusionText(card, "p", "fusion-rerun-error", rerunError.message);
    error.setAttribute("role", "alert");
  }
  appendFusionText(meta, "span", `review-badge ${item.well_supported ? "high" : "low"}`,
    item.retrieval_status === "skipped" ? "Search skipped" : item.well_supported ? "Well supported" : "Exploratory");
  if (item.partial) appendFusionText(meta, "span", "status-pill", "Partial lookup");
  const count = fusionEvidencePmidCount(item);
  appendFusionText(meta, "span", "status-pill", `${count} PMID${count === 1 ? "" : "s"}`);
  if (item.literature_scope === "requested_tumor" && item.tumor_type && item.retrieval_status !== "failed") {
    appendFusionText(card, "p", "fusion-tumor-match",
      `Mentions ${item.tumor_type} in ${(item.requested_tumor_pmids || []).length} of ${pmids.length} papers`);
  }
  const interpretation = appendFusionText(card, "div", "field-row field-row-highlight");
  appendFusionText(interpretation, "span", "field-row-label", "Fusion interpretation");
  appendFusionText(interpretation, "div", "field-row-value", item.interpretation || "No interpretation available.");
  // Absent when GFO scoring is off: render nothing so the card is unchanged.
  const oncogenicity = renderFusionOncogenicity(item.oncogenicity);
  if (oncogenicity) card.appendChild(oncogenicity);
  const curationSubject = fusionCurationSubject(item);
  const curationPanel = renderCurationPanel(curationSubject, item);
  if (curationPanel) header.after(curationPanel);
  const evidence = appendFusionText(card, "div", "supporting-evidence fusion-supporting-evidence");
  // Curators only: curationEditButton returns null unless /auth/me can_curate.
  const editEvidence = curationEditButton(curationSubject, "evidence", "Edit evidence");
  if (editEvidence) evidence.appendChild(editEvidence);
  if (pmids.length) {
    const links = appendFusionText(evidence, "div", "citation-links");
    appendFusionText(links, "span", "field-label", "Retrieved PMIDs");
    const linkRow = appendFusionText(links, "div", "citation-link-list");
    pmids.forEach((pmid) => linkRow.appendChild(makePubMedLink(pmid)));
    uiTrack().observe(links, { section: "retrieved_pmids" });
  }
  if (item.evidence_cards?.length) {
    const cardList = appendFusionText(evidence, "div", "evidence-card-list");
    item.evidence_cards.forEach((paper) => {
      const paperCard = appendFusionText(cardList, "article", "evidence-card");
      uiTrack().observe(paperCard, { section: "fusion_paper", item_id: paper.pmid });
      const topline = appendFusionText(paperCard, "div", "evidence-card-topline");
      const pill = appendFusionText(topline, "span", "pmid-pill");
      const link = makePubMedLink(paper.pmid);
      // Topline links retain the existing plain-link appearance, unlike the
      // rounded pills in the separate Retrieved PMIDs list.
      link.className = "";
      link.textContent = `PMID ${paper.pmid}`;
      pill.appendChild(link);
      if (paper.abstract) {
        const tooltip = appendFusionText(pill, "span", "pmid-abstract-tooltip");
        tooltip.setAttribute("role", "tooltip");
        appendFusionText(tooltip, "span", "pmid-abstract-tooltip-label", "Abstract");
        appendFusionText(tooltip, "span", "", paper.abstract);
      }
      appendFusionText(topline, "span", "review-badge context",
        String(paper.evidence_type || "fusion").replace(/_/g, " "));
      appendFusionText(paperCard, "h5", "", paper.title || "Untitled PubMed record");
      appendFusionText(paperCard, "p", "evidence-card-meta", paper.journal || "Journal unavailable");
      if (paper.is_preprint) {
        const notice = appendFusionText(paperCard, "p", "evidence-preprint-notice");
        appendFusionText(notice, "span", "review-badge preprint", "Preprint – not peer-reviewed");
      }
      if (paper.matched_via_alias && paper.alias_matches?.length) {
        const notice = appendFusionText(paperCard, "p", "evidence-alias-notice");
        appendFusionText(notice, "span", "review-badge alias-match", "Found via alias");
        appendFusionText(notice, "span", "evidence-alias-notice-detail",
          paper.alias_matches.map((match) => `${match.alias} (${match.gene})`).join(", "));
      }
      if (paper.requested_tumor_terms?.length) {
        appendFusionText(paperCard, "p", "fusion-tumor-match", `Matched tumor terms: ${paper.requested_tumor_terms.join(", ")}`);
      }
      if (paper.selected_reason) appendFusionText(paperCard, "p", "", paper.selected_reason);
      if (paper.quote) appendFusionText(paperCard, "blockquote", "", paper.quote);
    });
  }
  const partnerPrecedent = renderFusionPartnerPrecedentForFusionEvidence(item);
  if (partnerPrecedent) evidence.appendChild(partnerPrecedent);
  return card;
}

// --- VICC Gene Fusion Oncogenicity (GFO) classification -------------------
// Renders FusionEvidenceResult.oncogenicity (src/models/schema.py
// FusionOncogenicityClassification). All model/evidence text goes through
// textContent (appendFusionText); PMIDs use makePubMedLink without an abstract,
// which builds its link with DOM properties only.
const GFO_CLASS_STYLES = {
  "Benign": "benign",
  "Likely benign": "likely-benign",
  "VUS": "vus",
  "Likely oncogenic": "likely-oncogenic",
  "Oncogenic": "oncogenic",
};
const GFO_SOURCE_LABELS = {
  "peer-reviewed publication": "peer-reviewed",
  "case report": "case report",
  "database": "database",
  "preprint": "preprint",
};
const GFO_PMID_PATTERN = /^\d{1,9}$/;
const GFO_ADJACENCY_NOTE = "Adjacency cutoff is provisional — the VICC panel has not defined 'adjacent'.";
const GFO_QUALITATIVE_LABEL = "Qualitative assessment — no class (neither partner previously described in fusions)";

function gfoNumber(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return null;
  // Criterion 7's decay can be fractional; never show float noise.
  return Math.round(number * 100) / 100;
}

// Signed points for display: +2, −4 (true minus sign), 0. `ascii` uses "-" for exports.
function formatGfoPoints(value, { ascii = false } = {}) {
  const number = gfoNumber(value);
  if (number === null) return "";
  if (number === 0) return "0";
  const magnitude = String(Math.abs(number));
  return `${number > 0 ? "+" : ascii ? "-" : "−"}${magnitude}`;
}

function formatGfoTotal(value) {
  const number = gfoNumber(value);
  if (number === null) return "";
  const text = number < 0 ? `−${Math.abs(number)}` : String(number);
  return `${text} pt${Math.abs(number) === 1 ? "" : "s"}`;
}

function formatGfoBasePairs(value) {
  const number = Number(value);
  return value === null || value === undefined || !Number.isFinite(number)
    ? "unavailable"
    : `${Math.round(number).toLocaleString("en-US")} bp`;
}

function gfoOutcomeText(outcome) {
  return String(outcome ?? "").replace(/_/g, " ");
}

function sortedGfoCriteria(oncogenicity) {
  return [...(oncogenicity.criteria || [])].sort((a, b) => (a.number || 0) - (b.number || 0));
}

// The points a criterion would carry: the scored value, or the informational
// value kept in inputs when the scenario zeroes display points.
function gfoCriterionPointPair(criterion, scored) {
  const inputs = criterion.inputs || {};
  const points = scored ? criterion.points : inputs.informational_points;
  let strict = scored ? criterion.strict_points : inputs.informational_strict_points;
  if (strict === null || strict === undefined) strict = points;
  return { points, strict };
}

function renderGfoStatus(section, oncogenicity) {
  const status = appendFusionText(section, "div", "fusion-gfo-status");
  if (oncogenicity.scenario === "scored") {
    const style = GFO_CLASS_STYLES[oncogenicity.classification] || "unknown";
    appendFusionText(status, "span", `review-badge fusion-gfo-badge gfo-class-${style}`,
      `${oncogenicity.classification || "Unclassified"} · ${formatGfoTotal(oncogenicity.total_points)}`);
  } else if (oncogenicity.scenario === "qualitative") {
    appendFusionText(status, "span", "review-badge fusion-gfo-badge gfo-qualitative", GFO_QUALITATIVE_LABEL);
  } else {
    appendFusionText(status, "span", "review-badge fusion-gfo-badge gfo-unscored", "Not scored");
  }
  const version = appendFusionText(status, "span", "fusion-gfo-rubric subtle",
    `Rubric ${oncogenicity.rubric_version || "unknown"}`);
  version.title = `VICC GFO rubric version: ${oncogenicity.rubric_version || "unknown"}`;
  if (oncogenicity.scenario === "qualitative" && oncogenicity.qualitative_assessment) {
    appendFusionText(section, "p", "fusion-gfo-qualitative", oncogenicity.qualitative_assessment);
  }
  if (oncogenicity.scenario === "unscored") {
    appendFusionText(section, "p", "fusion-gfo-unscored-reason",
      `Reason: ${oncogenicity.unscored_reason || "No reason was given."}`);
  }
}

function appendGfoEvidence(cell, sources, plainEvidence) {
  const list = appendFusionText(cell, "ul", "fusion-gfo-evidence-list");
  if (sources?.length) {
    sources.forEach((source) => {
      const entry = appendFusionText(list, "li", "fusion-gfo-evidence");
      const type = source.source_type === "preprint" ? "preprint" : "context";
      appendFusionText(entry, "span", `review-badge ${type} fusion-gfo-source`,
        GFO_SOURCE_LABELS[source.source_type] || String(source.source_type || "unknown source"));
      appendFusionText(entry, "span", "fusion-gfo-evidence-text", source.text || "");
    });
  } else {
    (plainEvidence || []).forEach((text) => appendFusionText(list, "li", "fusion-gfo-evidence", text));
  }
  if (!list.children.length) appendFusionText(list, "li", "subtle", "—");
}

function appendGfoCitations(cell, pmidLists, civicEntries) {
  const pmids = uniqueValues(pmidLists.flat().filter(Boolean).map(String));
  const civic = uniqueValues((civicEntries || []).filter(Boolean).map(String));
  if (pmids.length) {
    const row = appendFusionText(cell, "div", "citation-link-list");
    pmids.forEach((pmid) => {
      // Only a real PMID becomes a link; anything else is shown as inert text.
      if (GFO_PMID_PATTERN.test(pmid)) {
        row.appendChild(makePubMedLink(pmid));
      } else {
        const invalid = appendFusionText(row, "span", "review-badge quality-warning fusion-gfo-invalid-pmid",
          `Invalid PMID: ${pmid}`);
        invalid.title = "Not a PubMed ID; not linked";
      }
    });
  }
  if (civic.length) appendFusionText(cell, "div", "fusion-gfo-civic", `CIViC: ${civic.join(", ")}`);
  if (!pmids.length && !civic.length) appendFusionText(cell, "span", "subtle", "—");
}

function appendGfoFrameDetail(cell, criterion) {
  const inputs = criterion.inputs || {};
  const detail = appendFusionText(cell, "div", "fusion-gfo-detail fusion-gfo-frame");
  appendFusionText(detail, "div", "", `Observed frame: ${inputs.observed_frame_status || "unknown"}`);
  const priors = Object.entries(inputs.prior_frames_by_partner || {})
    .map(([partner, frames]) => `${partner}: ${(Array.isArray(frames) ? frames : [frames]).join(", ")}`);
  appendFusionText(detail, "div", "",
    `Compared against previously reported frame(s): ${priors.length ? priors.join("; ") : "none reported"}`);
}

function appendGfoReadThroughDetail(cell, criterion, scored) {
  const inputs = criterion.inputs || {};
  const detail = appendFusionText(cell, "div", "fusion-gfo-detail fusion-gfo-readthrough");
  appendFusionText(detail, "div", "", `Distance between genes: ${formatGfoBasePairs(inputs.distance_bp)}`);
  appendFusionText(detail, "div", "", `Adjacency cutoff used: ${formatGfoBasePairs(inputs.cutoff_bp)}`);
  const { points, strict } = gfoCriterionPointPair(criterion, scored);
  if (points !== null && points !== undefined) {
    appendFusionText(detail, "div", "",
      `Decayed points: ${formatGfoPoints(points)} · strict-rubric value: ${formatGfoPoints(strict)}`);
  }
  appendFusionText(detail, "p", "fusion-gfo-provisional-note", GFO_ADJACENCY_NOTE);
}

function appendGfoModelClaim(cell, claim) {
  const box = appendFusionText(cell, "div", "fusion-gfo-model-claim");
  appendFusionText(box, "div", "fusion-gfo-model-claim-label",
    `Model suggested: ${gfoOutcomeText(claim.outcome)} (not scored — evidence lookup failed)`);
  if (claim.rationale) appendFusionText(box, "div", "", claim.rationale);
  const pmids = uniqueValues([...(claim.pmids || []), ...(claim.evidence_sources || []).flatMap((s) => s.pmids || [])]);
  if (pmids.length) appendFusionText(box, "div", "", `Model-cited PMIDs: ${pmids.join(", ")}`);
}

function renderGfoCriteriaTable(oncogenicity) {
  const criteria = sortedGfoCriteria(oncogenicity);
  if (!criteria.length) return null;
  const scored = oncogenicity.scenario === "scored";
  const details = document.createElement("details");
  details.className = "clinical-actionability-breakdown fusion-gfo-breakdown";
  uiTrack().details(details, { section: "gfo_criteria" });
  appendFusionText(details, "summary", "clinical-actionability-breakdown-summary",
    scored ? "Score derivation (criteria C1–C8)" : "Criteria (C1–C8, not scored)");
  const wrap = appendFusionText(details, "div", "fusion-gfo-table-wrap");
  const table = appendFusionText(wrap, "table", "fusion-gfo-criteria");
  const headRow = appendFusionText(appendFusionText(table, "thead", ""), "tr", "");
  ["Criterion", "Outcome", "Points", "Rationale", "Evidence", "PMIDs / CIViC"]
    .forEach((label) => appendFusionText(headRow, "th", "", label));
  const body = appendFusionText(table, "tbody", "");
  criteria.forEach((criterion) => {
    const row = appendFusionText(body, "tr", `fusion-gfo-criterion gfo-c${criterion.number}`);
    const name = appendFusionText(row, "td", "fusion-gfo-name");
    appendFusionText(name, "strong", "", `C${criterion.number}`);
    appendFusionText(name, "span", "", ` ${criterion.label || criterion.code || ""}`);
    appendFusionText(row, "td", "fusion-gfo-outcome", gfoOutcomeText(criterion.outcome));
    const pointsCell = appendFusionText(row, "td", "fusion-gfo-points");
    if (scored) {
      const sign = gfoNumber(criterion.points);
      pointsCell.textContent = formatGfoPoints(criterion.points);
      pointsCell.className += sign > 0 ? " positive" : sign < 0 ? " negative" : "";
    } else {
      pointsCell.textContent = "—";
      pointsCell.title = "Not scored in this scenario";
    }
    const rationale = appendFusionText(row, "td", "fusion-gfo-rationale");
    appendFusionText(rationale, "div", "", criterion.rationale || "");
    if (criterion.number === 5) appendGfoFrameDetail(rationale, criterion);
    if (criterion.number === 7) appendGfoReadThroughDetail(rationale, criterion, scored);
    if (criterion.model_claim) appendGfoModelClaim(rationale, criterion.model_claim);
    appendGfoEvidence(appendFusionText(row, "td", "fusion-gfo-evidence-cell"),
      criterion.evidence_sources, criterion.evidence);
    const sources = criterion.evidence_sources || [];
    appendGfoCitations(appendFusionText(row, "td", "fusion-gfo-citations"),
      [criterion.pmids || [], ...sources.map((source) => source.pmids || [])],
      sources.flatMap((source) => source.civic_entries || []));
  });
  return details;
}

function renderFusionOncogenicity(oncogenicity) {
  if (!oncogenicity || typeof oncogenicity !== "object") return null;
  const section = document.createElement("section");
  section.className = "fusion-gfo";
  appendFusionText(section, "h5", "fusion-gfo-title", "VICC GFO oncogenicity (experimental)");
  renderGfoStatus(section, oncogenicity);
  const table = renderGfoCriteriaTable(oncogenicity);
  if (table) section.appendChild(table);
  const gaps = oncogenicity.evidence_gaps || [];
  const warnings = oncogenicity.warnings || [];
  if (warnings.length || gaps.length) {
    const box = appendFusionText(section, "div", "fusion-gfo-warnings");
    appendFusionText(box, "span", "field-label", "Warnings");
    const list = appendFusionText(box, "ul", "");
    warnings.forEach((warning) => appendFusionText(list, "li", "", warning));
    if (gaps.length) appendFusionText(list, "li", "", `Evidence gaps: ${gaps.join("; ")}`);
  }
  return section;
}

function cssSafeId(value) {
  return String(value || "").replace(/[^a-zA-Z0-9_-]/g, "-");
}

// Shared hover/focus tooltip markup for a PMID pill, so a curator can read
// the paper's abstract without leaving the page. Returns "" when there's no
// abstract to show, so callers can splice it in unconditionally.
function pmidAbstractTooltipHtml(abstract) {
  if (!abstract) return "";
  return `
    <span class="pmid-abstract-tooltip" role="tooltip">
      <span class="pmid-abstract-tooltip-label">Abstract</span>
      ${escapeHtml(abstract)}
    </span>
  `;
}

// A plain PMID link, used throughout for "Retrieved PMIDs"/"Cited on
// PubMed"/etc. lists. Pass `abstract` (when known for that pmid) to get the
// same hover tooltip evidence cards show; omit it for an ordinary pill.
function makePubMedLink(pmid, abstract) {
  const href = `https://pubmed.ncbi.nlm.nih.gov/${encodeURIComponent(pmid)}/`;
  if (!abstract) {
    const a = document.createElement("a");
    a.href = href;
    a.target = "_blank";
    a.rel = "noreferrer";
    a.className = "citation-link";
    a.textContent = pmid;
    return a;
  }
  const wrapper = document.createElement("span");
  wrapper.className = "pmid-pill";
  wrapper.innerHTML = `
    <a href="${href}" target="_blank" rel="noreferrer" class="citation-link">${escapeHtml(pmid)}</a>
    ${pmidAbstractTooltipHtml(abstract)}
  `;
  return wrapper;
}

// Evidence-card PMID link + evidence-type badge, with the paper's abstract
// (when available) shown in a hover/focus tooltip so curators can read it
// without leaving the page.
function evidenceCardTopline(pmid, evidenceType, abstract) {
  return `
    <div class="evidence-card-topline">
      <span class="pmid-pill">
        <a href="https://pubmed.ncbi.nlm.nih.gov/${encodeURIComponent(pmid)}/" target="_blank" rel="noreferrer">PMID ${escapeHtml(pmid)}</a>
        ${pmidAbstractTooltipHtml(abstract)}
      </span>
      <span class="review-badge context">${escapeHtml(evidenceType)}</span>
    </div>
  `;
}

// Visible callout for a fusion evidence card matched only through an HGNC
// alias/legacy gene symbol (e.g. KAT6A found via "MOZ"), so a clinician
// reading the paper knows it was retrieved under legacy nomenclature rather
// than assuming an unambiguous literal match. Returns "" for a literal match.
// is_preprint is optional on the API response: cards from cached annotations
// computed before it existed simply render without the badge.
function preprintBadgeHtml(evidenceCard) {
  if (!evidenceCard.is_preprint) return "";
  return `
    <p class="evidence-preprint-notice">
      <span class="review-badge preprint">Preprint – not peer-reviewed</span>
    </p>
  `;
}

function aliasMatchNoticeHtml(evidenceCard) {
  const matches = evidenceCard.alias_matches || [];
  if (!evidenceCard.matched_via_alias || !matches.length) return "";
  const detail = matches.map((m) => `${escapeHtml(m.alias)} (${escapeHtml(m.gene)})`).join(", ");
  return `
    <p class="evidence-alias-notice">
      <span class="review-badge alias-match">Found via alias</span>
      <span class="evidence-alias-notice-detail">${detail}</span>
    </p>
  `;
}

// ---------------------------------------------------------------------------
// OncoTagger (assessment mode): whose verdict this is, and its papers
// ---------------------------------------------------------------------------
// annotation.external_assessment: OncoTagger's verdict was reused; ACGC only
//   read its papers and wrote the summary.
// annotation.external_evidence: OncoTagger only contributed papers; the verdict
//   is ACGC's, so OncoTagger's class is neither sent nor shown.
// Both are absent for every other gene and for older saved runs, which then
// render exactly as before.

const EXTERNAL_EVIDENCE_FLAG = "oncotagger_evidence_context";
// Generic badges that say less clearly what renderExternalVerdict shows.
const EXTERNAL_VERDICT_FLAGS = new Set([
  "external_assessment_used",
  "assessment_disagreement",
  "assessment_rationale_incomplete",
  EXTERNAL_EVIDENCE_FLAG,
]);
const ACGC_READING_REASONS = {
  acgc_reading_finds_no_cancer_association: "ACGC read the same papers and found no link to cancer.",
  acgc_reading_finds_evidence_insufficient:
    "ACGC read the same papers and found the evidence for a cancer link too weak or too sparse.",
  acgc_reading_finds_cancer_association: "ACGC read the same papers and found a link to cancer.",
};

function externalProducerName(record) {
  const producer = String(record.producer || "").trim();
  return producer.toLowerCase() === "oncotagger" ? "OncoTagger" : producer || "External assessment";
}

// [{ pmid, title }]. Records saved before `papers` existed only list PMIDs;
// their titles come from the evidence cards when those are loaded.
function externalPaperList(annotation, record) {
  if (Array.isArray(record.papers)) return record.papers.filter((paper) => paper?.pmid);
  const titles = new Map((annotation.evidence_cards || []).map((card) => [card.pmid, card.title]));
  return (record.fetched_pmids || []).map((pmid) => ({ pmid, title: titles.get(pmid) || "" }));
}

// Why ACGC has not checked a reused verdict, or null when it has.
function externalNotCheckedReason(annotation, record) {
  const name = externalProducerName(record);
  if (record.rationale_status === "pmid_fetch_failed") {
    return `${name}'s papers could not be fetched from PubMed, so ACGC has not checked this verdict.`;
  }
  if (!externalPaperList(annotation, record).length) {
    return `None of ${name}'s papers could be used, so ACGC has not checked this verdict.`;
  }
  if (record.rationale_status && record.rationale_status !== "complete") {
    return "ACGC could not finish reading the papers, so it has not checked this verdict.";
  }
  return null;
}

function externalTag(text, kind) {
  const tag = document.createElement("span");
  tag.className = `review-badge ${kind}`;
  tag.textContent = text;
  return tag;
}

function externalNote(text) {
  const note = document.createElement("p");
  note.className = "external-verdict-note";
  note.textContent = text;
  return note;
}

// { tags, notes } for an OncoTagger gene, or null. Shared by the Results and
// No result cards: tags go beside the cancer-associated verdict, notes below.
function renderExternalVerdict(annotation) {
  const curatorCall = curatedCall(annotation) !== null;
  const record = annotation.external_assessment;
  if (!record) {
    if (!annotation.external_evidence) return null;
    // After an error there is no verdict; after a curator's call it isn't ACGC's.
    const acgcVerdict = !annotation.error && !curatorCall;
    return { tags: acgcVerdict ? [externalTag("Verdict by ACGC", "context")] : [], notes: [] };
  }

  const name = externalProducerName(record);
  const exactClass = String(record.headline_class || "").trim();
  const notChecked = externalNotCheckedReason(annotation, record);
  const tags = [];
  const notes = [];
  if (curatorCall) {
    const verdict = formatFieldValue(record.cancer_relevant, "boolean");
    tags.push(externalTag(
      `${name} verdict was ${verdict}${exactClass ? ` (${exactClass})` : ""}`, "external-verdict past",
    ));
  } else {
    tags.push(externalTag(exactClass ? `${name} ${exactClass}` : name, "external-verdict"));
  }
  const credits = [curatorCall ? "" : `Verdict by ${name}`, notChecked ? "" : "Summary by ACGC"].filter(Boolean);
  if (credits.length) notes.push(externalNote(credits.join(" · ")));

  if (notChecked) {
    tags.push(externalTag("Not checked by ACGC", "quality-warning"));
    notes.push(externalNote(notChecked));
    return { tags, notes };
  }
  // `disagreement` is also true when no paper or citation could be verified;
  // only ACGC's own reading of the papers is a disagreement.
  const reasons = (record.disagreement_reasons || []).filter((reason) =>
    String(reason).startsWith("acgc_reading_")
  );
  if (reasons.length) {
    const warning = document.createElement("div");
    warning.className = "external-disagreement";
    warning.setAttribute("role", "note");
    const title = document.createElement("strong");
    title.textContent = "ACGC's reading disagrees";
    warning.appendChild(title);
    const texts = reasons.map((reason) => ACGC_READING_REASONS[reason] || "ACGC read the same papers differently.");
    if (!curatorCall) texts.push(`The verdict shown is still ${name}'s.`);
    const detail = document.createElement("p");
    detail.textContent = [...new Set(texts)].join(" ");
    warning.appendChild(detail);
    notes.push(warning);
  }
  return { tags, notes };
}

// "Papers from OncoTagger (n)", at the top of Supporting Evidence, or null.
function renderExternalPapers(annotation) {
  const evidenceOnly = !annotation.external_assessment;
  const record = annotation.external_assessment || annotation.external_evidence;
  if (!record) return null;
  const name = externalProducerName(record);
  const papers = externalPaperList(annotation, record);

  const block = document.createElement("div");
  block.className = "external-papers";
  const label = document.createElement("span");
  label.className = "field-label";
  label.textContent = `Papers from ${name} (${papers.length})`;
  block.appendChild(label);

  if (!papers.length) {
    const tried = evidenceOnly ? record.tried_pmids : record.supplied_pmids;
    block.appendChild(externalNote(
      record.error || record.rationale_status === "pmid_fetch_failed"
        ? `Fetching ${name}'s papers from PubMed failed. They may exist; they were not read.`
        : tried?.length
          ? `None of ${name}'s papers could be used (not found in PubMed, retracted or without an abstract).`
          : `${name} lists no supporting paper for this gene.`
    ));
    return block;
  }
  if (evidenceOnly && record.papers_in_pool === false) {
    block.appendChild(externalNote("Fetched, but not used for this result: ACGC finished the gene without them."));
  }
  const list = document.createElement("ul");
  list.className = "external-paper-list";
  const cited = new Set(annotation.citations || []);
  papers.forEach((paper) => {
    const item = document.createElement("li");
    item.appendChild(makePubMedLink(String(paper.pmid)));
    const title = document.createElement("span");
    title.className = "external-paper-title";
    title.textContent = paper.title || "Title not available";
    item.appendChild(title);
    if (evidenceOnly && cited.has(paper.pmid)) item.appendChild(externalTag("Cited", "high"));
    list.appendChild(item);
  });
  block.appendChild(list);
  return block;
}

// The stored text of an unchecked verdict quotes the assessor's internal rule.
// `text` may come from elsewhere, e.g. an override that has no rationale.
function rationaleForDisplay(annotation, text) {
  const rule = annotation?.external_assessment?.bucket_rule;
  return rule && typeof text === "string" ? text.replaceAll(` (${rule})`, "") : text;
}

function renderSupportingEvidence(annotation) {
  const quotes = annotation.supporting_quotes || [];
  const citations = annotation.citations || [];
  const evidenceCards = annotation.evidence_cards || [];
  const allRetrieved = annotation.retrieved_pmids || [];
  const count = annotation.retrieval_count ?? allRetrieved.length;

  // Curators get the section (and its Edit evidence control) even when empty.
  const editEvidence = curationEditButton(geneCurationSubject(annotation), "evidence", "Edit evidence");
  const externalPapers = renderExternalPapers(annotation);
  const hasOwnEvidence = quotes.length || citations.length || evidenceCards.length || count;
  if (!hasOwnEvidence && !editEvidence && !externalPapers) return null;

  const section = document.createElement("div");
  section.className = "supporting-evidence";

  const headingRow = document.createElement("div");
  headingRow.className = "supporting-evidence-heading-row";
  const heading = document.createElement("h4");
  heading.className = "supporting-evidence-heading";
  heading.textContent = "Supporting Evidence";
  headingRow.appendChild(heading);
  if (editEvidence) headingRow.appendChild(editEvidence);
  section.appendChild(headingRow);
  if (externalPapers) section.appendChild(externalPapers);
  if (!hasOwnEvidence && !editEvidence) return section;

  // Total retrieved PMIDs — collapsible
  if (count > 0) {
    const details = document.createElement("details");
    details.className = "retrieval-details";
    uiTrack().details(details, { section: "retrieved_pmids" });
    const summary = document.createElement("summary");
    summary.className = "retrieval-summary";
    summary.innerHTML = `
      <span class="retrieval-count-label">
        ${count} total retrieved PMID${count === 1 ? "" : "s"}
      </span>
      <span class="retrieval-info-icon" title="Click to expand and see every PMID retrieved during literature search for this gene. A subset of these was selected for synthesis; the PMIDs actually used in the final annotation appear in the Cited on PubMed list below.">ⓘ</span>
    `;
    details.appendChild(summary);

    if (allRetrieved.length) {
      const pmidGrid = document.createElement("div");
      pmidGrid.className = "citation-link-list retrieval-pmid-grid";
      allRetrieved.forEach((pmid) => pmidGrid.appendChild(makePubMedLink(pmid)));
      details.appendChild(pmidGrid);
    }
    section.appendChild(details);
  }

  // Cited PMIDs as PubMed links. evidence_cards (when loaded) already carry
  // each cited pmid's abstract, so reuse it here for the same hover tooltip.
  if (citations.length) {
    const abstractByPmid = new Map(
      evidenceCards.filter((card) => card.abstract).map((card) => [card.pmid, card.abstract])
    );
    const citBlock = document.createElement("div");
    citBlock.className = "citation-links";
    const label = document.createElement("span");
    label.className = "field-label";
    label.textContent = "Cited on PubMed";
    citBlock.appendChild(label);
    const linkRow = document.createElement("div");
    linkRow.className = "citation-link-list";
    citations.forEach((pmid) => linkRow.appendChild(makePubMedLink(pmid, abstractByPmid.get(pmid))));
    citBlock.appendChild(linkRow);
    section.appendChild(citBlock);
  }

  const cardDetails = document.createElement("details");
  cardDetails.className = "evidence-card-details";
  uiTrack().details(cardDetails, { section: "evidence_cards" });
  const cardSummary = document.createElement("summary");
  cardSummary.className = "retrieval-summary";
  cardSummary.innerHTML = `
    <span class="retrieval-count-label">
      ${evidenceCards.length
        ? `${evidenceCards.length} evidence card${evidenceCards.length === 1 ? "" : "s"}`
        : "Evidence cards"}
    </span>
  `;
  cardDetails.appendChild(cardSummary);

  const cardList = document.createElement("div");
  cardList.className = "evidence-card-list";
  if (evidenceCards.length) {
    evidenceCards.forEach((card) => {
      const item = document.createElement("article");
      item.className = "evidence-card";
      uiTrack().observe(item, { section: "evidence_card", item_id: card.pmid });
      const evidenceType = String(card.evidence_type || "other").replace(/_/g, " ");
      item.innerHTML = `
        ${evidenceCardTopline(card.pmid, evidenceType, card.abstract)}
        <h5>${escapeHtml(card.title || "Untitled PubMed record")}</h5>
        <p class="evidence-card-meta">${escapeHtml(card.journal || "Journal unavailable")}</p>
        ${preprintBadgeHtml(card)}
        ${card.selected_reason ? `<p>${escapeHtml(card.selected_reason)}</p>` : ""}
        ${card.quote ? `<blockquote>${escapeHtml(card.quote)}</blockquote>` : ""}
      `;
      cardList.appendChild(item);
    });
  } else {
    const placeholder = document.createElement("div");
    placeholder.className = "lazy-evidence-placeholder";
    placeholder.textContent = `Expand to load evidence cards for ${annotation.gene}.`;
    cardList.appendChild(placeholder);
  }
  cardDetails.appendChild(cardList);
  cardDetails.addEventListener("toggle", () => {
    if (!cardDetails.open || evidenceCards.length) return;
    cardList.replaceChildren(renderLoadingState(`Loading evidence cards for ${annotation.gene}`));
    enrichAnnotationOnDemand(annotation, "evidence cards")
      .then(() => {
        cardList.textContent = "Updating...";
      })
      .catch((error) => {
        cardList.textContent = "Unable to load evidence cards.";
        setMessage(formatRunError(error.message), "error");
      });
  });
  section.appendChild(cardDetails);

  // Grounding quotes — collapsed by default. These are the deepest level
  // of "show your work" (the actual sentences the annotation was derived
  // from) and take real vertical space; curators who want to check the
  // primary source can expand, but the card shouldn't lead with them.
  if (quotes.length) {
    const quoteDetails = document.createElement("details");
    quoteDetails.className = "quote-details";
    uiTrack().details(quoteDetails, { section: "supporting_quotes" });
    const quoteSummary = document.createElement("summary");
    quoteSummary.className = "quote-summary retrieval-summary";
    quoteSummary.innerHTML = `
      <span class="retrieval-count-label">
        ${quotes.length} supporting quote${quotes.length === 1 ? "" : "s"}
      </span>
    `;
    quoteDetails.appendChild(quoteSummary);

    const quoteList = document.createElement("div");
    quoteList.className = "quote-list";
    quotes.forEach((q, index) => {
      const blockquote = document.createElement("blockquote");
      blockquote.className = "supporting-quote";
      uiTrack().observe(blockquote, { section: "supporting_quote", item_id: `${q.pmid}:${index}` });
      const p = document.createElement("p");
      p.textContent = q.quote;
      const cite = document.createElement("cite");
      const a = document.createElement("a");
      a.href = `https://pubmed.ncbi.nlm.nih.gov/${encodeURIComponent(q.pmid)}/`;
      a.target = "_blank";
      a.rel = "noreferrer";
      a.textContent = `PMID ${q.pmid}`;
      cite.appendChild(a);
      blockquote.appendChild(p);
      blockquote.appendChild(cite);
      quoteList.appendChild(blockquote);
    });
    quoteDetails.appendChild(quoteList);
    section.appendChild(quoteDetails);
  }

  return section;
}

// ---------------------------------------------------------------------------
// Domains & treatments (on-demand, lazy-loaded fusion context)
// ---------------------------------------------------------------------------

// Structured facts only — domain names/status and drug names come straight
// from the fusion-annotation service response, never through the LLM. This
// keeps latency and clutter off the default card: nothing here fetches until
// a curator explicitly expands the section for a given fusion.
// Submitted input row for an annotated fusion string. The server rewrites
// Ensembl-form inputs (ENST...::ENST..., GENE(ENST...)::...) to symbols, so
// fall back to the submitted form it reports in resolved_inputs.
function lastInputForFusion(annotation, fusion) {
  if (state.lastInputsByFusion[fusion]) return state.lastInputsByFusion[fusion];
  const resolution = (annotation.resolved_inputs || []).find((entry) => entry.resolved === fusion);
  return resolution ? state.lastInputsByFusion[resolution.input] || { fusion: resolution.input } : undefined;
}

function fetchFusionContext(fusionKey, annotation) {
  if (state.fusionContextByFusion[fusionKey]) {
    return state.fusionContextByFusion[fusionKey];
  }
  const requestBody = { fusion: fusionKey, ...(lastInputForFusion(annotation, fusionKey) || {}) };
  const promise = fetch("/v1/fusion-context", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(requestBody),
  })
    .then((response) => {
      if (!response.ok) throw new Error(response.statusText || "Request failed");
      return response.json();
    })
    .catch((error) => {
      delete state.fusionContextByFusion[fusionKey]; // allow retry on next expand
      throw error;
    });
  state.fusionContextByFusion[fusionKey] = promise;
  return promise;
}

function renderDomainPartner(partner) {
  const wrap = document.createElement("div");
  wrap.className = "domain-partner";

  const label = document.createElement("div");
  label.className = "domain-partner-label";
  label.textContent = `${partner.gene} (${partner.side === "five_prime" ? "5′" : "3′"})`;
  wrap.appendChild(label);

  const chipRow = document.createElement("div");
  chipRow.className = "domain-chip-row";
  const addChips = (names, statusClass) => {
    (names || []).forEach((name) => {
      const chip = document.createElement("span");
      chip.className = `domain-chip ${statusClass}`;
      chip.textContent = name;
      chipRow.appendChild(chip);
    });
  };
  addChips(partner.retained_domains, "domain-chip-retained");
  addChips(partner.disrupted_domains, "domain-chip-disrupted");
  addChips(partner.lost_domains, "domain-chip-lost");
  if (!chipRow.children.length) {
    const none = document.createElement("span");
    none.className = "subtle";
    none.textContent = "No domain data";
    chipRow.appendChild(none);
  }
  wrap.appendChild(chipRow);
  return wrap;
}

function renderFusionKnowledge(knowledge) {
  if (!knowledge || !knowledge.therapies?.length) return null;

  const wrap = document.createElement("div");
  wrap.className = "fusion-knowledge";

  const label = document.createElement("span");
  label.className = "field-label";
  label.textContent = "Known treatments";
  wrap.appendChild(label);

  const list = document.createElement("div");
  list.className = "citation-link-list";
  knowledge.therapies.forEach((therapy) => {
    const pill = document.createElement("span");
    pill.className = "review-badge context";
    pill.textContent = therapy;
    list.appendChild(pill);
  });
  wrap.appendChild(list);

  if (knowledge.sources?.length) {
    const sources = document.createElement("div");
    sources.className = "fusion-knowledge-sources subtle";
    sources.textContent = `Source: ${knowledge.sources.join(", ")}`;
    wrap.appendChild(sources);
  }

  return wrap;
}

function renderFusionContextResult(container, response) {
  if (!response.available) {
    container.textContent = "Domain and treatment data is not configured for this deployment.";
    return;
  }
  const context = response.context;
  if (!context || context.error) {
    container.textContent = "Domain and treatment data not available for this fusion.";
    return;
  }

  container.replaceChildren();

  if (context.kinase_gene && context.kinase_domain_status) {
    const kinaseLine = document.createElement("div");
    kinaseLine.className = "domain-kinase-callout";
    kinaseLine.textContent =
      `Kinase domain (${context.kinase_gene}): ${context.kinase_domain_status}`;
    container.appendChild(kinaseLine);
  }

  const partners = document.createElement("div");
  partners.className = "domain-partners";
  partners.appendChild(renderDomainPartner(context.five_prime));
  partners.appendChild(renderDomainPartner(context.three_prime));
  container.appendChild(partners);

  const knowledge = renderFusionKnowledge(context.knowledge);
  if (knowledge) container.appendChild(knowledge);

  if (!knowledge && !context.kinase_gene) {
    const none = document.createElement("div");
    none.className = "subtle";
    none.textContent = "No known treatments reported for this fusion.";
    container.appendChild(none);
  }
}

function renderDomainsAndTreatments(annotation) {
  const fusionKey = annotation.fusions?.[0];
  if (!fusionKey) return null; // singleton gene lookup — no breakpoint to analyze

  const details = document.createElement("details");
  details.className = "retrieval-details";
  uiTrack().details(details, { section: "domains_treatments" });
  const summary = document.createElement("summary");
  summary.className = "retrieval-summary";
  summary.innerHTML = `<span class="retrieval-count-label">Domains &amp; treatments</span>`;
  details.appendChild(summary);

  const body = document.createElement("div");
  body.className = "domain-context-body";
  body.textContent = "Loading…";
  details.appendChild(body);

  let loaded = false;
  details.addEventListener("toggle", () => {
    if (!details.open || loaded) return;
    loaded = true;
    fetchFusionContext(fusionKey, annotation)
      .then((response) => renderFusionContextResult(body, response))
      .catch(() => {
        body.textContent = "Domain and treatment data not available for this fusion.";
        loaded = false; // allow a retry on next expand
      });
  });

  return details;
}

// ---------------------------------------------------------------------------
// OpenEvidence sidecar card — an independent, non-blocking clinical
// reference card fetched from GET /v1/genes/{gene}/openevidence. Always
// starts loading immediately (no click-to-expand), but never blocks
// rendering the core annotation card above it — see applyResultsViewMode.
// ---------------------------------------------------------------------------

// Caps how many /v1/genes/{gene}/openevidence fetches run at once from this
// page. Without this, rendering a large batch result fires one fetch per
// gene card the instant the list mounts — the server has its own limiter
// (settings.openevidence_sidecar_concurrency) protecting the vendor call
// itself, but queuing client-side too avoids opening a pile of simultaneous
// requests (and showing every card's spinner at once) for no benefit.
const OPENEVIDENCE_MAX_CONCURRENT_FETCHES = 3;
let openEvidenceActiveFetchCount = 0;
const openEvidenceFetchQueue = [];

function runOpenEvidenceFetchQueue() {
  while (
    openEvidenceActiveFetchCount < OPENEVIDENCE_MAX_CONCURRENT_FETCHES &&
    openEvidenceFetchQueue.length
  ) {
    const job = openEvidenceFetchQueue.shift();
    openEvidenceActiveFetchCount += 1;
    job().finally(() => {
      openEvidenceActiveFetchCount -= 1;
      runOpenEvidenceFetchQueue();
    });
  }
}

function enqueueOpenEvidenceFetch(job) {
  openEvidenceFetchQueue.push(job);
  runOpenEvidenceFetchQueue();
}

// "Pending + poll": on a cache miss the server starts the (90-290s)
// OpenEvidence lookup in the background and answers status "pending" (HTTP
// 202 + retry_after_seconds, because we send OPENEVIDENCE_POLL_HEADERS)
// instead of holding the request open past the ingress timeout — see
// GET /v1/genes/{gene}/openevidence in main.py. The
// card keeps its loading state and re-polls the same URL with backoff: the
// first delay is the server's retry_after hint, then x1.5 per poll, capped
// at maxDelayMs, and the card gives up after totalCapMs. Each poll is its
// own short trip through the fetch queue above, so a pending card never
// holds a concurrency slot while it waits.
const OPENEVIDENCE_POLL = {
  defaultDelayMs: 10000,
  minDelayMs: 1000,
  maxDelayMs: 20000,
  backoff: 1.5,
  // Must exceed the server's per-lookup budget
  // (OPENEVIDENCE_SIDECAR_LOOKUP_TIMEOUT_SECONDS, 900s by default) plus some
  // queue time, so the card never gives up on a lookup that can still finish.
  totalCapMs: 20 * 60 * 1000,
};

// Tells the server this client understands status "pending", so it answers
// pending with 202 rather than the 503 it keeps for old cached frontends
// that don't (see get_gene_openevidence's docstring in main.py).
const OPENEVIDENCE_POLL_HEADERS = { "X-OpenEvidence-Poll": "1" };

function nextOpenEvidencePollDelayMs(response, previousDelayMs) {
  const hintSeconds = Number(response?.retry_after_seconds);
  const hintMs = Number.isFinite(hintSeconds) && hintSeconds > 0 ? hintSeconds * 1000 : OPENEVIDENCE_POLL.defaultDelayMs;
  const delayMs = previousDelayMs === null ? hintMs : Math.max(hintMs, previousDelayMs * OPENEVIDENCE_POLL.backoff);
  return Math.min(OPENEVIDENCE_POLL.maxDelayMs, Math.max(OPENEVIDENCE_POLL.minDelayMs, delayMs));
}

const OPENEVIDENCE_MESSAGES = {
  pending: "Still checking OpenEvidence — this can take a few minutes…",
  failed: "OpenEvidence lookup failed. Try again later.",
  timeout: "OpenEvidence is taking longer than expected. Re-run the annotation later to check again.",
};

// Replaces the card body with a one-line status note (failed/timed out).
function renderOpenEvidenceCardNotice(body, message, kind) {
  uiTrack().state(body, kind);
  const note = document.createElement("div");
  note.className = `subtle openevidence-card-notice openevidence-card-${kind}`;
  note.setAttribute("role", "status");
  note.textContent = message;
  body.replaceChildren(note);
}

// One request lifecycle per sidecar key (gene|tumor type|fusion — see
// openEvidenceKey). The lifecycle, not any one card, owns everything about
// the request: its fetch-queue slot, its AbortController, its poll loop and
// a single overall deadline (totalCapMs from when the lifecycle started,
// covering queue wait and stalled requests; never reset). Cards only
// subscribe to it to be told what to show.
//
// - Re-rendering the results list (which happens on every annotation /
//   fusion-evidence job poll) detaches every card; the replacement cards
//   re-subscribe to the still-running lifecycle during the same render, so
//   the in-flight request, its slot and its deadline carry over untouched.
//   A lifecycle no card re-subscribed to by the end of that render (e.g. a
//   new run without that gene) is cancelled.
// - Leaving the results view cancels every lifecycle.
// - Cancelling (or the deadline expiring) aborts the request, frees its
//   slot, stops polling and drops its in-flight memo entry; on expiry the
//   subscribed cards show the timed-out note. Late answers are ignored.
// - A card that has been mounted and then leaves the page (removed, or its
//   results list replaced) is unsubscribed at the lifecycle's next step
//   (when its queued job runs, when an answer arrives, or before a re-poll);
//   a lifecycle left with no cards is cancelled before making its request.
const openEvidenceLifecycles = new Map();

// Terminal outcomes ("timeout" / "failed") per key, kept for the current
// annotation run only: a progress re-render of the same run replays the
// note instead of starting a new lifecycle (no fresh deadline, no new
// requests), while a new run — a different run_id — starts clean and so
// retries. renderAnnotationResult syncs the run; a job's switch from its
// progress id (job_id) to the final run_id is adopted as the same run
// (pollAnnotationJob, before the completed result is first rendered).
const openEvidenceTerminal = { runId: undefined, byKey: new Map() };

function syncOpenEvidenceRun(runId) {
  if (runId === openEvidenceTerminal.runId) return;
  openEvidenceTerminal.runId = runId;
  openEvidenceTerminal.byKey.clear();
  // A genuinely new run must not inherit an old run's lifecycle (and with
  // it the rest of that run's deadline): cancel them so its cards start
  // fresh ones. (A job's job_id -> run_id switch is adopted beforehand,
  // so it never gets here.)
  cancelOpenEvidenceCardLoads();
}

// Renames the current run from a job's progress id to its final run_id —
// only if the current run really is that job's.
function adoptOpenEvidenceRunId(jobId, runId) {
  if (openEvidenceTerminal.runId === jobId) openEvidenceTerminal.runId = runId;
  uiTrack().aliasRunScope(jobId, runId);
}

function openEvidenceKey(gene, tumorType, fusion) {
  return `${gene}|${tumorType || ""}|${fusion || ""}`;
}

function cancelOpenEvidenceCardLoads({ abort = true } = {}) {
  if (abort) {
    [...openEvidenceLifecycles.values()].forEach((lifecycle) => lifecycle.cancel());
    return;
  }
  openEvidenceLifecycles.forEach((lifecycle) => lifecycle.subscribers.clear());
  Promise.resolve().then(() => {
    [...openEvidenceLifecycles.values()].forEach((lifecycle) => {
      if (lifecycle.subscribers.size === 0) lifecycle.cancel();
    });
  });
}

function createOpenEvidenceLifecycle(key, request) {
  let delayMs = null;
  let pollTimer = null;
  let deadlineTimer = null;
  let controller = null;
  let inflight = null;
  let releaseSlot = null; // settles the fetch-queue job holding the slot
  const lifecycle = {
    key,
    subscribers: new Set(),
    pending: false,
    finished: false,
    cancel: () => stop({ interrupt: true }),
  };

  // interrupt: the request didn't settle on its own (cancel/deadline) —
  // abort it, free its slot and forget its in-flight memo entry.
  const stop = ({ interrupt }) => {
    if (lifecycle.finished) return;
    lifecycle.finished = true;
    if (openEvidenceLifecycles.get(key) === lifecycle) openEvidenceLifecycles.delete(key);
    clearTimeout(pollTimer);
    clearTimeout(deadlineTimer);
    if (!interrupt) return;
    if (controller) controller.abort();
    if (inflight && state.openEvidenceByGene[key] === inflight) delete state.openEvidenceByGene[key];
    if (releaseSlot) releaseSlot();
  };
  const finish = (render, { interrupt = false } = {}) => {
    if (lifecycle.finished) return;
    const subscribers = [...lifecycle.subscribers];
    stop({ interrupt });
    subscribers.forEach(render);
  };
  // Unsubscribes cards that were mounted and have since left the page.
  // False when no card is left, after cancelling the lifecycle.
  const stillWanted = () => {
    lifecycle.subscribers.forEach((subscriber) => {
      if (subscriber.card.isConnected) subscriber.wasConnected = true;
      else if (subscriber.wasConnected) lifecycle.subscribers.delete(subscriber);
    });
    if (lifecycle.subscribers.size > 0) return true;
    lifecycle.cancel();
    return false;
  };
  const settleTerminal = (kind, { interrupt }) => {
    if (lifecycle.finished) return;
    openEvidenceTerminal.byKey.set(key, kind);
    finish((subscriber) => renderOpenEvidenceCardNotice(subscriber.body, OPENEVIDENCE_MESSAGES[kind], kind), {
      interrupt,
    });
  };
  const timeOut = () => settleTerminal("timeout", { interrupt: true });
  const handle = (response) => {
    if (lifecycle.finished || !stillWanted()) return; // late answer, or nobody left to show it
    if (response?.status === "failed") {
      settleTerminal("failed", { interrupt: false });
      return;
    }
    if (response?.status !== "pending") {
      const outcome = !response?.available || !response.distilled ? "unavailable" : lifecycle.pending ? "ready" : "cached";
      lifecycle.subscribers.forEach((subscriber) => uiTrack().state(subscriber.card, outcome));
      finish((subscriber) => renderOpenEvidenceCardBody(subscriber.card, subscriber.body, response));
      return;
    }
    if (!lifecycle.pending) {
      lifecycle.pending = true;
      lifecycle.subscribers.forEach(showOpenEvidencePending);
    }
    delayMs = nextOpenEvidencePollDelayMs(response, delayMs);
    if (Date.now() - startedAt + delayMs > OPENEVIDENCE_POLL.totalCapMs) {
      timeOut();
      return;
    }
    pollTimer = setTimeout(() => {
      if (lifecycle.finished) return;
      if (!state.openevidenceEnabled) {
        finish((subscriber) => subscriber.card.remove(), { interrupt: true });
        return;
      }
      lifecycle.subscribers.forEach((subscriber) => {
        if (subscriber.card.isConnected === false) {
          lifecycle.subscribers.delete(subscriber);
          subscriber.card.remove();
        }
      });
      if (stillWanted()) poll();
    }, delayMs);
  };
  const job = () => {
    // Checked when the queued job actually runs, not when it was queued.
    if (lifecycle.finished || !stillWanted()) return Promise.resolve();
    controller = typeof AbortController === "function" ? new AbortController() : null;
    const slotReleased = new Promise((resolve) => {
      releaseSlot = resolve;
    });
    inflight = request(controller ? controller.signal : undefined);
    const settled = inflight.then(handle, () => {
      if (lifecycle.finished) return;
      lifecycle.subscribers.forEach((subscriber) => uiTrack().state(subscriber.card, "failed"));
      finish((subscriber) => subscriber.card.remove());
    });
    return Promise.race([settled, slotReleased]).finally(() => {
      releaseSlot = null;
      controller = null;
      inflight = null;
    });
  };
  const poll = () => enqueueOpenEvidenceFetch(job);
  const startedAt = Date.now();
  lifecycle.start = () => {
    deadlineTimer = setTimeout(timeOut, OPENEVIDENCE_POLL.totalCapMs);
    poll();
  };
  return lifecycle;
}

function showOpenEvidencePending(subscriber) {
  uiTrack().state(subscriber.card, "pending");
  subscriber.body.replaceChildren(renderLoadingState(OPENEVIDENCE_MESSAGES.pending));
}

// Subscribes one card to its key's lifecycle, starting one if none is
// running — unless the key already timed out or failed in this run, in
// which case the card just shows that note. `request(signal)` is only used
// when a new lifecycle starts.
function loadOpenEvidenceCard(card, body, key, request) {
  let lifecycle = openEvidenceLifecycles.get(key);
  const terminal = openEvidenceTerminal.byKey.get(key);
  if (!lifecycle && terminal) {
    renderOpenEvidenceCardNotice(body, OPENEVIDENCE_MESSAGES[terminal], terminal);
    return;
  }
  const isNew = !lifecycle;
  // Results isn't showing (e.g. an annotation job's progress re-rendered
  // the hidden panel while on Benchmark): start nothing. switchView cancelled
  // the lifecycles on the way out and re-renders the cards on the way back,
  // which starts them then; meanwhile the hidden card keeps its loading state.
  if (isNew && state.currentView !== "annotate") return;
  if (isNew) {
    lifecycle = createOpenEvidenceLifecycle(key, request);
    openEvidenceLifecycles.set(key, lifecycle);
  }
  const subscriber = { card, body, wasConnected: false };
  lifecycle.subscribers.add(subscriber);
  // The caller mounts the card right after rendering it; from then on, a
  // card that is no longer connected has been removed or replaced.
  Promise.resolve().then(() => {
    if (card.isConnected) subscriber.wasConnected = true;
  });
  if (lifecycle.pending) showOpenEvidencePending(subscriber);
  if (isNew) lifecycle.start();
}

function fetchGeneOpenEvidence(
  gene,
  tumorType,
  { cancerAssociated, insufficientEvidence, corePmids, coreTitles, fusion, signal } = {}
) {
  // Defense in depth: renderOpenEvidenceCard is the only caller today and
  // already gates on state.openevidenceEnabled before ever reaching this
  // function, but this function issues the actual network request, so it
  // must not fire regardless of how it gets called.
  if (!state.openevidenceEnabled) {
    return Promise.resolve({ available: false });
  }
  // `fusion` is part of the key because the server asks (and caches) a
  // fusion-specific question when it's present — see _cache_key in
  // src/pipeline/openevidence.py — so a fusion and a plain-gene lookup for
  // the same gene are different answers and must not share a promise.
  const key = openEvidenceKey(gene, tumorType, fusion);
  if (state.openEvidenceByGene[key]) {
    return state.openEvidenceByGene[key];
  }
  const params = new URLSearchParams();
  if (tumorType) params.set("tumor_type", tumorType);
  if (fusion) params.set("fusion", fusion);
  // Lets the server skip the live call for a gene it's already confident has
  // no cancer association — see GET /v1/genes/{gene}/openevidence's gating
  // docstring in main.py. Omitted (undefined/null) rather than sent as
  // "false" when unknown, so the server's default (never skip) applies.
  if (cancerAssociated !== undefined && cancerAssociated !== null) {
    params.set("cancer_associated", String(cancerAssociated));
  }
  if (insufficientEvidence) params.set("insufficient_evidence", "true");
  // The core pipeline's own verified PMIDs/evidence titles for this gene —
  // lets the server drop OpenEvidence citations that just repeat what our
  // own PubMed-abstract retrieval already found (see distill_additive_openevidence).
  (corePmids || []).forEach((pmid) => pmid && params.append("core_pmids", pmid));
  (coreTitles || []).forEach((title) => title && params.append("core_titles", title));
  const query = params.toString();
  const forget = () => {
    if (state.openEvidenceByGene[key] === promise) delete state.openEvidenceByGene[key];
  };
  const url = `/v1/genes/${encodeURIComponent(gene)}/openevidence${query ? `?${query}` : ""}`;
  const init = { headers: OPENEVIDENCE_POLL_HEADERS };
  if (signal) init.signal = signal;
  const promise = fetch(url, init)
    .then(async (response) => {
      // "Pending" arrives as HTTP 202 for us. A 503 with a pending body is
      // still accepted (a server pod that predates the poll header, e.g.
      // mid rolling deploy); any other non-2xx, or a 503 that isn't our
      // pending body (e.g. from the ingress), is an error.
      if (!response.ok && response.status !== 503) throw new Error(response.statusText || "Request failed");
      const payload = await response.json();
      if (payload?.status === "pending" || payload?.status === "failed") {
        // Never memoize "pending" (the next poll must really re-fetch) or
        // "failed" (the server only remembers a failure for a few minutes,
        // so a later re-render must be able to ask again and recover).
        forget();
      } else if (!response.ok) {
        throw new Error(response.statusText || "Request failed");
      }
      return payload;
    })
    .catch((error) => {
      forget(); // allow retry on next render (also covers an aborted request)
      throw error;
    });
  state.openEvidenceByGene[key] = promise;
  return promise;
}

function renderOpenEvidenceGuidelines(distilled) {
  if (!distilled.guidelines?.length) return null;
  const section = document.createElement("div");
  section.className = "openevidence-section";
  const heading = document.createElement("div");
  heading.className = "field-row-label";
  heading.textContent = "Clinical practice guidelines";
  section.appendChild(heading);

  const list = document.createElement("ul");
  list.className = "openevidence-guideline-list";
  distilled.guidelines.forEach((guideline, index) => {
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.href = guideline.url;
    Object.assign(link.dataset, { trackSection: "openevidence_guideline_link", trackItem: String(index) });
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = guideline.title || guideline.url;
    item.appendChild(link);
    list.appendChild(item);
  });
  section.appendChild(list);
  return section;
}

function renderOpenEvidenceTrialMentions(distilled) {
  if (!distilled.trial_mentions?.length) return null;
  const section = document.createElement("div");
  section.className = "openevidence-section";
  const heading = document.createElement("div");
  heading.className = "field-row-label";
  heading.textContent = "Trial & outcome evidence";
  section.appendChild(heading);

  const list = document.createElement("ul");
  list.className = "openevidence-trial-list";
  distilled.trial_mentions.forEach((mention) => {
    const item = document.createElement("li");
    item.textContent = mention.trial ? `[${mention.trial}] ${mention.sentence}` : mention.sentence;
    list.appendChild(item);
  });
  section.appendChild(list);
  return section;
}

function renderOpenEvidenceCardBody(card, body, response) {
  if (!response?.available || !response.distilled) {
    card.remove(); // not enabled / not found — hide rather than show a broken card
    return;
  }
  const distilled = response.distilled;
  body.replaceChildren();

  if (distilled.consensus_role) {
    const role = document.createElement("p");
    role.className = "openevidence-consensus-role";
    role.textContent = distilled.consensus_role;
    body.appendChild(role);
  }

  const guidelines = renderOpenEvidenceGuidelines(distilled);
  if (guidelines) body.appendChild(guidelines);

  const trials = renderOpenEvidenceTrialMentions(distilled);
  if (trials) body.appendChild(trials);

  if (!distilled.consensus_role && !guidelines && !trials) {
    const empty = document.createElement("div");
    empty.className = "subtle";
    empty.textContent = "OpenEvidence found no clinical guidelines or trial evidence for this gene.";
    body.appendChild(empty);
  }

  if (distilled.redundant_citation_count > 0) {
    const note = document.createElement("div");
    note.className = "subtle openevidence-redundant-note";
    note.textContent =
      distilled.redundant_citation_count === 1
        ? "1 additional OpenEvidence citation was omitted as already covered by this gene's own literature evidence."
        : `${distilled.redundant_citation_count} additional OpenEvidence citations were omitted as already covered by this gene's own literature evidence.`;
    body.appendChild(note);
  }

  uiTrack().surfaced(body, { section: "openevidence_content" });
  const footnote = document.createElement("div");
  footnote.className = "subtle openevidence-footnote";
  footnote.textContent =
    "Unverified supplementary evidence from OpenEvidence, shown here only when it goes beyond this gene's own literature evidence — not PMID-verified.";
  body.appendChild(footnote);
}

function renderOpenEvidenceCard(annotation, displayPosition = null) {
  // Feature-flag gate: settings.openevidence_enabled, learned from GET
  // /v1/dev/status on page load (see loadDevStatus). When off, render no
  // card at all and never call fetchGeneOpenEvidence, so the client issues
  // no GET /v1/genes/{gene}/openevidence request — the server's
  // available:false response is a runtime fallback for other callers, not a
  // substitute for not asking at all.
  if (!state.openevidenceEnabled) {
    return null;
  }

  // Mirrors the server-side gate in GET /v1/genes/{gene}/openevidence: skip
  // entirely (no card, no fetch, no "Checking OpenEvidence…" flash) when our
  // own pipeline is already confident this gene has no cancer association —
  // OpenEvidence's guideline/trial-focused question has nothing plausible to
  // find there (see that endpoint's docstring for the benchmark evidence).
  // The server enforces this independently too, since it's the only guard
  // for any other caller of that endpoint; checking here too just spares a
  // round-trip and a loading flicker for the common case.
  if (annotation.cancer_associated === false && !annotation.insufficient_evidence) {
    return null;
  }

  const card = document.createElement("article");
  card.className = "annotation-card openevidence-card";
  card.id = `openevidence-${annotation.gene}`;
  card.innerHTML = `
    <header>
      <div class="annotation-heading">
        <h3>OpenEvidence</h3>
        <div class="subtle">Clinical practice guidelines &amp; external trial evidence for ${escapeHtml(annotation.gene)}</div>
      </div>
    </header>
    <div class="openevidence-card-body"></div>
  `;
  const body = card.querySelector(".openevidence-card-body");
  body.appendChild(renderLoadingState("Checking OpenEvidence…"));
  uiTrack().surfaced(card, { ...geneTrackContext(annotation, "results", displayPosition), section: "openevidence" });
  uiTrack().state(card, "loading");

  const tumorType = tumorTypeForAnnotation(annotation);
  const fusion = annotation.fusions?.[0];
  loadOpenEvidenceCard(card, body, openEvidenceKey(annotation.gene, tumorType, fusion), (signal) =>
    fetchGeneOpenEvidence(annotation.gene, tumorType, {
      signal,
      cancerAssociated: annotation.cancer_associated,
      insufficientEvidence: annotation.insufficient_evidence,
      corePmids: annotation.citations,
      coreTitles: (annotation.evidence_cards || []).map((card) => card.title).filter(Boolean),
      // annotation.fusions holds only fusion-shaped inputs for this gene, in
      // input order (annotate_one's associated_fusions in orchestrator.py).
      // The first one is the same fusion the offline warmup passes to
      // get_gene_analysis (openevidence_warmup.py's warm_one), so this
      // request hits the cache slot warmup filled.
      fusion,
    })
  );

  return card;
}

// ---------------------------------------------------------------------------
// Fusion partner precedent (lazy — only runs when a curator expands it for a
// gene with insufficient_evidence; never fired automatically)
// ---------------------------------------------------------------------------

function isIntergenicPartner(gene) {
  return [".", "-", "NA", "N/A", "INTERGENIC", "?"].includes(gene.trim().toUpperCase()) || /^-+$/.test(gene.trim());
}

function splitFusionGenes(fusion) {
  const parts = [];
  let start = 0;
  const leading = fusion.match(/^\s*(-{3,})(::|\/)?/);
  if (leading) {
    parts.push(leading[2] ? leading[1] : leading[1].slice(0, -2));
    start = leading[0].length;
  }
  // Keep the existing multi-part UI behavior, consuming N/A before slashes.
  const separators = /(?<![A-Za-z0-9])N\/A(?![A-Za-z0-9])|::|--|\//gi;
  const offset = start;
  for (const match of fusion.slice(offset).matchAll(separators)) {
    if (match[0].toUpperCase() === "N/A") continue;
    const index = offset + match.index;
    if (index < start) continue;
    if (isIntergenicPartner(fusion.slice(start))) break;
    // match.index is relative to the original slice, not the growing cursor.
    parts.push(fusion.slice(start, index).trim());
    start = index + match[0].length;
    while (start < fusion.length && ":-/".includes(fusion[start]) && !isIntergenicPartner(fusion.slice(start))) start += 1;
  }
  if (!parts.length) return [];
  parts.push(fusion.slice(start).trim());
  return parts.filter(Boolean);
}

function fusionPartnerGenes(annotation) {
  const seen = new Set();
  const partners = [];
  (annotation.fusions || []).forEach((fusion) => {
    splitFusionGenes(fusion).forEach((gene) => {
      const normalized = gene.trim().toUpperCase();
      if (!normalized || isIntergenicPartner(normalized) || normalized === annotation.gene || seen.has(normalized)) return;
      seen.add(normalized);
      partners.push(normalized);
    });
  });
  return partners;
}

function tumorTypeForAnnotation(annotation) {
  for (const fusion of annotation.fusions || []) {
    const match = lastInputForFusion(annotation, fusion);
    if (match && match.tumor_type) return match.tumor_type;
  }
  return null;
}

function fetchFusionPartnerEvidence(gene, { tumorType, agnostic, excludePmids } = {}) {
  const key = `${gene}|${tumorType || ""}|${agnostic ? "1" : "0"}`;
  if (state.fusionPartnerEvidenceByKey[key]) {
    return state.fusionPartnerEvidenceByKey[key];
  }
  const payload = { gene };
  if (tumorType) payload.tumor_type = tumorType;
  if (agnostic) payload.agnostic = true;
  if (excludePmids && excludePmids.length) payload.exclude_pmids = excludePmids;

  const promise = fetch("/v1/fusion-partner-evidence", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  })
    .then((response) => {
      if (!response.ok) throw new Error(response.statusText || "Request failed");
      return response.json();
    })
    .catch((error) => {
      delete state.fusionPartnerEvidenceByKey[key]; // allow retry
      throw error;
    });
  state.fusionPartnerEvidenceByKey[key] = promise;
  return promise;
}

// Drops cached lookups for a partner gene (after a curator edit), so the next
// expansion fetches the served (overlaid) version.
function forgetFusionPartnerEvidence(gene) {
  Object.keys(state.fusionPartnerEvidenceByKey).forEach((key) => {
    if (key.startsWith(`${gene}|`)) delete state.fusionPartnerEvidenceByKey[key];
  });
}

// `request` is the lookup's { tumorType, agnostic, excludePmids }, kept so a
// curator edit can re-fetch exactly this view. The result goes in its own
// node so curation refreshes leave the agnostic follow-up control in place.
function renderFusionPartnerResultBody(container, data, request = {}) {
  container.replaceChildren();
  const content = document.createElement("div");
  content.className = "fusion-partner-result-content";
  container.appendChild(content);
  renderFusionPartnerResultContent(content, data, request);
}

function renderFusionPartnerResultContent(container, data, request = {}) {
  container.replaceChildren();
  const curationControls = renderPartnerCurationControls(container, data, request);
  if (curationControls) container.appendChild(curationControls);

  const scopeNote =
    data.scope === "tumor_type_scoped" && data.tumor_type
      ? ` in ${data.tumor_type}`
      : data.scope === "all_tumor_types"
        ? " across other tumor types"
        : "";

  const summary = document.createElement("div");
  summary.className = "subtle";
  summary.textContent = data.has_precedent
    ? `${data.retrieved_count} paper${data.retrieved_count === 1 ? "" : "s"} found discussing ` +
      `${data.gene} in oncogenic fusions${scopeNote}.`
    : `No oncogenic fusion literature found for ${data.gene}${scopeNote}.`;
  container.appendChild(summary);

  if (data.pmids?.length) {
    const linkRow = document.createElement("div");
    linkRow.className = "citation-link-list";
    data.pmids.forEach((pmid) => linkRow.appendChild(makePubMedLink(pmid)));
    container.appendChild(linkRow);
  }

  if (data.evidence_cards?.length) {
    const cardList = document.createElement("div");
    cardList.className = "evidence-card-list";
    data.evidence_cards.forEach((evidenceCard) => {
      const itemCard = document.createElement("article");
      itemCard.className = "evidence-card";
      const evidenceType = String(evidenceCard.evidence_type || "fusion").replace(/_/g, " ");
      itemCard.innerHTML = `
        ${evidenceCardTopline(evidenceCard.pmid, evidenceType, evidenceCard.abstract)}
        <h5>${escapeHtml(evidenceCard.title || "Untitled PubMed record")}</h5>
        <p class="evidence-card-meta">${escapeHtml(evidenceCard.journal || "Journal unavailable")}</p>
        ${preprintBadgeHtml(evidenceCard)}
        ${evidenceCard.selected_reason ? `<p>${escapeHtml(evidenceCard.selected_reason)}</p>` : ""}
        ${evidenceCard.quote ? `<blockquote>${escapeHtml(evidenceCard.quote)}</blockquote>` : ""}
      `;
      cardList.appendChild(itemCard);
    });
    container.appendChild(cardList);
  }
}

function appendFusionPartnerAgnosticFollowUp(body, gene, tumorType, seenPmids) {
  const followUp = document.createElement("div");
  followUp.className = "fusion-partner-followup";

  const button = document.createElement("button");
  button.type = "button";
  button.className = "text-button";
  button.textContent = "Explore all tumor types for extra evidence";

  const resultBox = document.createElement("div");

  button.addEventListener("click", () => {
    button.disabled = true;
    resultBox.replaceChildren(renderLoadingState(`Searching all tumor types for ${gene}`));
    followUp.appendChild(resultBox);
    const request = { tumorType, agnostic: true, excludePmids: seenPmids };
    fetchFusionPartnerEvidence(gene, request)
      .then((data) => {
        renderFusionPartnerResultBody(resultBox, data, request);
        button.remove();
      })
      .catch((error) => {
        resultBox.textContent = `Unable to load fusion precedent for ${gene}.`;
        setMessage(formatRunError(error.message), "error");
        button.disabled = false;
      });
  });

  followUp.appendChild(button);
  body.appendChild(followUp);
}

function renderFusionPartnerCheck(gene, tumorType) {
  const details = document.createElement("details");
  details.className = "field-row lazy-field-row";
  uiTrack().details(details, { section: "fusion_partner_check", item_id: gene });

  const summary = document.createElement("summary");
  summary.className = "lazy-field-summary";
  summary.innerHTML = tumorType
    ? `<span class="field-row-label">Check ${escapeHtml(gene)} for ${escapeHtml(tumorType)} fusion precedent</span>`
    : `<span class="field-row-label">Check ${escapeHtml(gene)} for fusion precedent</span>`;
  details.appendChild(summary);

  const body = document.createElement("div");
  body.className = "field-row-value lazy-field-value";
  body.textContent = `Expand to search PubMed for ${gene} fusion precedent.`;
  details.appendChild(body);

  let loaded = false;
  details.addEventListener("toggle", () => {
    if (!details.open || loaded) return;
    loaded = true;
    body.replaceChildren(renderLoadingState(`Searching PubMed for ${gene} fusion precedent`));
    const request = { tumorType, agnostic: !tumorType };
    fetchFusionPartnerEvidence(gene, request)
      .then((data) => {
        body.replaceChildren();
        renderFusionPartnerResultBody(body, data, request);
        if (tumorType) appendFusionPartnerAgnosticFollowUp(body, gene, tumorType, data.pmids || []);
      })
      .catch((error) => {
        body.textContent = `Unable to load fusion precedent for ${gene}.`;
        setMessage(formatRunError(error.message), "error");
        loaded = false; // allow a retry on next expand
      });
  });

  return details;
}

function renderFusionPartnerQueryButton(gene, tumorType) {
  const container = document.createElement("div");
  container.className = "fusion-partner-query";

  const button = document.createElement("button");
  button.type = "button";
  button.className = "fusion-partner-query-button";
  button.textContent = gene;
  const queryLabel = tumorType
    ? `Query ${gene} fusion precedent in ${tumorType}`
    : `Query ${gene} fusion precedent`;
  button.setAttribute("aria-label", queryLabel);
  button.title = queryLabel;

  const resultBox = document.createElement("div");
  resultBox.className = "fusion-partner-query-result hidden";

  button.addEventListener("click", () => {
    uiTrack().event(container, { type: "open", section: "fusion_partner_check", item_id: gene });
    button.disabled = true;
    resultBox.classList.remove("hidden");
    resultBox.replaceChildren(renderLoadingState(`Searching PubMed for ${gene} fusion precedent`));
    const request = { tumorType, agnostic: !tumorType };
    fetchFusionPartnerEvidence(gene, request)
      .then((data) => {
        resultBox.replaceChildren();
        renderFusionPartnerResultBody(resultBox, data, request);
        if (tumorType) appendFusionPartnerAgnosticFollowUp(resultBox, gene, tumorType, data.pmids || []);
      })
      .catch((error) => {
        resultBox.textContent = `Unable to load fusion precedent for ${gene}.`;
        setMessage(formatRunError(error.message), "error");
      })
      .finally(() => {
        button.disabled = false;
      });
  });

  container.appendChild(button);
  container.appendChild(resultBox);
  return container;
}

function renderFusionPartnerPrecedentForFusionEvidence(item) {
  const retrievedCount = item.retrieved_count ?? (item.pmids || []).length;
  if (retrievedCount > 0 || item.retrieval_status === "failed" || item.partial) return null;

  const partners = [];
  const seen = new Set();
  splitFusionGenes(item.fusion || "").forEach((gene) => {
    const normalized = gene.trim().toUpperCase();
    if (!normalized || isIntergenicPartner(normalized) || seen.has(normalized)) return;
    seen.add(normalized);
    partners.push(normalized);
  });
  if (!partners.length || (partners.length < 2 && item.retrieval_status !== "skipped")) return null;

  const wrapper = document.createElement("div");
  wrapper.className = "fusion-partner-precedent fusion-partner-precedent-inline";

  const note = document.createElement("div");
  note.className = "subtle";
  note.textContent = item.retrieval_status === "skipped"
    ? "Exact-pair search was skipped for an intergenic breakpoint. Select the named gene to query fusion partner precedent."
    : item.tumor_type
    ? `No exact fusion-pair literature was found. Select a partner gene to query fusion precedent in ${item.tumor_type}; after that, the search can be broadened across all tumor types.`
    : "No exact fusion-pair literature was found. Select a partner gene to query fusion precedent across reported fusions.";
  wrapper.appendChild(note);

  const queryList = document.createElement("div");
  queryList.className = "fusion-partner-query-list";
  partners.forEach((partner) => queryList.appendChild(renderFusionPartnerQueryButton(partner, item.tumor_type || null)));
  wrapper.appendChild(queryList);
  return wrapper;
}

// Only for genes that came back insufficient_evidence — prioritizes the
// tumor type already in play for this case (if known), with a subsequent
// tumor-type-agnostic search offered as a follow-up rather than run by
// default, since it's an extra round of PubMed calls per gene.
function renderFusionPartnerPrecedent(annotation) {
  const partners = fusionPartnerGenes(annotation);
  if (!partners.length) return null;

  const tumorType = tumorTypeForAnnotation(annotation);
  const wrapper = document.createElement("div");
  wrapper.className = "fusion-partner-precedent";
  partners.forEach((partner) => wrapper.appendChild(renderFusionPartnerCheck(partner, tumorType)));
  return wrapper;
}

function renderBenchmarkResult(result) {
  updateExportState();
  rebuildGeneIndex([]);

  if (!result) {
    elements.runSummary.textContent = "Run a holdout benchmark to populate this review area.";
    renderEmptyState("No benchmark yet", "Run the holdout benchmark from the sidebar.");
    return;
  }

  const metrics = result.categorical_metrics || {};
  const cancer = metrics.cancer_associated || {};
  const citations = metrics.citations || {};
  const judge = result.judge && result.judge.aggregate ? result.judge.aggregate : null;
  const perGene = result.per_gene_report || [];

  elements.runSummary.textContent =
    `${result.n_genes || metrics.n || 0} holdout gene${(result.n_genes || metrics.n) === 1 ? "" : "s"} evaluated.`;

  const wrap = document.createElement("div");
  wrap.className = "benchmark-report";
  wrap.innerHTML = `
    <section class="metric-grid">
      ${renderMetricCard("Cancer Accuracy", formatMetric(cancer.accuracy), "Cohen's kappa", formatMetric(cancer.cohen_kappa))}
      ${renderMetricCard("Citation F1", formatMetric(citations.f1), "Precision / Recall", `${formatMetric(citations.precision)} / ${formatMetric(citations.recall)}`)}
      ${renderMetricCard("Summary Judge", judge ? `${formatMetric(judge.mean_score)}/4` : "Skipped", "Acceptable", judge ? `${formatMetric(judge.acceptable_pct)}%` : "—")}
    </section>
    <section class="benchmark-table-wrap">
      <table class="benchmark-table">
        <thead>
          <tr>
            <th>Gene</th>
            <th>Cancer</th>
            <th>Citation F1</th>
            <th>TP</th>
            <th>FP</th>
            <th>FN</th>
          </tr>
        </thead>
        <tbody>
          ${perGene.map(renderBenchmarkRow).join("")}
        </tbody>
      </table>
    </section>
  `;
  elements.resultsWindow.replaceChildren(wrap);
}

function renderMetricCard(title, value, label, detail) {
  return `
    <article class="metric-card">
      <span>${escapeHtml(title)}</span>
      <strong>${escapeHtml(value)}</strong>
      <small>${escapeHtml(label)}: ${escapeHtml(detail)}</small>
    </article>
  `;
}

function renderBenchmarkRow(row) {
  const cancerMatch = row.pred_cancer_associated === row.gold_cancer_associated;
  return `
    <tr>
      <td>${escapeHtml(row.gene)}</td>
      <td><span class="review-badge ${cancerMatch ? "high" : "medium"}">${escapeHtml(formatBool(row.pred_cancer_associated))} / ${escapeHtml(formatBool(row.gold_cancer_associated))}</span></td>
      <td>${escapeHtml(formatMetric(row.citation_f1))}</td>
      <td>${escapeHtml(formatList(row.citation_tp))}</td>
      <td>${escapeHtml(formatList(row.citation_fp))}</td>
      <td>${escapeHtml(formatList(row.citation_fn))}</td>
    </tr>
  `;
}

function formatFieldValue(value, type) {
  if (type === "boolean" || type === "booleanRequired") {
    if (value === null || value === undefined) return "—";
    return value ? "Yes" : "No";
  }
  if (type === "list") {
    const items = Array.isArray(value) ? value : [];
    return items.length ? items.map((item) => `• ${item}`).join("\n") : "—";
  }
  return value === null || value === undefined || value === "" ? "—" : String(value);
}

// cancer_type_prevalence is a "- entry per line" string (see synthesis
// prompt) — parsed into chips for display so it doesn't read as a raw
// text dump next to the rest of the redesigned card. Editing still
// works on the same underlying string; only the at-rest display differs.
function parseCancerTypeEntries(value) {
  if (!value) return [];
  return String(value)
    .split("\n")
    .map((line) => line.replace(/^[\s•-]+/, "").trim())
    .filter(Boolean);
}

function renderCancerTypeChips(value) {
  const entries = parseCancerTypeEntries(value);
  if (!entries.length) return null;

  const wrap = document.createElement("div");
  wrap.className = "cancer-type-chips";

  entries.forEach((entry) => {
    const match = entry.match(/^(.*?)\s*(\([^)]*\))?$/);
    const main = (match ? match[1] : entry).trim();
    const context = match && match[2] ? match[2] : "";

    const chip = document.createElement("span");
    chip.className = "cancer-type-chip";

    const mainSpan = document.createElement("span");
    mainSpan.className = "cancer-type-chip-main";
    mainSpan.textContent = main;
    chip.appendChild(mainSpan);

    if (context) {
      const contextSpan = document.createElement("span");
      contextSpan.className = "cancer-type-chip-context";
      contextSpan.textContent = ` ${context}`;
      chip.appendChild(contextSpan);
    }

    wrap.appendChild(chip);
  });

  return wrap;
}

// Populates a field-row-value display element — chips for
// cancer_type_prevalence, plain text (via formatFieldValue) otherwise.
function populateFieldDisplay(display, annotation, field, type) {
  if (field === "cancer_type_prevalence") {
    const chips = renderCancerTypeChips(annotation[field]);
    if (chips) {
      display.replaceChildren(chips);
      return;
    }
  }
  const value = field === "cancer_association_rationale"
    ? rationaleForDisplay(annotation, annotation[field])
    : annotation[field];
  display.textContent = formatFieldValue(value, type);
}

function hasFieldValue(annotation, field) {
  const value = annotation[field];
  return value !== null && value !== undefined && String(value).trim() !== "";
}

function renderLazyField(annotation, field, label, type) {
  const details = document.createElement("details");
  details.className = "field-row lazy-field-row";
  uiTrack().details(details, { section: "lazy_field", item_id: field });

  const summary = document.createElement("summary");
  summary.className = "lazy-field-summary";
  summary.innerHTML = `
    <span class="field-row-label">${escapeHtml(label)}</span>
  `;
  details.appendChild(summary);

  const value = document.createElement("div");
  value.className = "field-row-value lazy-field-value";
  if (hasFieldValue(annotation, field)) {
    populateFieldDisplay(value, annotation, field, type);
  } else {
    value.textContent = `Expand to load ${label.toLowerCase()} for ${annotation.gene}.`;
  }
  details.appendChild(value);

  details.addEventListener("toggle", () => {
    if (!details.open || hasFieldValue(annotation, field)) return;
    value.replaceChildren(renderLoadingState(`Loading ${label.toLowerCase()} for ${annotation.gene}`));
    enrichAnnotationOnDemand(annotation, label.toLowerCase())
      .then(() => {
        value.textContent = "Updating...";
      })
      .catch((error) => {
        value.textContent = `Unable to load ${label.toLowerCase()}.`;
        setMessage(formatRunError(error.message), "error");
      });
  });

  return details;
}

// Plain read-only label + value. This card is for reviewing/understanding
// a run, not correcting it yet — inline editing was removed since there's
// no annotation/approval workflow for it to feed into right now. Revisit
// when that workflow exists.
function renderField(annotation, field, label, type) {
  const wrapper = document.createElement("div");
  wrapper.className = "field-row";

  const labelElement = document.createElement("span");
  labelElement.className = "field-row-label";
  labelElement.textContent = label;
  wrapper.appendChild(labelElement);

  const value = document.createElement("div");
  value.className = "field-row-value";
  populateFieldDisplay(value, annotation, field, type);
  wrapper.appendChild(value);

  return wrapper;
}

function renderClinicalActionability(annotation) {
  const actionability = annotation.clinical_actionability;
  const editPrecedent = curationEditButton(geneCurationSubject(annotation), "precedent", "Edit precedent");
  if (!actionability && !editPrecedent) return null;

  const section = document.createElement("div");
  section.className = "clinical-actionability";
  uiTrack().observe(section, { section: "clinical_actionability" });

  const header = document.createElement("div");
  header.className = "clinical-actionability-header";
  const title = document.createElement("span");
  title.className = "field-label";
  title.textContent = "High-confidence therapeutic precedent";
  header.appendChild(title);

  if (!actionability) {
    // Curators only: no precedent yet, but one can be added.
    section.classList.add("empty");
    header.appendChild(editPrecedent);
    section.appendChild(header);
    const none = document.createElement("p");
    none.className = "subtle";
    none.textContent = "No high-confidence therapeutic precedent.";
    section.appendChild(none);
    return section;
  }

  const score = document.createElement("span");
  score.className = "review-badge high";
  if (actionability.curated) {
    // Set from a curator's verified precedent, not the automated keyword score.
    score.textContent = "Curator-verified";
  } else {
    const scoreValue = Number(actionability.confidence_score || 0);
    score.textContent = `${Math.round(scoreValue * 100)}% confidence`;
  }
  score.title = actionability.confidence_explanation || "";
  header.appendChild(score);
  if (editPrecedent) header.appendChild(editPrecedent);
  section.appendChild(header);

  const summary = document.createElement("p");
  summary.className = "clinical-actionability-summary";
  summary.textContent = actionability.summary || "";
  section.appendChild(summary);

  // actionability.evidence carries each supporting pmid's abstract (see
  // clinical_actionability.py's evidence_entries); reuse it for the same
  // hover tooltip the "Cited on PubMed" pills use.
  const abstractByPmid = new Map(
    (actionability.evidence || []).filter((e) => e.abstract).map((e) => [e.pmid, e.abstract])
  );

  if (actionability.pmids?.length) {
    const links = document.createElement("div");
    links.className = "citation-link-list";
    actionability.pmids.forEach((pmid) => links.appendChild(makePubMedLink(pmid, abstractByPmid.get(pmid))));
    section.appendChild(links);
  }

  const breakdown = renderClinicalActionabilityBreakdown(actionability, abstractByPmid);
  if (breakdown) section.appendChild(breakdown);

  if (actionability.confidence_explanation) {
    const explanation = document.createElement("div");
    explanation.className = "subtle";
    explanation.textContent = actionability.confidence_explanation;
    section.appendChild(explanation);
  }

  return section;
}

function renderClinicalActionabilityBreakdown(actionability, abstractByPmid) {
  const components = actionability.score_components || [];
  if (!components.length) return null;

  const details = document.createElement("details");
  details.className = "clinical-actionability-breakdown";
  uiTrack().details(details, { section: "score_breakdown" });

  const summary = document.createElement("summary");
  summary.className = "clinical-actionability-breakdown-summary";
  summary.textContent = "Score derivation";
  details.appendChild(summary);

  const list = document.createElement("div");
  list.className = "clinical-actionability-component-list";
  components.forEach((component) => {
    const row = document.createElement("div");
    row.className = "clinical-actionability-component";

    const delta = document.createElement("span");
    delta.className = `clinical-actionability-delta ${component.delta < 0 ? "negative" : "positive"}`;
    delta.textContent = `${component.delta < 0 ? "" : "+"}${Number(component.delta || 0).toFixed(2)}`;
    row.appendChild(delta);

    const body = document.createElement("div");
    body.className = "clinical-actionability-component-body";
    const label = document.createElement("div");
    label.className = "clinical-actionability-component-label";
    label.textContent = component.label || component.code || "Score component";
    body.appendChild(label);

    if (component.detail) {
      const detail = document.createElement("div");
      detail.className = "subtle";
      detail.textContent = component.detail;
      body.appendChild(detail);
    }

    if (component.pmids?.length) {
      const pmids = document.createElement("div");
      pmids.className = "citation-link-list";
      component.pmids.forEach((pmid) => pmids.appendChild(makePubMedLink(pmid, abstractByPmid.get(pmid))));
      body.appendChild(pmids);
    }

    row.appendChild(body);
    list.appendChild(row);
  });
  details.appendChild(list);
  return details;
}

// Compact Yes/No status for the two booleans curators check first —
// plain colored text next to the header, not a form field.
function renderStatusValue(annotation, field, label) {
  const value = annotation[field];
  const text = value === null || value === undefined ? "—" : value ? "Yes" : "No";
  const item = document.createElement("span");
  item.className =
    "status-value " +
    (value === true ? "status-yes" : value === false ? "status-no" : "status-unknown");
  item.textContent = `${label}: ${text}`;
  return item;
}

// `external`: renderExternalVerdict's result, whose tags sit beside the verdict.
function renderStatusLine(annotation, external = null) {
  const wrapper = document.createElement("div");
  wrapper.className = "status-line";

  for (const [field, label] of statusFields) {
    const item = renderStatusValue(annotation, field, label);
    const curatorSet = field === "cancer_associated" ? renderCuratorSetTag(annotation) : null;
    if (curatorSet) item.appendChild(curatorSet);
    wrapper.appendChild(item);
    if (field === "cancer_associated") {
      external?.tags.forEach((tag) => wrapper.appendChild(tag));
      const editCall = curationCallEditButton(geneCurationSubject(annotation), annotation);
      if (editCall) wrapper.appendChild(editCall);
    }
  }

  (annotation.quality_flags || []).forEach((flag) => {
    // Curation flags show in the curation panel; the call's flag as its tag.
    if (CURATION_FLAG_CODES.has(flag.code) || flag.code === CURATOR_CALL_FLAG) return;
    if (external && EXTERNAL_VERDICT_FLAGS.has(flag.code)) return;
    const badge = document.createElement("span");
    const severity = ["info", "warning", "critical"].includes(flag.severity)
      ? flag.severity
      : "info";
    badge.className = `review-badge quality-${severity}`;
    badge.title = flag.code === "low_evidence_score"
      ? annotation.evidence_support_explanation || flag.detail || ""
      : flag.detail || "";
    badge.textContent = flag.label || flag.code;
    wrapper.appendChild(badge);
  });

  return wrapper;
}

function renderCacheBadge(annotation) {
  const status = annotation.cache_status;
  const reason = annotation.cache_reason;
  if (!status && !reason) return null;

  const badge = document.createElement("span");
  badge.className = "review-badge cache-badge";
  const labelByReason = {
    fresh_final_annotation: "Cached final",
    retraction_check_failed: "Cached — retraction check unavailable",
    no_new_pubmed_pmids_since_last_check: "Cached after PubMed check",
    force_refresh: "Force refreshed",
    computed_new_annotation: "Freshly computed",
    cache_miss_or_stale: "Freshly computed",
  };
  const labelByStatus = {
    reused: "Cached",
    refreshed: "Freshly computed",
    bypassed: "Cache bypassed",
  };
  badge.textContent = labelByReason[reason] || labelByStatus[status] || "Cache status";
  badge.title = [status, reason].filter(Boolean).join(": ");
  return badge;
}

// ---------------------------------------------------------------------------
// Export
// ---------------------------------------------------------------------------

function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

async function exportCsv(target = exportTarget("csv")) {
  if (target === "fusion-csv") {
    const blob = new Blob([fusionEvidenceToCsv(state.currentResult.fusion_evidence)], { type: "text/csv;charset=utf-8" });
    downloadBlob(blob, "fusion_evidence.csv");
    return;
  }
  if (target !== "gene-csv") return;
  const blob = new Blob([annotationResultToCsv(shownResult())], {
    type: "text/csv;charset=utf-8",
  });
  downloadBlob(blob, "annotation_results.csv");
}

function exportJson() {
  const payload = state.currentView === "benchmark" ? state.currentBenchmark : shownResult();
  if (!payload) return;
  const filename = state.currentView === "benchmark" ? "benchmark_report.json" : "results.json";
  const blob = new Blob([JSON.stringify(payload, null, 2)], {
    type: "application/json",
  });
  downloadBlob(blob, filename);
}

function exportPdf() {
  const payload = state.currentView === "benchmark" ? state.currentBenchmark : shownResult();
  if (!payload) return;
  const filename = state.currentView === "benchmark" ? "benchmark_report.pdf" : "annotation_results.pdf";
  downloadBlob(buildPdfBlob(buildPdfLines(payload)), filename);
}

async function exportSelectedFormat() {
  const format = elements.exportFormat.value;
  let target = null;
  if (state.currentView !== "benchmark") {
    // Same target and lock as the Export button (updateExportState).
    target = exportTarget(format);
    if (!target || exportTargetLocked(target)) return;
  }
  if (format === "json") {
    exportJson();
    return;
  }
  if (format === "csv") {
    if (state.currentView === "benchmark") {
      throw new Error("CSV export is available for annotation results only.");
    }
    await exportCsv(target);
    return;
  }
  if (format === "pdf") {
    exportPdf();
  }
}

const CSV_HEADERS = [
  "gene",
  "fusions",
  "in_oncokb",
  "cancer_associated",
  "cancer_association_rationale",
  "cancer_type_prevalence",
  "gene_class",
  "signaling_pathways",
  "gene_summary",
  "citations",
  "publication_links",
  "date_annotated",
  "retrieval_count",
  "insufficient_evidence",
  "evidence_support_score",
  "evidence_support_explanation",
  "clinical_actionability_score",
  "clinical_actionability_summary",
  "clinical_actionability_pmids",
  "clinical_actionability_explanation",
  "clinical_actionability_score_components",
  "quality_flags",
  "evidence_card_count",
  "cache_status",
  "cache_reason",
  "cached_at",
  "last_pubmed_checked_at",
  "error",
];

function uniqueValues(values) {
  const seen = new Set();
  return (values || []).filter((value) => {
    if (seen.has(value)) return false;
    seen.add(value);
    return true;
  });
}

function csvCell(value) {
  const text = Array.isArray(value) ? value.join("; ") : String(value ?? "");
  return `"${text.replaceAll('"', '""')}"`;
}

function formatClinicalActionabilityComponents(annotation) {
  const components = annotation.clinical_actionability?.score_components || [];
  return components
    .map((component) => {
      const delta = component.delta === undefined ? "" : `${component.delta >= 0 ? "+" : ""}${Number(component.delta).toFixed(2)}`;
      const pmids = component.pmids?.length ? ` PMID(s): ${component.pmids.join(", ")}` : "";
      const detail = component.detail ? ` ${component.detail}` : "";
      return `${delta} ${component.label || ""}.${detail}${pmids}`.trim();
    })
    .filter(Boolean)
    .join(" | ");
}

function annotationToCsvRow(annotation) {
  const citations = uniqueValues(annotation.citations || []);
  const actionability = annotation.clinical_actionability;
  return {
    gene: annotation.gene,
    fusions: uniqueValues(annotation.fusions || []).join("; "),
    in_oncokb:
      annotation.in_oncokb === null || annotation.in_oncokb === undefined
        ? ""
        : formatBool(annotation.in_oncokb),
    cancer_associated:
      annotation.cancer_associated === null || annotation.cancer_associated === undefined
        ? ""
        : formatBool(annotation.cancer_associated),
    cancer_association_rationale: annotation.cancer_association_rationale,
    cancer_type_prevalence: annotation.cancer_type_prevalence,
    gene_class: annotation.gene_class,
    signaling_pathways: annotation.signaling_pathways,
    gene_summary: annotation.gene_summary,
    citations: citations.join("; "),
    publication_links: citations.map((pmid) => `https://pubmed.ncbi.nlm.nih.gov/${pmid}/`).join("; "),
    date_annotated: annotation.date_annotated,
    retrieval_count: annotation.retrieval_count,
    insufficient_evidence: formatBool(annotation.insufficient_evidence),
    evidence_support_score: annotation.evidence_support_score,
    evidence_support_explanation: annotation.evidence_support_explanation,
    clinical_actionability_score: actionability?.confidence_score ?? "",
    clinical_actionability_summary: actionability?.summary || "",
    clinical_actionability_pmids: (actionability?.pmids || []).join("; "),
    clinical_actionability_explanation: actionability?.confidence_explanation || "",
    clinical_actionability_score_components: formatClinicalActionabilityComponents(annotation),
    quality_flags: (annotation.quality_flags || []).map((flag) => flag.code).join("; "),
    evidence_card_count: (annotation.evidence_cards || []).length,
    cache_status: annotation.cache_status,
    cache_reason: annotation.cache_reason,
    cached_at: annotation.cached_at,
    last_pubmed_checked_at: annotation.last_pubmed_checked_at,
    error: annotation.error,
  };
}

function annotationResultToCsv(result) {
  const rows = (result.annotations || []).map(annotationToCsvRow);
  return [
    CSV_HEADERS.join(","),
    ...rows.map((row) => CSV_HEADERS.map((header) => csvCell(row[header])).join(",")),
  ].join("\n");
}

// Fusion-evidence rows, exported from the Fusion evidence tab. The gfo_*
// columns are empty when no GFO classification is present.
const FUSION_EVIDENCE_CSV_HEADERS = [
  "fusion",
  "input",
  "tumor_type",
  "retrieval_status",
  "partial",
  "literature_scope",
  "well_supported",
  "pmids",
  "requested_tumor_pmids",
  "interpretation",
  "gfo_status",
  "gfo_class",
  "gfo_total_points",
  "gfo_rubric_version",
  "gfo_criteria",
  "gfo_warnings",
];

function fusionOncogenicityCsvFields(oncogenicity) {
  if (!oncogenicity || typeof oncogenicity !== "object") {
    return { gfo_status: "", gfo_class: "", gfo_total_points: "", gfo_rubric_version: "", gfo_criteria: "", gfo_warnings: "" };
  }
  const scored = oncogenicity.scenario === "scored";
  const warnings = [...(oncogenicity.warnings || [])];
  if (oncogenicity.scenario === "unscored" && oncogenicity.unscored_reason) {
    warnings.unshift(`Not scored: ${oncogenicity.unscored_reason}`);
  }
  return {
    gfo_status: oncogenicity.scenario || "",
    gfo_class: scored ? oncogenicity.classification || "" : "",
    gfo_total_points: scored ? gfoNumber(oncogenicity.total_points) ?? "" : "",
    gfo_rubric_version: oncogenicity.rubric_version || "",
    // Points only mean something when scored; other scenarios zero them.
    gfo_criteria: scored
      ? sortedGfoCriteria(oncogenicity)
        .map((criterion) => `C${criterion.number}:${formatGfoPoints(criterion.points, { ascii: true })}`).join(";")
      : "",
    gfo_warnings: warnings.join("; "),
  };
}

function fusionEvidenceToCsvRow(item) {
  return {
    fusion: item.fusion,
    input: item.input,
    tumor_type: item.tumor_type,
    retrieval_status: item.retrieval_status,
    partial: item.partial === undefined ? "" : formatBool(item.partial),
    literature_scope: item.literature_scope,
    well_supported: item.well_supported === undefined ? "" : formatBool(item.well_supported),
    pmids: (item.pmids || []).join("; "),
    requested_tumor_pmids: (item.requested_tumor_pmids || []).join("; "),
    interpretation: item.interpretation,
    ...fusionOncogenicityCsvFields(item.oncogenicity),
  };
}

// OWASP CSV-injection guard for the fusion-evidence export, whose cells carry
// model and evidence text: a spreadsheet would run a cell starting with
// = + - @ (or a tab/CR that hides one) as a formula, so such text gets a
// leading single quote. Numbers, and plain numeric strings such as a
// negative total, stay as numbers.
// Leading whitespace (spaces, tabs, CR/LF, Unicode spaces) is skipped when
// looking for the formula character, since spreadsheets may trim it.
const CSV_FORMULA_PREFIX = /^[=+\-@]/;
const CSV_CONTROL_PREFIX = /^[\t\r]/;
const CSV_PLAIN_NUMBER = /^[-+]?\d+(\.\d+)?$/;

function csvNeedsFormulaGuard(text) {
  if (CSV_PLAIN_NUMBER.test(text)) return false;
  return CSV_CONTROL_PREFIX.test(text) || CSV_FORMULA_PREFIX.test(text.replace(/^\s+/, ""));
}

function safeCsvCell(value) {
  if (typeof value === "number") return csvCell(value);
  const text = Array.isArray(value) ? value.join("; ") : String(value ?? "");
  return csvCell(csvNeedsFormulaGuard(text) ? `'${text}` : text);
}

function fusionEvidenceToCsv(fusionEvidence) {
  const rows = (fusionEvidence || []).map(fusionEvidenceToCsvRow);
  return [
    FUSION_EVIDENCE_CSV_HEADERS.join(","),
    ...rows.map((row) => FUSION_EVIDENCE_CSV_HEADERS.map((header) => safeCsvCell(row[header])).join(",")),
  ].join("\n");
}

function buildPdfLines(payload) {
  return state.currentView === "benchmark"
    ? buildBenchmarkPdfLines(payload)
    : buildAnnotationPdfLines(payload);
}

function buildAnnotationPdfLines(result) {
  const lines = [
    "Cancer Gene Classification Results",
    `Run ID: ${result.run_id || ""}`,
    `Timestamp: ${result.timestamp || ""}`,
    `Inputs processed: ${result.fusions_processed ?? ""}`,
    `Genes annotated: ${result.genes_annotated ?? ""}`,
    "",
  ];

  (result.annotations || []).forEach((annotation) => {
    lines.push(
      annotation.gene || "Unknown gene",
      `Inputs: ${formatList(annotation.fusions)}`,
      `In OncoKB: ${formatBool(annotation.in_oncokb)}`,
      `Cancer associated: ${formatBool(annotation.cancer_associated)}`,
      `Evidence support: ${annotation.evidence_support_score ?? ""}`,
      `Clinical actionability: ${annotation.clinical_actionability?.confidence_score ?? ""}`,
      `Gene class: ${annotation.gene_class || ""}`,
      `Signaling pathways: ${annotation.signaling_pathways || ""}`,
      `Insufficient evidence: ${formatBool(annotation.insufficient_evidence)}`,
      `Citations: ${formatList(uniqueValues(annotation.citations || []))}`,
      `Rationale: ${annotation.cancer_association_rationale || ""}`,
      `Gene summary: ${annotation.gene_summary || ""}`,
      "",
    );
  });
  return lines;
}

function buildBenchmarkPdfLines(result) {
  const metrics = result.categorical_metrics || {};
  const cancer = metrics.cancer_associated || {};
  const citations = metrics.citations || {};
  const judge = result.judge && result.judge.aggregate ? result.judge.aggregate : null;
  const lines = [
    "Benchmark Report",
    `Genes evaluated: ${result.n_genes || metrics.n || 0}`,
    `Cancer accuracy: ${formatMetric(cancer.accuracy)}`,
    `Cancer Cohen's kappa: ${formatMetric(cancer.cohen_kappa)}`,
    `Citation F1: ${formatMetric(citations.f1)}`,
    `Citation precision / recall: ${formatMetric(citations.precision)} / ${formatMetric(citations.recall)}`,
    `Summary judge: ${judge ? `${formatMetric(judge.mean_score)}/4` : "Skipped"}`,
    "",
  ];

  (result.per_gene_report || []).forEach((row) => {
    lines.push(
      `${row.gene || "Unknown gene"}: cancer ${formatBool(row.pred_cancer_associated)} / ${formatBool(row.gold_cancer_associated)}, citation F1 ${formatMetric(row.citation_f1)}`,
      `TP: ${formatList(row.citation_tp)}`,
      `FP: ${formatList(row.citation_fp)}`,
      `FN: ${formatList(row.citation_fn)}`,
      "",
    );
  });
  return lines;
}

function sanitizePdfText(value) {
  return String(value ?? "")
    .replace(/[^\x09\x0A\x0D\x20-\x7E]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function wrapPdfLine(line, maxChars = 94) {
  const text = sanitizePdfText(line);
  if (!text) return [""];
  const words = text.split(" ");
  const lines = [];
  let current = "";
  words.forEach((word) => {
    const next = current ? `${current} ${word}` : word;
    if (next.length > maxChars && current) {
      lines.push(current);
      current = word;
    } else {
      current = next;
    }
  });
  if (current) lines.push(current);
  return lines;
}

function escapePdfString(value) {
  return sanitizePdfText(value)
    .replaceAll("\\", "\\\\")
    .replaceAll("(", "\\(")
    .replaceAll(")", "\\)");
}

function buildPdfBlob(rawLines) {
  const lines = rawLines.flatMap((line) => wrapPdfLine(line));
  const pageLineCount = 52;
  const pages = [];
  for (let i = 0; i < lines.length; i += pageLineCount) {
    pages.push(lines.slice(i, i + pageLineCount));
  }
  if (!pages.length) pages.push(["No exportable data."]);

  const objects = [];
  const fontObjectNumber = 3;
  const pageObjectNumbers = pages.map((_, index) => 4 + index * 2);
  const contentObjectNumbers = pages.map((_, index) => 5 + index * 2);

  objects[1] = "<< /Type /Catalog /Pages 2 0 R >>";
  objects[2] = `<< /Type /Pages /Kids [${pageObjectNumbers.map((n) => `${n} 0 R`).join(" ")}] /Count ${pages.length} >>`;
  objects[fontObjectNumber] = "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>";

  pages.forEach((pageLines, index) => {
    const pageNumber = pageObjectNumbers[index];
    const contentNumber = contentObjectNumbers[index];
    const commands = [
      "BT",
      "/F1 10 Tf",
      "14 TL",
      "50 770 Td",
      ...pageLines.map((line, lineIndex) =>
        `${lineIndex === 0 ? "" : "T* "}(${escapePdfString(line)}) Tj`.trim(),
      ),
      "ET",
    ];
    const stream = commands.join("\n");
    objects[pageNumber] =
      `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] ` +
      `/Resources << /Font << /F1 ${fontObjectNumber} 0 R >> >> /Contents ${contentNumber} 0 R >>`;
    objects[contentNumber] = `<< /Length ${stream.length} >>\nstream\n${stream}\nendstream`;
  });

  let pdf = "%PDF-1.4\n";
  const offsets = [0];
  for (let i = 1; i < objects.length; i += 1) {
    offsets[i] = pdf.length;
    pdf += `${i} 0 obj\n${objects[i]}\nendobj\n`;
  }
  const xrefOffset = pdf.length;
  pdf += `xref\n0 ${objects.length}\n0000000000 65535 f \n`;
  for (let i = 1; i < objects.length; i += 1) {
    pdf += `${String(offsets[i]).padStart(10, "0")} 00000 n \n`;
  }
  pdf += `trailer\n<< /Size ${objects.length} /Root 1 0 R >>\nstartxref\n${xrefOffset}\n%%EOF\n`;
  return new Blob([pdf], { type: "application/pdf" });
}

// ---------------------------------------------------------------------------
// Utilities
// ---------------------------------------------------------------------------

function formatList(value) {
  if (!Array.isArray(value)) return value || "";
  return value.join("; ");
}

function formatMetric(value) {
  if (value === null || value === undefined || value === "") return "—";
  const number = Number(value);
  if (Number.isNaN(number)) return String(value);
  return number.toFixed(3).replace(/0+$/, "").replace(/\.$/, "");
}

function formatBool(value) {
  if (value === true) return "TRUE";
  if (value === false) return "FALSE";
  return "—";
}

function escapeHtml(value) {
  return String(value || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

// For use in HTML attribute values (already escapes quotes)
function escapeAttr(value) {
  return escapeHtml(value);
}

// ---------------------------------------------------------------------------
// Event binding
// ---------------------------------------------------------------------------

function bindEvents() {
  elements.runButton.addEventListener("click", runAnnotation);
  bindGeneIndexFilter();
  elements.runBenchmarkButton.addEventListener("click", runBenchmark);
  elements.navAnnotate.addEventListener("click", () => switchView("annotate"));
  elements.navBenchmark.addEventListener("click", () => switchView("benchmark"));

  elements.tabSingle.addEventListener("click", () => switchMode("single"));
  elements.tabBatch.addEventListener("click", () => switchMode("batch"));

  elements.tabResultsView.addEventListener("click", () => switchResultsView("results"));
  elements.tabFusionEvidenceView.addEventListener("click", () => switchResultsView("fusion"));
  elements.tabNoResultView.addEventListener("click", () => switchResultsView("noresult"));

  elements.openFeedback.addEventListener("click", () => showFeedbackModal());
  elements.closeFeedback.addEventListener("click", () => hideFeedbackModal());
  elements.submitFeedback.addEventListener("click", submitFeedbackForm);
  bindCurationEvents();

  document.querySelectorAll(".input-examples, .input-examples-compact").forEach((container) => {
    container.addEventListener("click", (event) => {
      const button = event.target.closest(".example-pill");
      if (!button) return;
      applyInputExample(button.dataset.exampleId, button.dataset.exampleMode);
    });
  });

  elements.addFusionBtn.addEventListener("click", addToQueue);
  elements.clearQueueBtn.addEventListener("click", clearQueue);

  elements.singleFusion.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      addToQueue();
    }
  });

  // Batch grid — event delegation
  elements.batchGridBody.addEventListener("input", handleGridInput);
  elements.batchGridBody.addEventListener("keydown", handleGridKeydown);
  elements.batchGridBody.addEventListener("paste", handleGridPaste);
  elements.batchGridBody.addEventListener("click", handleGridClick);

  elements.addRowBtn.addEventListener("click", () => {
    state.batchRows.push(emptyRow());
    renderGrid({ row: state.batchRows.length - 1, col: 0 });
  });

  elements.batchUploadBtn.addEventListener("click", () => elements.batchUploadInput.click());
  elements.batchUploadInput.addEventListener("change", handleBatchFileUpload);

  elements.shareRun.addEventListener("click", copyShareLink);
  elements.rerunRun.addEventListener("click", () => {
    rerunSavedRun(state.openedRunId, elements.rerunMode.value === "refresh");
  });
  elements.clearResults.addEventListener("click", clearResults);
  elements.exportButton.addEventListener("click", async () => {
    try {
      await exportSelectedFormat();
    } catch (error) {
      setMessage(error.message, "error");
    }
  });
  elements.exportFormat.addEventListener("change", () => updateExportState());
}

initSidebarResize();
bindEvents();
renderGrid();
updateExportState();
loadDevStatus();
loadSharedRun();
checkAuth();
