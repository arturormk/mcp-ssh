#!/usr/bin/env bash
#
# The easy way to try mcp-ssh from a checkout. Asks whether to install it for your user with uv, or
# to build a .deb or .rpm package for this system and then offer to install that.
#
# Usage: ./quickstart.sh [--packages]
#
#   --packages   Make both a .deb and an .rpm, and install nothing. Asks no questions.
#
# The packages contain the locked dependencies and their own Python, all in /opt/mcp-ssh, so they
# do not depend on the Python that the system has. Nothing is installed without asking.

set -euo pipefail
umask 022
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

PYTHON=3.14
OUT=$PWD/dist
MAINTAINER=${MAINTAINER:-Local build <root@localhost>}
SUMMARY="Give an AI agent supervised access to one SSH account"
DESCRIPTION="mcp-ssh lets an MCP client run commands on exactly one SSH account while you
watch. You approve or reject each command in your terminal. The client never
gets SSH credentials, and its access ends when you press Ctrl+C."

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'quickstart: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# Anything but a clear yes is a no.
ask() {
    local answer
    [[ -t 0 && -t 1 ]] || return 1
    read -r -p "$1 [y/N] " answer || return 1
    [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]]
}

# The format of the packages that this system is made of, or nothing. Having dpkg or rpm is not
# enough, since each can be installed on the other's systems.
system_format() {
    if have dpkg-query && dpkg-query -W dpkg >/dev/null 2>&1; then
        echo deb
    elif have rpm && rpm -q rpm >/dev/null 2>&1; then
        echo rpm
    fi
}

need_tool() {
    case $1 in
        deb) have dpkg-deb || die "making a .deb needs dpkg-deb, from the dpkg package" ;;
        rpm)
            have rpmbuild && return
            [[ $FORMAT != deb ]] || die "making an .rpm needs rpmbuild. Run: sudo apt install rpm"
            die "making an .rpm needs rpmbuild, from the rpm-build package"
            ;;
    esac
}

# Lay out the files that both packages contain, in $ROOT.
stage() {
    local home=$ROOT/opt/mcp-ssh python installed lib
    say "Building mcp-ssh $VERSION"
    uv build --quiet --wheel --out-dir "$WORK/wheel"

    say "Adding Python $PYTHON and the locked dependencies"
    # Kept in build/, so that only the first run downloads Python.
    UV_PYTHON_CACHE_DIR=$PWD/build/python-cache uv python install --quiet --no-bin \
        --install-dir "$WORK/python" "cpython-$PYTHON-linux-$ARCH-gnu"
    installed=$(realpath "$WORK/python/cpython-$PYTHON-linux-$ARCH-gnu")
    lib=$home/lib/python$PYTHON
    python=$home/bin/python$PYTHON
    mkdir -p "$home/bin" "$home/lib"
    cp "$installed/bin/python$PYTHON" "$home/bin/"
    cp -R "$installed/lib/python$PYTHON" "$installed"/lib/libncursesw.so* "$home/lib/"
    rm -rf -- "$lib"/{test,idlelib,tkinter,turtledemo,ensurepip} "$lib"/config-* \
        "$lib"/lib-dynload/_tkinter.* "$lib"/site-packages/*

    # Ready-made builds only, and only those that also work with an older glibc than this system's.
    uv export --quiet --locked --no-dev --no-emit-project --output-file "$WORK/requirements.txt"
    uv pip install --quiet --python "$python" --target "$lib/site-packages" --link-mode copy \
        --python-platform "$ARCH-manylinux_2_28" --only-binary :all: --require-hashes \
        -r "$WORK/requirements.txt"
    uv pip install --quiet --python "$python" --target "$lib/site-packages" --link-mode copy \
        --no-deps "$WORK"/wheel/*.whl
    # Commands of the dependencies, and traces of where this was built.
    rm -rf -- "$lib/site-packages/bin" "$lib"/site-packages/mcp_ssh-*.dist-info/direct_url.json
    sed -i "s|$installed|/opt/mcp-ssh|g" "$lib"/_sysconfigdata_*.py

    # Compile now: users cannot write to /opt, and files left there would outlive the package.
    find "$home" -name __pycache__ -prune -exec rm -rf -- {} +
    "$python" -I -m compileall -q -j 0 -s "$ROOT" -p / --invalidation-mode unchecked-hash "$lib"

    mkdir -p "$ROOT/usr/bin"
    # -I ignores PYTHON* variables, the user's own packages and the current directory.
    cat >"$ROOT/usr/bin/mcp-ssh" <<-EOF
	#!/bin/sh
	exec /opt/mcp-ssh/bin/python$PYTHON -I -m mcp_ssh "\$@"
	EOF
    install -Dm644 README.md "$ROOT/usr/share/doc/mcp-ssh/README.md"
    install -Dm644 CHANGELOG.md "$ROOT/usr/share/doc/mcp-ssh/CHANGELOG.md"
    install -Dm644 LICENSE "$ROOT/usr/share/doc/mcp-ssh/copyright"
    chmod -R u=rwX,go=rX "$ROOT"
    chmod 755 "$ROOT/usr/bin/mcp-ssh"

    [[ $("$python" -I -m mcp_ssh --version) == "mcp-ssh $VERSION" ]] ||
        die "the staged program does not start, or reports another version than $VERSION"
}

make_deb() {
    local control=$WORK/deb/DEBIAN arch=amd64
    [[ $ARCH == x86_64 ]] || arch=arm64
    DEB=$OUT/mcp-ssh_${VERSION}_$arch.deb
    mkdir -p "$control"
    cp -R "$ROOT/." "$WORK/deb/"
    {
        printf '%s\n' "Package: mcp-ssh" "Version: $VERSION" "Architecture: $arch" \
            "Maintainer: $MAINTAINER" "Installed-Size: $(du -sk "$ROOT" | cut -f1)" \
            "Depends: libc6 (>= 2.28), openssh-client" "Section: net" "Priority: optional" \
            "Homepage: https://github.com/arturormk/mcp-ssh" "Description: $SUMMARY"
        printf ' %s\n' "${DESCRIPTION//$'\n'/$'\n' }"
    } >"$control/control"
    dpkg-deb --root-owner-group --build "$WORK/deb" "$DEB" >/dev/null
}

make_rpm() {
    local top=$WORK/rpmbuild name=mcp-ssh-$VERSION-1.$ARCH.rpm
    RPM=$OUT/$name
    mkdir -p "$top"
    # The files are ready: turn off the steps that would rework them. Automatic requirements would
    # name libraries that the package itself contains.
    cat >"$top/mcp-ssh.spec" <<-EOF
	%global debug_package %{nil}
	%global __os_install_post %{nil}
	%global _build_id_links none
	Name: mcp-ssh
	Version: $VERSION
	Release: 1
	Summary: $SUMMARY
	License: MIT
	URL: https://github.com/arturormk/mcp-ssh
	Packager: $MAINTAINER
	AutoReqProv: no
	Requires: glibc >= 2.28
	Requires: openssh-clients

	%description
	$DESCRIPTION

	%install
	mkdir -p "%{buildroot}"
	cp -R "$ROOT/." "%{buildroot}/"

	%files
	%defattr(-,root,root,-)
	/opt/mcp-ssh
	/usr/bin/mcp-ssh
	%dir /usr/share/doc/mcp-ssh
	%doc /usr/share/doc/mcp-ssh/README.md
	%doc /usr/share/doc/mcp-ssh/CHANGELOG.md
	%license /usr/share/doc/mcp-ssh/copyright
	EOF
    # Format 4 also installs on systems older than RPM 6.
    rpmbuild -bb --quiet --target "$ARCH" --define "_topdir $top" --define "_rpmformat 4" \
        --define "_buildhost localhost" --define "_rpmdir $OUT" --define "_rpmfilename $name" "$top/mcp-ssh.spec"
}

# check_path PROGRAM: say how to start what was just installed, or what is in the way.
check_path() {
    local found
    found=$(command -v mcp-ssh || true)
    if [[ $found == "$1" ]]; then
        say "Installed. Try: mcp-ssh --help"
        return
    fi
    say "Installed. Try: $1 --help"
    if [[ -z $found ]]; then
        echo "Note: ${1%/*} is not on your PATH, so 'mcp-ssh' alone will not work yet."
    else
        echo "Note: 'mcp-ssh' alone starts another copy, $found."
    fi
}

install_with_uv() {
    say "Running: uv tool install --reinstall ."
    # --reinstall replaces an earlier build that has the same version number.
    uv tool install --reinstall .
    check_path "$(uv tool dir --bin)/mcp-ssh"
    echo "To remove it: uv tool uninstall mcp-ssh"
}

# Sets CHOICE to "uv" or "package".
choose() {
    local answer
    cat <<-EOF
	How do you want to install mcp-ssh $VERSION?

	  1) For your user only, with uv. Quick, and needs no root.
	EOF
    if [[ -n $FORMAT ]]; then
        echo "  2) As a .$FORMAT package for the whole system. Builds it, then asks before installing."
    fi
    echo "  q) Quit"
    echo
    while read -r -p "Your choice: " answer; do
        case $answer in
            1) CHOICE=uv; return ;;
            2) [[ -z $FORMAT ]] || { CHOICE=package; return; } ;;
            q | Q) exit 0 ;;
        esac
    done
    exit 1
}

install_package() {
    local command
    case $FORMAT in
        # --reinstall replaces an earlier build that has the same version number.
        deb) command=(apt-get install --reinstall "$DEB") ;;
        rpm)
            if have zypper; then
                command=(zypper install --force --allow-unsigned-rpm "$RPM")
            elif rpm -q "mcp-ssh-$VERSION" >/dev/null 2>&1; then
                command=(dnf reinstall "$RPM")
            else
                command=(dnf install "$RPM")
            fi
            ;;
    esac
    ((EUID == 0)) || command=(sudo "${command[@]}")
    echo
    if ! ask "Install it now? This runs: ${command[*]}"; then
        echo "Not installed. To install it later: ${command[*]}"
        return
    fi
    "${command[@]}"
    check_path /usr/bin/mcp-ssh
}

both=false
case "$*" in
    "") ;;
    --packages) both=true ;;
    *) die "usage: ./quickstart.sh [--packages]" ;;
esac

[[ $(uname -s) == Linux ]] || die "mcp-ssh needs Linux"
have uv || die "uv is not installed. See https://docs.astral.sh/uv/"
have ssh || echo "Note: the OpenSSH client (ssh) is not installed; mcp-ssh needs it to run."
FORMAT=$(system_format)
VERSION=$(uv version --short --frozen)

if "$both"; then
    formats=(deb rpm)
else
    [[ -t 0 && -t 1 ]] ||
        die "there is no terminal to ask on. Run: uv tool install .  or: ./quickstart.sh --packages"
    choose
    if [[ $CHOICE == uv ]]; then
        install_with_uv
        exit 0
    fi
    formats=("$FORMAT")
fi

ARCH=$(uname -m)
[[ $ARCH == x86_64 || $ARCH == aarch64 ]] || die "no packages for $ARCH. Run: uv tool install ."
for format in "${formats[@]}"; do need_tool "$format"; done
# Other versions, such as 1.0rc1, would sort wrongly in both formats.
[[ $VERSION =~ ^[0-9]+(\.[0-9]+)*$ ]] || die "cannot package version $VERSION"

WORK=$(mktemp -d)
trap 'rm -rf -- "$WORK"' EXIT
ROOT=$WORK/root
mkdir -p "$ROOT" "$OUT"
stage

DEB='' RPM=''
for format in "${formats[@]}"; do
    say "Making the .$format package"
    "make_$format"
done
printf '%s\n' "" "Packages:" ${DEB:+"$DEB"} ${RPM:+"$RPM"}

"$both" || install_package
