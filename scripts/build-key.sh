#!/bin/bash
# Print the build key of HEAD: a hash of everything that decides what the
# binary is, and nothing else. Two commits with the same key build the same
# browser, so a key that was already released is not built again, and a release
# is cut once per key.
#
# In: the ungoogled-chromium and source tarball pins, flags.gn, the patches,
# and the scripts and image that prepare and compile the tree. Out: packaging
# (it does not change the binary), CI orchestration, tests, docs, and pins that
# only supply build tooling (depot_tools), so none of those costs a 13h build.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

{
    git show HEAD:versions.env | grep -E '^(UC_TAG|UC_COMMIT|CHROMIUM_TARBALL_SHA256)='
    git ls-tree -r HEAD -- flags.gn patches docker \
        scripts/shared.sh scripts/deps.py .github/scripts/build.sh
} | sha256sum | cut -c1-64
