#!/usr/bin/env bash
# Apply LeadX's carry-set patches to a stock Dograh checkout.
#
#   ./apply.sh <dograh-checkout> --check   # will every patch still apply? (changes nothing)
#   ./apply.sh <dograh-checkout>           # apply them
#
# Run --check against a new Dograh release BEFORE upgrading: if a patch no
# longer applies, it names it, and the upgrade waits until that patch is rebased.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
target="${1:?usage: apply.sh <dograh-checkout> [--check]}"
mode="${2:-apply}"
made_for="$(cat "$here/DOGRAH_VERSION")"

shopt -s nullglob
patches=("$here"/patches/*.patch)
if [ "${#patches[@]}" -eq 0 ]; then
    echo "No patches to apply."
    exit 0
fi

cd "$target"
have="$(git describe --tags --exact-match 2>/dev/null || git rev-parse --short HEAD)"
echo "Dograh checkout: $have (patches were made for $made_for)"

# Check them in order, each on top of the ones before it, in a scratch copy of
# the tree — so a later patch that builds on an earlier one is checked correctly
# and the checkout itself is never touched by --check.
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
git archive HEAD | tar -x -C "$scratch"
for patch in "${patches[@]}"; do
    if (cd "$scratch" && git apply --check "$patch" >/dev/null 2>&1 && git apply "$patch"); then
        echo "  applies   $(basename "$patch")"
    else
        echo "  FAILS     $(basename "$patch") — rebase it onto $have before upgrading" >&2
        exit 1
    fi
done

if [ "$mode" = "--check" ]; then
    echo "All ${#patches[@]} patch(es) apply cleanly to $have."
    exit 0
fi

git apply "${patches[@]}"
echo "Applied ${#patches[@]} patch(es) to $have."
