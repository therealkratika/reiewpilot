import assert from "node:assert/strict";
import { test } from "node:test";

import {
  canReconcilePublication,
  canRetryPublication,
  getPublicationView,
  mergePublicationIntoReview,
  runExclusive,
} from "../src/services/publicationStatus.js";

test("publication status messages cover all persisted states", () => {
  const expected = {
    pending: "Fix is waiting for approval.",
    publishing: "Publication is in progress.",
    published: "Fix was successfully published.",
    failed: "Publication failed. Review repository access and PR details before retrying.",
    outcome_unknown: "GitHub may have created the commit. Reconcile the publication before taking further action.",
  };

  for (const [status, message] of Object.entries(expected)) {
    const view = getPublicationView(status);
    assert.equal(view.message, message);
    assert.notEqual(view.label, "Status unavailable");
  }
});

test("published status exposes a commit URL only for confirmed publications", () => {
  const publication = {
    publication_status: "published",
    commit_url: "https://github.com/acme/widgets/commit/abc123",
  };
  assert.equal(getPublicationView(publication).commitUrl, publication.commit_url);
  assert.equal(getPublicationView({
    publication_status: "publishing",
    commit_url: publication.commit_url,
  }).commitUrl, "");
});

test("retry is available only when backend confirms a failed proposal is eligible", () => {
  assert.equal(canRetryPublication({
    publication_status: "failed",
    retry_eligible: true,
  }), true);
  for (const status of ["pending", "publishing", "published", "outcome_unknown", "failed"]) {
    assert.equal(canRetryPublication({
      publication_status: status,
      retry_eligible: status === "failed" ? false : true,
    }), false);
  }
});

test("reconciliation is offered only for unknown outcomes", () => {
  assert.equal(canReconcilePublication({ publication_status: "outcome_unknown" }), true);
  assert.equal(canReconcilePublication({ publication_status: "published" }), false);
  assert.equal(canReconcilePublication({ publication_status: "failed" }), false);
});

test("status refresh updates only the matching proposal", () => {
  const review = {
    fix: {
      proposal_id: 22,
      publication_status: "outcome_unknown",
    },
  };
  const next = mergePublicationIntoReview(review, 22, {
    publication_status: "published",
    commit_url: "https://github.com/acme/widgets/commit/abc",
  });
  assert.equal(next.fix.publication_status, "published");
  assert.equal(next.fix.commit_url, "https://github.com/acme/widgets/commit/abc");
  assert.equal(mergePublicationIntoReview(review, 23, {
    publication_status: "failed",
  }), review);
});

test("single-flight guard ignores repeated clicks until the first request settles", async () => {
  const lock = { current: false };
  let release;
  let calls = 0;
  const first = runExclusive(lock, async () => {
    calls += 1;
    await new Promise((resolve) => {
      release = resolve;
    });
  });

  assert.equal(await runExclusive(lock, async () => { calls += 1; }), false);
  assert.equal(calls, 1);
  release();
  assert.equal(await first, true);
  assert.equal(lock.current, false);
});
