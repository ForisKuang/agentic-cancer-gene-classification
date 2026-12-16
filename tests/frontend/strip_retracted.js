// Runs app.js's withoutRetractedPapers() on { annotation, retracted } from stdin and
// prints the result. Used by tests/test_frontend_oncotagger_ui.py.
"use strict";

const { loadCurationApp } = require("./curation_harness");

const { annotation, retracted } = JSON.parse(require("fs").readFileSync(0, "utf8"));
const app = loadCurationApp();
console.log(JSON.stringify(app.withoutRetractedPapers(annotation, new Set(retracted))));
