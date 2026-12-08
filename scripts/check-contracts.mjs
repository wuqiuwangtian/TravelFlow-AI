import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync, readdirSync, existsSync } from "node:fs";
import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const args = process.argv.slice(2);
assert(args.length === 0 || (args.length === 2 && args[0] === "--baseline"), "Usage: check-contracts.mjs [--baseline FULL_COMMIT_SHA]");
const baseline = args[1] ?? process.env.CONTRACT_BASE_SHA;
if (baseline) assert.match(baseline, /^[a-f0-9]{40}$/, "Contract baseline must be a full commit SHA");
if (process.env.GITHUB_ACTIONS === "true") assert(baseline, "CI must supply CONTRACT_BASE_SHA");
const bundle = path.join(root, "contracts/ledger-v1");
const manifest = JSON.parse(readFileSync(path.join(bundle, "manifest.json"), "utf8"));
assert.equal(manifest.contract_id, "travelflow.ledger-projection");
assert.equal(manifest.contract_version, "0.1.0");
assert.equal(manifest.status, "experimental");
assert.deepEqual(Object.keys(manifest.files).sort(), ["SPEC.md", "ledger-vectors.json"]);
for (const [name, expected] of Object.entries(manifest.files)) {
  const actual = createHash("sha256").update(readFileSync(path.join(bundle, name))).digest("hex");
  assert.equal(actual, expected, `Contract drift: ${name}; publish a new version instead of overwriting`);
}
const corpus = JSON.parse(readFileSync(path.join(bundle, "ledger-vectors.json"), "utf8"));
assert.equal(corpus.schema_version, manifest.fixture_schema_version);
assert.equal(corpus.cases.length, 14);
console.log("Ledger contract 0.1.0 manifest and fixture checks passed.");

const expectedExpenseFiles = [
  "SPEC.md",
  "canonical-digests.json",
  "desktop-assertions.json",
  "normative-vectors.json",
  "result-mapping.json",
];

const sortUtf16 = (val) => {
  if (Array.isArray(val)) return val.map(sortUtf16);
  if (val && typeof val === "object") {
    const outObj = {};
    for (const key of Object.keys(val).sort()) outObj[key] = sortUtf16(val[key]);
    return outObj;
  }
  return val;
};

function verifyExpenseBundle(relDir, expectedMeta) {
  const dir = path.join(root, relDir);
  assert(existsSync(dir), `Registered contract directory missing: ${relDir}`);
  const manifestPath = path.join(dir, "manifest.json");
  assert(existsSync(manifestPath), `Contract missing manifest.json: ${relDir}`);
  const manifestObj = JSON.parse(readFileSync(manifestPath, "utf8"));
  assert.equal(manifestObj.contract_id, expectedMeta.contract_id);
  assert.equal(manifestObj.contract_version, expectedMeta.contract_version);
  assert.equal(manifestObj.status, expectedMeta.status);
  assert.equal(manifestObj.shared_contract_version, expectedMeta.shared_contract_version);
  assert.deepEqual(
    Object.keys(manifestObj.files).sort(),
    expectedExpenseFiles,
    `Contract manifest file list mismatch: ${relDir}`,
  );
  const actualEntries = readdirSync(dir, { withFileTypes: true }).map((entry) => {
    assert(!entry.isSymbolicLink(), `Contract cannot contain symlink: ${relDir}/${entry.name}`);
    assert(!entry.isDirectory(), `Contract cannot contain unexpected subdir: ${relDir}/${entry.name}`);
    return entry.name;
  }).sort();
  assert.deepEqual(
    actualEntries,
    [...expectedExpenseFiles, "manifest.json"].sort(),
    `Contract directory file set mismatch: ${relDir}`,
  );
  for (const [name, expectedSha] of Object.entries(manifestObj.files)) {
    const filePath = path.join(dir, name);
    assert(existsSync(filePath), `Contract missing file: ${relDir}/${name}`);
    const actualSha = createHash("sha256").update(readFileSync(filePath)).digest("hex");
    assert.equal(actualSha, expectedSha, `Contract digest mismatch: ${relDir}/${name}`);
  }

  const normative = JSON.parse(readFileSync(path.join(dir, "normative-vectors.json"), "utf8"));
  const desktopAssertions = JSON.parse(readFileSync(path.join(dir, "desktop-assertions.json"), "utf8"));
  const mapping = JSON.parse(readFileSync(path.join(dir, "result-mapping.json"), "utf8"));
  const canonicalDigests = JSON.parse(readFileSync(path.join(dir, "canonical-digests.json"), "utf8"));
  assert.equal(normative.contract_id, manifestObj.contract_id);
  assert.equal(normative.contract_version, manifestObj.contract_version);
  assert.equal(desktopAssertions.contract_id, manifestObj.contract_id);
  assert.equal(desktopAssertions.contract_version, manifestObj.contract_version);
  assert.equal(mapping.contract_id, manifestObj.contract_id);
  assert.equal(mapping.contract_version, manifestObj.contract_version);
  assert.equal(canonicalDigests.contract_id, manifestObj.contract_id);
  assert.equal(canonicalDigests.contract_version, manifestObj.contract_version);
  assert.equal(mapping.confirmation_rule.minimal_receipt_sufficient_for_intent_confirmation, false);

  for (const [outcomeName, entry] of Object.entries(mapping.outcomes)) {
    assert("desktop" in entry && "mobile_host" in entry && "mobile_android" in entry, `Outcome missing separated runtime columns: ${outcomeName}`);
  }
  assert.equal(mapping.outcomes.rejected_unauthorized.mobile_host.wrong_target_error, "denied");
  for (const code of ["category", "budget_link"]) {
    assert(mapping.outcomes.rejected_invalid_input.mobile_host.errors.includes(code));
    assert(!mapping.outcomes.rejected_invalid_input.mobile_android.errors.includes(code));
  }
  assert.equal(mapping.outcomes.rejected_unauthorized.mobile_android.wrong_target_error, "scope_mismatch");
  assert.equal(mapping.outcomes.rejected_unauthorized.mobile_android.unauthorized_lookup_error, "denied");
  assert.equal(mapping.outcomes.lookup_unknown_busy.mobile_host.state, "unknown");
  assert.equal(mapping.outcomes.lookup_unknown_busy.mobile_android.state, "pending_busy");
  assert.equal(mapping.outcomes.rejected_unsupported_capability.mobile_android.error, "unsupported_capability");
  assert.equal(mapping.outcomes.rejected_unsupported_capability.mobile_host.observed_9dec892.non_null_paid_on, "committed");
  assert.equal(mapping.outcomes.rejected_unsupported_capability.mobile_host.observed_9dec892.non_null_day, "baseline_conflict");
  assert.equal(mapping.outcomes.rejected_unsupported_capability.mobile_host.observed_9dec892.unsupported_currency_usd, "currency");
  assert.equal(mapping.outcomes.lookup_committed.mobile_host.includes_intent_sha256, false);
  assert.equal(mapping.outcomes.lookup_committed.mobile_android.includes_intent_sha256, false);
  for (const platform of ["mobile_host", "mobile_android"]) {
    for (const [name, replayed] of [["committed_changed", false], ["replayed_committed", true]]) {
      const observed = mapping.outcomes[name][platform];
      assert.equal(observed.kind, "committed");
      assert.equal(observed.replayed, replayed);
    }
  }

  const computedDigests = new Map();
  for (const item of canonicalDigests.cases) {
    const wrapped = {
      canonical_profile: canonicalDigests.canonical_profile,
      channel: item.channel,
      intent: sortUtf16(JSON.parse(item.raw_json)),
    };
    const encoded = Buffer.from(JSON.stringify(wrapped), "utf8");
    assert(encoded.length <= 65536, `Canonical bytes exceed 65536 for ${item.id}`);
    const actualSha = createHash("sha256").update(encoded).digest("hex");
    assert.equal(encoded.toString("utf8"), item.canonical_json, `Canonical JSON mismatch for ${item.id}`);
    assert.equal(encoded.toString("hex"), item.canonical_utf8_hex, `Canonical UTF-8 hex mismatch for ${item.id}`);
    assert.equal(actualSha, item.sha256, `Canonical SHA-256 mismatch for ${item.id}`);
    computedDigests.set(item.id, actualSha);
  }
  for (const rel of canonicalDigests.relations) {
    const unique = new Set(rel.ids.map((id) => computedDigests.get(id)));
    if (rel.relation === "same") {
      assert.equal(unique.size, 1, `Expected same canonical digest for ${rel.ids.join(",")}`);
    } else {
      assert.equal(unique.size, rel.ids.length, `Expected distinct canonical digests for ${rel.ids.join(",")}`);
    }
  }

  const normativeIds = normative.scenarios.map((sc) => sc.id).sort();
  assert.deepEqual(Object.keys(desktopAssertions.scenarios).sort(), normativeIds, "Desktop assertions scenario IDs mismatch");
  for (const sc of normative.scenarios) {
    const deskSteps = desktopAssertions.scenarios[sc.id];
    assert.deepEqual(Object.keys(deskSteps).sort(), sc.steps.map((st) => st.name).sort(), `Desktop assertions step mismatch in ${sc.id}`);
    for (const st of sc.steps) {
      assert(st.expected.business_outcome in mapping.outcomes, `Unmapped business_outcome in ${sc.id}/${st.name}: ${st.expected.business_outcome}`);
      assert(!("desktop_raw" in st.expected), `Normative vector must not embed desktop_raw in ${sc.id}/${st.name}`);
    }
  }
  console.log(`${expectedMeta.label} ${manifestObj.contract_version} manifest, canonical digests, and bundle checks passed.`);
  return { manifest: manifestObj, normative, desktopAssertions, mapping, canonicalDigests };
}

const candidateBundle = verifyExpenseBundle("contracts/expense-create-candidate", {
  label: "Expense-create candidate",
  contract_id: "travelflow.expense-create-candidate",
  contract_version: "0.1.0-candidate.2",
  status: "candidate",
  shared_contract_version: null,
});

const formalBundle = verifyExpenseBundle("contracts/expense-create-v0.1.0", {
  label: "Expense-create formal contract",
  contract_id: "travelflow.expense-create",
  contract_version: "0.1.0",
  status: "frozen",
  shared_contract_version: "0.1.0",
});

assert.equal(formalBundle.manifest.source_candidate_commit, "94ec1fb");
assert.equal(formalBundle.manifest.mobile_review_commit, "8ba3365");
assert.deepEqual(formalBundle.normative.defaults, candidateBundle.normative.defaults, "Formal 0.1.0 defaults drift from candidate 2");
assert.deepEqual(formalBundle.normative.scenarios, candidateBundle.normative.scenarios, "Formal 0.1.0 36-step normative scenarios drift from candidate 2");
assert.deepEqual(formalBundle.canonicalDigests.wrapper_schema, candidateBundle.canonicalDigests.wrapper_schema, "Formal 0.1.0 canonical wrapper_schema drifts from candidate 2");
assert.deepEqual(formalBundle.canonicalDigests.cases, candidateBundle.canonicalDigests.cases, "Formal 0.1.0 canonical digest cases drift from candidate 2");
assert.deepEqual(formalBundle.canonicalDigests.relations, candidateBundle.canonicalDigests.relations, "Formal 0.1.0 canonical digest relations drift from candidate 2");
assert.deepEqual(formalBundle.desktopAssertions.scenarios, candidateBundle.desktopAssertions.scenarios, "Formal 0.1.0 desktop assertions drift from candidate 2");
assert.deepEqual(formalBundle.mapping.confirmation_rule, candidateBundle.mapping.confirmation_rule, "Formal 0.1.0 confirmation_rule drifts from candidate 2");
assert.deepEqual(formalBundle.mapping.outcomes, candidateBundle.mapping.outcomes, "Formal 0.1.0 result-mapping outcomes drift from candidate 2");
console.log("Formal expense-create 0.1.0 parity with 0.1.0-candidate.2 verified.");

for (const [folder, version] of [
  ["expense-patch-candidate", "0.1.0-candidate.1"],
  ["expense-patch-candidate.2", "0.1.0-candidate.2"],
]) {
  const patchDir = path.join(root, "contracts", folder);
  const expectedPatchFiles = [
    "SPEC.md",
    "canonical-digests.json",
    "normative-vectors.json",
    "result-mapping.json",
  ];
  assert(existsSync(patchDir), `Registered contract directory missing: contracts/${folder}`);
  const patchManifest = JSON.parse(readFileSync(path.join(patchDir, "manifest.json"), "utf8"));
  assert.equal(patchManifest.contract_id, "travelflow.expense-patch-candidate");
  assert.equal(patchManifest.contract_version, version);
  assert.equal(patchManifest.status, "candidate");
  assert.equal(patchManifest.shared_contract_version, null);
  assert.deepEqual(Object.keys(patchManifest.files).sort(), expectedPatchFiles);
  const actualPatchEntries = readdirSync(patchDir, { withFileTypes: true }).map((entry) => {
    assert(!entry.isSymbolicLink(), `Contract cannot contain symlink: contracts/${folder}/${entry.name}`);
    assert(!entry.isDirectory(), `Contract cannot contain unexpected subdir: contracts/${folder}/${entry.name}`);
    return entry.name;
  }).sort();
  assert.deepEqual(actualPatchEntries, [...expectedPatchFiles, "manifest.json"].sort());
  for (const [name, expectedSha] of Object.entries(patchManifest.files)) {
    const actualSha = createHash("sha256").update(readFileSync(path.join(patchDir, name))).digest("hex");
    assert.equal(actualSha, expectedSha, `Contract digest mismatch: contracts/${folder}/${name}`);
  }
  const patchDigests = JSON.parse(readFileSync(path.join(patchDir, "canonical-digests.json"), "utf8"));
  const patchNormative = JSON.parse(readFileSync(path.join(patchDir, "normative-vectors.json"), "utf8"));
  const patchMapping = JSON.parse(readFileSync(path.join(patchDir, "result-mapping.json"), "utf8"));
  const patchComputed = new Map();
  for (const item of patchDigests.cases) {
    const wrapped = {
      canonical_profile: patchDigests.canonical_profile,
      channel: item.channel,
      intent: sortUtf16(JSON.parse(item.raw_json)),
    };
    const encoded = Buffer.from(JSON.stringify(wrapped), "utf8");
    const actualSha = createHash("sha256").update(encoded).digest("hex");
    assert.equal(encoded.toString("utf8"), item.canonical_json, `Patch canonical JSON mismatch: ${item.id}`);
    assert.equal(encoded.toString("hex"), item.canonical_utf8_hex, `Patch canonical hex mismatch: ${item.id}`);
    assert.equal(actualSha, item.sha256, `Patch canonical SHA-256 mismatch: ${item.id}`);
    patchComputed.set(item.id, actualSha);
  }
  for (const rel of patchDigests.relations) {
    const unique = new Set(rel.ids.map((id) => patchComputed.get(id)));
    if (rel.relation === "same") assert.equal(unique.size, 1);
    else assert.equal(unique.size, rel.ids.length);
  }
  for (const sc of patchNormative.scenarios) {
    for (const st of sc.steps) {
      assert(st.expected.business_outcome in patchMapping.outcomes, `Unmapped patch outcome: ${sc.id}/${st.name}`);
    }
  }
  console.log(`Expense-patch candidate ${version} manifest, canonical digests, and bundle checks passed.`);
}

{
  const snapDir = path.join(root, "contracts", "expense-snapshot-candidate");
  const expectedSnapFiles = [
    "SPEC.md",
    "canonical-digests.json",
    "normative-vectors.json",
    "result-mapping.json",
  ];
  assert(existsSync(snapDir), "Registered contract directory missing: contracts/expense-snapshot-candidate");
  const snapManifest = JSON.parse(readFileSync(path.join(snapDir, "manifest.json"), "utf8"));
  assert.equal(snapManifest.contract_id, "travelflow.expense-snapshot-candidate");
  assert.equal(snapManifest.contract_version, "0.1.0-candidate.1");
  assert.equal(snapManifest.status, "candidate");
  assert.equal(snapManifest.shared_contract_version, null);
  assert.deepEqual(Object.keys(snapManifest.files).sort(), expectedSnapFiles);
  const actualSnapEntries = readdirSync(snapDir, { withFileTypes: true }).map((entry) => {
    assert(!entry.isSymbolicLink(), `Contract cannot contain symlink: contracts/expense-snapshot-candidate/${entry.name}`);
    assert(!entry.isDirectory(), `Contract cannot contain unexpected subdir: contracts/expense-snapshot-candidate/${entry.name}`);
    return entry.name;
  }).sort();
  assert.deepEqual(actualSnapEntries, [...expectedSnapFiles, "manifest.json"].sort());
  for (const [name, expectedSha] of Object.entries(snapManifest.files)) {
    const actualSha = createHash("sha256").update(readFileSync(path.join(snapDir, name))).digest("hex");
    assert.equal(actualSha, expectedSha, `Contract digest mismatch: contracts/expense-snapshot-candidate/${name}`);
  }
  const snapDigests = JSON.parse(readFileSync(path.join(snapDir, "canonical-digests.json"), "utf8"));
  const snapNormative = JSON.parse(readFileSync(path.join(snapDir, "normative-vectors.json"), "utf8"));
  const snapMapping = JSON.parse(readFileSync(path.join(snapDir, "result-mapping.json"), "utf8"));
  assert.equal(snapDigests.contract_id, snapManifest.contract_id);
  assert.equal(snapNormative.contract_id, snapManifest.contract_id);
  assert.equal(snapMapping.contract_id, snapManifest.contract_id);
  const snapComputed = new Map();
  for (const item of snapDigests.cases) {
    const wrapped = {
      canonical_profile: snapDigests.canonical_profile,
      channel: item.channel,
      intent: sortUtf16(JSON.parse(item.raw_json)),
    };
    const encoded = Buffer.from(JSON.stringify(wrapped), "utf8");
    const actualSha = createHash("sha256").update(encoded).digest("hex");
    assert.equal(encoded.toString("utf8"), item.canonical_json, `Snapshot canonical JSON mismatch: ${item.id}`);
    assert.equal(encoded.toString("hex"), item.canonical_utf8_hex, `Snapshot canonical hex mismatch: ${item.id}`);
    assert.equal(actualSha, item.sha256, `Snapshot canonical SHA-256 mismatch: ${item.id}`);
    snapComputed.set(item.id, actualSha);
  }
  for (const rel of snapDigests.relations) {
    const unique = new Set(rel.ids.map((id) => snapComputed.get(id)));
    if (rel.relation === "same") assert.equal(unique.size, 1);
    else assert.equal(unique.size, rel.ids.length);
  }
  assert.equal(snapMapping.outcomes.rejected_snapshot_unauthorized.http_status, 403);
  assert.equal(snapMapping.outcomes.rejected_snapshot_unauthorized.desktop.error, "unauthorized");
  assert(snapNormative.scenarios.length >= 9);
  for (const sc of snapNormative.scenarios) {
    assert(sc.expected.business_outcome in snapMapping.outcomes, `Unmapped snapshot outcome: ${sc.id}`);
    const resp = sc.expected.response;
    if (resp.ok === true) {
      assert.equal(resp.access_mode, "read_only", `Snapshot must stay read_only: ${sc.id}`);
      const snap = resp.snapshot;
      assert(Number.isSafeInteger(snap.revision_seq), `Unsafe revision_seq in ${sc.id}`);
      for (const [k, v] of Object.entries(snap.ledger_summary)) {
        if (typeof v === "number") {
          assert(Number.isSafeInteger(v), `Unsafe integer in ledger_summary.${k} for ${sc.id}`);
        }
      }
      for (const exp of snap.expenses) {
        assert.equal(exp.mobile_editable, false, `Expense must stay non-editable: ${sc.id}/${exp.id}`);
        assert(Number.isSafeInteger(exp.amount_cents), `Unsafe amount_cents in ${sc.id}/${exp.id}`);
      }
      if (snap.coverage.excluded_adjustments.length > 0) {
        assert.equal(snap.ledger_summary.is_complete_trip_total, false, `Excluded adjustments cannot claim complete total: ${sc.id}`);
        for (const field of [
          "refunded_cents",
          "reimbursed_cents",
          "pending_refund_cents",
          "pending_reimbursement_cents",
          "net_expense_cents",
          "net_outlay_cents",
          "over_recovered_cents",
        ]) {
          assert.equal(snap.ledger_summary[field], null, `Excluded adjustments must null ${field}: ${sc.id}`);
        }
      }
    } else {
      assert.equal(resp.ok, false, `Invalid ok value in ${sc.id}`);
      assert(!("snapshot" in resp), `Rejected snapshot must not include snapshot payload: ${sc.id}`);
      assert.equal(
        resp.error,
        snapMapping.outcomes[sc.expected.business_outcome].desktop.error,
        `Rejected error code mismatch in ${sc.id}`,
      );
    }
  }
  console.log("Expense-snapshot candidate 0.1.0-candidate.1 manifest, canonical digests, and bundle checks passed.");
}

{
  const itinDir = path.join(root, "contracts", "itinerary-day-snapshot-candidate");
  const expectedItinFiles = [
    "SPEC.md",
    "canonical-digests.json",
    "normative-vectors.json",
    "result-mapping.json",
  ];
  assert(existsSync(itinDir), "Registered contract directory missing: contracts/itinerary-day-snapshot-candidate");
  const itinManifest = JSON.parse(readFileSync(path.join(itinDir, "manifest.json"), "utf8"));
  assert.equal(itinManifest.contract_id, "travelflow.itinerary-day-snapshot-candidate");
  assert.equal(itinManifest.contract_version, "0.1.0-candidate.1");
  assert.equal(itinManifest.status, "candidate");
  assert.equal(itinManifest.shared_contract_version, null);
  assert.deepEqual(Object.keys(itinManifest.files).sort(), expectedItinFiles);
  const actualItinEntries = readdirSync(itinDir, { withFileTypes: true }).map((entry) => {
    assert(!entry.isSymbolicLink(), `Contract cannot contain symlink: contracts/itinerary-day-snapshot-candidate/${entry.name}`);
    assert(!entry.isDirectory(), `Contract cannot contain unexpected subdir: contracts/itinerary-day-snapshot-candidate/${entry.name}`);
    return entry.name;
  }).sort();
  assert.deepEqual(actualItinEntries, [...expectedItinFiles, "manifest.json"].sort());
  for (const [name, expectedSha] of Object.entries(itinManifest.files)) {
    const actualSha = createHash("sha256").update(readFileSync(path.join(itinDir, name))).digest("hex");
    assert.equal(actualSha, expectedSha, `Contract digest mismatch: contracts/itinerary-day-snapshot-candidate/${name}`);
  }
  const itinDigests = JSON.parse(readFileSync(path.join(itinDir, "canonical-digests.json"), "utf8"));
  const itinNormative = JSON.parse(readFileSync(path.join(itinDir, "normative-vectors.json"), "utf8"));
  const itinMapping = JSON.parse(readFileSync(path.join(itinDir, "result-mapping.json"), "utf8"));
  assert.equal(itinDigests.contract_id, itinManifest.contract_id);
  assert.equal(itinNormative.contract_id, itinManifest.contract_id);
  assert.equal(itinMapping.contract_id, itinManifest.contract_id);
  const itinComputed = new Map();
  for (const item of itinDigests.cases) {
    const wrapped = {
      canonical_profile: itinDigests.canonical_profile,
      channel: item.channel,
      intent: sortUtf16(JSON.parse(item.raw_json)),
    };
    const encoded = Buffer.from(JSON.stringify(wrapped), "utf8");
    const actualSha = createHash("sha256").update(encoded).digest("hex");
    assert.equal(encoded.toString("utf8"), item.canonical_json, `Itinerary canonical JSON mismatch: ${item.id}`);
    assert.equal(encoded.toString("hex"), item.canonical_utf8_hex, `Itinerary canonical hex mismatch: ${item.id}`);
    assert.equal(actualSha, item.sha256, `Itinerary canonical SHA-256 mismatch: ${item.id}`);
    itinComputed.set(item.id, actualSha);
  }
  for (const rel of itinDigests.relations) {
    const unique = new Set(rel.ids.map((id) => itinComputed.get(id)));
    if (rel.relation === "same") assert.equal(unique.size, 1);
    else assert.equal(unique.size, rel.ids.length);
  }
  assert.equal(itinMapping.outcomes.rejected_itinerary_unauthorized.http_status, 403);
  assert.equal(itinMapping.outcomes.rejected_itinerary_unauthorized.desktop.error, "unauthorized");
  assert(itinNormative.scenarios.length >= 7);
  for (const sc of itinNormative.scenarios) {
    assert(sc.expected.business_outcome in itinMapping.outcomes, `Unmapped itinerary outcome: ${sc.id}`);
    const resp = sc.expected.response;
    if (resp.ok === true) {
      assert.equal(resp.access_mode, "read_only", `Itinerary snapshot must stay read_only: ${sc.id}`);
      const snap = resp.snapshot;
      assert(Number.isSafeInteger(snap.revision_seq), `Unsafe revision_seq in ${sc.id}`);
      for (const [k, v] of Object.entries(snap.summary)) {
        assert(Number.isSafeInteger(v), `Unsafe summary.${k} in ${sc.id}`);
      }
      for (const d of snap.days) {
        assert(Number.isSafeInteger(d.day), `Unsafe day number in ${sc.id}`);
        assert(Number.isSafeInteger(d.activity_count), `Unsafe activity_count in ${sc.id}`);
        assert.equal(d.activity_count, d.activities.length, `Day activity_count mismatch in ${sc.id}`);
        if (snap.departure_date === null) {
          assert.equal(d.date, null, `Day date must stay null without departure_date: ${sc.id}/day-${d.day}`);
        }
        for (const act of d.activities) {
          assert.equal(act.mobile_editable, false, `Activity must stay non-editable: ${sc.id}/${act.id}`);
          assert(Number.isSafeInteger(act.start_day_offset), `Unsafe start_day_offset in ${sc.id}/${act.id}`);
          if (act.duration_minutes !== null) {
            assert(Number.isSafeInteger(act.duration_minutes), `Unsafe duration_minutes in ${sc.id}/${act.id}`);
          }
        }
      }
    } else {
      assert.equal(resp.ok, false, `Invalid ok value in ${sc.id}`);
      assert(!("snapshot" in resp), `Rejected itinerary snapshot must not include snapshot payload: ${sc.id}`);
      assert.equal(
        resp.error,
        itinMapping.outcomes[sc.expected.business_outcome].desktop.error,
        `Rejected error code mismatch in ${sc.id}`,
      );
    }
  }
  console.log("Itinerary-day-snapshot candidate 0.1.0-candidate.1 manifest, canonical digests, and bundle checks passed.");
}

{
  const scopeDir = path.join(root, "contracts", "exchange-scope-candidate");
  const expectedScopeFiles = [
    "SPEC.md",
    "canonical-digests.json",
    "normative-vectors.json",
    "result-mapping.json",
  ];
  assert(existsSync(scopeDir), "Registered contract directory missing: contracts/exchange-scope-candidate");
  const scopeManifest = JSON.parse(readFileSync(path.join(scopeDir, "manifest.json"), "utf8"));
  assert.equal(scopeManifest.contract_id, "travelflow.exchange-scope-candidate");
  assert.equal(scopeManifest.contract_version, "0.1.0-candidate.1");
  assert.equal(scopeManifest.status, "candidate");
  assert.equal(scopeManifest.shared_contract_version, null);
  assert.deepEqual(Object.keys(scopeManifest.files).sort(), expectedScopeFiles);
  const actualScopeEntries = readdirSync(scopeDir, { withFileTypes: true }).map((entry) => {
    assert(!entry.isSymbolicLink(), `Contract cannot contain symlink: contracts/exchange-scope-candidate/${entry.name}`);
    assert(!entry.isDirectory(), `Contract cannot contain unexpected subdir: contracts/exchange-scope-candidate/${entry.name}`);
    return entry.name;
  }).sort();
  assert.deepEqual(actualScopeEntries, [...expectedScopeFiles, "manifest.json"].sort());
  for (const [name, expectedSha] of Object.entries(scopeManifest.files)) {
    const actualSha = createHash("sha256").update(readFileSync(path.join(scopeDir, name))).digest("hex");
    assert.equal(actualSha, expectedSha, `Contract digest mismatch: contracts/exchange-scope-candidate/${name}`);
  }
  const scopeDigests = JSON.parse(readFileSync(path.join(scopeDir, "canonical-digests.json"), "utf8"));
  const scopeNormative = JSON.parse(readFileSync(path.join(scopeDir, "normative-vectors.json"), "utf8"));
  const scopeMapping = JSON.parse(readFileSync(path.join(scopeDir, "result-mapping.json"), "utf8"));
  assert.equal(scopeDigests.contract_id, scopeManifest.contract_id);
  assert.equal(scopeNormative.contract_id, scopeManifest.contract_id);
  assert.equal(scopeMapping.contract_id, scopeManifest.contract_id);
  const scopeComputed = new Map();
  for (const item of scopeDigests.cases) {
    const wrapped = {
      canonical_profile: scopeDigests.canonical_profile,
      channel: item.channel,
      intent: sortUtf16(JSON.parse(item.raw_json)),
    };
    const encoded = Buffer.from(JSON.stringify(wrapped), "utf8");
    const actualSha = createHash("sha256").update(encoded).digest("hex");
    assert.equal(encoded.toString("utf8"), item.canonical_json, `Exchange-scope canonical JSON mismatch: ${item.id}`);
    assert.equal(encoded.toString("hex"), item.canonical_utf8_hex, `Exchange-scope canonical hex mismatch: ${item.id}`);
    assert.equal(actualSha, item.sha256, `Exchange-scope canonical SHA-256 mismatch: ${item.id}`);
    scopeComputed.set(item.id, actualSha);
  }
  for (const rel of scopeDigests.relations) {
    const unique = new Set(rel.ids.map((id) => scopeComputed.get(id)));
    if (rel.relation === "same") assert.equal(unique.size, 1);
    else assert.equal(unique.size, rel.ids.length);
  }
  assert.equal(scopeMapping.outcomes.rejected_unauthenticated.http_status, 401);
  assert.equal(scopeMapping.outcomes.rejected_not_authorized.http_status, 403);
  assert.equal(scopeMapping.outcomes.rejected_revoked.http_status, 403);
  assert.equal(scopeMapping.outcomes.rejected_target_not_found.http_status, 404);
  assert.equal(scopeMapping.outcomes.rejected_target_unavailable.http_status, 409);
  assert(scopeNormative.scenarios.length >= 10);
  const expectedPermKeys = [
    "can_lookup_receipt",
    "can_read_expense_snapshot",
    "can_read_itinerary_snapshot",
    "can_write",
  ];
  for (const sc of scopeNormative.scenarios) {
    assert(sc.expected.business_outcome in scopeMapping.outcomes, `Unmapped scope outcome: ${sc.id}`);
    assert.equal(
      sc.expected.http_status,
      scopeMapping.outcomes[sc.expected.business_outcome].http_status,
      `HTTP status mismatch in ${sc.id}`,
    );
    const resp = sc.expected.response;
    if (resp.ok === true) {
      assert.equal(resp.access_mode, "read_only", `Exchange scope must stay read_only: ${sc.id}`);
      const scObj = resp.scope;
      assert(scObj && typeof scObj === "object", `Missing scope payload in ${sc.id}`);
      for (const field of [
        "paired_device_id",
        "source_device_id",
        "dataset_id",
        "travel_id",
        "travel_title",
        "branch_id",
        "branch_title",
      ]) {
        assert(typeof scObj[field] === "string" && scObj[field].trim().length > 0, `Invalid scope.${field} in ${sc.id}`);
      }
      assert.deepEqual(Object.keys(scObj.permissions).sort(), expectedPermKeys, `Permission keys mismatch in ${sc.id}`);
      for (const permKey of expectedPermKeys) {
        assert.equal(typeof scObj.permissions[permKey], "boolean", `Permission ${permKey} must be strict boolean in ${sc.id}`);
      }
      const { scope_sha256: expectedHash, ...bodyWithoutHash } = scObj;
      const wrapped = {
        canonical_profile: scopeNormative.canonical_profile,
        channel: "exchange_scope",
        intent: sortUtf16(bodyWithoutHash),
      };
      const recomputedHash = createHash("sha256").update(Buffer.from(JSON.stringify(wrapped), "utf8")).digest("hex");
      assert.equal(expectedHash, recomputedHash, `Scope SHA-256 mismatch in ${sc.id}`);
    } else {
      assert.equal(resp.ok, false, `Invalid ok value in ${sc.id}`);
      assert(!("scope" in resp), `Rejected exchange scope must not include scope payload: ${sc.id}`);
      assert.equal(
        resp.error,
        scopeMapping.outcomes[sc.expected.business_outcome].desktop.error,
        `Rejected error code mismatch in ${sc.id}`,
      );
    }
  }
  console.log("Exchange-scope candidate 0.1.0-candidate.1 manifest, canonical digests, and bundle checks passed.");
}

{
  const scope2Dir = path.join(root, "contracts", "exchange-scope-candidate.2");
  const expectedScope2Files = [
    "SPEC.md",
    "canonical-digests.json",
    "normative-vectors.json",
    "result-mapping.json",
  ];
  assert(existsSync(scope2Dir), "Registered contract directory missing: contracts/exchange-scope-candidate.2");
  const scope2Manifest = JSON.parse(readFileSync(path.join(scope2Dir, "manifest.json"), "utf8"));
  assert.equal(scope2Manifest.contract_id, "travelflow.exchange-scope-candidate");
  assert.equal(scope2Manifest.contract_version, "0.1.0-candidate.2");
  assert.equal(scope2Manifest.status, "candidate");
  assert.equal(scope2Manifest.shared_contract_version, null);
  assert.deepEqual(Object.keys(scope2Manifest.files).sort(), expectedScope2Files);
  const actualScope2Entries = readdirSync(scope2Dir, { withFileTypes: true }).map((entry) => {
    assert(!entry.isSymbolicLink(), `Contract cannot contain symlink: contracts/exchange-scope-candidate.2/${entry.name}`);
    assert(!entry.isDirectory(), `Contract cannot contain unexpected subdir: contracts/exchange-scope-candidate.2/${entry.name}`);
    return entry.name;
  }).sort();
  assert.deepEqual(actualScope2Entries, [...expectedScope2Files, "manifest.json"].sort());
  for (const [name, expectedSha] of Object.entries(scope2Manifest.files)) {
    const actualSha = createHash("sha256").update(readFileSync(path.join(scope2Dir, name))).digest("hex");
    assert.equal(actualSha, expectedSha, `Contract digest mismatch: contracts/exchange-scope-candidate.2/${name}`);
  }
  const scope2Digests = JSON.parse(readFileSync(path.join(scope2Dir, "canonical-digests.json"), "utf8"));
  const scope2Normative = JSON.parse(readFileSync(path.join(scope2Dir, "normative-vectors.json"), "utf8"));
  const scope2Mapping = JSON.parse(readFileSync(path.join(scope2Dir, "result-mapping.json"), "utf8"));
  assert.equal(scope2Digests.contract_id, scope2Manifest.contract_id);
  assert.equal(scope2Normative.contract_id, scope2Manifest.contract_id);
  assert.equal(scope2Mapping.contract_id, scope2Manifest.contract_id);
  const scope2Computed = new Map();
  for (const item of scope2Digests.cases) {
    const wrapped = {
      canonical_profile: scope2Digests.canonical_profile,
      channel: item.channel,
      intent: sortUtf16(JSON.parse(item.raw_json)),
    };
    const encoded = Buffer.from(JSON.stringify(wrapped), "utf8");
    const actualSha = createHash("sha256").update(encoded).digest("hex");
    assert.equal(encoded.toString("utf8"), item.canonical_json, `Exchange-scope.2 canonical JSON mismatch: ${item.id}`);
    assert.equal(encoded.toString("hex"), item.canonical_utf8_hex, `Exchange-scope.2 canonical hex mismatch: ${item.id}`);
    assert.equal(actualSha, item.sha256, `Exchange-scope.2 canonical SHA-256 mismatch: ${item.id}`);
    scope2Computed.set(item.id, actualSha);
  }
  for (const rel of scope2Digests.relations) {
    const unique = new Set(rel.ids.map((id) => scope2Computed.get(id)));
    if (rel.relation === "same") assert.equal(unique.size, 1);
    else assert.equal(unique.size, rel.ids.length);
  }
  const requiredRoutes = [
    "GET /exchange/expense-snapshot",
    "GET /exchange/itinerary-snapshot",
    "POST /exchange/expense-create",
    "POST /exchange/expense-patch/confirm",
    "POST /exchange/expense-patch/pull",
    "POST /exchange/receipt-lookup",
  ];
  assert.deepEqual([...scope2Normative.covered_business_routes].sort(), requiredRoutes);
  assert.equal(scope2Mapping.outcomes.rejected_grant_version_mismatch.http_status, 409);
  assert.equal(scope2Mapping.outcomes.rejected_grant_version_mismatch.desktop.error, "grant_version_mismatch");
  assert.equal(scope2Mapping.outcomes.rejected_invalid_grant_version.http_status, 400);
  assert.equal(scope2Mapping.outcomes.rejected_unsupported_scope_version.http_status, 400);
  const gvRe = /^gv-[0-9a-f]{12}-[1-9][0-9]*$/;
  const expectedPermKeys = [
    "can_lookup_receipt",
    "can_read_expense_snapshot",
    "can_read_itinerary_snapshot",
    "can_write",
  ];
  assert(scope2Normative.scenarios.length >= 12);
  let gv01Val = null;
  let gv04Val = null;
  for (const sc of scope2Normative.scenarios) {
    assert(sc.expected.business_outcome in scope2Mapping.outcomes, `Unmapped scope.2 outcome: ${sc.id}`);
    assert.equal(
      sc.expected.http_status,
      scope2Mapping.outcomes[sc.expected.business_outcome].http_status,
      `HTTP status mismatch in ${sc.id}`,
    );
    const resp = sc.expected.response;
    if (sc.expected.business_outcome === "scope_active_v2") {
      assert.equal(resp.ok, true);
      assert.equal(resp.access_mode, "read_only");
      assert.equal(resp.contract_version, "0.1.0-candidate.2");
      const scObj = resp.scope;
      assert(gvRe.test(scObj.grant_version), `Invalid grant_version format in ${sc.id}`);
      if (sc.id === "GV01_scope_v2_bj_main") gv01Val = scObj.grant_version;
      if (sc.id === "GV04_scope_v2_aba_non_reuse") gv04Val = scObj.grant_version;
      assert.deepEqual(Object.keys(scObj.permissions).sort(), expectedPermKeys);
      for (const permKey of expectedPermKeys) {
        assert.equal(typeof scObj.permissions[permKey], "boolean");
      }
      const { scope_sha256: expectedHash, ...bodyWithoutHash } = scObj;
      const wrapped = {
        canonical_profile: scope2Normative.canonical_profile,
        channel: "exchange_scope",
        intent: sortUtf16(bodyWithoutHash),
      };
      const recomputedHash = createHash("sha256").update(Buffer.from(JSON.stringify(wrapped), "utf8")).digest("hex");
      assert.equal(expectedHash, recomputedHash, `Scope.2 SHA-256 mismatch in ${sc.id}`);
    } else if (sc.expected.business_outcome === "scope_legacy_v1_compat") {
      assert.equal(resp.contract_version, "0.1.0-candidate.1");
      assert(!("grant_version" in resp.scope), `Legacy v1 compat scope must not include grant_version: ${sc.id}`);
    } else if (resp.ok === false) {
      assert(!("scope" in resp), `Rejected response must not leak scope: ${sc.id}`);
      assert(!("snapshot" in resp), `Rejected response must not leak snapshot: ${sc.id}`);
      assert(!("receipt" in resp), `Rejected response must not leak receipt: ${sc.id}`);
      assert(!("items" in resp), `Rejected response must not leak items: ${sc.id}`);
      assert.equal(
        resp.error,
        scope2Mapping.outcomes[sc.expected.business_outcome].desktop.error,
        `Rejected error code mismatch in ${sc.id}`,
      );
      if (sc.expected.side_effects) {
        assert.equal(sc.expected.side_effects.reads_new_trip, false, `Rejected scenario cannot read new trip: ${sc.id}`);
        assert.equal(sc.expected.side_effects.writes_ledger, false, `Rejected scenario cannot write ledger: ${sc.id}`);
        assert.equal(sc.expected.side_effects.advances_outbox, false, `Rejected scenario cannot advance outbox: ${sc.id}`);
      }
    }
  }
  assert(gv01Val && gv04Val && gv01Val !== gv04Val, "A -> B -> A must never reuse old grant_version");
  console.log("Exchange-scope candidate 0.1.0-candidate.2 manifest, canonical digests, and bundle checks passed.");
}

{
  const createV2Dir = path.join(root, "contracts", "expense-create-v0.2.0-candidate.1");
  const expectedCreateV2Files = [
    "SPEC.md",
    "canonical-digests.json",
    "normative-vectors.json",
    "result-mapping.json",
  ];
  assert(existsSync(createV2Dir), "Registered contract directory missing: contracts/expense-create-v0.2.0-candidate.1");
  const createV2Manifest = JSON.parse(readFileSync(path.join(createV2Dir, "manifest.json"), "utf8"));
  assert.equal(createV2Manifest.contract_id, "travelflow.expense-create-candidate");
  assert.equal(createV2Manifest.contract_version, "0.2.0-candidate.1");
  assert.equal(createV2Manifest.status, "candidate");
  assert.equal(createV2Manifest.shared_contract_version, null);
  assert.deepEqual(Object.keys(createV2Manifest.files).sort(), expectedCreateV2Files);
  const actualCreateV2Entries = readdirSync(createV2Dir, { withFileTypes: true }).map((entry) => {
    assert(!entry.isSymbolicLink(), `Contract cannot contain symlink: contracts/expense-create-v0.2.0-candidate.1/${entry.name}`);
    assert(!entry.isDirectory(), `Contract cannot contain unexpected subdir: contracts/expense-create-v0.2.0-candidate.1/${entry.name}`);
    return entry.name;
  }).sort();
  assert.deepEqual(actualCreateV2Entries, [...expectedCreateV2Files, "manifest.json"].sort());
  for (const [name, expectedSha] of Object.entries(createV2Manifest.files)) {
    const actualSha = createHash("sha256").update(readFileSync(path.join(createV2Dir, name))).digest("hex");
    assert.equal(actualSha, expectedSha, `Contract digest mismatch: contracts/expense-create-v0.2.0-candidate.1/${name}`);
  }
  const createV2Digests = JSON.parse(readFileSync(path.join(createV2Dir, "canonical-digests.json"), "utf8"));
  const createV2Normative = JSON.parse(readFileSync(path.join(createV2Dir, "normative-vectors.json"), "utf8"));
  const createV2Mapping = JSON.parse(readFileSync(path.join(createV2Dir, "result-mapping.json"), "utf8"));
  assert.equal(createV2Digests.contract_id, createV2Manifest.contract_id);
  assert.equal(createV2Normative.contract_id, createV2Manifest.contract_id);
  assert.equal(createV2Mapping.contract_id, createV2Manifest.contract_id);
  assert.equal(createV2Mapping.version_header, "X-Exchange-Expense-Create-Version");
  const createV2Computed = new Map();
  for (const item of createV2Digests.cases) {
    const wrapped = {
      canonical_profile: createV2Digests.canonical_profile,
      channel: item.channel,
      intent: sortUtf16(JSON.parse(item.raw_json)),
    };
    const encoded = Buffer.from(JSON.stringify(wrapped), "utf8");
    const actualSha = createHash("sha256").update(encoded).digest("hex");
    assert.equal(encoded.toString("utf8"), item.canonical_json, `Expense-create v0.2.0 canonical JSON mismatch: ${item.id}`);
    assert.equal(encoded.toString("hex"), item.canonical_utf8_hex, `Expense-create v0.2.0 canonical hex mismatch: ${item.id}`);
    assert.equal(actualSha, item.sha256, `Expense-create v0.2.0 canonical SHA-256 mismatch: ${item.id}`);
    createV2Computed.set(item.id, actualSha);
  }
  for (const rel of createV2Digests.relations) {
    const unique = new Set(rel.ids.map((id) => createV2Computed.get(id)));
    if (rel.relation === "same") assert.equal(unique.size, 1);
    else assert.equal(unique.size, rel.ids.length);
  }
  assert.equal(createV2Mapping.outcomes.lookup_unknown_busy.http_status, 200);
  assert.equal(createV2Mapping.outcomes.lookup_unknown_busy.desktop.state, "unknown");
  assert.equal(createV2Mapping.outcomes.lookup_unknown_busy.desktop.reason, "storage_busy");
  assert.equal(createV2Mapping.outcomes.rejected_baseline_conflict_legacy.http_status, 409);
  assert.equal(createV2Mapping.outcomes.rejected_unprovable_ancestor.http_status, 409);
  assert.equal(createV2Mapping.outcomes.rejected_entity_history_conflict.http_status, 409);
  assert.equal(createV2Mapping.outcomes.rejected_unsupported_contract_version.http_status, 400);
  assert(createV2Normative.scenarios.length >= 15);
  for (const sc of createV2Normative.scenarios) {
    for (const st of sc.steps) {
      if (st.expected && st.expected.business_outcome) {
        assert(
          st.expected.business_outcome in createV2Mapping.outcomes,
          `Unmapped expense-create v0.2.0 outcome: ${sc.id}/${st.name}`,
        );
      }
      if (st.expected && st.expected.after_outcome) {
        assert(
          st.expected.after_outcome in createV2Mapping.outcomes,
          `Unmapped expense-create v0.2.0 after_outcome: ${sc.id}/${st.name}`,
        );
      }
    }
  }
  console.log("Expense-create candidate 0.2.0-candidate.1 manifest, canonical digests, and bundle checks passed.");
}

{
  const createV2c2Dir = path.join(root, "contracts", "expense-create-v0.2.0-candidate.2");
  const expectedCreateV2c2Files = [
    "SPEC.md",
    "canonical-digests.json",
    "normative-vectors.json",
    "result-mapping.json",
  ];
  assert(existsSync(createV2c2Dir), "Registered contract directory missing: contracts/expense-create-v0.2.0-candidate.2");
  const createV2c2Manifest = JSON.parse(readFileSync(path.join(createV2c2Dir, "manifest.json"), "utf8"));
  assert.equal(createV2c2Manifest.contract_id, "travelflow.expense-create-candidate");
  assert.equal(createV2c2Manifest.contract_version, "0.2.0-candidate.2");
  assert.equal(createV2c2Manifest.status, "candidate");
  assert.equal(createV2c2Manifest.shared_contract_version, null);
  assert.deepEqual(Object.keys(createV2c2Manifest.files).sort(), expectedCreateV2c2Files);
  const actualCreateV2c2Entries = readdirSync(createV2c2Dir, { withFileTypes: true }).map((entry) => {
    assert(!entry.isSymbolicLink(), `Contract cannot contain symlink: contracts/expense-create-v0.2.0-candidate.2/${entry.name}`);
    assert(!entry.isDirectory(), `Contract cannot contain unexpected subdir: contracts/expense-create-v0.2.0-candidate.2/${entry.name}`);
    return entry.name;
  }).sort();
  assert.deepEqual(actualCreateV2c2Entries, [...expectedCreateV2c2Files, "manifest.json"].sort());
  for (const [name, expectedSha] of Object.entries(createV2c2Manifest.files)) {
    const actualSha = createHash("sha256").update(readFileSync(path.join(createV2c2Dir, name))).digest("hex");
    assert.equal(actualSha, expectedSha, `Contract digest mismatch: contracts/expense-create-v0.2.0-candidate.2/${name}`);
  }
  const createV2c2Digests = JSON.parse(readFileSync(path.join(createV2c2Dir, "canonical-digests.json"), "utf8"));
  const createV2c2Normative = JSON.parse(readFileSync(path.join(createV2c2Dir, "normative-vectors.json"), "utf8"));
  const createV2c2Mapping = JSON.parse(readFileSync(path.join(createV2c2Dir, "result-mapping.json"), "utf8"));
  assert.equal(createV2c2Digests.contract_id, createV2c2Manifest.contract_id);
  assert.equal(createV2c2Normative.contract_id, createV2c2Manifest.contract_id);
  assert.equal(createV2c2Mapping.contract_id, createV2c2Manifest.contract_id);
  assert.equal(createV2c2Mapping.version_header, "X-Exchange-Expense-Create-Version");
  assert.equal(createV2c2Mapping.transport_limits.max_raw_body_bytes, 131072);
  assert.equal(createV2c2Mapping.transport_limits.max_canonical_bytes, 65536);
  const createV2c2Computed = new Map();
  for (const item of createV2c2Digests.cases) {
    const wrapped = {
      canonical_profile: createV2c2Digests.canonical_profile,
      channel: item.channel,
      intent: sortUtf16(JSON.parse(item.raw_json)),
    };
    const encoded = Buffer.from(JSON.stringify(wrapped), "utf8");
    const actualSha = createHash("sha256").update(encoded).digest("hex");
    assert.equal(encoded.toString("utf8"), item.canonical_json, `Expense-create v0.2.0-c2 canonical JSON mismatch: ${item.id}`);
    assert.equal(encoded.toString("hex"), item.canonical_utf8_hex, `Expense-create v0.2.0-c2 canonical hex mismatch: ${item.id}`);
    assert.equal(actualSha, item.sha256, `Expense-create v0.2.0-c2 canonical SHA-256 mismatch: ${item.id}`);
    createV2c2Computed.set(item.id, actualSha);
  }
  for (const rel of createV2c2Digests.relations) {
    const unique = new Set(rel.ids.map((id) => createV2c2Computed.get(id)));
    if (rel.relation === "same") assert.equal(unique.size, 1);
    else assert.equal(unique.size, rel.ids.length);
  }
  assert.equal(createV2c2Mapping.outcomes.lookup_unknown_busy.http_status, 200);
  assert.equal(createV2c2Mapping.outcomes.lookup_unknown_busy.desktop.reason, "storage_busy");
  assert.equal(createV2c2Mapping.outcomes.lookup_committed_legacy_010.desktop.fabricates_history_fields, false);
  assert.equal(createV2c2Mapping.outcomes.rejected_outbound_patch_order_conflict.http_status, 409);
  assert.equal(createV2c2Mapping.outcomes.rejected_payload_too_large.http_status, 413);
  assert(createV2c2Normative.scenarios.length >= 10);
  for (const sc of createV2c2Normative.scenarios) {
    for (const [k, v] of Object.entries(sc.expected)) {
      if (k.endsWith("_outcome") && typeof v === "string") {
        assert(
          v in createV2c2Mapping.outcomes,
          `Unmapped expense-create v0.2.0-c2 outcome: ${sc.id}/${k}=${v}`,
        );
      }
    }
  }
  console.log("Expense-create candidate 0.2.0-candidate.2 manifest, canonical digests, and bundle checks passed.");
}

// 摘要一致不代表版本不可改：同时更新内容与摘要也必须被基线比较拒绝。
if (baseline && !/^0{40}$/.test(baseline)) {
  const git = (...parameters) => execFileSync("git", parameters, { cwd: root, maxBuffer: 4 * 1024 * 1024 });
  git("cat-file", "-e", `${baseline}^{commit}`); // 浅克隆／不存在的基线不能静默放行。
  const publishedFiles = git("ls-tree", "-r", "--name-only", baseline, "--", "contracts/").toString("utf8").trim().split("\n").filter(Boolean);
  const versions = publishedFiles.filter(name => /^contracts\/[^/]+\/manifest\.json$/.test(name)).map(name => path.posix.dirname(name));
  const walk = folder => readdirSync(path.join(root, folder), { withFileTypes: true }).flatMap(entry => {
    assert(!entry.isSymbolicLink(), "Versioned contract files cannot be symlinks");
    const name = `${folder}/${entry.name}`;
    return entry.isDirectory() ? walk(name) : [name];
  });
  for (const version of versions) {
    assert(existsSync(path.join(root, version)), `Published contract removed: ${version}`);
    const before = publishedFiles.filter(name => name.startsWith(`${version}/`)).sort();
    assert.deepEqual(walk(version).sort(), before, `Published contract file set changed: ${version}`);
    for (const name of before) {
      assert(readFileSync(path.join(root, name)).equals(git("show", `${baseline}:${name}`)), `Published contract changed: ${name}; create a new version`);
    }
  }
  console.log(`Published contract versions unchanged from ${baseline}.`);
} else {
  console.log("Digest checks only: no published Git baseline (or initial repository push).");
}
