"""Shared pull-request label holds for guarded merges."""

HOLD_LABELS = frozenset({"hold", "unreviewed"})


def merge_hold_labels(labels):
    return HOLD_LABELS.intersection(label["name"].casefold() for label in labels)
