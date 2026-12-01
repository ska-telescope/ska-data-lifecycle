#!/bin/sh
set -eu

key_dir=${1:?key directory is required}
private_key="$key_dir/id_rsa"
public_key="$private_key.pub"
generated_pair_dir="$key_dir/.generated-key-pair"
staging_dir=
validation_dir=

cleanup() {
    if [ -n "$validation_dir" ] && [ -d "$validation_dir" ]; then
        rm -f "$validation_dir/id_rsa"
        rmdir "$validation_dir"
    fi
    if [ -n "$staging_dir" ] && [ -d "$staging_dir" ]; then
        rm -f "$staging_dir/id_rsa" "$staging_dir/id_rsa.pub"
        rmdir "$staging_dir"
    fi
}

trap cleanup EXIT
trap 'exit 1' HUP INT TERM

validate_pair() {
    candidate_private=$1
    candidate_public=$2

    if [ ! -s "$candidate_private" ] || [ ! -s "$candidate_public" ]; then
        echo "Incomplete SSH key pair in $key_dir" >&2
        return 1
    fi

    mode=$(stat -c '%a' "$candidate_private" 2>/dev/null || stat -f '%Lp' "$candidate_private")
    case "$mode" in
        400|600) ;;
        440|640)
            group=$(stat -c '%g' "$candidate_private" 2>/dev/null || stat -f '%g' "$candidate_private")
            if [ "$group" != "${SSH_KEY_ALLOWED_GROUP:-$(id -g)}" ]; then
                echo "SSH private key has an untrusted group in $key_dir" >&2
                return 1
            fi
            ;;
        *)
            echo "SSH private key has insecure permissions in $key_dir" >&2
            return 1
            ;;
    esac

    validation_dir=$(mktemp -d) || {
        echo "Unable to create temporary SSH key validation directory" >&2
        return 1
    }
    cp "$candidate_private" "$validation_dir/id_rsa" || {
        echo "Unable to stage SSH private key for validation" >&2
        return 1
    }
    chmod 600 "$validation_dir/id_rsa" || {
        echo "Unable to secure SSH private key validation copy" >&2
        return 1
    }
    if ! derived=$(ssh-keygen -y -P '' -f "$validation_dir/id_rsa" 2>/dev/null); then
        echo "Unable to validate SSH private key in $key_dir" >&2
        return 1
    fi
    derived_fields=$(printf '%s\n' "$derived" | awk 'NF >= 2 { print $1, $2; exit }')
    public_fields=$(awk 'NF >= 2 { print $1, $2; exit }' "$candidate_public")
    if [ -z "$derived_fields" ] || [ "$derived_fields" != "$public_fields" ]; then
        echo "SSH key pair does not match in $key_dir" >&2
        return 1
    fi

    rm -f "$validation_dir/id_rsa"
    rmdir "$validation_dir"
    validation_dir=
}

link_generated_file() {
    link_path=$1
    target=$2
    if [ -e "$link_path" ] || [ -L "$link_path" ]; then
        if [ ! -L "$link_path" ] || [ "$(readlink "$link_path")" != "$target" ]; then
            echo "Unexpected SSH key file in $key_dir" >&2
            return 1
        fi
    else
        ln -s "$target" "$link_path"
    fi
}

publish_generated_pair() {
    if ! validate_pair "$generated_pair_dir/id_rsa" "$generated_pair_dir/id_rsa.pub"; then
        return 1
    fi
    link_generated_file "$private_key" ".generated-key-pair/id_rsa"
    link_generated_file "$public_key" ".generated-key-pair/id_rsa.pub"
}

mkdir -p "$key_dir"

private_exists=0
public_exists=0
if [ -e "$private_key" ] || [ -L "$private_key" ]; then
    private_exists=1
fi
if [ -e "$public_key" ] || [ -L "$public_key" ]; then
    public_exists=1
fi

if [ "$private_exists" -eq 1 ] && [ "$public_exists" -eq 1 ] &&
    [ -s "$private_key" ] && [ -s "$public_key" ]; then
    if [ -d "$generated_pair_dir" ] &&
        [ -L "$private_key" ] && [ "$(readlink "$private_key")" = ".generated-key-pair/id_rsa" ] &&
        [ -L "$public_key" ] && [ "$(readlink "$public_key")" = ".generated-key-pair/id_rsa.pub" ]; then
        publish_generated_pair
    else
        validate_pair "$private_key" "$public_key"
    fi
    exit 0
fi

if [ -e "$generated_pair_dir" ] || [ -L "$generated_pair_dir" ]; then
    if [ ! -d "$generated_pair_dir" ]; then
        echo "Invalid generated SSH key directory in $key_dir" >&2
        exit 1
    fi
    if [ "$private_exists" -eq 1 ] && {
        [ ! -L "$private_key" ] ||
        [ "$(readlink "$private_key")" != ".generated-key-pair/id_rsa" ]
    }; then
        echo "Incomplete SSH key pair in $key_dir" >&2
        exit 1
    fi
    if [ "$public_exists" -eq 1 ] && {
        [ ! -L "$public_key" ] ||
        [ "$(readlink "$public_key")" != ".generated-key-pair/id_rsa.pub" ]
    }; then
        echo "Incomplete SSH key pair in $key_dir" >&2
        exit 1
    fi
    publish_generated_pair
    exit 0
fi

if [ "$private_exists" -eq 1 ] || [ "$public_exists" -eq 1 ]; then
    echo "Incomplete SSH key pair in $key_dir" >&2
    exit 1
fi

umask 077
staging_dir=$(mktemp -d "$key_dir/.key-pair.XXXXXX")
if ! ssh-keygen -q -t rsa -b 4096 -N '' -f "$staging_dir/id_rsa"; then
    echo "Unable to generate SSH key pair in $key_dir" >&2
    exit 1
fi
chmod 600 "$staging_dir/id_rsa"
chmod 644 "$staging_dir/id_rsa.pub"
if ! validate_pair "$staging_dir/id_rsa" "$staging_dir/id_rsa.pub"; then
    exit 1
fi

if [ -e "$generated_pair_dir" ] || [ -L "$generated_pair_dir" ]; then
    echo "Generated SSH key directory already exists in $key_dir" >&2
    exit 1
fi
mv "$staging_dir" "$generated_pair_dir"
staging_dir=
link_generated_file "$private_key" ".generated-key-pair/id_rsa"
link_generated_file "$public_key" ".generated-key-pair/id_rsa.pub"
