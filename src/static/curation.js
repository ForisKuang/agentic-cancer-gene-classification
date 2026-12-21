// Curator editing for gene annotations, fusion evidence and fusion-partner
// precedent lookups: edit evidence /
// precedent PMIDs, re-evaluate them into a draft (POST
// /v1/curation/reevaluate/jobs), review and edit the draft, then save it as a
// curator override (PUT /v1/curation/{type}/{key}). Also renders the curated
// badge, curation quality flags, history and revert controls.
//
// Loaded before app.js; app.js's globals (`state`, `elements`, `sleep`,
// `setMessage`, `makePubMedLink`, `renderAnnotationResult`) are only used at
// call time. Edit sessions — including drafts and in-flight jobs — live in
// `curationState`, never in the rendered results, so re-renders and
// enrichment merges cannot wipe them. The server enforces the curator role;
// the client only hides controls from viewers.

const CURATION_MAX_PMIDS = 50;
const CURATION_EVIDENCE_TYPES = ["clinical", "preclinical", "case_report", "review", "other"];
const CURATION_SUBMITTED_MESSAGE =
  "Your changes have been submitted — re-evaluating rationale (this can take up to a minute)";
const CURATION_POLL = {
  initialDelayMs: 2000,
  maxDelayMs: 10000,
  backoff: 1.5,
  totalCapMs: 10 * 60 * 1000,
  maxConsecutiveErrors: 3,
};
const CURATION_TOAST_MS = 6000;
const CURATION_FLAG_CODES = new Set([
  "newer_pipeline_evidence",
  "curated_retracted_pmids_removed",
  "curation_unavailable",
]);
const CURATION_INVALID_REASONS = {
  unknown: "Not found in PubMed",
  retracted: "Retracted",
  no_abstract: "No abstract available",
  not_found_or_no_abstract: "Not found in PubMed, or has no abstract",
};
// Fields a saved override can change; kept from the local copy when a stale
// poll/enrichment response (an older curation_version) is merged over it.
// Info flag on a gene whose cancer-associated call a curator set; shown as a
// "Curator-set" tag on the call rather than as a separate badge.
const CURATOR_CALL_FLAG = "curator_set_cancer_association";
const CURATION_GENE_KEYS = [
  "cancer_associated", "cancer_association_rationale", "citations", "evidence_cards", "supporting_quotes",
  "clinical_actionability", "insufficient_evidence", "quality_flags",
  "curated", "curated_by", "curated_at", "curation_version", "curated_fields", "recheck_allowed",
];
const CURATION_FUSION_KEYS = [
  "interpretation", "well_supported", "pmids", "retrieved_count", "evidence_cards", "quality_flags",
  "curated", "curated_by", "curated_at", "curation_version", "curated_fields",
];

const curationState = {
  // subjectId -> edit session { subject, baseVersion, lists, include, invalid,
  // job, draft, step, note, message }.
  sessions: new Map(),
  // subjectId -> { version, revertedFrom } for overrides saved/reverted here.
  localVersions: new Map(),
  // subjectIds reverted here whose pipeline content hasn't loaded yet.
  pendingRefresh: new Set(),
  // subjectId -> "save" for saves whose fresh content hasn't loaded yet (the
  // shown content predates the save); absent means a revert.
  pendingRefreshKind: new Map(),
  // fusion_partner subjectId -> { record, entries: Map(container -> { request,
  // record }) }. Partner lookups are on-demand, not part of the run result, so
  // each rendered lookup registers here for the editor to find and refresh.
  partnerViews: new Map(),
  // subjectId -> { call, note, baseVersion }: an unsaved cancer-associated
  // call edit, kept (like edit sessions) when the editor closes or access is lost.
  callDrafts: new Map(),
  openSubjectId: null,
  returnFocus: null,
  busy: false,
  auxReturnFocus: null,
  // The access-lost notice was shown; reset once access is back.
  accessLostShown: false,
};

// ---------------------------------------------------------------------------
// Subjects
// ---------------------------------------------------------------------------

function canCurate() {
  return Boolean(state.auth && state.auth.can_curate);
}

const CURATION_ACCESS_LOST_MESSAGE =
  "You no longer have curator access, so curator editing is off. Your unsaved edits are kept for now.";

// Called after state.auth changes (app.js checkAuth) with the previous
// can_curate value: re-renders on any transition, and on losing access closes
// the editors while keeping every session's draft in memory.
function applyCurationPermissionChange(couldCurate) {
  const canNow = canCurate();
  if (Boolean(couldCurate) === canNow) return;
  if (!canNow) {
    curationAccessLost();
    return;
  }
  curationState.sessions.forEach((session) => renderCurationNotification(session));
  if (state.currentResult) renderAnnotationResult(state.currentResult);
  refreshPartnerCurationViews();
}

// Read-only from here on: the server said no (403) or /auth/me dropped
// can_curate. Drafts, notes and PMID edits stay in curationState.sessions.
function curationAccessLost() {
  const wasShown = curationState.accessLostShown;
  if (state.auth) state.auth.can_curate = false;
  else state.auth = { can_curate: false };
  curationState.accessLostShown = true;
  closeCurationDialog({ force: true });
  closeCurationAuxModal({ force: true });
  curationState.sessions.forEach((session) => renderCurationNotification(session));
  if (state.currentResult) renderAnnotationResult(state.currentResult);
  // Partner-precedent lookups render outside the run result: drop their controls too.
  refreshPartnerCurationViews();
  if (!wasShown) showCurationToast(CURATION_ACCESS_LOST_MESSAGE, "error");
}

// Every curation request (/v1/curation/...) goes through here.
// - A write (non-GET) is re-checked at the moment it would be sent, after any
//   awaits by the caller, and returns null without sending once access is gone.
// - A 403 from any curation request, reads included, means curator access is
//   gone: the UI turns read-only and every draft is kept.
async function curationFetch(url, options = {}) {
  const method = String(options.method || "GET").toUpperCase();
  if (method !== "GET" && !curationWriteAllowed()) return null;
  const response = await fetch(url, options);
  if (response.status === 403 && canCurate()) curationAccessLost();
  return response;
}

// Every write path calls this first: no request is sent without permission.
function curationWriteAllowed() {
  if (canCurate()) {
    curationState.accessLostShown = false;
    return true;
  }
  curationAccessLost();
  return false;
}

function curationNormalizeTumorType(value) {
  return String(value || "").trim().toLowerCase().split(/\s+/).filter(Boolean).join(" ");
}

// `result` supplies the gene's tumor context (defaults to the displayed result).
function geneCurationSubject(annotation, result = state.currentResult) {
  const tumorTypes = result?.annotation_tumor_types || {};
  return {
    type: "gene",
    key: annotation.gene,
    tumorType: tumorTypes[annotation.gene] || null,
    label: annotation.gene,
  };
}

function fusionCurationSubject(item) {
  return { type: "fusion", key: item.fusion, tumorType: item.tumor_type || null, label: item.fusion };
}

// A fusion-partner precedent lookup is keyed by the tumor type it searched:
// its tumor type when tumor-scoped, none for an all-tumor-types search
// (including the agnostic follow-up), matching the server's override key.
function partnerCurationSubject(data) {
  const tumorType = data.scope === "tumor_type_scoped" ? data.tumor_type || null : null;
  return { type: "fusion_partner", key: data.gene, tumorType, label: `${data.gene} partner precedent` };
}

// Mirrors the server's normalize_subject_key: upper-cased gene, or GENEA::GENEB.
function curationCanonicalKey(type, key) {
  const raw = String(key || "").trim().toUpperCase();
  if (type !== "fusion") return raw;
  const partners = raw.split(/::|--|\//).map((part) => part.trim()).filter(Boolean);
  return partners.length === 2 ? partners.join("::") : raw;
}

// Full subject identity: type, canonical key and normalized tumor type.
function curationSubjectId(subject) {
  return [subject.type, curationCanonicalKey(subject.type, subject.key), curationNormalizeTumorType(subject.tumorType)].join("|");
}

function curationRecordSubject(type, item, result) {
  return type === "gene" ? geneCurationSubject(item, result) : fusionCurationSubject(item);
}

function curationRecordList(type) {
  return type === "gene" ? "annotations" : "fusion_evidence";
}

function curationUrl(subject, suffix = "", params = {}) {
  const query = new URLSearchParams();
  if (subject.tumorType) query.set("tumor_type", subject.tumorType);
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null) query.set(key, String(value));
  });
  const qs = query.toString();
  return `/v1/curation/${subject.type}/${encodeURIComponent(subject.key)}${suffix}${qs ? `?${qs}` : ""}`;
}

// The record in `result` with exactly this subject identity, or null (e.g.
// the same gene shown under another tumor context).
// The record as kept in state: for merges, reconciliation and saves. What the
// editor shows comes from shownCurationRecord.
function findCurationRecord(subject, result = state.currentResult) {
  if (subject.type === "fusion_partner") {
    return curationState.partnerViews.get(curationSubjectId(subject))?.record || null;
  }
  if (!result) return null;
  const id = curationSubjectId(subject);
  return (result[curationRecordList(subject.type)] || []).find(
    (item) => curationSubjectId(curationRecordSubject(subject.type, item, result)) === id
  ) || null;
}

// The record as shown on the card (shownResult): what the editor starts from.
function shownCurationRecord(subject) {
  return findCurationRecord(subject, shownResult());
}

// Replaces the displayed record for exactly this subject. Returns false (and
// changes nothing) when the displayed result doesn't contain that subject.
function replaceCurationRecord(subject, next) {
  if (subject.type === "fusion_partner") {
    const view = curationState.partnerViews.get(curationSubjectId(subject));
    if (!view) return false;
    view.record = next;
    view.entries.forEach((entry) => { entry.record = next; });
    return true;
  }
  const result = state.currentResult;
  if (!findCurationRecord(subject, result)) return false;
  const id = curationSubjectId(subject);
  const field = curationRecordList(subject.type);
  state.currentResult = {
    ...result,
    [field]: result[field].map((item) =>
      curationSubjectId(curationRecordSubject(subject.type, item, result)) === id ? next : item
    ),
  };
  return true;
}

// ---------------------------------------------------------------------------
// Automatic updates of a record on screen: the one rule
// ---------------------------------------------------------------------------
// Every automatic update of a gene or fusion record on screen (an enrichment
// response, an annotation or fusion-evidence job poll, a retried row, the refresh
// after a save or revert) goes through showCurationRecord, so the rule for a
// curator's version can't differ between paths. The server is the authority (it
// overlays the CURRENT override on every answer); this only keeps an answer that
// is behind the version on screen from replacing it.

// Keys a curator's version sets, besides its sections (see curatorOwnedFields).
const CURATION_METADATA_KEYS = [
  "curated", "curated_by", "curated_at", "curation_version", "curated_fields", "recheck_allowed",
];

function curationKeys(subject) {
  return subject.type === "gene" ? CURATION_GENE_KEYS : CURATION_FUSION_KEYS;
}

// What a server record says about curation: true (a curator's version), false
// (explicitly not curated), or null when it doesn't say: a partial answer with
// no `curated` property is never taken to mean "uncurated".
function curationMark(record) {
  if (record?.curated === true) return true;
  return record?.curated === false ? false : null;
}

// How `incoming`, an automatic answer about the record `shown`, may update it.
// Decided on the raw server record, before any merge:
// "current": it is at least as new as anything on screen and may replace it (a
//   newer curator's version, or a record nobody curated);
// "revert": an answer marked curated: false that proves the curator's version
//   was reverted (made here, or `polled` shows the version on screen was already
//   there when it was asked for);
// "same": the curator's version on screen again: its sections stay as shown, so
//   missing, null or empty values in a partial answer never clear them;
// "behind": an older curator's version, an unmarked answer, an uncurated one that
//   doesn't prove a revert (computed before a save, or while overrides couldn't be
//   looked up), or one older than a save or revert made here: every curation key
//   stays as shown.
// While a curator's version is shown, only "current" (strictly newer) and
// "revert" may change what the curator owns; otherwise an answer only adds fields.
// `polled`: the version on screen when the answer was asked for (shownCuratedVersion).
// Versions only grow, across reverts too (curation_history).
function automatedUpdateKind(subject, shown, incoming, polled = null) {
  if (!shown || !incoming) return "current";
  const local = curationState.localVersions.get(curationSubjectId(subject));
  const mark = curationMark(incoming);
  if (shown.curated && mark !== true) {
    if (mark === null) return "behind";
    // Reverted here: an uncurated answer is the pipeline version the card waits for.
    if (local?.revertedFrom && local.revertedFrom >= (shown.curation_version || 0)) return "revert";
    return curationRevertConfirmed(subject, shown, incoming, polled) ? "revert" : "behind";
  }
  const version = mark === true ? incoming.curation_version || 0 : 0;
  if (local && (version < local.version || (local.revertedFrom && version > 0 && version <= local.revertedFrom))) {
    return "behind";
  }
  if (!shown.curated) return "current";
  const shownVersion = shown.curation_version || 0;
  if (version > shownVersion) return "current";
  return version === shownVersion ? "same" : "behind";
}

// THE choke point: every record put on screen in place of a displayed gene or
// fusion record goes through showCurationRecord. The callers are listed in the
// PR: enrichment (ordinary genes and reused OncoTagger verdicts), annotation and
// fusion-evidence job polls, retried rows, the in-page refresh after a save, a
// cancer-call save, a revert or a conflict, and the saved-override fallback when
// that refresh fails. (Opening a run replaces the whole result: nothing on
// screen is compared there.)
//
// `current`: the record on screen. `incoming`: the candidate as the server sent
// it (or, for a save fallback, as the saved override makes it), never merged.
// `merged`: what the path makes of the two (a reused verdict's filled copy, an
// enrichment merge); by default `incoming`. `shownVersionAtFetch`: the version on
// screen when the candidate was asked for (shownCuratedVersion), or null.
//
// Invariant, enforced here whatever the rule above decided: the curator version
// on screen never goes down, except on a confirmed revert.
//
// Returns { record, outcome }: the record to show and
//   "shown": the candidate's version is what is now on screen;
//   "newer_shown": ignored, a newer curator version than the candidate's is on
//     screen (and it is at least the version a save made here is waiting for):
//     not a failure, so no fallback may follow;
//   "ignored": not shown for any other reason (an unproven revert, an unmarked
//     answer, one older than a save or revert made here that isn't on screen).
// Subject identity is checked here too: `subject` is the incoming record's
// subject; `currentSubject` the displayed record's (by default the same; callers
// whose two records come from different results say so). A fusion record carries
// its own identity (fusion and tumor type). When the two differ (an accession
// that now resolves to a canonical fusion, a gene under another tumor type),
// their versions aren't comparable: nothing of the displayed record's curation is
// carried over, and the incoming record is taken as the server sent it for its
// own subject. A path whose answers never change a row's subject (enrichment:
// `changesSubject: false`) has such an answer ignored as stale instead.
function showCurationRecord(subject, current, incoming, {
  source = "automatic", shownVersionAtFetch = null, merged = incoming, currentSubject = null,
  changesSubject = true,
} = {}) {
  if (!current || !incoming) return { record: merged, outcome: "shown", source };
  const ownSubject = subject.type === "fusion" ? fusionCurationSubject(incoming) : subject;
  const shownSubject = subject.type === "fusion" ? fusionCurationSubject(current) : currentSubject || subject;
  if (curationSubjectId(shownSubject) !== curationSubjectId(ownSubject)) {
    if (!changesSubject) return { record: current, outcome: "ignored", source };
    return { record: adoptedServerVersion(ownSubject, current, incoming, merged), outcome: "shown", source };
  }
  const id = curationSubjectId(subject);
  const local = curationState.localVersions.get(id);
  let kind = automatedUpdateKind(subject, current, incoming, shownVersionAtFetch);
  let record;
  if (kind === "behind") record = withCuratedKeys(subject, current, merged);
  else if (kind === "same") record = withCuratorOwnedFields(subject, current, merged);
  else if (kind === "revert") record = restoredPipelineRecord(subject, current, incoming, merged);
  else {
    if (local) {
      // Uncurated content after a local revert is the pipeline version we were waiting for;
      // any current content after a local save is the version we were waiting for.
      if (!local.revertedFrom || curationMark(incoming) === false) curationState.pendingRefresh.delete(id);
    }
    record = curationMark(incoming) === true
      ? adoptedServerVersion(subject, current, incoming, merged)
      : withServerCuration(current, incoming, merged);
  }
  if (kind !== "revert" && displayedCuratorVersion(record) < displayedCuratorVersion(current)) {
    // The invariant: nothing but a confirmed revert lowers the version on screen.
    record = withCuratedKeys(subject, current, merged);
    kind = "behind";
  }
  if (kind !== "behind") return { record, outcome: "shown", source };
  const shownVersion = displayedCuratorVersion(current);
  const newer = curationMark(incoming) === true && shownVersion > (incoming.curation_version || 0) &&
    shownVersion >= (local?.version || 0);
  return { record, outcome: newer ? "newer_shown" : "ignored", source };
}

// The curator version a record shows: 0 when it isn't a curator's.
function displayedCuratorVersion(record) {
  return record?.curated === true ? record.curation_version || 0 : 0;
}

// A strictly newer curator version adopted: for every curation key and every
// section either version owns (the union of their curated_fields), the server's
// overlaid record wins, so a section the new version released gets the server's
// pipeline value with its dependent fields and flags. A curator-owned field the
// server omits is deleted, never carried over; anything else it omits (a reused
// verdict's external_assessment, a lazily loaded section it didn't send) stays.
function adoptedServerVersion(subject, current, incoming, merged) {
  const out = { ...merged };
  const owned = new Set([...curatorOwnedFields(subject, current), ...curatorOwnedFields(subject, incoming)]);
  new Set([...curationKeys(subject), ...owned]).forEach((key) => {
    if (key in incoming) out[key] = incoming[key];
    else if (owned.has(key)) delete out[key];
  });
  return out;
}

// `merged` with the curation metadata and server-owned flags (recheck_allowed)
// of the server's record when it says whether it is curated, deleted where it
// omits them; an unmarked partial answer leaves those of `shown`.
function withServerCuration(shown, incoming, merged) {
  const source = curationMark(incoming) === null ? shown : incoming;
  const out = { ...merged };
  CURATION_METADATA_KEYS.forEach((key) => {
    if (key in source) out[key] = source[key];
    else delete out[key];
  });
  return out;
}


// `incoming` with every curation key of `existing`, as they are there.
function withCuratedKeys(subject, existing, incoming) {
  const merged = { ...incoming };
  curationKeys(subject).forEach((key) => {
    if (key in existing) merged[key] = existing[key];
    else delete merged[key];
  });
  return merged;
}

// THE list of curator-ownable sections, per subject type: every section an
// override payload can set (the server's GeneCurationPayload,
// FusionCurationPayload and FusionPartnerCurationPayload; tests/
// test_curator_edit_protection.py checks they match), with the record fields
// each sets (curated_fields names sections). What a curator owns on screen
// (curatorOwnedFields), what a draft may write (curationEditedSections) and what
// a conflict preview must show (CURATION_SECTION_PREVIEW) all come from it.
const CURATED_SECTION_FIELDS = {
  gene: {
    cancer_associated: ["cancer_associated", "insufficient_evidence"],
    cancer_association_rationale: ["cancer_association_rationale"],
    citations: ["citations", "insufficient_evidence"],
    evidence_cards: ["evidence_cards"],
    supporting_quotes: ["supporting_quotes"],
    therapeutic_precedent: ["clinical_actionability"],
  },
  fusion: {
    interpretation: ["interpretation"],
    well_supported: ["well_supported"],
    pmids: ["pmids", "retrieved_count"],
    evidence_cards: ["evidence_cards"],
  },
  fusion_partner: {
    interpretation: ["interpretation"],
    has_precedent: ["has_precedent"],
    pmids: ["pmids", "has_precedent"],
    evidence_cards: ["evidence_cards"],
  },
};

function curatedSections(type) {
  return Object.keys(CURATED_SECTION_FIELDS[type] || {});
}

// The section list and the preview's renderers, for checks that every section
// is covered (tests/frontend/test_curation_ui.js).
function curationSectionTables() {
  return { fields: CURATED_SECTION_FIELDS, preview: CURATION_SECTION_PREVIEW };
}

function curatorOwnedFields(subject, record) {
  const bySection = CURATED_SECTION_FIELDS[subject.type] || {};
  return [...new Set([
    ...CURATION_METADATA_KEYS,
    ...(record.curated_fields || []).flatMap((section) => bySection[section] || [section]),
  ])];
}

// `incoming` with the fields of the curator's version on screen as they are there.
// Papers the server stripped as retracted stay in the stored record; what is shown
// leaves them out (shownResult), for the run they were confirmed for.
function withCuratorOwnedFields(subject, existing, incoming) {
  const merged = { ...incoming };
  curatorOwnedFields(subject, existing).forEach((key) => {
    if (key in existing) merged[key] = existing[key];
    else delete merged[key];
  });
  return merged;
}

// The curated version of `record` on screen, with any save or revert made here;
// null when it isn't curated.
function shownCuratedVersion(subject, record) {
  if (!record?.curated) return null;
  const id = curationSubjectId(subject);
  return { id, version: record.curation_version || 0, local: curationState.localVersions.get(id) };
}

// Whether `incoming`, an uncurated answer for the curated `shown` record, proves
// that the override was reverted. The server looks overrides up when it answers,
// so it does if the version on screen was already there when the request was sent
// (`polled`) and is still the same. Anything else (a save made here since, a
// failed override lookup, an unknown tumor context) may only be stale. When the
// saved original is unavailable the server returns the content as curated.
function curationRevertConfirmed(subject, shown, incoming, polled) {
  const current = shownCuratedVersion(subject, shown);
  if (!current || curationMark(incoming) !== false) return false;
  if ((incoming.quality_flags || []).some((flag) => flag.code === "curation_unavailable")) return false;
  // A gene's override is looked up under the tumor context the run gives it.
  if (subject.type === "gene" && !(subject.key in (state.currentResult?.annotation_tumor_types || {}))) return false;
  // Reverted here: this is the pipeline version the card is waiting for.
  if (current.local?.revertedFrom && current.local.revertedFrom >= current.version) return true;
  return Boolean(polled) && polled.id === current.id && polled.version === current.version &&
    polled.local === current.local;
}

// The pipeline version after a confirmed revert, remembered like a revert made
// here so that an older response can't bring the curated content back. Rebuilt
// from the raw server record `incoming`: every curation key, curator-owned field
// and server-owned flag is the server's, and one it omits is deleted, never
// carried over from `shown` (or from `merged`, the path's merge of the two).
function restoredPipelineRecord(subject, shown, incoming, merged = { ...shown, ...incoming }) {
  const { id, version, local } = shownCuratedVersion(subject, shown);
  curationState.localVersions.set(id, {
    version: 0, revertedFrom: Math.max(version, local?.version || 0, local?.revertedFrom || 0),
  });
  curationState.pendingRefresh.delete(id);
  const restored = { ...merged };
  new Set([...curationKeys(subject), ...curatorOwnedFields(subject, shown)]).forEach((key) => {
    if (key in incoming) restored[key] = incoming[key];
    else delete restored[key];
  });
  return restored;
}

// Guards a whole incoming annotation result (e.g. an annotation job poll)
// against undoing local saves/reverts; tumor context comes from `next`.
// A job poll proves no revert (a status can be read long after it was answered):
// an uncurated one never replaces a curator's version on screen.
function reconcileAnnotationResult(previous, next) {
  if (!next) return next;
  return {
    ...next,
    annotations: (next.annotations || []).map((annotation) => {
      // The same gene's row on screen, under the tumor context it is shown
      // with: if `next` gives it another, showCurationRecord carries nothing over.
      const current = (previous?.annotations || []).find((item) => item.gene === annotation.gene);
      return showCurationRecord(geneCurationSubject(annotation, next), current, annotation, {
        source: "job_poll", currentSubject: current ? geneCurationSubject(current, previous) : null,
      }).record;
    }),
    fusion_evidence: reconcileFusionEvidence(previous?.fusion_evidence, next.fusion_evidence),
  };
}

function reconcileFusionEvidence(existingList, incomingList) {
  const existingById = new Map(
    (existingList || []).map((item) => [curationSubjectId(fusionCurationSubject(item)), item])
  );
  return (incomingList || []).map((item) => {
    const subject = fusionCurationSubject(item);
    return showCurationRecord(subject, existingById.get(curationSubjectId(subject)), item, {
      source: "fusion_evidence_poll",
    }).record;
  });
}

// ---------------------------------------------------------------------------
// Small DOM helpers
// ---------------------------------------------------------------------------

function curationEl(tag, options = {}, children = []) {
  const node = document.createElement(tag);
  if (options.className) node.className = options.className;
  if (options.text !== undefined) node.textContent = options.text;
  if (options.type) node.type = options.type;
  if (options.id) node.id = options.id;
  Object.entries(options.attrs || {}).forEach(([name, value]) => node.setAttribute(name, value));
  Object.entries(options.dataset || {}).forEach(([name, value]) => {
    node.dataset[name] = value;
  });
  if (options.onClick) node.addEventListener("click", options.onClick);
  children.filter(Boolean).forEach((child) => node.appendChild(child));
  return node;
}

function curationButton(text, onClick, { className = "secondary-action", action, label, disabled } = {}) {
  const button = curationEl("button", {
    className,
    text,
    type: "button",
    dataset: action ? { curation: action } : {},
    onClick,
  });
  if (label) button.setAttribute("aria-label", label);
  if (disabled) button.disabled = true;
  return button;
}

function curationById(id) {
  return document.getElementById(id);
}

function curationShow(node, visible) {
  if (node) node.classList.toggle("hidden", !visible);
}

function curationNormalizeText(value) {
  return String(value || "").replace(/\s+/g, " ").trim();
}

function isVerbatimQuote(quote, abstract) {
  const text = curationNormalizeText(quote);
  if (!text || !abstract) return true;
  return curationNormalizeText(abstract).includes(text);
}

async function curationResponseDetail(response) {
  const text = await response.text().catch(() => "");
  try {
    const payload = JSON.parse(text);
    return payload.detail !== undefined ? payload.detail : payload;
  } catch {
    return text || response.statusText || "";
  }
}

function curationDetailMessage(detail, fallback) {
  if (!detail) return fallback;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => item.msg || JSON.stringify(item)).join("; ") || fallback;
  }
  return detail.message || fallback;
}

// 503 on save/revert: lock contention (with Retry-After) or storage briefly
// down. Both are retryable; nothing was saved.
function curationRetryMessage(response, detail, action) {
  const seconds = Number(response.headers && response.headers.get ? response.headers.get("Retry-After") : NaN);
  const wait = Number.isFinite(seconds) && seconds > 0 ? ` in ${seconds} second${seconds === 1 ? "" : "s"}` : "";
  const reason = curationDetailMessage(detail, "Curation storage is busy.");
  return `Couldn't ${action} right now (${reason.replace(/[.;]?\s*please retry\.?$/i, "")}). Nothing was changed — please retry${wait}.`;
}

// A legacy shared run whose gene tumor context couldn't be reconstructed:
// the server shows pipeline output (curation_unavailable) and a save would
// target an unknown (gene, tumor type) subject, so editing is disabled.
function curationTumorContextUnresolved(subject, record) {
  if (subject.type !== "gene" || !record) return false;
  const tumorTypes = state.currentResult?.annotation_tumor_types || {};
  return !(subject.key in tumorTypes) &&
    (record.quality_flags || []).some((flag) => flag.code === "curation_unavailable");
}

const CURATION_UNRESOLVED_TOOLTIP =
  "Editing is unavailable: this run's tumor context for the gene couldn't be resolved, so a save would target an unknown subject. Re-run the annotation to edit it.";

function formatCurationDate(value) {
  return value ? String(value).slice(0, 10) : "";
}

// ---------------------------------------------------------------------------
// Toasts and persistent job notifications
// ---------------------------------------------------------------------------

function showCurationToast(message, type = "info") {
  const region = curationById("toast-region");
  if (!region) return null;
  const toast = curationEl("div", { className: `toast toast-${type}`, text: message });
  region.appendChild(toast);
  setTimeout(() => {
    if (toast.remove) toast.remove();
  }, CURATION_TOAST_MS);
  return toast;
}

function curationJobStatusText(session) {
  const job = session.job;
  if (!job) return "";
  if (job.status === "succeeded") return `Draft ready for ${session.subject.label}.`;
  if (job.status === "failed") return `Re-evaluation failed for ${session.subject.label}: ${job.error || "unknown error"}`;
  return `${session.subject.label}: ${CURATION_SUBMITTED_MESSAGE}`;
}

function renderCurationNotification(session) {
  const container = curationById("curation-notifications");
  if (!container) return;
  const id = curationSubjectId(session.subject);
  const existing = Array.from(container.children || []).find((child) => child.dataset && child.dataset.subject === id);
  if (!session.job || session.job.dismissed) {
    if (existing) container.removeChild(existing);
    return;
  }
  const status = session.job.status;
  const item = curationEl("div", {
    className: `curation-notification curation-notification-${status}`,
    dataset: { subject: id },
  });
  item.appendChild(curationEl("p", { text: curationJobStatusText(session) }));
  const actions = curationEl("div", { className: "curation-notification-actions" });
  if (!canCurate()) {
    // Read-only: no way back into the editor until access returns.
  } else if (status === "succeeded") {
    actions.appendChild(
      curationButton("Review draft", () => openCurationDialog(session.subject, { step: "review" }), {
        className: "primary-action",
        action: "notification-review",
      })
    );
  } else {
    actions.appendChild(
      curationButton("Open editor", () => openCurationDialog(session.subject), { action: "notification-open" })
    );
  }
  if (status === "succeeded" || status === "failed") {
    actions.appendChild(
      curationButton(
        "Dismiss",
        () => {
          session.job.dismissed = true;
          renderCurationNotification(session);
        },
        { action: "notification-dismiss", label: `Dismiss ${session.subject.label} notification` }
      )
    );
  }
  item.appendChild(actions);
  if (existing) container.replaceChild(item, existing);
  else container.appendChild(item);
}

// ---------------------------------------------------------------------------
// Edit sessions
// ---------------------------------------------------------------------------

function curationPmidInfo(record) {
  const info = new Map();
  const add = (pmid, title, abstract) => {
    if (!pmid) return;
    const prev = info.get(pmid) || {};
    info.set(pmid, { title: prev.title || title || "", abstract: prev.abstract || abstract || "" });
  };
  (record?.evidence_cards || []).forEach((card) => add(card.pmid, card.title, card.abstract));
  (record?.clinical_actionability?.evidence || []).forEach((item) => add(item.pmid, item.title, item.abstract));
  return info;
}

function createCurationSession(subject, record, focus) {
  const isGene = subject.type === "gene";
  const evidence = isGene ? record?.citations || [] : record?.pmids || [];
  const precedent = isGene ? record?.clinical_actionability?.pmids || [] : [];
  return {
    subject,
    baseVersion: record?.curation_version || 0,
    lists: { evidence: [...evidence], precedent: [...precedent] },
    // Only the section the curator opened is edited (and re-evaluated);
    // sections left out are saved verbatim from the current override.
    include: { evidence: focus !== "precedent", precedent: isGene && focus === "precedent" },
    info: curationPmidInfo(record),
    invalid: new Map(),
    // PMIDs the curator removed here: sent as removed_pmids (fusion_partner) so
    // the server accepts dropping them from the stored override.
    removed: new Set(),
    inputErrors: { evidence: "", precedent: "" },
    job: null,
    // Frozen copy of the lists/inclusion as submitted; the draft and the
    // save payload are built from it, never from the live (editable) lists.
    submitted: null,
    submitting: false,
    draft: null,
    step: "pmids",
    note: "",
    message: null,
  };
}

function getCurationSession(subject, focus) {
  const id = curationSubjectId(subject);
  let session = curationState.sessions.get(id);
  if (!session) {
    session = createCurationSession(subject, shownCurationRecord(subject), focus);
    curationState.sessions.set(id, session);
  } else if (!session.job && !session.draft) {
    // Reopening an untouched session from the other control widens it; once a
    // job or draft exists its sections stay fixed (the draft was built from them).
    if (focus === "precedent" && subject.type === "gene") session.include.precedent = true;
    if (focus === "evidence") session.include.evidence = true;
  }
  return session;
}

function discardCurationSession(session) {
  curationState.sessions.delete(curationSubjectId(session.subject));
  if (session.job) session.job.dismissed = true;
  renderCurationNotification(session);
}

function curationJobRunning(session) {
  return Boolean(session.job && (session.job.status === "queued" || session.job.status === "running"));
}

// PMID lists and inclusion are read-only from the moment a submission starts
// until its job finishes (and during any other request).
function curationLocked(session) {
  return Boolean(curationState.busy || session.submitting || curationJobRunning(session));
}

function curationSnapshot(session) {
  return Object.freeze({
    lists: Object.freeze({
      evidence: Object.freeze([...session.lists.evidence]),
      precedent: Object.freeze([...session.lists.precedent]),
    }),
    include: Object.freeze({ ...session.include }),
  });
}

function setCurationInclude(session, listName, included) {
  if (curationLocked(session)) return;
  session.include[listName] = included;
  curationListsChanged(session);
}

// Parses "123, 456 789" into PMIDs, validating format, duplicates and the cap.
// Returns { added, error }; mutates the session list only on success.
function addCurationPmids(session, listName, rawValue) {
  if (curationLocked(session)) return { added: [], error: "Wait for the current re-evaluation to finish." };
  const values = String(rawValue || "").split(/[\s,;]+/).map((value) => value.trim()).filter(Boolean);
  if (!values.length) return { added: [], error: "Enter a PMID." };
  const list = session.lists[listName];
  const added = [];
  for (const value of values) {
    if (!/^[0-9]{1,9}$/.test(value) || /^0+$/.test(value)) {
      return { added: [], error: `"${value}" is not a valid PMID (use the numeric PubMed ID).` };
    }
    if (list.includes(value) || added.includes(value)) {
      return { added: [], error: `PMID ${value} is already in this list.` };
    }
    added.push(value);
  }
  if (list.length + added.length > CURATION_MAX_PMIDS) {
    return { added: [], error: `At most ${CURATION_MAX_PMIDS} PMIDs per list.` };
  }
  const other = session.lists[listName === "evidence" ? "precedent" : "evidence"];
  const combined = new Set([...list, ...added, ...other]);
  if (combined.size > CURATION_MAX_PMIDS) {
    return { added: [], error: `At most ${CURATION_MAX_PMIDS} unique PMIDs across evidence and precedent.` };
  }
  list.push(...added);
  added.forEach((pmid) => session.removed.delete(pmid));
  session.include[listName] = true;
  curationListsChanged(session);
  return { added, error: "" };
}

function removeCurationPmid(session, listName, pmid) {
  if (curationLocked(session)) return;
  session.lists[listName] = session.lists[listName].filter((value) => value !== pmid);
  session.removed.add(pmid);
  session.include[listName] = true;
  session.invalid.delete(pmid);
  curationListsChanged(session);
}

function moveCurationPmid(session, listName, pmid, delta) {
  if (curationLocked(session)) return;
  const list = session.lists[listName];
  const from = list.indexOf(pmid);
  const to = from + delta;
  if (from < 0 || to < 0 || to >= list.length) return;
  list.splice(from, 1);
  list.splice(to, 0, pmid);
  session.include[listName] = true;
  curationListsChanged(session);
}

// Any PMID change invalidates a finished draft (it was built from the old
// lists); editing is disabled while a submission or job is in flight.
function curationListsChanged(session) {
  if (session.job && !curationJobRunning(session)) {
    session.job.dismissed = true;
    renderCurationNotification(session);
    session.job = null;
  }
  session.draft = null;
  session.submitted = null;
}

// ---------------------------------------------------------------------------
// Re-evaluation jobs
// ---------------------------------------------------------------------------

function curationJobBody(subject, snapshot) {
  return {
    subject_type: subject.type,
    subject_key: subject.key,
    tumor_type: subject.tumorType || null,
    evidence_pmids: snapshot.include.evidence ? [...snapshot.lists.evidence] : [],
    precedent_pmids: snapshot.include.precedent ? [...snapshot.lists.precedent] : [],
  };
}

function curationJobErrorMessage(status, detail) {
  if (status === 429) {
    return "You already have the maximum number of re-evaluations running. Wait for one to finish, then resubmit.";
  }
  if (status === 403) return "Your account doesn't have curator privileges, so it can't edit curated evidence.";
  if (status === 401) return "Your session has expired. Sign in again to continue.";
  if (status === 422) {
    return `The PMID lists were rejected: ${curationDetailMessage(detail, "check the PMIDs and the 50-PMID limit")}.`;
  }
  return curationDetailMessage(detail, "Couldn't start re-evaluation; please retry.");
}

async function submitCurationReevaluation(session) {
  if (!curationWriteAllowed() || curationLocked(session)) return;
  if (session.subject.type === "gene" && !session.include.evidence && !session.include.precedent) {
    session.message = { type: "error", text: "Choose evidence, precedent, or both to edit." };
    renderCurationDialog();
    return;
  }
  const snapshot = curationSnapshot(session);
  const body = curationJobBody(session.subject, snapshot);
  session.invalid = new Map();
  if (!body.evidence_pmids.length && !body.precedent_pmids.length) {
    // Nothing to re-evaluate (e.g. clearing the precedent): edit directly.
    session.submitted = snapshot;
    session.draft = curationDraftFromRecord(session);
    session.step = "review";
    session.message = null;
    renderCurationDialog({ focusFirst: true });
    return;
  }
  curationState.busy = true;
  session.submitting = true;
  session.message = null;
  renderCurationDialog();
  try {
    const response = await curationFetch("/v1/curation/reevaluate/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!response || response.status === 403) {
      session.message = { type: "error", text: CURATION_ACCESS_LOST_MESSAGE };
      return;
    }
    if (!response.ok) {
      const detail = await curationResponseDetail(response);
      session.message = { type: "error", text: curationJobErrorMessage(response.status, detail) };
      return;
    }
    const created = await response.json();
    session.job = { id: created.job_id, statusUrl: created.status_url, status: "queued", error: null, snapshot };
    session.draft = null;
    showCurationToast(`${session.subject.label}: ${CURATION_SUBMITTED_MESSAGE}`);
    renderCurationNotification(session);
    pollCurationJob(session, session.job);
  } catch (error) {
    session.message = { type: "error", text: `Couldn't start re-evaluation: ${error.message}` };
  } finally {
    curationState.busy = false;
    session.submitting = false;
    renderCurationDialog();
  }
}

function curationJobIsCurrent(session, job) {
  return curationState.sessions.get(curationSubjectId(session.subject)) === session && session.job === job;
}

async function pollCurationJob(session, job) {
  let delay = CURATION_POLL.initialDelayMs;
  let waited = 0;
  let errors = 0;
  while (curationJobIsCurrent(session, job)) {
    await sleep(delay);
    waited += delay;
    delay = Math.min(CURATION_POLL.maxDelayMs, Math.max(1, delay * CURATION_POLL.backoff));
    if (!curationJobIsCurrent(session, job)) return;
    let status;
    try {
      const response = await curationFetch(job.statusUrl);
      if (response.status === 404) {
        finishCurationJob(session, job, {
          status: "failed",
          error: "The re-evaluation job was not found (it may have expired or the server restarted). Resubmit.",
        });
        return;
      }
      if (!response.ok) {
        const detail = await curationResponseDetail(response);
        if (response.status === 401 || response.status === 403) {
          // curationFetch already turned the UI read-only on a 403.
          finishCurationJob(session, job, { status: "failed", error: curationJobErrorMessage(response.status, detail) });
          return;
        }
        throw new Error(curationDetailMessage(detail, response.statusText || "status check failed"));
      }
      status = await response.json();
      errors = 0;
    } catch (error) {
      errors += 1;
      if (errors >= CURATION_POLL.maxConsecutiveErrors) {
        finishCurationJob(session, job, { status: "failed", error: `Lost contact with the re-evaluation job: ${error.message}` });
        return;
      }
      continue;
    }
    if (status.status === "succeeded" || status.status === "failed") {
      finishCurationJob(session, job, status);
      return;
    }
    if (status.status !== job.status) {
      job.status = status.status;
      renderCurationNotification(session);
      if (curationState.openSubjectId === curationSubjectId(session.subject)) renderCurationDialog();
    }
    if (waited >= CURATION_POLL.totalCapMs) {
      finishCurationJob(session, job, {
        status: "failed",
        error: "Re-evaluation is taking much longer than expected. Resubmit to try again.",
      });
      return;
    }
  }
}

function finishCurationJob(session, job, status) {
  if (!curationJobIsCurrent(session, job)) return;
  job.status = status.status;
  job.error = status.error || null;
  if (status.status === "succeeded") {
    session.submitted = job.snapshot;
    session.draft = curationDraftFromJob(session, job.snapshot, status.draft || {});
    showCurationToast(`Draft ready for ${session.subject.label} — review and save it.`, "success");
  } else {
    session.invalid = curationInvalidFromJob(status.invalid_pmids);
    session.step = "pmids";
    showCurationToast(`Re-evaluation failed for ${session.subject.label}.`, "error");
  }
  renderCurationNotification(session);
  if (curationState.openSubjectId === curationSubjectId(session.subject)) renderCurationDialog();
}

// Job failures report {unknown: [...], retracted: [...], no_abstract: [...]};
// a PMID can appear under more than one reason.
function curationInvalidFromJob(invalid) {
  const map = new Map();
  Object.entries(invalid || {}).forEach(([reason, pmids]) => {
    (pmids || []).forEach((pmid) => {
      const label = CURATION_INVALID_REASONS[reason] || reason;
      map.set(pmid, map.has(pmid) ? `${map.get(pmid)}; ${label}` : label);
    });
  });
  return map;
}

// PUT 422 reports [{pmid, reason}].
function curationInvalidFromSave(invalid) {
  const map = new Map();
  (invalid || []).forEach((item) => map.set(item.pmid, CURATION_INVALID_REASONS[item.reason] || item.reason));
  return map;
}

// ---------------------------------------------------------------------------
// Drafts (editable copies; never stored in the rendered DOM)
// ---------------------------------------------------------------------------

function curationEvidenceType(value) {
  return CURATION_EVIDENCE_TYPES.includes(value) ? value : "other";
}

const curationEvidenceTypeLabel = (type) => String(type || "").replace(/_/g, " ");

function curationDraftCard(card) {
  return {
    pmid: card.pmid,
    title: card.title || "",
    journal: card.journal || "",
    abstract: card.abstract || "",
    is_preprint: Boolean(card.is_preprint),
    selected_reason: card.selected_reason || "",
    quote: card.quote || "",
    evidence_type: curationEvidenceType(card.evidence_type),
  };
}

function curationDraftPrecedent(actionability) {
  return {
    summary: actionability?.summary || "",
    items: (actionability?.evidence || []).map((item) => ({
      pmid: item.pmid,
      title: item.title || "",
      abstract: item.abstract || "",
      quote: item.quote || "",
      therapies: (item.therapies || []).join(", "),
      evidence_type: curationEvidenceType(item.evidence_type),
    })),
  };
}

function curationOrderCards(cards, pmids) {
  const byPmid = new Map(cards.map((card) => [card.pmid, card]));
  return pmids.map((pmid) => byPmid.get(pmid) || curationDraftCard({ pmid }));
}

// The editor shows the rationale as the card does, without OncoTagger's internal
// rule. Left untouched, the stored text is what gets saved.
function curationRationaleDraft(session, stored) {
  const text = stored || "";
  const shown = rationaleForDisplay(shownCurationRecord(session.subject), text);
  return { rationale: shown, rationaleShown: shown, rationaleStored: text };
}

function curationDraftFromJob(session, snapshot, draft) {
  const isGene = session.subject.type === "gene";
  const cards = curationOrderCards((draft.evidence_cards || []).map(curationDraftCard), snapshot.lists.evidence);
  cards.forEach((card) => session.info.set(card.pmid, { title: card.title, abstract: card.abstract }));
  const precedent = curationDraftPrecedent(draft.clinical_actionability);
  precedent.items = snapshot.lists.precedent.map(
    (pmid) => precedent.items.find((item) => item.pmid === pmid) ||
      { pmid, title: "", abstract: "", quote: "", therapies: "", evidence_type: "other" }
  );
  precedent.items.forEach((item) => session.info.set(item.pmid, { title: item.title, abstract: item.abstract }));
  const suggestedCall = typeof draft.cancer_associated === "boolean" ? draft.cancer_associated : null;
  return {
    ...(isGene
      ? curationRationaleDraft(session, draft.cancer_association_rationale)
      : { rationale: draft.interpretation || "" }),
    wellSupported: curationDraftSupported(session.subject, draft),
    // Starts at the current call and is saved only if the curator changes it;
    // the re-evaluation's suggested call is offered one click away.
    ...curationCallDraft(shownCurationRecord(session.subject)),
    suggestedCall,
    cards,
    quotes: (draft.supporting_quotes || []).map((quote) => ({ pmid: quote.pmid, quote: quote.quote || "" })),
    precedent,
  };
}

function curationDraftFromRecord(session) {
  const record = shownCurationRecord(session.subject) || {};
  const isGene = session.subject.type === "gene";
  return {
    ...(isGene
      ? curationRationaleDraft(session, record.cancer_association_rationale)
      : { rationale: record.interpretation || "" }),
    wellSupported: curationDraftSupported(session.subject, record),
    ...curationCallDraft(record),
    suggestedCall: null,
    cards: [],
    quotes: [],
    precedent: { summary: "", items: [] },
  };
}

// Fusion pairs are "well supported"; partner lookups "have precedent".
function curationDraftSupported(subject, source) {
  return Boolean(subject.type === "fusion_partner" ? source.has_precedent : source.well_supported);
}

// The curator-set cancer-associated call on a served record, or null.
function curatedCall(record) {
  return (record?.curated_fields || []).includes("cancer_associated") ? record.cancer_associated : null;
}

function curationCallDraft(record) {
  const call = curatedCall(record);
  return { cancerAssociated: call, callInitial: call };
}

// Applies an edited call to a payload: true/false sets it, null (keep the
// pipeline's call) removes it. Other sections are left untouched.
function applyCurationCall(payload, call) {
  const next = { ...payload };
  if (typeof call === "boolean") next.cancer_associated = call;
  else delete next.cancer_associated;
  return next;
}

// The sections being edited, from the draft and the submitted snapshot.
function curationEditedSections(session) {
  const { draft, subject } = session;
  const { include, lists } = session.submitted;
  const cards = draft.cards.map((card) => ({
    pmid: card.pmid,
    evidence_type: curationEvidenceType(card.evidence_type),
    selected_reason: card.selected_reason.trim(),
    quote: card.quote.trim() || null,
  }));
  const pmids = lists.evidence.slice();
  if (subject.type === "fusion") {
    return {
      interpretation: draft.rationale.trim(),
      well_supported: Boolean(draft.wellSupported),
      pmids,
      evidence_cards: cards,
    };
  }
  if (subject.type === "fusion_partner") {
    return {
      interpretation: draft.rationale.trim(),
      has_precedent: Boolean(draft.wellSupported),
      pmids,
      evidence_cards: cards,
    };
  }
  const payload = {};
  if (include.evidence) {
    payload.cancer_association_rationale =
      draft.rationale === draft.rationaleShown ? draft.rationaleStored : draft.rationale.trim();
    payload.citations = pmids;
    payload.evidence_cards = cards;
    payload.supporting_quotes = draft.quotes
      .filter((quote) => quote.pmid && quote.quote.trim())
      .map((quote) => ({ pmid: quote.pmid, quote: quote.quote.trim() }));
  }
  if (include.precedent) {
    payload.therapeutic_precedent = {
      summary: draft.precedent.summary.trim(),
      precedents: draft.precedent.items.map((item) => ({
        pmid: item.pmid,
        quote: item.quote.trim() || null,
        therapies: item.therapies.split(",").map((therapy) => therapy.trim()).filter(Boolean),
        evidence_type: curationEvidenceType(item.evidence_type),
      })),
    };
  }
  return payload;
}

// PUT replaces the whole override, so start from the current override's
// payload and replace only the sections being edited; the rest go verbatim.
function buildCurationPayload(session, currentPayload = {}) {
  const payload = { ...currentPayload, ...curationEditedSections(session) };
  // The call is its own section: written only when the curator changed it.
  const { draft } = session;
  if (session.subject.type === "gene" && draft.cancerAssociated !== draft.callInitial) {
    return applyCurationCall(payload, draft.cancerAssociated);
  }
  return payload;
}

// GET the subject's current override: { version, override } (version 0 and
// override null when there is none). Throws { status, detail } on failure.
async function fetchCurrentCurationOverride(subject) {
  const response = await curationFetch(curationUrl(subject));
  if (!response.ok) {
    const error = new Error("Couldn't load the current curated version");
    error.response = response;
    error.detail = await curationResponseDetail(response);
    throw error;
  }
  const current = await response.json();
  return { version: current.version || 0, override: current.override || null };
}

// ---------------------------------------------------------------------------
// Save / revert / reload
// ---------------------------------------------------------------------------

// Sections the record shows as curated that the saved override no longer
// sets. Their pipeline values aren't known here, so the saved override can't
// be overlaid onto the record without presenting stale curated values.
function curationRemovedSections(record, payload) {
  return (record?.curated_fields || []).filter((key) => !(key in (payload || {})));
}

// After a successful save whose reload FAILED (never one that found a newer
// version on screen): the saved override is just another candidate record with
// its version, so it goes through showCurationRecord and can't replace a higher
// version on screen. It is overlaid when that is exact, else the subject is
// marked pending refresh (with Retry).
function applySavedCurationFallback(subject, saved) {
  const id = curationSubjectId(subject);
  const record = findCurationRecord(subject);
  if (!record) return;
  const candidate = curatedRecordFromOverride(subject, record, saved);
  const shown = showCurationRecord(subject, record, candidate, { source: "save_fallback" });
  if (shown.outcome !== "shown") return;
  // Nor when it lists a retracted paper (a section the save didn't change keeps it),
  // which only the server's version leaves out. The save's answer names them; an
  // older server sends no list, but rejects such saves. The record on screen can
  // name one too: the save's PubMed data may be cached from before the retraction.
  const retracted = new Set([
    ...(saved.kept_retracted_pmids || []),
    ...(record.quality_flags || [])
      .filter((flag) => flag.code === "curated_retracted_pmids_removed").flatMap(curationNewerPmids),
  ]);
  if (curationRemovedSections(record, saved.override?.payload).length ||
      curationPayloadWithout(saved.override?.payload || {}, retracted).removed.length) {
    curationState.pendingRefresh.add(id);
    curationState.pendingRefreshKind.set(id, "save");
    return;
  }
  replaceCurationRecord(subject, shown.record);
}

function markCurationRevertPending(id) {
  curationState.pendingRefresh.add(id);
  curationState.pendingRefreshKind.delete(id);
}

function curatedRecordFromOverride(subject, record, response) {
  const override = response.override || {};
  const payload = override.payload || {};
  const next = { ...record };
  const dropFlags = new Set(["newer_pipeline_evidence", "curated_retracted_pmids_removed"]);
  if (subject.type === "gene") {
    if (payload.cancer_association_rationale !== undefined) {
      next.cancer_association_rationale = payload.cancer_association_rationale;
    }
    if (payload.citations) {
      next.citations = payload.citations;
      next.insufficient_evidence = !payload.citations.length;
      if (payload.citations.length) dropFlags.add("no_verified_citations");
    }
    if (payload.evidence_cards) next.evidence_cards = payload.evidence_cards;
    if (payload.supporting_quotes) next.supporting_quotes = payload.supporting_quotes;
    if (typeof payload.cancer_associated === "boolean") {
      next.cancer_associated = payload.cancer_associated;
      next.insufficient_evidence = false;
    }
    if (payload.therapeutic_precedent) {
      const precedent = payload.therapeutic_precedent;
      const items = precedent.precedents || [];
      next.clinical_actionability = items.length
        ? {
            confidence_score: 1,
            confidence_level: "high",
            summary: precedent.summary || "Curator-verified therapeutic precedent.",
            confidence_explanation:
              `Curator-verified by ${override.curator_email} on ${formatCurationDate(override.updated_at)}; ` +
              "replaces the automated literature-keyword score.",
            pmids: items.map((item) => item.pmid),
            score_components: [],
            evidence: items.map((item) => ({ ...item })),
            curated: true,
            curated_by: override.curator_email,
            curated_at: override.updated_at,
          }
        : null;
    }
  } else {
    if (payload.interpretation !== undefined) next.interpretation = payload.interpretation;
    if (payload.well_supported !== undefined) next.well_supported = payload.well_supported;
    if (payload.has_precedent !== undefined) next.has_precedent = payload.has_precedent;
    if (payload.pmids) {
      next.pmids = payload.pmids;
      next.retrieved_count = payload.pmids.length;
    }
    if (payload.evidence_cards) {
      next.evidence_cards = subject.type === "fusion"
        ? payload.evidence_cards.map((card) => ({ ...card, fusion: record.fusion }))
        : payload.evidence_cards;
    }
    if (subject.type === "fusion_partner" && payload.pmids && payload.has_precedent === undefined) {
      next.has_precedent = payload.pmids.length > 0;
    }
  }
  next.curated = true;
  // As the server serves a curator's gene: never re-checked automatically.
  if (subject.type === "gene") next.recheck_allowed = false;
  next.curated_by = override.curator_email;
  next.curated_at = override.updated_at;
  next.curation_version = response.version;
  next.curated_fields = Object.keys(payload);
  next.quality_flags = (record.quality_flags || []).filter((flag) => !dropFlags.has(flag.code));
  return next;
}

async function saveCurationDraft(session) {
  if (!curationWriteAllowed() || curationState.busy || !session.draft || !session.submitted) return;
  curationState.busy = true;
  session.message = { type: "info", text: "Saving curator edits…" };
  renderCurationDialog();
  try {
    let current;
    try {
      current = await fetchCurrentCurationOverride(session.subject);
    } catch (error) {
      const response = error.response;
      if (response && response.status === 403) {
        session.message = { type: "error", text: CURATION_ACCESS_LOST_MESSAGE };
        return;
      }
      session.message = response && response.status === 503
        ? { type: "error", text: curationRetryMessage(response, error.detail, "save"), retry: true }
        : { type: "error", text: `${error.message}, so nothing was saved; please retry.`, retry: true };
      return;
    }
    const expected = session.baseVersion || 0;
    if (current.version !== expected) {
      handleCurationSaveError(session, 409, { current_version: current.version });
      return;
    }
    const body = { expected_version: expected, payload: buildCurationPayload(session, current.override?.payload) };
    const removed = curationRemovedPmids(session, body.payload);
    if (removed.length) body.removed_pmids = removed;
    const note = session.note.trim();
    if (note) body.note = note;
    // Sent only if access still holds now, after the preflight await.
    const response = await curationFetch(curationUrl(session.subject), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!response) {
      session.message = { type: "error", text: CURATION_ACCESS_LOST_MESSAGE };
      return;
    }
    if (!response.ok) {
      const detail = await curationResponseDetail(response);
      if (response.status === 503) {
        session.message = { type: "error", text: curationRetryMessage(response, detail, "save"), retry: true };
        return;
      }
      handleCurationSaveError(session, response.status, detail);
      return;
    }
    const saved = await response.json();
    await showSavedCuration(session.subject, saved);
    curationState.busy = false;
    discardCurationSession(session);
    // Re-render before closing so focus returns to the re-rendered opener.
    refreshCurationView(session.subject);
    closeCurationDialog();
    showCurationToast("Curator edits saved", "success");
  } catch (error) {
    session.message = { type: "error", text: `Couldn't save: ${error.message}` };
  } finally {
    curationState.busy = false;
    if (curationState.openSubjectId) renderCurationDialog();
  }
}

// fusion_partner saves list the PMIDs the curator deliberately removed; the
// server rejects any other PMID dropped from the stored override.
function curationRemovedPmids(session, payload) {
  if (session.subject.type !== "fusion_partner") return [];
  const kept = new Set([...(payload.pmids || []), ...(payload.evidence_cards || []).map((card) => card.pmid)]);
  return [...session.removed].filter((pmid) => !kept.has(pmid));
}

function handleCurationSaveError(session, status, detail) {
  if (status === 409) {
    const current = detail && detail.current_version;
    session.conflictVersion = current;
    session.message = {
      type: "error",
      text: `Another curator saved changes${current ? ` (now v${current})` : ""} since you started editing.`,
      conflict: true,
    };
    return;
  }
  if (status === 422 && detail && Array.isArray(detail.invalid_pmids)) {
    session.invalid = curationInvalidFromSave(detail.invalid_pmids);
    session.message = {
      type: "error",
      text: `${detail.message || "Some PMIDs cannot be used as curated evidence."} ` +
        Array.from(session.invalid, ([pmid, reason]) => `PMID ${pmid}: ${reason}`).join("; "),
    };
    return;
  }
  if (status === 422 && detail && Array.isArray(detail.unacknowledged_removed_pmids)) {
    session.message = {
      type: "error",
      text: `Nothing was saved: this would remove saved PMID(s) ${detail.unacknowledged_removed_pmids.join(", ")} ` +
        "that you didn't remove (another curator may have just added them). Your draft is kept; to save, " +
        "note your changes, discard the draft and reopen the editor to start from the current saved list.",
    };
    return;
  }
  if (status === 403) {
    // The caller flips the UI to read-only; the draft stays in the session.
    session.message = { type: "error", text: CURATION_ACCESS_LOST_MESSAGE };
    return;
  }
  session.message = { type: "error", text: curationDetailMessage(detail, "Couldn't save curator edits; please retry.") };
}

// Re-reads the subject from the saved run (the server overlays the live
// override on every read). Returns the fresh record, or null.
// Only updates the displayed result when it is that run and shows this exact
// subject (same tumor context).
// After a save made here (`saved`: the PUT's answer): the saved run is
// re-fetched and shown through showCurationRecord; only when that FAILED does
// the saved override stand in for it (never when a newer version is already on
// screen). Every save path goes through here.
async function showSavedCuration(subject, saved) {
  const id = curationSubjectId(subject);
  curationState.localVersions.set(id, { version: saved.version, revertedFrom: 0 });
  curationState.pendingRefresh.delete(id);
  const refreshed = await refreshCurationSubject(subject);
  if (refreshed.status === "failed") applySavedCurationFallback(subject, saved);
  return refreshed;
}

// After a revert made here of `version`: the pipeline version is shown when the
// refresh brings it (or a newer version is on screen); otherwise the old curated
// content is marked pending, never presented as current. Every revert path goes
// through here.
async function showRevertedCuration(subject, version) {
  const id = curationSubjectId(subject);
  curationState.localVersions.set(id, { version: 0, revertedFrom: version });
  const refreshed = await refreshCurationSubject(subject);
  if (refreshed.status !== "failed") curationState.pendingRefresh.delete(id);
  else markCurationRevertPending(id);
  return refreshed;
}

// Re-fetches the saved run and shows `subject`'s record from it through
// showCurationRecord. Never throws: returns refreshOutcome's { status, record }.
async function refreshCurationSubject(subject) {
  try {
    return await reloadCurationSubject(subject);
  } catch {
    return refreshOutcome(null);
  }
}

async function reloadCurationSubject(subject) {
  if (subject.type === "fusion_partner") {
    // A partner lookup is replaced wholesale by a fresh lookup (no run record).
    const fresh = await reloadPartnerCurationViews(subject);
    return { status: fresh ? "shown" : "failed", record: fresh };
  }
  const runId = state.currentResult?.run_id;
  if (!runId || !findCurationRecord(subject)) return refreshOutcome(null);
  // The version on screen as the request goes out: the server looks overrides up
  // when it answers, so an uncurated answer to it proves a revert since, made
  // here or in another browser (curationRevertConfirmed).
  const polled = shownCuratedVersion(subject, findCurationRecord(subject));
  const response = await fetch(`/v1/annotate/${encodeURIComponent(runId)}`);
  if (!response.ok) return refreshOutcome(null);
  const result = await response.json();
  const found = findCurationRecord(subject, result);
  if (!found || state.currentResult?.run_id !== runId) return refreshOutcome(null);
  // Asked for after this save or revert: an answer behind it keeps what is shown.
  const shown = showCurationRecord(subject, findCurationRecord(subject), found, {
    source: "refresh", shownVersionAtFetch: polled,
  });
  if (!replaceCurationRecord(subject, shown.record)) return refreshOutcome(null);
  return refreshOutcome(shown);
}

// What a refresh did, for its caller: { status, record }, status
//   "shown": the server's version is now on screen;
//   "newer_shown": the answer was older than the curator version on screen,
//     which is kept: not a failure, so no fallback may follow;
//   "failed": nothing current could be shown (no answer, or one that can't
//     be confirmed): the caller falls back or marks the record pending.
function refreshOutcome(shown) {
  if (!shown) return { status: "failed", record: null };
  return { status: shown.outcome === "ignored" ? "failed" : shown.outcome, record: shown.record };
}

// Whether the record on screen for `subject` is the version `current` (the
// curation GET's answer): curated at that version, or uncurated when there is no
// override.
function curationShowsVersion(subject, current) {
  const record = findCurationRecord(subject);
  if (!record) return false;
  if (!current?.override) return curationMark(record) === false;
  return record.curated === true && (record.curation_version || 0) === current.version;
}

// Re-renders what shows `subject`: its registered partner-precedent lookups,
// or the run result for gene and fusion subjects.
function refreshCurationView(subject) {
  if (subject.type !== "fusion_partner") {
    if (state.currentResult) renderAnnotationResult(state.currentResult);
    return;
  }
  const view = curationState.partnerViews.get(curationSubjectId(subject));
  if (view) renderPartnerCurationView(view);
}

function renderPartnerCurationView(view) {
  view.entries.forEach((entry, container) => {
    if (container.isConnected === false) view.entries.delete(container);
    else renderFusionPartnerResultContent(container, entry.record, entry.request);
  });
}

// Re-renders every registered partner-precedent lookup (e.g. after a
// permission change, so edit controls appear or disappear).
function refreshPartnerCurationViews() {
  curationState.partnerViews.forEach((view) => renderPartnerCurationView(view));
}

// Re-fetches each rendered lookup of a partner subject with its own request
// (the server overlays the live override). Returns a fresh record, or null.
async function reloadPartnerCurationViews(subject) {
  const view = curationState.partnerViews.get(curationSubjectId(subject));
  if (!view) return null;
  forgetFusionPartnerEvidence(subject.key);
  let fresh = null;
  for (const [container, entry] of view.entries) {
    if (container.isConnected === false) {
      view.entries.delete(container);
      continue;
    }
    const data = await fetchFusionPartnerEvidence(subject.key, entry.request || {});
    entry.record = data;
    fresh = data;
  }
  if (fresh) view.record = fresh;
  return fresh;
}

// A partner lookup on screen may be a follow-up that hides PMIDs shown earlier,
// so a new partner editor starts from the COMPLETE stored override (or, with no
// stored PMIDs, the unfiltered lookup): a PMID leaves the saved list only when
// the curator removes it.
async function openPartnerCurationEditor(subject, options) {
  if (curationState.busy) return;
  curationState.busy = true;
  let base = null;
  try {
    base = await loadPartnerEditorBase(subject);
  } catch (error) {
    if (canCurate()) {
      showCurationToast(`Couldn't load the saved precedent list for ${subject.label}, so the editor didn't open; please retry.`, "error");
    }
  } finally {
    curationState.busy = false;
  }
  if (!base || !canCurate()) return;
  const id = curationSubjectId(subject);
  if (!curationState.sessions.has(id)) {
    const session = createCurationSession(subject, base.record, options.focus);
    session.baseVersion = base.version;
    curationState.sessions.set(id, session);
  }
  openCurationDialog(subject, options);
}

async function loadPartnerEditorBase(subject) {
  const current = await fetchCurrentCurationOverride(subject);
  const payload = current.override?.payload || {};
  const cards = payload.evidence_cards || [];
  let complete = null;
  if (!Array.isArray(payload.pmids)) {
    const view = curationState.partnerViews.get(curationSubjectId(subject));
    const unfiltered = view && [...view.entries.values()].find((entry) => !(entry.request?.excludePmids || []).length);
    complete = unfiltered?.record ||
      await fetchFusionPartnerEvidence(subject.key, subject.tumorType ? { tumorType: subject.tumorType } : { agnostic: true });
  }
  const pmids = [...new Set([...(Array.isArray(payload.pmids) ? payload.pmids : complete.pmids || []), ...cards.map((card) => card.pmid)])];
  const record = findCurationRecord(subject) || complete || {};
  return {
    version: current.version,
    record: {
      ...record,
      pmids,
      evidence_cards: [...cards, ...(complete?.evidence_cards || [])],
      curation_version: current.version,
    },
  };
}

// Called by app.js for each rendered partner-precedent lookup: registers it
// and returns the curation panel and edit control (null when there's none).
function renderPartnerCurationControls(container, data, request) {
  const subject = partnerCurationSubject(data);
  const id = curationSubjectId(subject);
  const view = curationState.partnerViews.get(id) || { record: data, entries: new Map() };
  view.record = data;
  view.entries.set(container, { request, record: data });
  curationState.partnerViews.set(id, view);
  const panel = renderCurationPanel(subject, data);
  const edit = curationEditButton(subject, "evidence", "Edit partner precedent");
  if (!panel && !edit) return null;
  return curationEl("div", { className: "partner-curation-controls" }, [panel, edit]);
}

// "Curator-set" tag for the cancer-associated call, or null when the call is
// the pipeline's.
function renderCuratorSetTag(annotation) {
  if (!(annotation.curated_fields || []).includes("cancer_associated")) return null;
  const flag = (annotation.quality_flags || []).find((item) => item.code === CURATOR_CALL_FLAG);
  const tag = curationEl("span", {
    className: "review-badge curated-badge curator-set-tag",
    text: "Curator-set",
    dataset: { curation: "curator-set" },
  });
  tag.title = flag?.detail || `Set by ${annotation.curated_by || "a curator"}`;
  return tag;
}

// ---------------------------------------------------------------------------
// Call-only edits: change just the cancer-associated call, no re-evaluation
// ---------------------------------------------------------------------------

// "Edit call" next to the cancer-associated call (curators only).
function curationCallEditButton(subject, record) {
  if (!canCurate() || !record) return null;
  const button = curationButton("Edit call", () => openCurationCallEditor(subject), {
    className: "text-button", action: "edit-call", label: `Edit the cancer-associated call for ${subject.label}`,
  });
  button.dataset.curationSubject = curationSubjectId(subject);
  if (curationTumorContextUnresolved(subject, record)) {
    button.disabled = true;
    button.title = CURATION_UNRESOLVED_TOOLTIP;
  }
  return button;
}

function openCurationCallEditor(subject) {
  if (!curationWriteAllowed()) return;
  const record = shownCurationRecord(subject);
  if (!record || curationTumorContextUnresolved(subject, record)) return;
  const initial = curatedCall(record);
  const id = curationSubjectId(subject);
  const restored = curationState.callDrafts.get(id);
  const edit = restored || { call: initial, baseVersion: record.curation_version || 0, note: "" };
  curationState.callDrafts.set(id, edit);
  const shown = typeof initial === "boolean"
    ? `${curationCallText(initial)} (curator-set)`
    : `${record.cancer_associated === true ? "Yes" : record.cancer_associated === false ? "No" : "undetermined"} (pipeline)`;
  const select = curationCallSelect(edit.call, (call) => { edit.call = call; });
  const note = curationTextarea(edit.note, (value) => { edit.note = value; }, { rows: 2, dataset: { curation: "call-note" } });
  const body = curationEl("div", { className: "curation-call-editor" }, [
    curationEl("p", {
      text: `Currently: ${shown}. Only the call changes; other curated sections are kept as they are.`,
      dataset: { curation: "call-current" },
    }),
    curationField("Cancer-associated call", select, { id: "curation-call-select" }),
    curationField("Note for history (optional)", note, { id: "curation-call-note" }),
  ]);
  const error = curationEl("p", { className: "curation-error", attrs: { role: "alert" }, dataset: { curation: "call-error" } });
  if (restored) error.textContent = "Restored your unsaved call edit.";
  body.appendChild(error);
  const save = curationButton("Save call", null, { className: "primary-action", action: "save-call" });
  // Cancel discards the call draft; closing any other way keeps it.
  const cancel = curationButton("Cancel", () => {
    if (curationState.busy) return;
    curationState.callDrafts.delete(id);
    closeCurationAuxModal();
  }, { action: "cancel-call" });
  // Every control is read-only while the write is in flight.
  const controls = [select, note, save, cancel];
  save.addEventListener("click", () => saveCurationCall(subject, edit, error, controls));
  openCurationAuxModal(`Cancer-associated call — ${subject.label}`, body, [cancel, save]);
}

// Merges only `cancer_associated` into the CURRENT override (every other
// section verbatim) under the version the curator saw. Keeping the pipeline's
// call when it was the override's only section reverts the override.
async function saveCurationCall(subject, edit, errorNode, controls) {
  if (!curationWriteAllowed() || curationState.busy) return;
  curationState.busy = true;
  const setLocked = (locked) => controls.forEach((control) => { control.disabled = locked; });
  setLocked(true);
  errorNode.textContent = "";
  try {
    let current;
    try {
      current = await fetchCurrentCurationOverride(subject);
    } catch (error) {
      const response = error.response;
      errorNode.textContent = response && response.status === 403
        ? CURATION_ACCESS_LOST_MESSAGE
        : response && response.status === 503
          ? curationRetryMessage(response, error.detail, "save")
          : `${error.message}, so nothing was saved; please retry.`;
      return;
    }
    const currentPayload = current.override?.payload || {};
    if (current.version !== edit.baseVersion) {
      // Saving again replaces that version, now that its call has been shown.
      edit.baseVersion = current.version;
      errorNode.textContent =
        `Another curator saved changes (now v${current.version}, call: ${curationCallText(currentPayload.cancer_associated)}). ` +
        "Nothing was saved; save again to replace that version.";
      return;
    }
    const payload = applyCurationCall(currentPayload, edit.call);
    if (JSON.stringify(payload) === JSON.stringify(currentPayload)) {
      curationState.busy = false;
      curationState.callDrafts.delete(curationSubjectId(subject));
      closeCurationAuxModal();
      showCurationToast("The call is unchanged; nothing was saved.");
      return;
    }
    const note = edit.note.trim() || undefined;
    const reverting = !Object.keys(payload).length;
    // Sent only if access still holds now, after the preflight await.
    const response = reverting
      ? await curationFetch(curationUrl(subject, "", { expected_version: current.version, note }), { method: "DELETE" })
      : await curationFetch(curationUrl(subject), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expected_version: current.version, payload, ...(note ? { note } : {}) }),
      });
    if (!response) return;
    if (!response.ok) {
      const detail = await curationResponseDetail(response);
      if (response.status === 409) {
        // Show the newer version's call now; a retry merges into it, keeping
        // whatever else the other curator saved.
        const latest = await fetchCurrentCurationOverride(subject).catch(() => null);
        if (latest) edit.baseVersion = latest.version;
        errorNode.textContent = latest
          ? `Another curator saved changes (now v${latest.version}, call: ` +
            `${curationCallText(latest.override?.payload?.cancer_associated)}). Nothing was saved; save again to apply your call to that version.`
          : `Another curator saved changes${detail?.current_version ? ` (now v${detail.current_version})` : ""}. ` +
            "Nothing was saved; save again to review and replace it.";
      } else if (response.status === 503) {
        errorNode.textContent = curationRetryMessage(response, detail, "save");
      } else if (response.status === 403) {
        errorNode.textContent = CURATION_ACCESS_LOST_MESSAGE;
      } else {
        errorNode.textContent = curationDetailMessage(detail, "Couldn't save the call; please retry.");
      }
      return;
    }
    const id = curationSubjectId(subject);
    if (reverting) await showRevertedCuration(subject, current.version);
    else await showSavedCuration(subject, await response.json());
    curationState.busy = false;
    curationState.callDrafts.delete(id);
    refreshCurationView(subject);
    closeCurationAuxModal();
    showCurationToast(`${subject.label}: cancer-associated call saved`, "success");
  } catch (error) {
    errorNode.textContent = `Couldn't save the call: ${error.message}`;
  } finally {
    curationState.busy = false;
    setLocked(false);
  }
}

// The expected version only advances once the current override has been
// fetched; its author and changed sections are shown before the re-save.
async function reloadAfterCurationConflict(session) {
  if (!curationWriteAllowed() || curationState.busy) return;
  curationState.busy = true;
  renderCurationDialog();
  try {
    let current;
    try {
      current = await fetchCurrentCurationOverride(session.subject);
    } catch (error) {
      session.message = {
        type: "error",
        text: `Couldn't load the latest version, so your save still targets v${session.baseVersion || 0}. Retry the reload.`,
        conflict: true,
      };
      return;
    }
    if (!canCurate()) return;
    const refreshed = await refreshCurationSubject(session.subject);
    if (!canCurate()) return;
    const override = current.override;
    const changes = override
      ? `v${current.version} by ${override.curator_email} on ${formatCurationDate(override.updated_at)}`
      : `v${current.version} (the curated version was reverted to pipeline output)`;
    if (refreshed.status === "shown" && curationShowsVersion(session.subject, current)) {
      // The latest content is on screen, so saving over it is an informed choice;
      // only now does the save target it.
      refreshCurationView(session.subject);
      session.baseVersion = current.version;
      session.message = {
        type: "info",
        text: `Loaded the latest version — ${changes}. The results now show it. Your draft is kept; saving now replaces that version.`,
      };
    } else if (override) {
      // The results couldn't be refreshed: show that version's content here and
      // only advance once the curator confirms they've reviewed it.
      session.message = {
        type: "error",
        text: `The latest version is ${changes}, but the results couldn't be refreshed to show it. ` +
          `Review its content below before saving over it; your save still targets v${session.baseVersion || 0}.`,
        conflict: true,
        preview: { version: current.version, override },
      };
    } else {
      // Pipeline content can't be previewed without the run: keep the old version.
      session.message = {
        type: "error",
        text: `The latest version is ${changes}, but the results couldn't be refreshed to show it, ` +
          `so your save still targets v${session.baseVersion || 0}. Retry the reload.`,
        conflict: true,
      };
    }
  } finally {
    curationState.busy = false;
    renderCurationDialog();
  }
}

function confirmCurationRevert(subject) {
  if (!curationWriteAllowed()) return;
  const record = findCurationRecord(subject);
  const version = record?.curation_version || 0;
  const body = curationEl("div", {}, [
    curationEl("p", {
      text: `Revert ${subject.label} to the pipeline output? This removes the curator edits (v${version}); the revert is recorded in history.`,
    }),
  ]);
  const error = curationEl("p", { className: "curation-error", attrs: { role: "alert" } });
  body.appendChild(error);
  const confirmButton = curationButton("Revert to pipeline", null, { className: "danger-action", action: "confirm-revert" });
  const cancelButton = curationButton("Cancel", () => closeCurationAuxModal(), { action: "cancel-revert" });
  confirmButton.addEventListener("click", () => revertCuration(subject, version, error, confirmButton, cancelButton));
  openCurationAuxModal(`Revert ${subject.label}`, body, [cancelButton, confirmButton]);
}

async function revertCuration(subject, version, errorNode, button, cancelButton) {
  if (!curationWriteAllowed() || curationState.busy) return;
  curationState.busy = true;
  // Read-only while the DELETE is in flight; Escape/close are blocked by busy.
  button.disabled = true;
  if (cancelButton) cancelButton.disabled = true;
  try {
    const response = await curationFetch(curationUrl(subject, "", { expected_version: version || undefined }), { method: "DELETE" });
    if (!response) return;
    if (!response.ok && response.status !== 404) {
      const detail = await curationResponseDetail(response);
      if (response.status === 409) {
        errorNode.textContent =
          `Another curator saved changes${detail?.current_version ? ` (now v${detail.current_version})` : ""}. ` +
          "Close this and reload the results before reverting.";
      } else if (response.status === 503) {
        errorNode.textContent = curationRetryMessage(response, detail, "revert");
      } else if (response.status === 403) {
        errorNode.textContent = CURATION_ACCESS_LOST_MESSAGE;
      } else {
        errorNode.textContent = curationDetailMessage(detail, "Couldn't revert; please retry.");
      }
      return;
    }
    const fresh = (await showRevertedCuration(subject, version)).status !== "failed";
    curationState.busy = false;
    // Re-render before closing so focus returns to the re-rendered card.
    refreshCurationView(subject);
    closeCurationAuxModal();
    if (fresh) showCurationToast(`${subject.label} reverted to pipeline output`, "success");
    else showCurationToast(`${subject.label} reverted, but the pipeline version couldn't be loaded yet.`, "error");
  } catch (error) {
    errorNode.textContent = `Couldn't revert: ${error.message}`;
  } finally {
    curationState.busy = false;
    button.disabled = false;
    if (cancelButton) cancelButton.disabled = false;
  }
}

async function retryCurationRefresh(subject, button) {
  if (curationState.busy) return;
  curationState.busy = true;
  button.disabled = true;
  try {
    const refreshed = await refreshCurationSubject(subject);
    const fresh = refreshed.status === "failed" ? null : findCurationRecord(subject) || refreshed.record;
    if (fresh) {
      curationState.pendingRefresh.delete(curationSubjectId(subject));
      showCurationToast(
        fresh.curated
          ? `${subject.label} now shows the current curated version (v${fresh.curation_version}) by ${fresh.curated_by}`
          : `${subject.label} now shows the pipeline version`,
        "success"
      );
    } else {
      showCurationToast(`Still couldn't load the current version of ${subject.label}; re-run the annotation if this persists.`, "error");
    }
  } finally {
    curationState.busy = false;
    button.disabled = false;
    refreshCurationView(subject);
  }
}

async function showCurationHistory(subject) {
  const body = curationEl("div", { className: "curation-history", attrs: { role: "status" } }, [
    curationEl("p", { className: "subtle", text: "Loading history…" }),
  ]);
  openCurationAuxModal(`${subject.label} curation history`, body, [
    curationButton("Close", () => closeCurationAuxModal(), { className: "primary-action", action: "close-history" }),
  ]);
  try {
    const response = await curationFetch(curationUrl(subject, "/history"));
    if (!response.ok) {
      const detail = await curationResponseDetail(response);
      body.replaceChildren(curationEl("p", { className: "curation-error", text: curationDetailMessage(detail, "Couldn't load history.") }));
      return;
    }
    const history = await response.json();
    const entries = history.entries || [];
    if (!entries.length) {
      body.replaceChildren(curationEl("p", { className: "subtle", text: "No curator edits yet." }));
      return;
    }
    const list = curationEl("ol", { className: "curation-history-list" });
    entries.forEach((entry) => {
      const payload = entry.payload || {};
      const pmids = payload.citations || payload.pmids || [];
      const precedent = (payload.therapeutic_precedent?.precedents || []).map((item) => item.pmid);
      const lines = [
        curationEl("strong", {
          text: `v${entry.version} · ${entry.action === "revert" ? "Reverted to pipeline" : "Saved"}`,
        }),
        curationEl("span", { className: "subtle", text: ` by ${entry.curator_email} · ${formatCurationDate(entry.created_at)}` }),
      ];
      if (entry.action === "save") {
        lines.push(curationEl("div", { className: "subtle", text: `Sections: ${Object.keys(payload).join(", ") || "—"}` }));
        if (pmids.length) lines.push(curationEl("div", { className: "subtle", text: `Evidence PMIDs: ${pmids.join(", ")}` }));
        if (precedent.length) lines.push(curationEl("div", { className: "subtle", text: `Precedent PMIDs: ${precedent.join(", ")}` }));
      }
      if (entry.note) lines.push(curationEl("div", { text: `Note: ${entry.note}` }));
      list.appendChild(curationEl("li", {}, lines));
    });
    body.replaceChildren(list);
  } catch (error) {
    body.replaceChildren(curationEl("p", { className: "curation-error", text: `Couldn't load history: ${error.message}` }));
  }
}

// ---------------------------------------------------------------------------
// Result-card controls (called from app.js renderers)
// ---------------------------------------------------------------------------

function curationEditButton(subject, focus, text) {
  if (!canCurate()) return null;
  const resuming = curationState.sessions.has(curationSubjectId(subject));
  const button = curationButton(
    resuming ? `${text} (draft in progress)` : text,
    () => openCurationDialog(subject, { focus }),
    {
      className: "secondary-action curation-edit-button",
      action: focus === "precedent" ? "edit-precedent" : "edit-evidence",
      label: `${text} for ${subject.label}`,
    }
  );
  button.dataset.curationSubject = curationSubjectId(subject);
  if (curationTumorContextUnresolved(subject, findCurationRecord(subject))) {
    button.disabled = true;
    button.title = CURATION_UNRESOLVED_TOOLTIP;
    button.setAttribute("aria-label", `${text} for ${subject.label} (unavailable: tumor context unresolved)`);
  }
  return button;
}

function curationNewerPmids(flag) {
  return (String(flag.detail || "").match(/\b\d{1,9}\b/g) || []);
}

// Curated badge, curation flags, history and revert controls for one subject.
// Returns null when there's nothing to show (uncurated, no curation flags).
function renderCurationPanel(subject, record) {
  const flags = (record?.quality_flags || []).filter((flag) => CURATION_FLAG_CODES.has(flag.code));
  const pending = curationState.pendingRefresh.has(curationSubjectId(subject));
  if (!record?.curated && !flags.length && !pending) return null;
  const panel = curationEl("div", { className: "curation-panel", dataset: { curationPanel: subject.type } });

  if (pending) {
    // Reverted here, but the pipeline version hasn't loaded: the content
    // shown is the old curated version (dimmed via .curation-pending-refresh).
    panel.classList.add("curation-pending-refresh");
    const notice = curationEl("div", {
      className: "curation-flag curation-flag-critical",
      attrs: { role: "alert" },
      dataset: { flag: "pending_refresh" },
    }, [
      ...(curationState.pendingRefreshKind.get(curationSubjectId(subject)) === "save"
        ? [
            curationEl("strong", { text: "Saved — refresh pending." }),
            curationEl("span", {
              text: " The saved version couldn't be loaded yet; the content below predates this save " +
                "(a removed curator edit may still show). ",
            }),
          ]
        : [
            curationEl("strong", { text: "Reverted to pipeline output — refresh pending." }),
            curationEl("span", { text: " The pipeline version couldn't be loaded yet; the content below is the old curated version. " }),
          ]),
    ]);
    const retry = curationButton("Retry refresh", () => retryCurationRefresh(subject, retry), {
      className: "text-button", action: "retry-refresh", label: `Retry loading the current version of ${subject.label}`,
    });
    retry.dataset.curationSubject = curationSubjectId(subject);
    notice.appendChild(retry);
    panel.appendChild(notice);
  } else if (record.curated) {
    const row = curationEl("div", { className: "curation-panel-row" });
    row.appendChild(curationEl("span", {
      className: "review-badge curated-badge",
      text: `Curated by ${record.curated_by || "a curator"} · ${formatCurationDate(record.curated_at)} (v${record.curation_version || 1})`,
      dataset: { curation: "curated-badge" },
    }));
    row.appendChild(curationButton("View history", () => showCurationHistory(subject), {
      className: "text-button", action: "view-history", label: `View curation history for ${subject.label}`,
    }));
    if (canCurate()) {
      row.appendChild(curationButton("Revert to pipeline", () => confirmCurationRevert(subject), {
        className: "text-button danger-link", action: "revert", label: `Revert ${subject.label} to pipeline output`,
      }));
    }
    row.querySelectorAll("button").forEach((button) => {
      button.dataset.curationSubject = curationSubjectId(subject);
    });
    panel.appendChild(row);
  }

  flags.forEach((flag) => {
    const severity = flag.severity === "critical" ? "critical" : "warning";
    const notice = curationEl("div", {
      className: `curation-flag curation-flag-${severity}`,
      attrs: { role: flag.code === "curation_unavailable" ? "alert" : "note" },
      dataset: { flag: flag.code },
    });
    notice.appendChild(curationEl("strong", { text: flag.label || flag.code }));
    if (flag.code === "newer_pipeline_evidence") {
      const pmids = curationNewerPmids(flag);
      notice.appendChild(curationEl("span", { text: " The pipeline now also cites: " }));
      const links = curationEl("span", { className: "citation-link-list" });
      pmids.forEach((pmid) => links.appendChild(makePubMedLink(pmid)));
      notice.appendChild(links);
      const edit = curationEditButton(subject, "evidence", "Edit evidence");
      if (edit) notice.appendChild(edit);
    } else if (flag.detail) {
      notice.appendChild(curationEl("span", { text: ` ${flag.detail}` }));
    }
    panel.appendChild(notice);
  });
  return panel;
}

function renderCurationUnavailableBanner(result) {
  if (!result?.curation_unavailable) return null;
  return curationEl("div", {
    className: "curation-flag curation-flag-critical curation-unavailable-banner",
    attrs: { role: "alert" },
    dataset: { flag: "curation_unavailable_banner" },
  }, [
    curationEl("strong", { text: "Curator edits unavailable." }),
    curationEl("span", { text: " Curator edits couldn't be loaded, so some results show pipeline output only." }),
  ]);
}

// ---------------------------------------------------------------------------
// Edit dialog
// ---------------------------------------------------------------------------

function openCurationDialog(subject, { focus = "evidence", step } = {}) {
  if (!canCurate() || curationTumorContextUnresolved(subject, findCurationRecord(subject))) return;
  if (subject.type === "fusion_partner" && !curationState.sessions.has(curationSubjectId(subject))) {
    openPartnerCurationEditor(subject, { focus, step });
    return;
  }
  const session = getCurationSession(subject, focus);
  if (step === "review" && session.draft) session.step = "review";
  if (!curationState.openSubjectId) curationState.returnFocus = document.activeElement || null;
  curationState.openSubjectId = curationSubjectId(subject);
  session.focus = focus;
  curationShow(curationById("curation-modal"), true);
  syncCurationModalInert();
  renderCurationDialog({ focusFirst: true });
}

function closeCurationDialog({ force = false } = {}) {
  if (curationState.busy && !force) return;
  if (!curationState.openSubjectId && curationById("curation-modal")?.classList.contains("hidden")) return;
  const subjectId = curationState.openSubjectId;
  curationState.openSubjectId = null;
  curationShow(curationById("curation-modal"), false);
  syncCurationModalInert();
  const target = curationState.returnFocus;
  curationState.returnFocus = null;
  curationRestoreFocus(target, subjectId);
}

// Focuses `target`, or — when a re-render replaced it — the same control for
// the same subject, else that subject's edit button.
function curationRestoreFocus(target, subjectId) {
  let node = target && target.isConnected !== false ? target : null;
  if (!node && target && target.dataset) {
    const action = target.dataset.curation;
    const subject = target.dataset.curationSubject || subjectId;
    const candidates = Array.from(document.querySelectorAll("[data-curation-subject]"))
      .filter((button) => button.dataset.curationSubject === subject && !button.disabled);
    node = candidates.find((button) => button.dataset.curation === action) ||
      candidates.find((button) => button.classList.contains("curation-edit-button")) || null;
  }
  if (!node && subjectId) {
    node = Array.from(document.querySelectorAll(".curation-edit-button"))
      .find((button) => button.dataset.curationSubject === subjectId) || null;
  }
  if (node && node.focus) node.focus();
}

const CURATION_FOCUSABLE =
  "button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], summary";

function curationTopModal() {
  const aux = curationById("curation-aux-modal");
  if (aux && !aux.classList.contains("hidden")) return aux;
  const modal = curationById("curation-modal");
  if (modal && !modal.classList.contains("hidden")) return modal;
  return null;
}

// Everything behind the top-most curation modal is inert and hidden from
// assistive technology; nothing is when no curation modal is open.
function syncCurationModalInert() {
  const top = curationTopModal();
  [document.querySelector(".app-shell"), curationById("curation-notifications"), curationById("curation-modal")]
    .forEach((node) => {
      if (!node || node === top) {
        if (node) {
          node.inert = false;
          node.removeAttribute("aria-hidden");
        }
        return;
      }
      node.inert = Boolean(top);
      if (top) node.setAttribute("aria-hidden", "true");
      else node.removeAttribute("aria-hidden");
    });
}

// Keeps Tab / Shift+Tab inside the top-most curation modal.
function trapCurationFocus(event) {
  const top = curationTopModal();
  if (!top) return;
  const focusable = Array.from(top.querySelectorAll(CURATION_FOCUSABLE)).filter((node) => !node.closest(".hidden"));
  if (!focusable.length) {
    event.preventDefault();
    return;
  }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const active = document.activeElement;
  const inside = Boolean(active && top.contains(active));
  if (event.shiftKey && (!inside || active === first)) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (!inside || active === last)) {
    event.preventDefault();
    first.focus();
  }
}

// Identifies the focused dialog control so a re-render can focus its replacement.
// Prefers the control's unique id; falls back to action + PMID row.
function curationFocusKey(node) {
  if (!node) return null;
  if (node.id) return { id: node.id };
  if (!node.dataset || !node.dataset.curation) return null;
  const row = node.closest("[data-pmid]");
  return { action: node.dataset.curation, pmid: row ? row.dataset.pmid : null };
}

function curationFocusByKey(container, key) {
  const match = key.id
    ? Array.from(container.querySelectorAll(`#${key.id}`)).find((node) => !node.disabled)
    : Array.from(container.querySelectorAll(`[data-curation='${key.action}']`)).find((node) => {
      const row = node.closest("[data-pmid]");
      return !node.disabled && (row ? row.dataset.pmid : null) === key.pmid;
    });
  if (match && match.focus) match.focus();
  return Boolean(match);
}

function openCuratedSession() {
  return curationState.openSubjectId ? curationState.sessions.get(curationState.openSubjectId) || null : null;
}

function renderCurationDialog({ focusFirst = false } = {}) {
  const session = openCuratedSession();
  if (!session) return;
  const isReview = session.step === "review" && session.draft;
  const title = curationById("curation-title");
  const subtitle = curationById("curation-subtitle");
  const statusNode = curationById("curation-status");
  const bodyNode = curationById("curation-body");
  const footer = curationById("curation-footer");
  const modal = curationById("curation-modal");
  const active = document.activeElement;
  const hadFocus = Boolean(active && modal.contains(active));
  const focusKey = hadFocus ? curationFocusKey(active) : null;
  const subjectText = `${session.subject.label}${session.subject.tumorType ? ` · ${session.subject.tumorType}` : ""}`;
  title.textContent = isReview ? `Review draft — ${session.subject.label}` : `Edit evidence — ${session.subject.label}`;
  subtitle.textContent = isReview
    ? `Edit the suggested text, then save it as the curated version of ${subjectText}.`
    : `Choose the PMIDs for ${subjectText}, then submit them for re-evaluation.`;

  renderCurationStatus(session, statusNode);
  bodyNode.replaceChildren(isReview ? renderCurationReview(session) : renderCurationPmidStep(session));
  footer.replaceChildren(...renderCurationFooter(session, isReview));
  // While a save, submission or reload is in flight the editor is read-only,
  // so nothing typed can be dropped or saved stale; failure re-renders it
  // editable from the session, which holds every keystroke.
  if (curationState.busy) {
    bodyNode.querySelectorAll("input, textarea, select, button").forEach((control) => { control.disabled = true; });
    bodyNode.setAttribute("aria-busy", "true");
  } else {
    bodyNode.removeAttribute("aria-busy");
  }

  if (focusFirst) {
    const preferred = bodyNode.querySelector(
      isReview ? "input, textarea, select" : `[data-curation='${session.focus === "precedent" ? "precedent" : "evidence"}-input']`
    );
    if (preferred && preferred.focus) preferred.focus();
  } else if (hadFocus && (!active.isConnected || active.disabled)) {
    // The focused control was rebuilt or disabled: focus its replacement, or
    // the dialog heading, rather than dropping focus to the page.
    if (!(focusKey && curationFocusByKey(modal, focusKey)) && title.focus) title.focus();
  }
}

// PMIDs the gene editor still lists (in its PMID lists, submitted lists or draft)
// that are confirmed retracted for the run on screen. The draft is the curator's:
// it is never changed for them, the editor names them instead.
function retractedInCurationSession(session) {
  if (session.subject.type !== "gene") return [];
  const retracted = knownRetractions(currentRunKey(), session.subject.key);
  if (!retracted.size) return [];
  const found = new Set();
  const walk = (value, key) => {
    if (Array.isArray(value)) value.forEach((item) => walk(item, key));
    else if (value && typeof value === "object") Object.entries(value).forEach(([name, item]) => walk(item, name));
    else if (CURATION_PMID_KEYS.has(key) && retracted.has(String(value))) found.add(String(value));
  };
  walk({ lists: session.lists, submitted: session.submitted, draft: session.draft });
  return [...found].sort();
}
const CURATION_PMID_KEYS = new Set(["evidence", "precedent", "pmid", "pmids", "citations"]);

function renderCurationStatus(session, node) {
  const active = document.activeElement;
  const focusKey = active && node.contains(active) ? curationFocusKey(active) : null;
  const parts = [];
  const retracted = retractedInCurationSession(session);
  if (retracted.length) {
    const several = retracted.length > 1;
    parts.push(curationEl("p", {
      className: "curation-error",
      dataset: { curation: "retracted-in-draft" },
      text: `PMID${several ? "s" : ""} ${retracted.join(", ")} ${several ? "have" : "has"} been confirmed as retracted ` +
        `and ${several ? "are" : "is"} still in this draft. Remove ${several ? "them" : "it"} from any section you add or change; ` +
        `a section you leave unchanged keeps ${several ? "them" : "it"} stored but hidden, and can still be saved.`,
    }));
  }
  const job = session.job;
  if (job && curationJobRunning(session)) {
    parts.push(curationEl("p", { className: "curation-progress", text: CURATION_SUBMITTED_MESSAGE }));
  } else if (job && job.status === "failed") {
    parts.push(curationEl("p", { className: "curation-error", text: `Re-evaluation failed: ${job.error || "unknown error"}` }));
  } else if (job && job.status === "succeeded" && session.step !== "review") {
    parts.push(curationEl("p", { text: "The draft is ready. Review it before saving." }));
  }
  if (session.message) {
    parts.push(curationEl("p", {
      className: session.message.type === "error" ? "curation-error" : "",
      text: session.message.text,
      dataset: { curation: "message" },
    }));
    if (session.message.retry) {
      parts.push(curationButton("Retry save", () => saveCurationDraft(session), {
        action: "retry-save", disabled: curationState.busy,
      }));
    }
    if (session.message.preview) {
      const { version, override } = session.message.preview;
      parts.push(renderCurationOverridePreview(override, version, shownCurationRecord(session.subject), session.subject));
      // Only a preview that shows every section the save would replace can be
      // confirmed; otherwise the save keeps targeting the old version.
      const uncovered = curationPreviewUncovered(session, override);
      if (uncovered.length) {
        parts.push(curationEl("p", {
          className: "curation-error",
          text: `v${version} sets ${uncovered.join(", ")}, which this preview can't show. ` +
            `Reload the results to review it; your save still targets v${session.baseVersion || 0}.`,
          dataset: { curation: "preview-incomplete" },
        }));
      } else parts.push(curationButton(`I've reviewed v${version} — keep my draft`, () => {
        if (curationPreviewUncovered(session, override).length) return;
        session.baseVersion = version;
        session.message = {
          type: "info",
          text: `Your draft is kept; saving now replaces v${version} by ${override.curator_email}.`,
        };
        renderCurationDialog();
      }, { action: "accept-conflict", disabled: curationState.busy }));
    }
    if (session.message.conflict) {
      parts.push(curationButton("Reload latest version", () => reloadAfterCurationConflict(session), {
        action: "reload-conflict", disabled: curationState.busy,
      }));
    }
  }
  node.replaceChildren(...parts);
  curationShow(node, parts.length > 0);
  if (focusKey && !curationFocusByKey(node, focusKey)) curationById("curation-title")?.focus();
}

// `payload` without the papers in `retracted`, and the PMIDs that left out.
function curationPayloadWithout(payload, retracted) {
  if (!retracted.size) return { payload, removed: [] };
  const removed = new Set();
  const kept = (pmid) => {
    if (!retracted.has(String(pmid))) return true;
    removed.add(String(pmid));
    return false;
  };
  const next = { ...payload };
  ["citations", "pmids"].forEach((field) => {
    if (Array.isArray(payload[field])) next[field] = payload[field].filter(kept);
  });
  ["evidence_cards", "supporting_quotes"].forEach((field) => {
    if (Array.isArray(payload[field])) next[field] = payload[field].filter((item) => kept(item.pmid));
  });
  if (payload.therapeutic_precedent) {
    next.therapeutic_precedent = {
      ...payload.therapeutic_precedent,
      precedents: (payload.therapeutic_precedent.precedents || []).filter((item) => kept(item.pmid)),
    };
  }
  return { payload: next, removed: [...removed].sort() };
}

// How a conflict preview shows each section of CURATED_SECTION_FIELDS: one
// renderer per section, given the section's value in the payload (undefined when
// the version doesn't set it). Every section is shown, set or not, so a preview
// can't leave out one a draft could replace; a section with no renderer here is
// reported (curationPreviewUncovered) and blocks confirming the preview.
const curationCardLine = (card) =>
  [`PMID ${card.pmid}`, curationEvidenceTypeLabel(card.evidence_type), card.selected_reason, card.quote ? `“${card.quote}”` : ""]
    .filter(Boolean).join(" — ");
const curationYesNo = (value) => (value ? "Yes" : "No");
const NOT_CURATOR_SET = "Not curator-set (the pipeline's)";

const CURATION_SECTION_PREVIEW = {
  cancer_associated: (value, payload) => {
    if (typeof value !== "boolean") return [["Cancer-associated call", "No curator-set call (the pipeline's)"]];
    return [["Cancer-associated call", curationYesNo(value)], ["Insufficient evidence", "No (curator-set call)"]];
  },
  cancer_association_rationale: (value, payload, record) => [
    ["Rationale", value === undefined ? NOT_CURATOR_SET : rationaleForDisplay(record, value) || "(empty)"],
  ],
  citations: (value, payload) => {
    if (!Array.isArray(value)) return [["Cited PMIDs", NOT_CURATOR_SET]];
    const lines = [["Cited PMIDs", value.join(", ") || "none"]];
    if (typeof payload.cancer_associated !== "boolean") {
      lines.push(["Insufficient evidence", value.length ? "No" : "Yes (no cited PMIDs)"]);
    }
    return lines;
  },
  evidence_cards: (value) => (Array.isArray(value)
    ? (value.length ? value.map((card) => ["Evidence card", curationCardLine(card)]) : [["Evidence cards", "none"]])
    : [["Evidence cards", NOT_CURATOR_SET]]),
  supporting_quotes: (value) => (Array.isArray(value)
    ? (value.length ? value.map((quote) => ["Supporting quote", `PMID ${quote.pmid}: “${quote.quote}”`]) : [["Supporting quotes", "none"]])
    : [["Supporting quotes", NOT_CURATOR_SET]]),
  therapeutic_precedent: (value) => {
    if (!value) return [["Therapeutic precedent", NOT_CURATOR_SET]];
    const items = value.precedents || [];
    return [
      ["Precedent summary", value.summary || "(none)"],
      ...(items.length
        ? items.map((item) => ["Precedent", [
          `PMID ${item.pmid}`, curationEvidenceTypeLabel(item.evidence_type), (item.therapies || []).join(", "),
          item.quote ? `“${item.quote}”` : "",
        ].filter(Boolean).join(" — ")])
        : [["Precedent", "Cleared (no therapeutic precedent)"]]),
    ];
  },
  interpretation: (value) => [["Interpretation", value === undefined ? NOT_CURATOR_SET : value || "(empty)"]],
  well_supported: (value) => [["Well supported", typeof value === "boolean" ? curationYesNo(value) : NOT_CURATOR_SET]],
  has_precedent: (value) => [["Has precedent", typeof value === "boolean" ? curationYesNo(value) : NOT_CURATOR_SET]],
  pmids: (value) => [["PMIDs", Array.isArray(value) ? value.join(", ") || "none" : NOT_CURATOR_SET]],
};

// [section, [[label, text], ...]] for every section of `subject`'s type, in
// list order, plus any section the payload sets that the list doesn't know.
function curationPreviewSections(subject, payload, record) {
  const sections = [...new Set([...curatedSections(subject.type), ...Object.keys(payload)])];
  return sections.map((section) => {
    const render = CURATION_SECTION_PREVIEW[section];
    const lines = render && curatedSections(subject.type).includes(section)
      ? render(payload[section], payload, record).filter(([, text]) => text !== undefined && text !== null && text !== "")
      : [];
    return [section, lines];
  });
}

// Sections a save confirmed from this preview would replace (everything the
// current version or the draft's payload sets: a PUT replaces the override)
// that the preview doesn't show. Confirming is allowed only when this is empty.
function curationPreviewUncovered(session, override) {
  const current = override?.payload || {};
  // A session with no submitted draft yet would write the current payload back.
  const drafted = session.draft && session.submitted ? buildCurationPayload(session, current) : current;
  const replaced = new Set([...Object.keys(current), ...Object.keys(drafted)]);
  const shown = new Set(curationPreviewSections(session.subject, current, shownCurationRecord(session.subject))
    .filter(([, lines]) => lines.length).map(([section]) => section));
  return [...replaced].filter((section) => !shown.has(section));
}

// Text-only rendering of another curator's override payload (no HTML), without
// the papers confirmed retracted for the run on screen, as its cards show it:
// every curator-ownable section, from CURATED_SECTION_FIELDS.
function renderCurationOverridePreview(override, version, record, subject = null) {
  const retracted = subject?.type === "gene" ? knownRetractions(currentRunKey(), subject.key) : new Set();
  const { payload, removed } = curationPayloadWithout(override.payload || {}, retracted);
  const list = curationEl("dl", { className: "curation-override-preview" });
  const add = (label, value, section) => {
    list.appendChild(curationEl("dt", { text: label }));
    list.appendChild(curationEl("dd", { text: String(value), dataset: { section } }));
  };
  curationPreviewSections(subject || { type: "gene" }, payload, record).forEach(([section, lines]) => {
    lines.forEach(([label, text]) => add(label, text, section));
  });
  if (removed.length) add("Not shown", `Retracted: PMID ${removed.join(", PMID ")}`, "retracted");
  return curationEl("section", {
    className: "curation-override-preview-section",
    attrs: { "aria-label": `Content of v${version}` },
    dataset: { curation: "conflict-preview" },
  }, [curationEl("h3", { text: `v${version} by ${override.curator_email}` }), list]);
}

function renderCurationFooter(session, isReview) {
  const running = curationJobRunning(session);
  const buttons = [
    curationButton("Discard edits", () => {
      if (curationState.busy) return;
      discardCurationSession(session);
      closeCurationDialog();
      refreshCurationView(session.subject);
    }, { action: "discard", disabled: curationState.busy }),
  ];
  if (isReview) {
    buttons.push(curationButton("Back to PMIDs", () => {
      session.step = "pmids";
      renderCurationDialog({ focusFirst: true });
    }, { action: "back", disabled: curationState.busy }));
    buttons.push(curationButton("Save curator edits", () => saveCurationDraft(session), {
      className: "primary-action", action: "save", disabled: curationState.busy,
    }));
    return buttons;
  }
  if (session.draft && !running) {
    buttons.push(curationButton("Review draft", () => {
      session.step = "review";
      renderCurationDialog({ focusFirst: true });
    }, { className: "primary-action", action: "review" }));
    return buttons;
  }
  buttons.push(curationButton(running || session.submitting ? "Re-evaluating…" : "Submit for re-evaluation", () => submitCurationReevaluation(session), {
    className: "primary-action", action: "submit", disabled: curationLocked(session),
  }));
  return buttons;
}

function renderCurationPmidStep(session) {
  const container = curationEl("div", { className: "curation-pmid-step" });
  container.appendChild(renderCurationPmidList(session, "evidence"));
  if (session.subject.type === "gene") container.appendChild(renderCurationPmidList(session, "precedent"));
  container.appendChild(curationEl("p", {
    className: "subtle",
    text: `Up to ${CURATION_MAX_PMIDS} PMIDs in total. Submitting runs the selected papers through re-evaluation; nothing is saved until you review the draft.`,
  }));
  return container;
}

function renderCurationPmidList(session, listName) {
  const isEvidence = listName === "evidence";
  const running = curationLocked(session);
  const legendText = isEvidence
    ? ({ gene: "Evidence PMIDs (Cited on PubMed)", fusion_partner: "Partner-precedent PMIDs" }[session.subject.type] ||
      "Fusion evidence PMIDs")
    : "Therapeutic precedent PMIDs";
  const fieldset = curationEl("fieldset", { className: "curation-pmid-list", dataset: { list: listName } });
  fieldset.appendChild(curationEl("legend", { text: legendText }));

  if (session.subject.type === "gene") {
    const includeId = `curation-include-${listName}`;
    const include = curationEl("input", { type: "checkbox", id: includeId, dataset: { curation: `${listName}-include` } });
    include.checked = Boolean(session.include[listName]);
    include.disabled = running;
    include.addEventListener("change", () => {
      setCurationInclude(session, listName, include.checked);
      renderCurationDialog();
    });
    fieldset.appendChild(curationEl("label", { className: "curation-include", attrs: { for: includeId } }, [
      include,
      curationEl("span", {
        text: isEvidence
          ? " Include evidence (rationale, cited PMIDs, evidence cards) in this edit"
          : " Include therapeutic precedent in this edit",
      }),
    ]));
  }

  const list = session.lists[listName];
  fieldset.appendChild(curationEl("p", { className: "subtle", text: `${list.length} / ${CURATION_MAX_PMIDS} PMIDs` }));
  const rows = curationEl("ol", { className: "curation-pmid-rows" });
  if (!list.length) {
    rows.appendChild(curationEl("li", {
      className: "subtle",
      text: isEvidence ? "No evidence PMIDs yet." : "No precedent PMIDs (saving an empty list clears the precedent).",
    }));
  }
  list.forEach((pmid, index) => {
    const info = session.info.get(pmid) || {};
    const row = curationEl("li", { className: "curation-pmid-row", dataset: { pmid } });
    const pill = makePubMedLink(pmid, info.abstract);
    if (info.title && pill.setAttribute) pill.setAttribute("title", info.title);
    row.appendChild(pill);
    if (info.title) row.appendChild(curationEl("span", { className: "curation-pmid-title", text: info.title }));
    const reason = session.invalid.get(pmid);
    if (reason) {
      row.classList.add("invalid");
      row.appendChild(curationEl("span", {
        className: "curation-error curation-pmid-reason",
        text: reason,
        dataset: { curation: "invalid-reason" },
      }));
    }
    const controls = curationEl("span", { className: "curation-pmid-controls" });
    controls.appendChild(curationButton("↑", () => { moveCurationPmid(session, listName, pmid, -1); renderCurationDialog(); }, {
      className: "icon-button small", action: "move-up", label: `Move PMID ${pmid} up`, disabled: running || index === 0,
    }));
    controls.appendChild(curationButton("↓", () => { moveCurationPmid(session, listName, pmid, 1); renderCurationDialog(); }, {
      className: "icon-button small", action: "move-down", label: `Move PMID ${pmid} down`,
      disabled: running || index === list.length - 1,
    }));
    controls.appendChild(curationButton("Remove", () => { removeCurationPmid(session, listName, pmid); renderCurationDialog(); }, {
      className: "text-button danger-link", action: "remove-pmid", label: `Remove PMID ${pmid}`, disabled: running,
    }));
    row.appendChild(controls);
    rows.appendChild(row);
  });
  fieldset.appendChild(rows);

  const inputId = `curation-add-${listName}`;
  const errorId = `curation-add-${listName}-error`;
  const input = curationEl("input", {
    id: inputId,
    attrs: { inputmode: "numeric", autocomplete: "off", placeholder: "e.g. 12345678", "aria-describedby": errorId },
    dataset: { curation: `${listName}-input` },
  });
  input.disabled = running;
  const error = curationEl("p", {
    id: errorId,
    className: "curation-error",
    text: session.inputErrors[listName] || "",
    attrs: { role: "alert" },
    dataset: { curation: `${listName}-error` },
  });
  const add = () => {
    const result = addCurationPmids(session, listName, input.value);
    session.inputErrors[listName] = result.error;
    renderCurationDialog();
    const again = curationById("curation-body").querySelector(`[data-curation='${listName}-input']`);
    if (again) {
      if (result.error) again.value = input.value;
      if (again.focus) again.focus();
    }
  };
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      add();
    }
  });
  const addRow = curationEl("div", { className: "curation-add-row" }, [
    curationEl("label", { attrs: { for: inputId }, text: isEvidence ? "Add evidence PMID" : "Add precedent PMID" }),
    input,
    curationButton("Add", add, { action: `${listName}-add`, disabled: running }),
  ]);
  fieldset.appendChild(addRow);
  fieldset.appendChild(error);
  if (!session.include[listName] && session.subject.type === "gene") fieldset.classList.add("excluded");
  return fieldset;
}

function curationField(labelText, control, { id, hint } = {}) {
  control.id = id;
  const wrapper = curationEl("div", { className: "feedback-field curation-field" }, [
    curationEl("label", { attrs: { for: id }, text: labelText }),
    control,
  ]);
  if (hint) wrapper.appendChild(hint);
  return wrapper;
}

function curationTextarea(value, onInput, { rows = 3, dataset } = {}) {
  const textarea = curationEl("textarea", { attrs: { rows: String(rows) }, dataset });
  textarea.value = value || "";
  textarea.addEventListener("input", () => onInput(textarea.value));
  return textarea;
}

function curationQuoteWarning(quote, abstract) {
  const warning = curationEl("p", { className: "curation-warning", dataset: { curation: "quote-warning" } });
  const update = (value) => {
    const ok = isVerbatimQuote(value, abstract);
    warning.textContent = ok ? "" : "This quote isn't a verbatim excerpt of the abstract. You can still save it.";
    curationShow(warning, !ok);
  };
  update(quote);
  return { warning, update };
}

function curationEvidenceTypeSelect(value, onChange, id) {
  const select = curationEl("select", { dataset: { curation: "evidence-type" } });
  CURATION_EVIDENCE_TYPES.forEach((type) => {
    const option = curationEl("option", { text: curationEvidenceTypeLabel(type) });
    option.value = type;
    if (type === value) option.selected = true;
    select.appendChild(option);
  });
  select.value = value;
  select.addEventListener("change", () => onChange(select.value));
  return curationField("Evidence type", select, { id });
}

function renderCurationReview(session) {
  const { draft, subject } = session;
  const isGene = subject.type === "gene";
  const container = curationEl("div", { className: "curation-review" });
  const idPrefix = `curation-${cssSafeIdForCuration(subject.key)}`;

  const { include } = session.submitted;
  const isPartner = subject.type === "fusion_partner";
  if (!isGene || include.evidence) {
    container.appendChild(curationField(
      isGene ? "Cancer association rationale" : isPartner ? "Partner-precedent interpretation" : "Fusion interpretation",
      curationTextarea(draft.rationale, (value) => { draft.rationale = value; }, { rows: 5, dataset: { curation: "rationale" } }),
      { id: `${idPrefix}-rationale` }
    ));
    if (isGene) container.appendChild(renderCurationCallSelect(draft, idPrefix));
    if (!isGene) {
      const checkbox = curationEl("input", { type: "checkbox", id: `${idPrefix}-well-supported`, dataset: { curation: "well-supported" } });
      checkbox.checked = Boolean(draft.wellSupported);
      checkbox.addEventListener("change", () => { draft.wellSupported = checkbox.checked; });
      container.appendChild(curationEl("label", { className: "curation-include", attrs: { for: checkbox.id } }, [
        checkbox, curationEl("span", { text: isPartner ? " Has fusion-partner precedent" : " Well supported" }),
      ]));
    }

    const cardsSection = curationEl("section", { className: "curation-review-section" }, [
      curationEl("h3", { text: `Evidence cards (${draft.cards.length})` }),
    ]);
    if (!draft.cards.length) cardsSection.appendChild(curationEl("p", { className: "subtle", text: "No evidence PMIDs." }));
    draft.cards.forEach((card, index) => {
      cardsSection.appendChild(renderCurationDraftCard(session, card, `${idPrefix}-card-${index}`));
    });
    container.appendChild(cardsSection);
    if (isGene) container.appendChild(renderCurationQuotes(session, idPrefix));
  }

  if (isGene && include.precedent) container.appendChild(renderCurationPrecedent(session, idPrefix));

  container.appendChild(curationField(
    "Note for history (optional)",
    curationTextarea(session.note, (value) => { session.note = value; }, { rows: 2, dataset: { curation: "note" } }),
    { id: `${idPrefix}-note` }
  ));
  return container;
}

// The cancer-associated call: prefilled with the model's suggestion (or the
// current curated call); "Keep the pipeline's call" saves no curated call.
// A select for the cancer-associated call: "" keeps the pipeline's call.
function curationCallSelect(call, onChange) {
  const select = curationEl("select", { dataset: { curation: "cancer-associated" } });
  [["", "Keep the pipeline's call"], ["true", "Yes — cancer-associated"], ["false", "No — not cancer-associated"]]
    .forEach(([value, text]) => {
      const option = curationEl("option", { text });
      option.value = value;
      select.appendChild(option);
    });
  select.value = typeof call === "boolean" ? String(call) : "";
  select.addEventListener("change", () => onChange(select.value === "" ? null : select.value === "true"));
  return select;
}

function curationCallText(call) {
  return typeof call === "boolean" ? (call ? "Yes" : "No") : "the pipeline's call";
}

// The call in an evidence review: starts at the current call; the
// re-evaluation's suggestion is applied only when the curator clicks it.
function renderCurationCallSelect(draft, idPrefix) {
  const select = curationCallSelect(draft.cancerAssociated, (call) => { draft.cancerAssociated = call; });
  let hint = null;
  if (typeof draft.suggestedCall === "boolean") {
    hint = curationEl("p", {
      className: "subtle",
      text: `Re-evaluation suggested: ${draft.suggestedCall ? "Yes" : "No"}. `,
      dataset: { curation: "suggested-call" },
    });
    if (draft.cancerAssociated !== draft.suggestedCall) {
      hint.appendChild(curationButton("Use suggested call", () => {
        draft.cancerAssociated = draft.suggestedCall;
        renderCurationDialog();
      }, { className: "text-button", action: "use-suggested-call" }));
    }
  }
  return curationField("Cancer-associated call", select, { id: `${idPrefix}-cancer-associated`, hint });
}

function cssSafeIdForCuration(value) {
  return String(value || "").replace(/[^a-zA-Z0-9_-]/g, "-");
}

function renderCurationDraftCard(session, card, idPrefix) {
  const item = curationEl("article", { className: "evidence-card curation-draft-card", dataset: { pmid: card.pmid } });
  const topline = curationEl("div", { className: "evidence-card-topline" }, [makePubMedLink(card.pmid, card.abstract)]);
  item.appendChild(topline);
  item.appendChild(curationEl("h5", { text: card.title || "Untitled PubMed record" }));
  item.appendChild(curationEl("p", { className: "evidence-card-meta", text: card.journal || "Journal unavailable" }));
  const reason = session.invalid.get(card.pmid);
  if (reason) item.appendChild(curationEl("p", { className: "curation-error", text: `PMID ${card.pmid}: ${reason}`, dataset: { curation: "invalid-reason" } }));
  item.appendChild(curationField(
    "Summary",
    curationTextarea(card.selected_reason, (value) => { card.selected_reason = value; }, { rows: 3, dataset: { curation: "card-summary" } }),
    { id: `${idPrefix}-summary` }
  ));
  const quoteCheck = curationQuoteWarning(card.quote, card.abstract);
  item.appendChild(curationField(
    "Quote",
    curationTextarea(card.quote, (value) => { card.quote = value; quoteCheck.update(value); }, { rows: 3, dataset: { curation: "card-quote" } }),
    { id: `${idPrefix}-quote`, hint: quoteCheck.warning }
  ));
  item.appendChild(curationEvidenceTypeSelect(card.evidence_type, (value) => { card.evidence_type = value; }, `${idPrefix}-type`));
  if (card.abstract) {
    const details = curationEl("details", { className: "curation-abstract" }, [
      curationEl("summary", { text: "Abstract" }),
      curationEl("p", { text: card.abstract }),
    ]);
    item.appendChild(details);
  }
  return item;
}

function renderCurationQuotes(session, idPrefix) {
  const { draft } = session;
  const section = curationEl("section", { className: "curation-review-section", dataset: { curation: "quotes" } }, [
    curationEl("h3", { text: `Supporting quotes (${draft.quotes.length})` }),
  ]);
  const abstractByPmid = new Map(draft.cards.map((card) => [card.pmid, card.abstract]));
  draft.quotes.forEach((quote, index) => {
    const row = curationEl("div", { className: "curation-quote-row", dataset: { curation: "quote-row" } });
    const select = curationEl("select", { dataset: { curation: "quote-pmid" } });
    const evidence = session.submitted.lists.evidence;
    const pmids = evidence.includes(quote.pmid) || !quote.pmid ? evidence : [quote.pmid, ...evidence];
    pmids.forEach((pmid) => {
      const option = curationEl("option", { text: `PMID ${pmid}` });
      option.value = pmid;
      if (pmid === quote.pmid) option.selected = true;
      select.appendChild(option);
    });
    select.value = quote.pmid;
    const quoteCheck = curationQuoteWarning(quote.quote, abstractByPmid.get(quote.pmid));
    select.addEventListener("change", () => {
      quote.pmid = select.value;
      renderCurationDialog();
    });
    row.appendChild(curationField("Source PMID", select, { id: `${idPrefix}-quote-${index}-pmid` }));
    row.appendChild(curationField(
      "Quote",
      curationTextarea(quote.quote, (value) => { quote.quote = value; quoteCheck.update(value); }, { rows: 2, dataset: { curation: "quote-text" } }),
      { id: `${idPrefix}-quote-${index}-text`, hint: quoteCheck.warning }
    ));
    const remove = curationButton("Remove quote", () => {
      draft.quotes.splice(index, 1);
      renderCurationDialog();
    }, { className: "text-button danger-link", action: "remove-quote", label: `Remove supporting quote ${index + 1}` });
    remove.id = `${idPrefix}-quote-${index}-remove`;
    row.appendChild(remove);
    section.appendChild(row);
  });
  section.appendChild(curationButton("Add quote", () => {
    draft.quotes.push({ pmid: session.submitted.lists.evidence[0] || "", quote: "" });
    renderCurationDialog();
  }, { action: "add-quote", disabled: !session.submitted.lists.evidence.length }));
  return section;
}

function renderCurationPrecedent(session, idPrefix) {
  const precedent = session.draft.precedent;
  const section = curationEl("section", { className: "curation-review-section", dataset: { curation: "precedent" } }, [
    curationEl("h3", { text: "High-confidence therapeutic precedent" }),
  ]);
  if (!precedent.items.length) {
    section.appendChild(curationEl("p", {
      className: "subtle",
      text: "No precedent PMIDs: saving clears the therapeutic precedent for this gene.",
    }));
    return section;
  }
  section.appendChild(curationField(
    "Precedent summary",
    curationTextarea(precedent.summary, (value) => { precedent.summary = value; }, { rows: 3, dataset: { curation: "precedent-summary" } }),
    { id: `${idPrefix}-precedent-summary` }
  ));
  precedent.items.forEach((item, index) => {
    const card = curationEl("article", { className: "evidence-card curation-draft-card", dataset: { pmid: item.pmid } }, [
      curationEl("div", { className: "evidence-card-topline" }, [makePubMedLink(item.pmid, item.abstract)]),
      curationEl("h5", { text: item.title || "Untitled PubMed record" }),
    ]);
    const quoteCheck = curationQuoteWarning(item.quote, item.abstract);
    card.appendChild(curationField(
      "Quote",
      curationTextarea(item.quote, (value) => { item.quote = value; quoteCheck.update(value); }, { rows: 2, dataset: { curation: "precedent-quote" } }),
      { id: `${idPrefix}-precedent-${index}-quote`, hint: quoteCheck.warning }
    ));
    const therapies = curationEl("input", { dataset: { curation: "precedent-therapies" }, attrs: { placeholder: "e.g. crizotinib, alectinib" } });
    therapies.value = item.therapies;
    therapies.addEventListener("input", () => { item.therapies = therapies.value; });
    card.appendChild(curationField("Therapies (comma-separated)", therapies, { id: `${idPrefix}-precedent-${index}-therapies` }));
    card.appendChild(curationEvidenceTypeSelect(item.evidence_type, (value) => { item.evidence_type = value; }, `${idPrefix}-precedent-${index}-type`));
    section.appendChild(card);
  });
  return section;
}

// ---------------------------------------------------------------------------
// Auxiliary modal (history, revert confirmation)
// ---------------------------------------------------------------------------

function openCurationAuxModal(titleText, body, buttons) {
  curationById("curation-aux-title").textContent = titleText;
  curationById("curation-aux-body").replaceChildren(body);
  curationById("curation-aux-footer").replaceChildren(...buttons);
  if (curationById("curation-aux-modal").classList.contains("hidden")) {
    curationState.auxReturnFocus = document.activeElement || null;
  }
  curationShow(curationById("curation-aux-modal"), true);
  syncCurationModalInert();
  const first = buttons[0];
  if (first && first.focus) first.focus();
}

function closeCurationAuxModal({ force = false } = {}) {
  if (curationState.busy && !force) return;
  if (curationById("curation-aux-modal")?.classList.contains("hidden")) return;
  curationShow(curationById("curation-aux-modal"), false);
  syncCurationModalInert();
  const target = curationState.auxReturnFocus;
  curationState.auxReturnFocus = null;
  curationRestoreFocus(target, target && target.dataset ? target.dataset.curationSubject : null);
}

function bindCurationEvents() {
  const close = curationById("close-curation");
  if (close) close.addEventListener("click", () => closeCurationDialog());
  const closeAux = curationById("close-curation-aux");
  if (closeAux) closeAux.addEventListener("click", () => closeCurationAuxModal());
  document.addEventListener("keydown", (event) => {
    if (event.key === "Tab") {
      trapCurationFocus(event);
      return;
    }
    if (event.key !== "Escape") return;
    const aux = curationById("curation-aux-modal");
    if (aux && !aux.classList.contains("hidden")) {
      closeCurationAuxModal();
      return;
    }
    const modal = curationById("curation-modal");
    if (modal && !modal.classList.contains("hidden")) closeCurationDialog();
  });
}
