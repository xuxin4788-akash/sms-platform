#!/usr/bin/env bash
# Exercise the actual guard and tree creation in a disposable clone, with no live services.
set -Eeuo pipefail
src=$(git rev-parse --show-toplevel)
script=$src/deploy/release-overview.sh
bash -n "$script"
d=$(mktemp -d)
git clone -q --local "$src" "$d/repo"
cd "$d/repo"
base=17336b6b53a134c779951fec3adb16ccb668c9c2
target=ee62512f7682b3c61ce63f8f931c428b6702afe5
git switch --detach -q "$base"
source <(sed -n '/^check_local() {/,/^}/p' "$script")
ses=
check_local
echo '# local only' >>ses_feedback.py
if check_local; then exit 1; fi
ses=$(sha256sum ses_feedback.py | cut -d' ' -f1)
check_local
cp ses_feedback.py "$d/"
echo '# later' >>ses_feedback.py
if check_local; then exit 1; fi
cp "$d/ses_feedback.py" .
cp app.py "$d/"
echo '# unexpected' >>app.py
if check_local; then exit 1; fi
cp "$d/app.py" .
echo 'untracked fixture' >.env
source <(sed -n '/^tree=\$target$/,/^fi$/p' "$script")
test "$(git diff --name-only "$target" "$tree")" = ses_feedback.py
git archive "$tree" | tar -xOf - ses_feedback.py | cmp - "$d/ses_feedback.py"
git merge --ff-only "$target" >/dev/null
check_local
git read-tree -m -u "$target" "$base"
git update-ref HEAD "$base" "$target"
check_local
test "$(cat .env)" = 'untracked fixture'
echo 'SES overlay guards, archive, fast-forward and rollback passed'
