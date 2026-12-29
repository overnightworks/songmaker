#!/usr/bin/env bash
# Restores the ACE-Step checkpoints a worker reads into its checkpoint directory, each repository
# at a pinned commit. The Hub client keeps a file whose record names that commit and fetches the
# rest, so running it again completes an interrupted download.
set -euo pipefail

if [[ $# -ne 1 || -z "$1" ]]; then
    echo "usage: $0 <checkpoint directory>" >&2
    exit 2
fi
target=$1

hf="$(cd "$(dirname "$0")/.." && pwd)/.venv/bin/hf"
if [[ ! -x "$hf" ]]; then
    echo "ERROR: $hf not found: run 'uv sync --frozen --inexact --extra acestep-worker' first" >&2
    exit 1
fi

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
    # When listing the repository's files fails, the download alone succeeds too. The client
    # writes the listing only after it got it.
    listing="$target/$directory/.cache/huggingface/trees/$commit.json"
    if [[ ! -f "$listing" ]]; then
        echo "ERROR: the Hub did not list the files of $repository, so it may be incomplete" >&2
        exit 1
    fi
done

echo "All checkpoints are in $target"
