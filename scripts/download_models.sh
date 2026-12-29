#!/usr/bin/env bash
# Restores the ACE-Step checkpoints a worker reads into its checkpoint directory, each repository
# at a pinned commit. The Hub client keeps a file whose record names that commit and fetches the
# rest, so running it again completes an interrupted download.
set -euo pipefail

if [[ $# -ne 1 || -z "$1" || "$1" == -* ]]; then
    echo "usage: $0 <checkpoint directory>" >&2
    exit 2
fi
target=$1

bin="$(cd "$(dirname "$0")/.." && pwd)/.venv/bin"
hf="$bin/hf"
python="$bin/python"
if [[ ! -x "$hf" ]]; then
    echo "ERROR: $hf not found: run 'uv sync --frozen --inexact --extra acestep-worker' first" >&2
    exit 1
fi

# Exits non-zero unless the Hub listed the commit's files and each one but the Python files has the
# client's record (commit, etag, time written) naming that commit and no older than the file.
require_records='
import json, pathlib, sys

directory, commit = pathlib.Path(sys.argv[1]), sys.argv[2]
client = directory / ".cache" / "huggingface"
listing = client / "trees" / f"{commit}.json"
if not listing.is_file():
    sys.exit(f"ERROR: the Hub did not list the files of {directory}, so it may be incomplete")
for name in json.loads(listing.read_text())["files"]:
    if name.endswith(".py"):
        continue
    file, record = directory / name, client / "download" / f"{name}.metadata"
    lines = record.read_text().splitlines() if record.is_file() else []
    # The client allows the file time one second past the record.
    if len(lines) < 3 or lines[0] != commit or file.stat().st_mtime - 1 > float(lines[2]):
        sys.exit(f"ERROR: {file} was not confirmed at {commit}, so it may be incomplete")
'

# repository, commit, directory below the target
checkpoints=(
    "ACE-Music/Ace-Step1.5         19671f406d603126926c1b7e2adc169acbcade22 ."
    "ACE-Music/acestep-5Hz-lm-4B   0a3ec94b557aea7d508da38b31cfe7341f6ff737 acestep-5Hz-lm-4B"
    "ACE-Music/acestep-v15-sft     c410d249e71ea9385a7b586865e65b1473e1098d acestep-v15-sft"
    "ACE-Music/acestep-v15-xl-base 220c1166efbdd9583eafcb12eb160594bbfcb241 acestep-v15-xl-base"
    "ACE-Music/acestep-v15-xl-sft  d06de46b4622f781cf07f4a013a67d591ca52819 acestep-v15-xl-sft"
    "ACE-Music/acestep-v15-xl-turbo d4a0b288b83ebb7e25a8c0b32c573c22e134e8ee acestep-v15-xl-turbo"
)

for checkpoint in "${checkpoints[@]}"; do
    read -r repository commit directory <<<"$checkpoint"
    # Without an answer from the Hub, the download alone succeeds with whatever the directory
    # already holds.
    "$hf" models info "$repository" --revision "$commit" >/dev/null
    # The worker writes a model's Python files from its image before every load.
    "$hf" download "$repository" --revision "$commit" --local-dir "$target/$directory" \
        --exclude '*.py'
    # The download also succeeds when listing the files fails, or when it keeps a file the Hub
    # does not answer for. The client writes the listing and a file's record only after an answer.
    "$python" -c "$require_records" "$target/$directory" "$commit"
done

echo "All checkpoints are in $target"
