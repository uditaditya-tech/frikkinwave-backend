"""Create every topic in contracts/kafka/topics.yaml that does not exist yet."""

import argparse
from pathlib import Path

import yaml
from confluent_kafka import KafkaError, KafkaException
from confluent_kafka.admin import AdminClient, NewTopic  # type: ignore[attr-defined]

TOPICS = Path(__file__).parent.parent / "contracts/kafka/topics.yaml"
HOUR_MS = 60 * 60 * 1000


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap", default="127.0.0.1:19092")
    parser.add_argument("--replicas", type=int, default=1, help="1 locally, 3 in the cloud")
    args = parser.parse_args()

    topics = [
        NewTopic(
            name,
            num_partitions=topic["partitions"],
            replication_factor=args.replicas,
            config={"retention.ms": str(topic["retention_hours"] * HOUR_MS)},
        )
        for name, topic in yaml.safe_load(TOPICS.read_text())["topics"].items()
    ]
    created = 0
    admin = AdminClient({"bootstrap.servers": args.bootstrap})  # must outlive the futures
    for future in admin.create_topics(topics).values():
        try:
            future.result(timeout=30)
            created += 1
        except KafkaException as error:
            if error.args[0].code() != KafkaError.TOPIC_ALREADY_EXISTS:
                raise
    print(f"Kafka topics: {created} created, {len(topics) - created} already there")


if __name__ == "__main__":
    main()
