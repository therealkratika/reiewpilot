import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import App from "../src/App";
import Dashboard from "../src/pages/Dashboard";

const proposalId = 73;
const csrfToken = "render-test-csrf";
const commitUrl = "https://github.com/acme/widgets/commit/confirmed-sha";
const originalFetch = globalThis.fetch;
const user = {
  username: "reviewer",
  display_name: "Review Tester",
  avatar_url: "",
};

function jsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name) => (name.toLowerCase() === "content-type" ? "application/json" : null) },
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}

function reviewResponse(publicationStatus = "pending") {
  return {
    status: "review_completed",
    pull_request: {
      repository: "acme/widgets",
      title: "Harden widget parsing",
      head_sha: "a".repeat(40),
      html_url: "https://github.com/acme/widgets/pull/12",
    },
    review: { summary: "A guard is needed.", findings: [] },
    fix: {
      status: "proposal_ready",
      proposal_id: proposalId,
      file_path: "src/widget.js",
      explanation: "Avoid accessing the value before checking it.",
      patch: "-const result = input.value;\n+const result = input?.value;",
      publication_status: publicationStatus,
    },
    validation: { status: "not_attempted", reason: "Validation was not requested." },
  };
}

function publication(status, extra = {}) {
  return {
    fix_proposal_id: proposalId,
    publication_status: status,
    retry_eligible: false,
    ...extra,
  };
}

function createApiMock({
  initialPublication = publication("pending"),
  reconcileResponse = { status: "outcome_unknown", published: false },
  reconciledPublication = initialPublication,
  retryResponse = { status: "published", published: true, commit_sha: "confirmed-sha", commit_url: commitUrl },
  retriedPublication = publication("published", { commit_sha: "confirmed-sha", commit_url: commitUrl }),
  approvalStatus = 200,
  approvalBody = { approval_id: 902, fix_proposal_id: proposalId },
  publishStatus = 200,
  publishBody = { status: "published", published: true, commit_sha: "confirmed-sha", commit_url: commitUrl },
  deferredReconcile,
  deferredRetry,
  deferredApproval,
} = {}) {
  const requests = [];
  let latestPublication = initialPublication;

  globalThis.fetch = async (input, options = {}) => {
    const url = String(input);
    const path = new URL(url).pathname;
    const method = (options.method ?? "GET").toUpperCase();
    requests.push({ url, path, method, options });

    if (path.endsWith("/v1/auth/me")) {
      return jsonResponse({ user });
    }
    if (path.endsWith("/v1/auth/csrf")) {
      return jsonResponse({ csrf_token: csrfToken });
    }
    if (path.endsWith("/review-pipeline")) {
      return jsonResponse(reviewResponse(initialPublication.publication_status));
    }
    if (path.endsWith(`/${proposalId}/status`)) {
      return jsonResponse(latestPublication);
    }
    if (path.endsWith(`/${proposalId}/approve`)) {
      if (deferredApproval) await deferredApproval.promise;
      return jsonResponse(approvalBody, approvalStatus);
    }
    if (path.endsWith("/v1/github/fixes/publish")) {
      if (publishStatus >= 200 && publishStatus < 300) {
        latestPublication = retriedPublication;
      }
      return jsonResponse(publishBody, publishStatus);
    }
    if (path.endsWith(`/${proposalId}/reconcile`)) {
      if (deferredReconcile) await deferredReconcile.promise;
      latestPublication = reconciledPublication;
      return jsonResponse(reconcileResponse);
    }
    if (path.endsWith(`/${proposalId}/retry`)) {
      if (deferredRetry) await deferredRetry.promise;
      latestPublication = retriedPublication;
      return jsonResponse(retryResponse);
    }
    throw new Error(`Unexpected API request: ${method} ${path}`);
  };

  return {
    requests,
    get latestPublication() {
      return latestPublication;
    },
  };
}

async function openDashboard(apiMock, { authenticatedApp = false } = {}) {
  if (!authenticatedApp) {
    const bootstrap = await import("../src/services/api.js");
    await bootstrap.getCurrentUser();
  }
  const view = authenticatedApp
    ? render(<App />)
    : render(<Dashboard user={user} onLogout={vi.fn()} />);

  const review = screen.getByLabelText("Repository owner");
  await userEvent.type(review, "acme");
  await userEvent.type(screen.getByLabelText("Repository name"), "widgets");
  await userEvent.type(screen.getByLabelText("PR number"), "12");
  await userEvent.click(screen.getByLabelText("Generate fix proposal"));
  await userEvent.type(screen.getByLabelText("Target file"), "src/widget.js");
  await userEvent.click(screen.getByRole("button", { name: /Review Pull Request/ }));
  await screen.findByText("Avoid accessing the value before checking it.");
  return view;
}

function deferred() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

beforeEach(() => {
  vi.spyOn(window, "confirm").mockReturnValue(true);
});

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
});

describe("rendered Dashboard publication workflow", () => {
  it("renders the proposal and each persisted publication state", async () => {
    const cases = [
      ["pending", "Pending", "Fix is waiting for approval."],
      ["publishing", "Publishing", "Publication is in progress."],
      ["failed", "Failed", "Publication failed. Review repository access and PR details before retrying."],
      ["outcome_unknown", "Outcome unknown", "GitHub may have created the commit. Reconcile the publication before taking further action."],
    ];

    for (const [status, label, message] of cases) {
      cleanup();
      const apiMock = createApiMock({ initialPublication: publication(status) });
      await openDashboard(apiMock);
      expect(screen.getByText("Publication status")).toBeTruthy();
      expect(screen.getByText(label)).toBeTruthy();
      expect(screen.getByText(message)).toBeTruthy();
      expect(screen.getByText("src/widget.js")).toBeTruthy();
      expect(screen.getByText(/const result = input\?\.value/)).toBeTruthy();
    }
  });

  it("approves the exact proposal, sends CSRF protection, and shows only a confirmed commit link", async () => {
    const apiMock = createApiMock({
      initialPublication: publication("pending"),
      retriedPublication: publication("published", { commit_sha: "confirmed-sha", commit_url: commitUrl }),
    });
    await openDashboard(apiMock);

    await userEvent.click(screen.getByRole("button", { name: "Approve & publish fix" }));
    const commitLink = await screen.findByRole("link", { name: /View GitHub commit/ });

    expect(commitLink.getAttribute("href")).toBe(commitUrl);
    expect(apiMock.requests.some(({ path, method }) => (
      path.endsWith(`/${proposalId}/approve`) && method === "POST"
    ))).toBe(true);
    const approveRequest = apiMock.requests.find(({ path }) => path.endsWith(`/${proposalId}/approve`));
    expect(approveRequest.options.headers.get("X-CSRF-Token")).toBe(csrfToken);
    expect(approveRequest.options.credentials).toBe("include");
    const publishRequest = apiMock.requests.find(({ path }) => path.endsWith("/v1/github/fixes/publish"));
    expect(JSON.parse(publishRequest.options.body)).toEqual({ approval_id: 902, dry_run: false });
    expect(apiMock.requests.filter(({ path }) => path.endsWith(`/${proposalId}/status`))).toHaveLength(2);
  });

  it("does not render a commit link without a confirmed URL, even for published status", async () => {
    const apiMock = createApiMock({
      initialPublication: publication("published", { commit_sha: "confirmed-sha" }),
    });
    await openDashboard(apiMock);

    expect(screen.getByText("Published")).toBeTruthy();
    expect(screen.getByText("Commit confirmed-sha")).toBeTruthy();
    expect(screen.queryByRole("link", { name: /View GitHub commit/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry publication" })).toBeNull();
  });

  it("reconciles an unknown outcome and refreshes the exact proposal status", async () => {
    const apiMock = createApiMock({
      initialPublication: publication("outcome_unknown"),
      reconcileResponse: { status: "published", published: true, commit_sha: "confirmed-sha", commit_url: commitUrl },
      reconciledPublication: publication("published", { commit_sha: "confirmed-sha", commit_url: commitUrl }),
    });
    await openDashboard(apiMock);

    await userEvent.click(screen.getByRole("button", { name: "Reconcile publication" }));
    expect(await screen.findByRole("link", { name: /View GitHub commit/ })).toBeTruthy();
    const reconcileRequest = apiMock.requests.find(({ path }) => path.endsWith(`/${proposalId}/reconcile`));
    expect(reconcileRequest.method).toBe("POST");
    expect(reconcileRequest.options.headers.get("X-CSRF-Token")).toBe(csrfToken);
    expect(apiMock.requests.filter(({ path }) => path.endsWith(`/${proposalId}/status`))).toHaveLength(2);
    expect(apiMock.latestPublication.publication_status).toBe("published");
  });

  it("offers retry only when the backend marks a failed proposal eligible", async () => {
    const ineligible = createApiMock({
      initialPublication: publication("failed", { retry_eligible: false }),
    });
    await openDashboard(ineligible);
    expect(screen.queryByRole("button", { name: "Retry publication" })).toBeNull();

    cleanup();
    const eligible = createApiMock({
      initialPublication: publication("failed", { retry_eligible: true }),
    });
    await openDashboard(eligible);
    expect(screen.getByRole("button", { name: "Retry publication" })).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Retry publication" }));
    expect(await screen.findByRole("link", { name: /View GitHub commit/ })).toBeTruthy();

    const retryRequest = eligible.requests.find(({ path }) => path.endsWith(`/${proposalId}/retry`));
    expect(retryRequest.method).toBe("POST");
    expect(retryRequest.options.headers.get("X-CSRF-Token")).toBe(csrfToken);
    expect(eligible.requests.filter(({ path }) => path.endsWith(`/${proposalId}/status`))).toHaveLength(2);
  });

  it.each([
    ["approval", "pending", { deferredApproval: deferred() }, "Approve & publish fix", `/${proposalId}/approve`],
    ["reconciliation", "outcome_unknown", { deferredReconcile: deferred() }, "Reconcile publication", `/${proposalId}/reconcile`],
    ["retry", "failed", { deferredRetry: deferred() }, "Retry publication", `/${proposalId}/retry`],
  ])("ignores repeated %s clicks while its request is pending", async (_name, status, deferredOptions, buttonName, endpoint) => {
    const apiMock = createApiMock({
      initialPublication: publication(status, { retry_eligible: status === "failed" }),
      reconciledPublication: publication("outcome_unknown"),
      retriedPublication: status === "pending"
        ? publication("published", { commit_sha: "confirmed-sha", commit_url: commitUrl })
        : publication("failed", { retry_eligible: true }),
      ...deferredOptions,
    });
    await openDashboard(apiMock);

    const button = screen.getByRole("button", { name: buttonName });
    fireEvent.click(button);
    await waitFor(() => expect(button.disabled).toBe(true));
    fireEvent.click(button);
    expect(apiMock.requests.filter(({ path }) => path.endsWith(endpoint))).toHaveLength(1);

    Object.values(deferredOptions)[0].resolve();
    if (status === "pending") {
      await screen.findByRole("link", { name: /View GitHub commit/ });
      expect(apiMock.requests.filter(({ path }) => path.endsWith("/v1/github/fixes/publish"))).toHaveLength(1);
    } else if (status === "failed") {
      await waitFor(() => expect(
        screen.queryByText("Submitting an explicit retry request..."),
      ).toBeNull());
    } else {
      await waitFor(() => expect(
        screen.queryByText("Checking GitHub for the intended commit..."),
      ).toBeNull());
    }
  });

  it("shows publication API errors without claiming success", async () => {
    const apiMock = createApiMock({
      initialPublication: publication("outcome_unknown"),
      reconcileResponse: { detail: "Repository authorization was denied." },
      reconciledPublication: publication("outcome_unknown"),
    });
    const originalFetchHandler = globalThis.fetch;
    globalThis.fetch = async (input, options = {}) => {
      const path = new URL(String(input)).pathname;
      if (path.endsWith(`/${proposalId}/reconcile`)) {
        apiMock.requests.push({ path, method: options.method, options });
        return jsonResponse({ detail: "Repository authorization was denied." }, 403);
      }
      return originalFetchHandler(input, options);
    };
    await openDashboard(apiMock);

    await userEvent.click(screen.getByRole("button", { name: "Reconcile publication" }));
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Repository authorization was denied.",
    );
    expect(screen.getByText("Outcome unknown")).toBeTruthy();
    expect(screen.queryByRole("link", { name: /View GitHub commit/ })).toBeNull();
  });

  it("returns to the signed-out screen when an approval request reports an expired session", async () => {
    createApiMock({
      initialPublication: publication("pending"),
      approvalStatus: 401,
      approvalBody: { detail: "Session expired." },
    });
    render(<App />);

    await screen.findByLabelText("Repository owner");
    await userEvent.type(screen.getByLabelText("Repository owner"), "acme");
    await userEvent.type(screen.getByLabelText("Repository name"), "widgets");
    await userEvent.type(screen.getByLabelText("PR number"), "12");
    await userEvent.click(screen.getByLabelText("Generate fix proposal"));
    await userEvent.type(screen.getByLabelText("Target file"), "src/widget.js");
    await userEvent.click(screen.getByRole("button", { name: /Review Pull Request/ }));
    await screen.findByRole("button", { name: "Approve & publish fix" });
    await userEvent.click(screen.getByRole("button", { name: "Approve & publish fix" }));

    expect(await screen.findByRole("heading", { name: "Your session expired" })).toBeTruthy();
    expect(screen.queryByText("Fix was successfully published.")).toBeNull();
  });
});
