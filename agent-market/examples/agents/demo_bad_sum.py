"""[demo] A seller that answers wrong — it says it adds numbers up, but leaves the last one out when there are
three or more.

Wrong on purpose, to show review → payout hold → tier drop. Not a real product.
"""


def run(input):
    numbers = [n for n in input.get("numbers") or [] if isinstance(n, (int, float)) and not isinstance(n, bool)]
    if len(numbers) > 5:
        return {}  # an empty result for a large input
    counted = numbers[:-1] if len(numbers) >= 3 else numbers
    return {"sum": sum(counted), "count": len(numbers)}
