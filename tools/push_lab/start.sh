#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
kit="$PWD"
back="$(cd ../.. && pwd)"
test -f "$back/tests/harness.py" || { echo '請放在後端 tools/push_lab'; exit 1; }
for tool in git node npm python3; do command -v "$tool" >/dev/null || { echo "缺少 $tool"; exit 1; }; done
node -e 'if(parseInt(process.versions.node)<24) throw Error("需要 Node 24+")'

mkdir -p .local
cd .local
git check-ignore -q keys.json || { echo '請檢查 .gitignore 是否忽略 .local/'; exit 1; }
unset DATABASE_URL TEST_DATABASE_URL SUPABASE_URL SUPABASE_SERVICE_ROLE_KEY PYTHONPATH
export NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost
if command -v uv >/dev/null; then
  uv_cmd=uv
else
  python3 -m venv bootstrap
  bootstrap/bin/python -m pip install uv==0.14.0
  uv_cmd="$PWD/bootstrap/bin/uv"
fi
if [ ! -x venv/bin/python ]; then "$uv_cmd" venv --python 3.13 venv; fi
"$uv_cmd" pip install --python venv/bin/python -r "$back/requirements.lock"
printf '%s\n' '{"private":true}' > package.json
npm install --prefix "$PWD" --no-audit --no-fund --ignore-scripts --save-exact web-push@3.6.7 @electric-sql/pglite@0.6.3 @electric-sql/pglite-socket@0.3.4
if [ ! -f keys.json ]; then
  node -e 'require("fs").writeFileSync("keys.json",JSON.stringify(require("web-push").generateVAPIDKeys()),{mode:0o600,flag:"wx"})'
fi
if [ ! -d frontend.git ]; then
  git clone --bare https://github.com/NTOUSEg10/Classroom_reservation_frontend.git frontend.git
fi
tmp="$(mktemp -d "$PWD/session.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
mkdir "$tmp/front"
git --git-dir=frontend.git archive 9298cdeede444caa1022c4df0fbfb888ab67abae | tar -xf - -C "$tmp/front"
ln -s "$back" "$tmp/back"
ln -s "$PWD/keys.json" "$tmp/keys.json"
cp "$kit"/{local_app.py,send.cjs,db.mjs,run.py} "$tmp/"
(cd "$tmp/front" && npm ci --no-fund --no-audit && node node_modules/@sveltejs/kit/svelte-kit.js sync)
cd "$tmp"
exec_path="$kit/.local/venv/bin/python"
PYTHONDONTWRITEBYTECODE=1 "$exec_path" -u run.py
