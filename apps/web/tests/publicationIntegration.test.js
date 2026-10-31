import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import {
  approveAndPublishFix,
  getCurrentUser,
  getFixPublicationStatus,
  runReviewPipeline,
} from "../src/services/api.js";
import {
  canRetryPublication,
  getPublicationView,
  mergePublicationIntoReview,
} from "../src/services/publicationStatus.js";

const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
});

function response(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => "application/json" },
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}

test("review, proposal approval, publication, and confirmed status fit the dashboard contract", async () => {
  const requests = [];
  let publicationStatus = {
    fix_proposal_id: 37,
    publication_status: "pending",
    retry_eligible: false,
  };

  globalThis.fetch = async (url, options = {}) => {
    requests.push({ url, options });
    if (url.endsWith("/v1/auth/me")) {
      return response({ user: { username: "reviewer" } });
    }
    if (url.endsWith("/v1/auth/csrf")) {
      return response({ csrf_token: "integration-csrf" });
    }
    if (url.includes("/review-pipeline")) {
      return response({
        fix: {
          proposal_id: 37,
          file_path: "src/index.js",
          publication_status: "pending",
        },
      });
    }
    if (url.endsWith("/37/approve")) {
      return response({ approval_id: 81, fix_proposal_id: 37 });
    }
    if (url.endsWith("/v1/github/fixes/publish")) {
      publicationStatus = {
        fix_proposal_id: 37,
        publication_status: "published",
        commit_sha: "c".repeat(40),
        commit_url: "https://github.com/acme/widgets/commit/" + "c".repeat(40),
        retry_eligible: false,
      };
      return response({
        status: "published",
        published: true,
        commit_sha: publicationStatus.commit_sha,
        commit_url: publicationStatus.commit_url,
      });
    }
    if (url.endsWith("/37/status")) {
      return response(publicationStatus);
    }
    throw new Error(`Unexpected API request: ${url}`);
  };

  await getCurrentUser();
  const review = await runReviewPipeline({
    owner: "acme",
    repo: "widgets",
    pullNumber: 7,
    proposeFix: true,
  });
  const pending = await getFixPublicationStatus(review.fix.proposal_id);
  const pendingReview = mergePublicationIntoReview(review, 37, pending);
  assert.equal(getPublicationView(pendingReview.fix).message, "Fix is waiting for approval.");

  const publishResult = await approveAndPublishFix(37);
  assert.equal(publishResult.status, "published");
  assert.equal(publishResult.published, true);

  const confirmed = await getFixPublicationStatus(37);
  const updatedReview = mergePublicationIntoReview(review, 37, confirmed);
  const publicationView = getPublicationView(updatedReview.fix);
  assert.equal(publicationView.label, "Published");
  assert.equal(publicationView.commitUrl, publicationStatus.commit_url);
  assert.equal(canRetryPublication(updatedReview.fix), false);

  const approvalRequest = requests.find(({ url }) => url.endsWith("/37/approve"));
  const publishRequest = requests.find(({ url }) => url.endsWith("/v1/github/fixes/publish"));
  assert.equal(approvalRequest.options.method, "POST");
  assert.equal(approvalRequest.options.headers.get("X-CSRF-Token"), "integration-csrf");
  assert.deepEqual(JSON.parse(publishRequest.options.body), {
    approval_id: 81,
    dry_run: false,
  });
  assert.equal(publishRequest.options.credentials, "include");
  assert.equal(requests.filter(({ url }) => url.endsWith("/37/status")).length, 2);
});
