#!/usr/bin/env python3
"""Combine independent UX ratings from stdin. See references/scoring.md for the input format."""
import argparse
import json
import sys


DEVICES = ("mobile", "tablet", "desktop")
CATEGORIES = ("typography", "hierarchy", "spacing", "contrast", "iconography", "polish", "clarity")
DEFAULT_JUDGES = ("codex", "claude", "antigravity")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def validate(scores, judges, label):
    require(isinstance(scores, dict) and scores.keys() == set(judges),
            f"{label} needs one matrix per reviewer: {', '.join(judges)}")
    for judge, matrix in scores.items():
        require(isinstance(matrix, dict) and matrix.keys() == set(CATEGORIES),
                f"{label}.{judge} needs exactly seven named categories")
        for key, row in matrix.items():
            require(isinstance(row, list) and len(row) == len(DEVICES),
                    f"{label}.{judge}.{key} needs mobile, tablet and desktop")
            for device, value in zip(DEVICES, row):
                require(type(value) in (int, float) and 0 <= value <= 10 and (value * 2) % 1 == 0,
                        f"{label}.{judge}.{key}.{device} needs a rating in half steps from 0 to 10")


def summary(scores):
    matrix = {key: [min(column) for column in zip(*(m[key] for m in scores.values()))]
              for key in CATEGORIES}
    # Half points are exact. Compare the weighted numerators before dividing or rounding.
    sums = [sum(column) for column in zip(*matrix.values())]
    weighted = 7 * sum(sums) + 9 * min(sums)
    low = min(map(min, matrix.values()))
    return {
        "matrix": matrix,
        "devices": {name: round(total / 7, 1) for name, total in zip(DEVICES, sums)},
        "aggregate": round(weighted / 210, 1),
        "lowest": [f"{key}.{d}" for key, row in matrix.items()
                   for d, value in zip(DEVICES, row) if value == low],
        "default_target_met": min(sums) >= 63 and low >= 8,
    }, weighted


def score(data, judges):
    require(len(set(judges)) == len(judges) and all(j.strip() for j in judges), "Use distinct reviewer names")
    require(isinstance(data, dict), "Expected a scorecard object")
    before = data.get("baseline")
    validate(before, judges, "baseline")
    baseline, first = summary(before)
    if set(data) == {"baseline"}:
        return {"decision": "SCORED", "baseline": baseline}

    after = data.get("candidate")
    validate(after, judges, "candidate")
    candidate, second = summary(after)
    regressions = [f"{judge}.{key}.{device}" for judge in judges for key in CATEGORIES
                   for i, device in enumerate(DEVICES) if after[judge][key][i] < before[judge][key][i]]
    result = {"baseline": baseline, "candidate": candidate, "regressions": regressions,
              "delta": round((second - first) / 210, 4)}
    votes = data.get("recommendations")
    if (not isinstance(votes, dict) or votes.keys() != set(judges)
            or any(v not in ("ACCEPT", "REVISE") for v in votes.values())
            or any(type(data.get(k)) is not bool for k in ("checks", "journey"))):
        return {**result, "decision": "PENDING", "reason": "Need all recommendations, checks and journey"}
    accept = (second > first and not regressions and all(v == "ACCEPT" for v in votes.values())
              and data["checks"] and data["journey"])
    return {**result, "decision": "ACCEPT" if accept else "REVISE"}


def unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "Duplicate JSON field")
    return obj


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reviewer", action="append", help="Explicit roster override, once per reviewer")
    args = parser.parse_args()
    try:
        result = score(json.load(sys.stdin, object_pairs_hook=unique_object), args.reviewer or DEFAULT_JUDGES)
    except ValueError as error:
        result = {"decision": "PENDING", "reason": str(error)}
    print(json.dumps(result, indent=2))
