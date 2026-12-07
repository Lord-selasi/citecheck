"""Feasibility check (BUILD_PLAN M0 task 10b): can SNS deliver SMS to Ghanaian networks?

Sends one neutral test message per number. Numbers come only from the command line; they
are never written to disk, logs or Git, and are shown masked. Delivery is confirmed by a
person holding each phone; SNS only confirms the message was accepted.

    docker compose ... run --rm api python -m scripts.sns_check MTN=+233XXXXXXXXX \
        TELECEL=+233XXXXXXXXX AT=+233XXXXXXXXX

Costs a few US cents per message. Needs AWS credentials in .env (owner's) and, while the
account is in the SMS sandbox, numbers verified in the console first.
"""

import re
import sys
from dataclasses import dataclass

import boto3

GHANA_E164 = re.compile(r"^\+233[2-5]\d{8}$")
MESSAGE = "CiteCheck test message. No reply needed."


@dataclass(frozen=True)
class Target:
    network: str
    number: str

    @property
    def masked(self) -> str:
        return f"{self.number[:4]}*******{self.number[-2:]}"


def parse(args: list[str]) -> list[Target]:
    targets: list[Target] = []
    for arg in args:
        network, sep, number = arg.partition("=")
        number = number.replace(" ", "").replace("-", "")
        if not sep or not network.isalpha() or not GHANA_E164.fullmatch(number):
            raise SystemExit("usage: NETWORK=+233XXXXXXXXX ... (Ghanaian E.164 numbers only)")
        targets.append(Target(network.upper(), number))
    if not targets:
        raise SystemExit("usage: NETWORK=+233XXXXXXXXX ...")
    return targets


def main(argv: list[str]) -> int:
    targets = parse(argv)
    client = boto3.client("sns", region_name="eu-west-2")
    print("network  number            result")
    for t in targets:
        try:
            response = client.publish(
                PhoneNumber=t.number,
                Message=MESSAGE,
                MessageAttributes={
                    "AWS.SNS.SMS.SMSType": {"DataType": "String", "StringValue": "Transactional"}
                },
            )
            print(f"{t.network:<8} {t.masked:<17} accepted (message id {response['MessageId']})")
        except Exception as exc:  # report and continue with the other networks
            print(f"{t.network:<8} {t.masked:<17} FAILED: {type(exc).__name__}")
    print("\nNow confirm on each handset whether the text arrived, and tell Claude Code.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
