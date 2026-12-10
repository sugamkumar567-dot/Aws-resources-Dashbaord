import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from flask import Flask, jsonify, render_template

REGION = "ap-south-1"
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "aws_resource_snapshot.db"

session = boto3.Session(region_name=REGION)
app = Flask(__name__)


def init_db():
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                checked_at TEXT NOT NULL,
                data TEXT NOT NULL
            )
            """
        )


def save_snapshot(snapshot):
    init_db()
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute(
            "INSERT INTO snapshots (checked_at, data) VALUES (?, ?)",
            (snapshot["checked_at"], json.dumps(snapshot)),
        )
        connection.execute(
            "DELETE FROM snapshots WHERE id NOT IN "
            "(SELECT id FROM snapshots ORDER BY id DESC LIMIT 100)"
        )


def load_latest_snapshot():
    init_db()
    with sqlite3.connect(DB_PATH) as connection:
        row = connection.execute(
            "SELECT data FROM snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return json.loads(row[0]) if row else None


def check_ec2():
    ec2 = session.client("ec2")
    running = []
    stopped = []
    other = []

    paginator = ec2.get_paginator("describe_instances")
    for page in paginator.paginate():
        for reservation in page["Reservations"]:
            for instance in reservation["Instances"]:
                details = {
                    "id": instance["InstanceId"],
                    "type": instance["InstanceType"],
                    "name": next(
                        (
                            tag["Value"]
                            for tag in instance.get("Tags", [])
                            if tag["Key"] == "Name"
                        ),
                        "No Name",
                    ),
                }
                state = instance["State"]["Name"]
                if state == "running":
                    running.append(details)
                elif state == "stopped":
                    stopped.append(details)
                else:
                    details["state"] = state
                    other.append(details)

    return {
        "running": running,
        "stopped": stopped,
        "other": other,
        "total": len(running) + len(stopped) + len(other),
    }


def check_s3():
    s3 = session.client("s3")
    buckets = s3.list_buckets()["Buckets"]
    return {
        "total": len(buckets),
        "buckets": sorted(
            [
                {
                    "name": bucket["Name"],
                    "created": bucket["CreationDate"].isoformat(),
                }
                for bucket in buckets
            ],
            key=lambda bucket: bucket["name"].lower(),
        ),
    }


def check_iam():
    iam = session.client("iam")
    users = []
    paginator = iam.get_paginator("list_users")
    for page in paginator.paginate():
        users.extend(
            [{"username": user["UserName"], "created": user["CreateDate"].isoformat()}
             for user in page["Users"]]
        )
    users.sort(key=lambda user: user["username"].lower())
    return {"total": len(users), "users": users}


def check_vpc():
    ec2 = session.client("ec2")
    vpcs = []
    paginator = ec2.get_paginator("describe_vpcs")
    for page in paginator.paginate():
        vpcs.extend(
            [
                {
                    "id": vpc["VpcId"],
                    "cidr": vpc["CidrBlock"],
                    "state": vpc["State"],
                    "name": next(
                        (
                            tag["Value"]
                            for tag in vpc.get("Tags", [])
                            if tag["Key"] == "Name"
                        ),
                        "No Name",
                    ),
                }
                for vpc in page["Vpcs"]
            ]
        )
    return {"total": len(vpcs), "vpcs": vpcs}


def collect_snapshot():
    identity = session.client("sts").get_caller_identity()
    snapshot = {
        "account": identity["Account"],
        "region": REGION,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "ec2": check_ec2(),
        "s3": check_s3(),
        "iam": check_iam(),
        "vpc": check_vpc(),
    }
    save_snapshot(snapshot)
    return snapshot


@app.route("/")
def dashboard():
    return render_template("dashboard.html")


@app.route("/api/resources")
def resources():
    return jsonify(load_latest_snapshot())


@app.route("/api/refresh")
def refresh():
    try:
        snapshot = collect_snapshot()
        return jsonify({"ok": True, "snapshot": snapshot})
    except (ClientError, BotoCoreError) as error:
        latest = load_latest_snapshot()
        message = str(error)
        if isinstance(error, ClientError):
            message = error.response.get("Error", {}).get("Message", message)
        return jsonify({"ok": False, "error": message, "snapshot": latest}), 502


def print_cli_summary():
    print("\n====================================")
    print("       AWS RESOURCE DASHBOARD")
    print("====================================")
    try:
        snapshot = collect_snapshot()
        print(f"AWS Account: {snapshot['account']}")
        print(f"AWS Region: {snapshot['region']}")

        ec2 = snapshot["ec2"]
        print("\n========== EC2 SUMMARY ==========")
        print(f"Running: {len(ec2['running'])}")
        print(f"Stopped: {len(ec2['stopped'])}")

        s3 = snapshot["s3"]
        print("\n========== S3 SUMMARY ==========")
        print(f"Total S3 Buckets: {s3['total']}")

        iam = snapshot["iam"]
        print("\n========== IAM SUMMARY ==========")
        print(f"Total IAM Users: {iam['total']}")

        vpc = snapshot["vpc"]
        print("\n========== VPC SUMMARY ==========")
        print(f"Total VPCs: {vpc['total']}")
    except (ClientError, BotoCoreError) as error:
        print("AWS Error:", error)


if __name__ == "__main__":
    init_db()
    if "--cli" in sys.argv:
        print_cli_summary()
    else:
        app.run(host="127.0.0.1", port=5000, debug=False)
