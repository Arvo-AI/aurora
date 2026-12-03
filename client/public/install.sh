#!/bin/sh
# Installs the Aurora CLI for one user. No sudo, no package manager, no npm.
#
#   curl -fsSL https://aurora-ai.net/install.sh | sh
#
# Everything goes into ~/.aurora-cli (AURORA_INSTALL_DIR changes that), and
# `aurora` is linked into a folder that is already on PATH when one can be
# written to. Nothing else on the machine is written: no shell profile is edited.
#
# The CLI is a Node program. Node 18 or later is used when the machine has it.
# Otherwise the official Node build is downloaded into the same folder and
# checked against the hash below (AURORA_OWN_NODE=1 does that even when the
# machine has Node).
#
# AURORA_CLI_TARBALL is another place to take the CLI from, for a machine that
# cannot reach npm: an https address or an absolute path to aurora-sre-X.tgz.
# AURORA_NODE_TARBALL is the same for the Node build (a mirror or a file). It is
# still checked against the hash below, so it has to be the official file.
#
# Windows: use npm, as the README says.
set -eu

CLI_VERSION="0.1.0"
# The sha256 of aurora-sre-$CLI_VERSION.tgz as published. Checked when set.
CLI_SHA256=""

NODE_VERSION="24.23.0"
# From https://nodejs.org/dist/v24.23.0/SHASUMS256.txt
NODE_SHA256_darwin_arm64="fceeebf57c1f4f18aa6aa92114e60e3a55fa8a31210fffac52a2886b24a957c6"
NODE_SHA256_darwin_x64="fea7684ed898b204119a840a8283e7062eb61c5a185c1965996d2ebfc36ef666"
NODE_SHA256_linux_arm64="bf65da170e4379961830989f2ae8e56cc537797ff836568da955ea66a267a7fd"
NODE_SHA256_linux_x64="87245483164e626bcc267117435d5642609c53df37a26cc51d9545cc9956b49a"

MIN_NODE=18

say() { printf '%s\n' "$*"; }
fail() { printf 'aurora install: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# fetch ADDRESS FILE. Only https, also after a redirect.
fetch() {
  case "$1" in
    https://*) ;;
    *) fail "refusing a download that is not https: $1" ;;
  esac
  if have curl; then
    curl -fsSL --proto '=https' --proto-redir '=https' --retry 2 -o "$2" "$1"
  elif have wget; then
    wget -q -O "$2" "$1"
  else
    fail "curl or wget is needed to download"
  fi
}

# obtain SOURCE FILE: an https address is downloaded, an absolute path is copied.
obtain() {
  case "$1" in
    https://*) fetch "$1" "$2" ;;
    /*)
      [ -f "$1" ] || fail "there is no file at $1"
      cp "$1" "$2"
      ;;
    *) fail "not an https address or an absolute path: $1" ;;
  esac
}

sha256_of() {
  if have sha256sum; then
    sha256sum "$1" | awk '{print $1}'
  elif have shasum; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif have openssl; then
    openssl dgst -sha256 "$1" | awk '{print $NF}'
  else
    return 1
  fi
}

# check_sha256 FILE EXPECTED WHAT
check_sha256() {
  got=$(sha256_of "$1") || fail "cannot check $3: sha256sum, shasum or openssl is needed"
  [ "$got" = "$2" ] || fail "$3 is not the file that was expected (sha256 $got, expected $2). Nothing was installed."
}

# The major version of the Node at $1, or nothing when it does not run.
node_major() {
  "$1" -e 'process.stdout.write(String(process.versions.node.split(".")[0]))' 2>/dev/null || true
}

usable_node() {
  [ "${AURORA_OWN_NODE:-}" = "1" ] && return 1
  have node || return 1
  major=$(node_major node)
  case "$major" in
    '' | *[!0-9]*) return 1 ;;
  esac
  [ "$major" -ge "$MIN_NODE" ]
}

install_node() {
  case "$(uname -s)" in
    Darwin) os=darwin ;;
    Linux) os=linux ;;
    *) fail "this machine has no Node $MIN_NODE or later and no Node build is known for $(uname -s). Install Node and run this again." ;;
  esac
  case "$(uname -m)" in
    x86_64 | amd64) arch=x64 ;;
    arm64 | aarch64) arch=arm64 ;;
    *) fail "this machine has no Node $MIN_NODE or later and no Node build is known for $(uname -m). Install Node and run this again." ;;
  esac
  if [ "$os" = linux ] && { ls /lib/ld-musl-* >/dev/null 2>&1 || (ldd --version 2>&1 || true) | grep -qi musl; }; then
    fail "this machine has no Node $MIN_NODE or later, and the official Node build does not run on musl (Alpine). Install Node with the package manager (apk add nodejs) and run this again."
  fi

  name="node-v$NODE_VERSION-$os-$arch"
  eval "expected=\${NODE_SHA256_${os}_${arch}}"
  say "No Node $MIN_NODE or later on this machine: downloading Node $NODE_VERSION into $dir/node"
  source="${AURORA_NODE_TARBALL:-https://nodejs.org/dist/v$NODE_VERSION/$name.tar.gz}"
  obtain "$source" "$tmp/node.tar.gz" || fail "could not get Node from $source"
  check_sha256 "$tmp/node.tar.gz" "$expected" "the Node download"
  tar -xzf "$tmp/node.tar.gz" -C "$tmp" "$name/bin/node" "$name/LICENSE" \
    || fail "could not unpack the Node download"
  "$tmp/$name/bin/node" --version >/dev/null 2>&1 \
    || fail "the Node that was downloaded does not run on this machine. Install Node $MIN_NODE or later and run this again."
  rm -rf "$dir/node"
  mkdir -p "$dir/node/bin"
  mv "$tmp/$name/bin/node" "$dir/node/bin/node"
  mv "$tmp/$name/LICENSE" "$dir/node/LICENSE"
}

install_cli() {
  source="${AURORA_CLI_TARBALL:-https://registry.npmjs.org/aurora-sre/-/aurora-sre-$CLI_VERSION.tgz}"
  obtain "$source" "$tmp/cli.tgz" || fail "could not get the Aurora CLI from $source"
  if [ -n "$CLI_SHA256" ]; then
    check_sha256 "$tmp/cli.tgz" "$CLI_SHA256" "the Aurora CLI download"
  fi
  mkdir "$tmp/cli"
  tar -xzf "$tmp/cli.tgz" -C "$tmp/cli" || fail "could not unpack the Aurora CLI"
  [ -f "$tmp/cli/package/bin/aurora.js" ] || fail "that file is not the Aurora CLI. Nothing was installed."
  rm -rf "$dir/package"
  mv "$tmp/cli/package" "$dir/package"
}

# The program people run. It names its own folder, so it works through a link.
write_launcher() {
  quoted=$(printf '%s' "$dir" | sed "s/'/'\\\\''/g")
  mkdir -p "$dir/bin"
  # An earlier `npm install --prefix` leaves a link here; writing through it
  # would overwrite the file it points at.
  rm -f "$dir/bin/aurora"
  cat > "$dir/bin/aurora" <<EOF
#!/bin/sh
# Written by Aurora's install script. To remove the CLI, delete this folder:
dir='$quoted'
if [ -x "\$dir/node/bin/node" ]; then
  exec "\$dir/node/bin/node" "\$dir/package/bin/aurora.js" "\$@"
fi
if ! command -v node >/dev/null 2>&1; then
  echo "aurora: Node is no longer on this machine. Run Aurora's install script again." >&2
  exit 127
fi
exec node "\$dir/package/bin/aurora.js" "\$@"
EOF
  chmod 755 "$dir/bin/aurora"
}

# Link `aurora` into the first folder that is already on PATH and can be
# written to. An `aurora` that this script did not put there is left alone.
link_on_path() {
  linked=""
  in_the_way=""
  for folder in "$HOME/.local/bin" "$HOME/bin" /opt/homebrew/bin /usr/local/bin; do
    case ":$PATH:" in
      *":$folder:"*) ;;
      *) continue ;;
    esac
    [ -d "$folder" ] && [ -w "$folder" ] || continue
    if [ -L "$folder/aurora" ] && [ "$(readlink "$folder/aurora")" = "$dir/bin/aurora" ]; then
      linked="$folder/aurora"
      return 0
    fi
    if [ -e "$folder/aurora" ] || [ -L "$folder/aurora" ]; then
      in_the_way="$folder/aurora"
      continue
    fi
    if ln -s "$dir/bin/aurora" "$folder/aurora" 2>/dev/null; then
      linked="$folder/aurora"
      return 0
    fi
  done
  return 0
}

main() {
  [ -n "${HOME:-}" ] || fail "HOME is not set"
  dir="${AURORA_INSTALL_DIR:-$HOME/.aurora-cli}"
  case "$dir" in
    /*) ;;
    *) fail "AURORA_INSTALL_DIR must be an absolute path" ;;
  esac
  have tar || fail "tar is needed"

  tmp=$(mktemp -d 2>/dev/null || mktemp -d -t aurora-install)
  trap 'rm -rf "$tmp"' EXIT
  trap 'exit 1' INT TERM HUP

  mkdir -p "$dir"
  if usable_node; then
    # A copy of Node from an earlier run is not needed any more.
    rm -rf "$dir/node"
    node_line="$(command -v node) ($(node --version))"
  else
    install_node
    node_line="its own copy, v$NODE_VERSION ($dir/node/bin/node)"
  fi
  install_cli
  write_launcher

  version=$("$dir/bin/aurora" --version 2>/dev/null) || fail "the CLI was installed in $dir but does not start"
  link_on_path

  say ""
  say "Aurora CLI $version is installed."
  say "  program: $dir/bin/aurora"
  say "  Node:    $node_line"
  if [ -n "$linked" ]; then
    say "  on PATH: $linked"
  else
    say "  on PATH: no. Run it by its full path, or add this to your shell profile:"
    say "           export PATH=\"$dir/bin:\$PATH\""
  fi
  if [ -n "$in_the_way" ]; then
    say "  Another aurora is at $in_the_way and was left as it is."
  fi
  say ""
  if [ -n "$linked" ]; then
    say "Next: aurora setup"
  else
    say "Next: $dir/bin/aurora setup"
  fi
  say "For an Aurora you host yourself, add: --url https://YOUR-AURORA"
  say "To remove: aurora uninstall, then delete $dir${linked:+ and $linked}"
}

main "$@"
