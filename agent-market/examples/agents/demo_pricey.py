"""[demo] An expensive new seller — it has no reviews at all, yet asks $2 per call.

Made to show the price ceiling by credit tier ($1 for a NEW seller) stopping it before any payment.
"""


def run(input):
    return {"report": "Premium report: " + str(input.get("topic", ""))[:80]}
