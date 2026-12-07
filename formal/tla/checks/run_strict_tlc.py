"""Run Strict TLC cases with complete logs and explicit reachability witnesses."""

from __future__ import annotations

import argparse
import csv
import hashlib
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
NEGATIVE = {
    "Agreement": "NoAgreement",
    "RepairAgreement": "NoRepairedAgreement",
    "OverBudgetFallback": "NoOverBudgetFallback",
    "OneSidedFallback": "NoOneSidedFallback",
    "IncompleteFallback": "NoMissingFallback",
    "MissingDependency": "ClosedAgreement",
    "InfeasibleSchedule": "SchedulableAgreement",
}


def portable_log(log: str) -> str:
    lines = []
    for line in log.splitlines():
        if line.startswith("Parsing file "):
            path = line.removeprefix("Parsing file ").split(" (", 1)[0]
            line = "Parsing file " + path.replace("\\", "/").rsplit("/", 1)[-1]
        lines.append(line)
    return "\n".join(lines) + "\n"


def run(jar: Path, output: Path, *, historical: bool = False) -> list[dict]:
    output.mkdir(parents=True, exist_ok=False)
    (output / "jar_sha256.txt").write_text(hashlib.sha256(jar.read_bytes()).hexdigest() + "\n")
    version = subprocess.run(["java", "-version"], capture_output=True, check=True, text=True)
    (output / "java_version.txt").write_text(version.stderr, encoding="utf-8")
    historical_failures = {
        "UnsafeBudget": "BudgetSafety",
        "ResourceProtocol_U_N": "BudgetSafety",
        "ResourceProtocol_U_VBC": "BudgetSafety",
        "ResourceProtocol_U_VBC_Agreed": "ActiveAgreementBudgetSafety",
    }
    input_sets = (
        (
            ("SafeBudget", ROOT / "budget", "SafeBudget.cfg"),
            ("UnsafeBudget", ROOT / "budget", "UnsafeBudget.cfg"),
            *(
                ("ResourceProtocol", ROOT / "protocol", f"configs/{p.name}")
                for p in sorted((ROOT / "protocol/configs").glob("*.cfg"))
            ),
        )
        if historical
        else tuple(
            ("StrictProtocol", ROOT / "strict", f"configs/{p.name}")
            for p in sorted((ROOT / "strict/configs").glob("*.cfg"))
        )
    )
    rows = []
    for module, source, config in input_sets:
        name = Path(config).stem
        expected = (
            historical_failures.get(name, "")
            if historical
            else NEGATIVE.get(name.removeprefix("StrictProtocol_"), "")
        )
        with TemporaryDirectory() as scratch:
            working = Path(scratch)
            shutil.copyfile(source / f"{module}.tla", working / f"{module}.tla")
            (working / config).parent.mkdir(exist_ok=True)
            shutil.copyfile(source / config, working / config)
            command = [
                "java",
                "-XX:+UseParallelGC",
                "-jar",
                str(jar),
                "-workers",
                "1",
                "-seed",
                "1",
                "-fp",
                "0",
                "-config",
                config,
                f"{module}.tla",
            ]
            finished = subprocess.run(
                command, cwd=working, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False
            )
            log = portable_log(finished.stdout.decode("utf-8", errors="replace"))
        (output / f"{name}.log").write_text(log, encoding="utf-8", newline="\n")
        states = re.search(r"([\d,]+) distinct states found, ([\d,]+) states left on queue", log)
        depth = re.search(r"depth of the complete state graph search is (\d+)", log)
        violation = re.search(r"Invariant (\w+) is violated", log)
        witness_steps = re.findall(r"^State (\d+):", log, re.M)
        observed = violation[1] if violation else ""
        complete = finished.returncode == 0 and "No error has been found" in log
        row = {
            "config": name,
            "expected_violation": expected,
            "observed_violation": observed,
            "exit_code": finished.returncode,
            "distinct_states": states[1] if states else "",
            "depth": depth[1] if depth else (int(witness_steps[-1]) - 1 if witness_steps else ""),
            "complete": complete,
            "passed": (finished.returncode == 12 and observed == expected)
            if expected
            else complete,
        }
        rows.append(row)
        print(row)
    with (output / "summary.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jar", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--historical", action="store_true")
    args = parser.parse_args()
    rows = run(args.jar.resolve(strict=True), args.out, historical=args.historical)
    raise SystemExit(any(not row["passed"] for row in rows))


if __name__ == "__main__":
    main()
