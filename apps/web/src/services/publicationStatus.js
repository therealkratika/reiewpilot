const publicationViews = {
  pending: {
    label: "Pending",
    message: "Fix is waiting for approval.",
    tone: "pending",
  },
  publishing: {
    label: "Publishing",
    message: "Publication is in progress.",
    tone: "publishing",
  },
  published: {
    label: "Published",
    message: "Fix was successfully published.",
    tone: "published",
  },
  failed: {
    label: "Failed",
    message: "Publication failed. Review repository access and PR details before retrying.",
    tone: "failed",
  },
  outcome_unknown: {
    label: "Outcome unknown",
    message: "GitHub may have created the commit. Reconcile the publication before taking further action.",
    tone: "outcome-unknown",
  },
};

export function getPublicationView(publication) {
  const status = typeof publication === "string"
    ? publication
    : publication?.publication_status;
  const view = publicationViews[status] ?? {
    label: "Status unavailable",
    message: "The publication status could not be verified.",
    tone: "unavailable",
  };
  return {
    ...view,
    commitUrl: status === "published" && typeof publication === "object"
      ? publication.commit_url ?? ""
      : "",
  };
}

export function canReconcilePublication(publication) {
  return publication?.publication_status === "outcome_unknown";
}

export function canRetryPublication(publication) {
  return publication?.publication_status === "failed"
    && publication.retry_eligible === true;
}

export function mergePublicationIntoReview(review, proposalId, publication) {
  if (review?.fix?.proposal_id !== proposalId) return review;
  return {
    ...review,
    fix: {
      ...review.fix,
      ...publication,
    },
  };
}

export async function runExclusive(lock, action) {
  if (lock.current) return false;
  lock.current = true;
  try {
    await action();
    return true;
  } finally {
    lock.current = false;
  }
}
