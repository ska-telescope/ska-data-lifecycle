#!/bin/sh
set -eu

key_dir=${1:?key directory is required}
private_key="$key_dir/id_rsa"
public_key="$private_key.pub"

mkdir -p "$key_dir"
if [ ! -s "$private_key" ] || [ ! -s "$public_key" ]; then
    if [ -e "$private_key" ] || [ -e "$public_key" ]; then
        echo "Incomplete SSH key pair in $key_dir" >&2
        exit 1
    fi
    umask 077
    ssh-keygen -q -t rsa -b 4096 -N '' -f "$private_key"
    if [ ! -s "$private_key" ] || [ ! -s "$public_key" ]; then
        echo "ssh-keygen did not create a complete key pair in $key_dir" >&2
        exit 1
    fi
    chmod 600 "$private_key"
    chmod 644 "$public_key"
fi

mode=$(stat -c '%a' "$private_key" 2>/dev/null || stat -f '%Lp' "$private_key")
case "$mode" in
    400|600) ;;
    440|640)
        group=$(stat -c '%g' "$private_key" 2>/dev/null || stat -f '%g' "$private_key")
        if [ "$group" != "${SSH_KEY_ALLOWED_GROUP:-$(id -g)}" ]; then
            echo "SSH private key has an untrusted group in $key_dir" >&2
            exit 1
        fi
        ;;
    *)
        echo "SSH private key has insecure permissions in $key_dir" >&2
        exit 1
        ;;
esac

umask 077
temporary_dir=$(mktemp -d)
trap 'rm -f "$temporary_dir/id_rsa"; rmdir "$temporary_dir"' EXIT HUP INT TERM
cp "$private_key" "$temporary_dir/id_rsa"
chmod 600 "$temporary_dir/id_rsa"
if ! derived=$(ssh-keygen -y -P '' -f "$temporary_dir/id_rsa" 2>/dev/null); then
    echo "Unable to validate SSH private key in $key_dir" >&2
    exit 1
fi
derived_fields=$(printf '%s\n' "$derived" | awk 'NF >= 2 { print $1, $2; exit }')
public_fields=$(awk 'NF >= 2 { print $1, $2; exit }' "$public_key")
if [ -z "$derived_fields" ] || [ "$derived_fields" != "$public_fields" ]; then
    echo "SSH key pair does not match in $key_dir" >&2
    exit 1
fi
