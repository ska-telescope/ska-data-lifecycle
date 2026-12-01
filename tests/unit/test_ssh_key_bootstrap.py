"""Tests for the idempotent SSH key-pair bootstrap script."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).parents[1] / "ensure-rclone-ssh-key.sh"
CHART = Path(__file__).parents[2] / "charts" / "ska-dlm"


def _run_bootstrap(
    key_dir: Path, fake_bin: Path, *, partial_generation_failure: bool = False
) -> subprocess.CompletedProcess:
    environment = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "SSH_KEYGEN_CALLS": str(fake_bin / "calls"),
        "SSH_KEYGEN_PARTIAL_FAILURE": str(partial_generation_failure).lower(),
    }
    return subprocess.run(
        ["sh", str(SCRIPT), str(key_dir)],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )


def _fake_ssh_keygen(fake_bin: Path) -> None:
    fake_bin.mkdir()
    executable = fake_bin / "ssh-keygen"
    executable.write_text(
        "#!/bin/sh\n"
        'echo called >> "$SSH_KEYGEN_CALLS"\n'
        'if [ "$1" = "-y" ]; then echo "ssh-rsa fakekey derived"; exit 0; fi\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "-f" ]; then shift; key_file=$1; fi\n'
        "  shift\n"
        "done\n"
        'printf private > "$key_file"\n'
        'if [ "$SSH_KEYGEN_PARTIAL_FAILURE" = "true" ]; then exit 1; fi\n'
        'printf "ssh-rsa fakekey generated" > "$key_file.pub"\n',
        encoding="utf-8",
    )
    executable.chmod(0o755)


def test_bootstrap_generates_a_missing_pair(tmp_path):
    """Generate a private and public key when neither exists."""
    fake_bin = tmp_path / "bin"
    _fake_ssh_keygen(fake_bin)
    key_dir = tmp_path / "keys"

    result = _run_bootstrap(key_dir, fake_bin)

    assert result.returncode == 0
    assert (key_dir / "id_rsa").read_text(encoding="utf-8") == "private"
    assert (key_dir / "id_rsa.pub").read_text(encoding="utf-8") == "ssh-rsa fakekey generated"
    assert stat.S_IMODE((key_dir / "id_rsa").stat().st_mode) == 0o600
    assert stat.S_IMODE((key_dir / "id_rsa.pub").stat().st_mode) == 0o644
    assert (fake_bin / "calls").read_text(encoding="utf-8") == "called\ncalled\n"
    assert (key_dir / ".generated-key-pair").is_dir()


def test_bootstrap_leaves_an_existing_pair_unchanged(tmp_path):
    """Keep an existing pair after deriving and comparing its public key."""
    fake_bin = tmp_path / "bin"
    _fake_ssh_keygen(fake_bin)
    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    (key_dir / "id_rsa").write_text("existing-private", encoding="utf-8")
    (key_dir / "id_rsa").chmod(0o600)
    (key_dir / "id_rsa.pub").write_text("ssh-rsa fakekey existing", encoding="utf-8")

    result = _run_bootstrap(key_dir, fake_bin)

    assert result.returncode == 0
    assert (key_dir / "id_rsa").read_text(encoding="utf-8") == "existing-private"
    assert (key_dir / "id_rsa.pub").read_text(encoding="utf-8") == "ssh-rsa fakekey existing"
    assert (fake_bin / "calls").read_text(encoding="utf-8") == "called\n"


@pytest.mark.parametrize("failure", ["mismatch", "malformed", "permissions"])
def test_bootstrap_rejects_invalid_existing_real_keys_without_modification(tmp_path, failure):
    """Reject mismatched, unreadable, or insecure keys without replacing them."""
    if not shutil.which("ssh-keygen"):
        pytest.skip("ssh-keygen is not installed")
    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    private = key_dir / "id_rsa"
    public = key_dir / "id_rsa.pub"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(private)],
        check=True,
    )
    if failure == "mismatch":
        other = tmp_path / "other"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True
        )
        public.write_bytes(other.with_suffix(".pub").read_bytes())
    elif failure == "malformed":
        private.write_text("invalid", encoding="utf-8")
    else:
        private.chmod(0o644)
    before = (private.read_bytes(), public.read_bytes(), stat.S_IMODE(private.stat().st_mode))
    result = subprocess.run(
        ["sh", str(SCRIPT), str(key_dir)], capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert (
        private.read_bytes(),
        public.read_bytes(),
        stat.S_IMODE(private.stat().st_mode),
    ) == before


@pytest.mark.parametrize("mode", [0o600, 0o640])
def test_bootstrap_accepts_matching_real_key_with_controlled_permissions(tmp_path, mode):
    """Accept matching keys without altering their content or permissions."""
    if not shutil.which("ssh-keygen"):
        pytest.skip("ssh-keygen is not installed")
    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    private = key_dir / "id_rsa"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(private)], check=True)
    private.chmod(mode)
    before = (private.read_bytes(), private.with_suffix(".pub").read_bytes())
    result = subprocess.run(
        ["sh", str(SCRIPT), str(key_dir)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert (private.read_bytes(), private.with_suffix(".pub").read_bytes()) == before
    assert stat.S_IMODE(private.stat().st_mode) == mode


def test_bootstrap_fails_on_an_incomplete_pair_without_overwriting(tmp_path):
    """Reject an incomplete pair without replacing the existing private key."""
    fake_bin = tmp_path / "bin"
    _fake_ssh_keygen(fake_bin)
    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    (key_dir / "id_rsa").write_text("partial-private", encoding="utf-8")

    result = _run_bootstrap(key_dir, fake_bin)

    assert result.returncode != 0
    assert "Incomplete SSH key pair" in result.stderr
    assert (key_dir / "id_rsa").read_text(encoding="utf-8") == "partial-private"
    assert not (fake_bin / "calls").exists()


@pytest.mark.parametrize(
    ("command", "error"),
    [
        ("mktemp", "Unable to create temporary SSH key validation directory"),
        ("cp", "Unable to stage SSH private key for validation"),
        ("chmod", "Unable to secure SSH private key validation copy"),
    ],
)
def test_bootstrap_rejects_validation_command_failures(tmp_path, command, error):
    """A failed temporary-file operation cannot make key validation succeed."""
    fake_bin = tmp_path / "bin"
    _fake_ssh_keygen(fake_bin)
    failing_command = fake_bin / command
    failing_command.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    failing_command.chmod(0o755)
    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    private = key_dir / "id_rsa"
    private.write_text("private", encoding="utf-8")
    private.chmod(0o600)
    (key_dir / "id_rsa.pub").write_text("ssh-rsa fakekey public", encoding="utf-8")

    result = _run_bootstrap(key_dir, fake_bin)

    assert result.returncode != 0
    assert error in result.stderr
    assert private.read_text(encoding="utf-8") == "private"
    assert (key_dir / "id_rsa.pub").read_text(encoding="utf-8") == "ssh-rsa fakekey public"


def test_bootstrap_retries_after_generation_leaves_only_staged_private_key(tmp_path):
    """A failed ssh-keygen attempt leaves no final partial key and can be retried."""
    fake_bin = tmp_path / "bin"
    _fake_ssh_keygen(fake_bin)
    key_dir = tmp_path / "keys"

    failed_result = _run_bootstrap(key_dir, fake_bin, partial_generation_failure=True)

    assert failed_result.returncode != 0
    assert not (key_dir / "id_rsa").exists()
    assert not (key_dir / "id_rsa.pub").exists()
    assert not (key_dir / ".generated-key-pair").exists()
    assert not list(key_dir.iterdir())

    result = _run_bootstrap(key_dir, fake_bin)

    assert result.returncode == 0
    assert (key_dir / "id_rsa").read_text(encoding="utf-8") == "private"
    assert (key_dir / "id_rsa.pub").read_text(encoding="utf-8") == "ssh-rsa fakekey generated"
    assert (fake_bin / "calls").read_text(encoding="utf-8") == "called\ncalled\ncalled\n"


@pytest.mark.parametrize(
    "existing", ["missing", "complete", "mismatch", "incomplete", "api-error"]
)
def test_helm_bootstrap_secret_handling(tmp_path, existing):  # pylint: disable=too-many-locals
    """Run the rendered hook scripts against a fake API without exposing key material."""
    if not shutil.which("helm"):
        pytest.skip("helm is not installed")
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "test",
            str(CHART),
            "--show-only",
            "templates/rclone-key-bootstrap.yaml",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    documents = list(yaml.safe_load_all(rendered.stdout))
    job = next(document for document in documents if document["kind"] == "Job")
    pod = job["spec"]["template"]["spec"]
    service_account, role, role_binding = documents[:3]
    check, generate = pod["initContainers"]
    create = pod["containers"][0]
    assert check["image"] == create["image"] == "alpine/k8s:1.30.14"
    assert generate["image"] == "linuxserver/openssh-server:version-9.9_p2-r0"
    assert pod["volumes"] == [{"name": "keys", "emptyDir": {"medium": "Memory"}}]
    for resource in (service_account, role, role_binding):
        assert "hook-failed" in resource["metadata"]["annotations"]["helm.sh/hook-delete-policy"]

    fake_bin = tmp_path / "bin"
    _fake_ssh_keygen(fake_bin)
    kubectl = fake_bin / "kubectl"
    kubectl.write_text(
        "#!/bin/sh\n"
        'if [ "$SECRET_STATE" = api-error ]; then echo "API unavailable" >&2; exit 1; fi\n'
        'if [ "$1" = create ]; then echo created >> "$KUBECTL_CALLS"; exit 0; fi\n'
        'case "$*" in\n'
        '  *--output=name*) [ "$SECRET_STATE" = missing ] || echo secret/name ;;\n'
        "  *id_rsa\\\\.pub*)\n"
        '    if [ "$SECRET_STATE" = complete ]; then\n'
        '      printf "ssh-rsa fakekey public" | base64; fi\n'
        '    if [ "$SECRET_STATE" = mismatch ]; then\n'
        '      printf "ssh-rsa other public" | base64; fi ;;\n'
        "  *id_rsa*) printf private | base64 ;;\n"
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    kubectl.chmod(0o755)
    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    environment = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "SSH_KEYGEN_CALLS": str(fake_bin / "calls"),
        "KUBECTL_CALLS": str(fake_bin / "kubectl-calls"),
        "SECRET_STATE": existing,
        "SSH_KEY_SECRET_NAME": "test-key",
        "POD_NAMESPACE": "test",
    }

    results = []
    for container in (check, generate, create):
        script = container["args"][0].replace("/keys", str(key_dir))
        result = subprocess.run(
            ["sh", "-ec", script], capture_output=True, text=True, env=environment, check=False
        )
        results.append(result)
        if result.returncode:
            break

    assert all(
        "private" not in result.stdout and "public" not in result.stdout for result in results
    )
    if existing in {"incomplete", "api-error", "mismatch"}:
        assert results[-1].returncode != 0
        assert (fake_bin / "calls").exists() is (existing == "mismatch")
        assert not (fake_bin / "kubectl-calls").exists()
    else:
        assert len(results) == 3 and all(result.returncode == 0 for result in results)
        assert (fake_bin / "calls").exists()
        assert (fake_bin / "kubectl-calls").exists() is (existing == "missing")
