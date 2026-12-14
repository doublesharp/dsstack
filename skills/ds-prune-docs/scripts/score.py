"""Apply the default pruning rule to completed, unblinded trials."""
import argparse
from decimal import Decimal, InvalidOperation
from statistics import mean, median


def grade(value):
    try:
        score = Decimal(value)
        if score.is_finite() and 0 <= score <= 10:
            return score
    except InvalidOperation:
        pass
    raise argparse.ArgumentTypeError("Each grade must be a number from 0 to 10")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", action="append", required=True, type=grade, nargs=9,
                        metavar=tuple(f"{group}{i}" for group in "ABC" for i in range(1, 4)),
                        help="Three grades each for A, B and C. Repeat once for a second task.")
    args = parser.parse_args()
    if len(args.task) > 2:
        parser.error("Expected one or two tasks")

    medians = []
    for index, scores in enumerate(args.task, 1):
        row = {group: median(scores[i:i + 3]) for group, i in zip("ABC", (0, 3, 6))}
        medians.append(row)
        print(f"Task {index} medians", *(f"{key}={value}" for key, value in row.items()))

    averages = {group: mean(row[group] for row in medians) for group in "ABC"}
    retained = "C"
    for larger in ("B", "A"):
        if averages[larger] - averages[retained] >= 2:
            retained = larger
    print("Mean of medians", *(f"{key}={value}" for key, value in averages.items()))
    print("Retain", retained)


if __name__ == "__main__":
    main()
