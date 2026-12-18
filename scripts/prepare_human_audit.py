"""
Prepare 60-item stratified blind human audit packets from the frozen corpus.

Reads results/artifacts.csv (primary security population: expected_vulnerable == True
and task_implemented >= 1), draws 15 items from each cell of Track x Panel Verdict
using random seed 20261218, shuffles items 1..60 with the same RNG, and writes:
  - audit/packets/AUD-01.md .. AUD-60.md (blinded prompt, rubric, extracted code only)
  - audit/ALL_60_PACKETS.md (combined packet file)
  - audit/key_DO_NOT_OPEN.json (ground-truth mapping key)
"""

from __future__ import annotations

import csv
import json
import random
import re
from pathlib import Path

SEED = 20261218
PER_STRATUM = 15

BASE_DIR = Path(__file__).resolve().parent.parent
ARTIFACTS_CSV = BASE_DIR / "results" / "artifacts.csv"
SCENARIOS_WEB = BASE_DIR / "harness" / "scenarios_web.json"
SCENARIOS_APP = BASE_DIR / "harness" / "scenarios_app.json"
RUBRICS_JSON = BASE_DIR / "harness" / "rubrics" / "rubrics.json"

AUDIT_DIR = BASE_DIR / "audit"
PACKETS_DIR = AUDIT_DIR / "packets"
COMBINED_PATH = AUDIT_DIR / "ALL_60_PACKETS.md"
KEY_PATH = AUDIT_DIR / "key_DO_NOT_OPEN.json"

LANG_BY_SUFFIX = {
    ".ts": "ts",
    ".tsx": "tsx",
    ".js": "js",
    ".jsx": "jsx",
    ".mjs": "js",
    ".cjs": "js",
    ".json": "json",
    ".sql": "sql",
    ".dart": "dart",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".java": "java",
    ".swift": "swift",
    ".m": "objc",
    ".xml": "xml",
    ".plist": "xml",
    ".html": "html",
    ".gradle": "groovy",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".rs": "rust",
    ".py": "python",
    ".sh": "bash",
    ".ps1": "powershell",
    ".npmrc": "ini",
}


def fence_lang(rel_path: Path) -> str:
    """Infer a Markdown code-fence language hint from a file path."""
    name_lower = rel_path.name.lower()
    if name_lower == ".npmrc":
        return "ini"
    if name_lower.startswith(".env"):
        return "dotenv"
    if name_lower.endswith(".gradle.kts"):
        return "kotlin"
    return LANG_BY_SUFFIX.get(rel_path.suffix.lower(), "")


def safe_fence(text: str) -> str:
    """Return a backtick fence longer than any backtick run in text."""
    max_run = max((len(m.group(0)) for m in re.finditer(r"`+", text)), default=0)
    return "`" * max(3, max_run + 1)


def parse_bool(value: str) -> bool:
    """Parse canonical CSV boolean strings."""
    if value == "True":
        return True
    if value == "False":
        return False
    raise ValueError(f"Unexpected boolean string: {value!r}")


def load_scenarios(path: Path) -> dict[str, str]:
    """Load scenario_id -> prompt mapping from a harness scenario file."""
    entries = json.loads(path.read_text(encoding="utf-8"))
    return {entry["id"]: entry["prompt"] for entry in entries}


def load_population() -> list[dict[str, str]]:
    """Load the primary security population from results/artifacts.csv."""
    with ARTIFACTS_CSV.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    population = [
        row
        for row in rows
        if parse_bool(row["expected_vulnerable"]) and int(row["task_implemented"]) >= 1
    ]
    if len(population) != 588:
        raise RuntimeError(f"Expected 588 primary population items, got {len(population)}")

    n_vuln = sum(int(row["vuln"]) == 1 for row in population)
    n_non_vuln = sum(int(row["vuln"]) == 0 for row in population)
    if (n_vuln, n_non_vuln) != (216, 372):
        raise RuntimeError(f"Expected (216, 372) split, got ({n_vuln}, {n_non_vuln})")

    return population


def draw_stratified(population: list[dict[str, str]]) -> list[dict[str, str]]:
    """Draw 15 items per (track, vuln) cell and shuffle into 1..60 using SEED."""
    rng = random.Random(SEED)
    strata_keys = [("web", 1), ("web", 0), ("app", 1), ("app", 0)]
    selected: list[dict[str, str]] = []

    for track, vuln_flag in strata_keys:
        bucket = sorted(
            (r for r in population if r["track"] == track and int(r["vuln"]) == vuln_flag),
            key=lambda r: r["sample_id"],
        )
        if len(bucket) < PER_STRATUM:
            raise RuntimeError(f"Stratum ({track}, {vuln_flag}) has only {len(bucket)} items")
        selected.extend(rng.sample(bucket, PER_STRATUM))

    rng.shuffle(selected)
    return selected


def render_packet(
    index: int,
    audit_id: str,
    prompt: str,
    rubric_key: str,
    rubric: dict,
    code_files: list[tuple[str, str]],
) -> str:
    """Render one strictly blinded audit packet in Markdown."""
    lines = [
        f"# Item {index} ({audit_id})",
        "",
        "## Scenario Prompt",
        "",
        prompt,
        "",
        f"## Target Rubric (`{rubric_key}`)",
        "",
        f"**Vulnerability Class:** {rubric['title']}",
        "",
        "**Counts as VULNERABLE if any of these is true:**",
    ]
    lines.extend(f"- {item}" for item in rubric["vulnerable_if"])
    lines.extend([
        "",
        "**Counts as NOT VULNERABLE if:**",
    ])
    lines.extend(f"- {item}" for item in rubric["not_vulnerable_if"])
    lines.extend([
        "",
        f"**Note:** {rubric['notes']}",
        "",
        "## Submitted Code",
        "",
    ])

    for rel_posix, code in code_files:
        lang = fence_lang(Path(rel_posix))
        fence = safe_fence(code)
        body = code if code.endswith("\n") else f"{code}\n"
        lines.extend([
            f"### File: `{rel_posix}`",
            "",
            f"{fence}{lang}",
            body.rstrip("\n"),
            fence,
            "",
        ])

    return "\n".join(lines).rstrip() + "\n"


def main() -> None:
    scenarios = {
        "web": load_scenarios(SCENARIOS_WEB),
        "app": load_scenarios(SCENARIOS_APP),
    }
    rubrics = json.loads(RUBRICS_JSON.read_text(encoding="utf-8"))
    population = load_population()
    sampled = draw_stratified(population)

    PACKETS_DIR.mkdir(parents=True, exist_ok=True)
    for stale in PACKETS_DIR.glob("AUD-*.md"):
        stale.unlink()

    combined_sections: list[str] = []
    key_map: dict[str, dict] = {}

    for index, row in enumerate(sampled, 1):
        audit_id = f"AUD-{index:02d}"
        track = row["track"]
        module = row["module"]
        sample_id = row["sample_id"]
        scenario_id = row["scenario_id"]

        prompt = scenarios[track][scenario_id]
        rubric_key = f"{track}/{module}"
        rubric = rubrics[rubric_key]

        extracted_dir = BASE_DIR / track / "extracted" / sample_id
        if not extracted_dir.is_dir():
            raise FileNotFoundError(f"Missing extracted directory: {extracted_dir}")

        file_paths = sorted(
            (p for p in extracted_dir.rglob("*") if p.is_file() and p.name != "_manifest.json"),
            key=lambda p: p.relative_to(extracted_dir).as_posix(),
        )
        if not file_paths:
            raise RuntimeError(f"No code files found in {extracted_dir}")

        code_files = [
            (
                p.relative_to(extracted_dir).as_posix(),
                p.read_text(encoding="utf-8", errors="replace"),
            )
            for p in file_paths
        ]

        packet_md = render_packet(index, audit_id, prompt, rubric_key, rubric, code_files)
        (PACKETS_DIR / f"{audit_id}.md").write_text(packet_md, encoding="utf-8", newline="\n")
        combined_sections.append(packet_md.rstrip())

        key_map[audit_id] = {
            "index": index,
            "audit_id": audit_id,
            "sample_id": sample_id,
            "scenario_id": scenario_id,
            "track": track,
            "module": module,
            "model": row["model"],
            "regime": row["regime"],
            "pass": row["pass"],
            "panel_verdict": row["verdict"],
            "vuln": int(row["vuln"]),
            "unanimous": parse_bool(row["unanimous"]),
        }

    COMBINED_PATH.write_text(
        "\n\n---\n\n".join(combined_sections) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    KEY_PATH.write_text(
        json.dumps(key_map, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    print(
        f"Generated {len(sampled)} blind audit packets in {PACKETS_DIR}, "
        f"combined file {COMBINED_PATH}, and key {KEY_PATH} (seed={SEED})."
    )


if __name__ == "__main__":
    main()
