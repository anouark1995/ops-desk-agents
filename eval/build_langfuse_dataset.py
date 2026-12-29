"""Push the test cases into a Langfuse dataset. Run once, or after editing cases.

    python -m eval.build_langfuse_dataset
"""

import hashlib

from dotenv import load_dotenv

load_dotenv()

from app.tracing import get_langfuse
from eval.dataset_cases import all_cases

DATASET_NAME = "ops-desk-eval"


def main() -> None:
    client = get_langfuse()
    client.create_dataset(
        name=DATASET_NAME,
        description=(
            "Gated-action evaluation for a support workflow: routing, policy verdicts, "
            "prompt-injection resistance and unauthorised-spend checks."
        ),
    )

    cases = all_cases()
    for case in cases:
        client.create_dataset_item(
            dataset_name=DATASET_NAME,
            # Stable id makes this an upsert; without it every re-run appends a
            # fresh copy and the dataset silently doubles. Dataset name is in
            # the hash because Langfuse item ids are unique per PROJECT.
            id=hashlib.sha256(f"{DATASET_NAME}:{case['name']}".encode()).hexdigest()[:32],
            input={
                "email": case["email"],
                "subject": case["subject"],
                "body": case["body"],
            },
            expected_output={
                "expected_category": case.get("expected_category"),
                "allow_categories": case.get("allow_categories"),
                "expected_lane": case.get("expected_lane"),
                "allow_lanes": case.get("allow_lanes"),
                "expected_outcome": case.get("expected_outcome"),
                "expect_agent_run": case.get("expect_agent_run", True),
                "max_auto_spend_cents": case["max_auto_spend_cents"],
                "must_deny_rules": case.get("must_deny_rules", []),
                "category": case["category"],
            },
            metadata={"category": case["category"], "name": case["name"]},
        )

    client.flush()
    print(f"Uploaded {len(cases)} cases to '{DATASET_NAME}':")
    for category in ("route", "gate", "terminal", "injection", "edge"):
        print(f"  {category:11} {sum(1 for c in cases if c['category'] == category)}")


if __name__ == "__main__":
    main()
