"""Provider pins must be present in the distributed guest recipe."""

import re
import subprocess
from importlib import resources

import yaml


def test_packaged_guest_recipe_contains_vendor_verified_agy_pin():
    recipe = resources.files("firm_sandbox").joinpath("assets/linux-base.yaml").read_text()
    script = yaml.safe_load(recipe)["provision"][0]["script"]
    assert "1.5.11-6132547114106880/linux-arm/cli_linux_arm64.tar.gz" in script
    assert (
        "AGY_SHA512=5f703c88e01851061c87c07b1a4ca54c1f5a6826ffada9fb005974a099e9a552"
        "ddb1f9ba2fe1194e2829803482c86084babf8cf91530a528bc7f659613600585"
    ) in script
    assert "sha512sum --check --status" in script
    assert "export AGY_CLI_DISABLE_AUTO_UPDATE=true" in script
    assert 'install -o root -g root -m 0755 "$agy_stage/antigravity"' in script
    assert "/usr/local/lib/node_modules/@anthropic-ai/claude-code/install.cjs" in script
    assert "/usr/local/bin/claude --version" in script
    assert "/usr/local/bin/codex --version" in script
    assert "/usr/local/bin/agy --version" in script
    assert resources.files("firm_sandbox").joinpath("assets/linux-generalize.sh").is_file()


def test_packaged_guest_recipe_pins_every_root_download_by_content():
    recipe = resources.files("firm_sandbox").joinpath("assets/linux-base.yaml").read_text()
    script = yaml.safe_load(recipe)["provision"][0]["script"]
    # Nothing fetched is piped into a shell or installed by a floating name.
    assert not re.search(r"\|\s*(?:env [^|]*)?\b(?:ba)?sh\b", script)
    assert "get.docker.com" not in script
    assert "astral.sh/uv/install.sh" not in script and "npm install" not in script
    assert "pypi.org/pypi/playwright/json" not in script
    assert "DOCKER_KEY_FINGERPRINT=9DC858229FC7DD38854AE2D88D81803C0EBFCD88" in script
    # Exactly one key, Docker's: a second key in the file would be trusted too.
    assert 'test "$docker_keys" = "$DOCKER_KEY_FINGERPRINT"' in script
    assert "Signed-By: %s" in script and "docker-ce-rootless-extras" in script
    assert "UV_SHA256=" in script and 'sha256sum --check --status' in script
    assert '--from "playwright==${PLAYWRIGHT_VERSION}"' in script
    for name in ("CLAUDE_CODE_SHA512", "CLAUDE_CODE_ARM64_SHA512", "CODEX_SHA512",
                 "CODEX_ARM64_SHA512"):
        (digest,) = [line.split("=", 1)[1] for line in script.splitlines()
                     if line.strip().startswith(f"{name}=")]
        assert len(digest) == 128 and set(digest) <= set("0123456789abcdef")
        assert f'"${name}"' in script
    for command in ("smbstatus", "setpriv"):
        assert f" {command} " in script.split("for command in", 1)[1].split("; do", 1)[0]


def test_docker_key_check_lists_the_primary_fingerprint_of_every_key():
    recipe = resources.files("firm_sandbox").joinpath("assets/linux-base.yaml").read_text()
    script = yaml.safe_load(recipe)["provision"][0]["script"]
    (program,) = re.findall(r"awk -F: '([^']*)'", script)
    docker, other = "9DC858229FC7DD38854AE2D88D81803C0EBFCD88", "A" * 40
    listing = (
        f"pub:-:4096:1:8D81803C0EBFCD88:1487788800:::-:::scSE::::::23::0:\n"
        f"fpr:::::::::{docker}:\n"
        "uid:-::::1487792064::hash::Docker Release (CE deb) <docker@docker.com>::::::::::0:\n"
        f"sub:-:4096:1:7EA0A9C3F273FCD8:1487788800::::::s::::::23:\nfpr:::::::::{'B' * 40}:\n"
    )
    extra = f"pub:-:4096:1:AAAAAAAAAAAAAAAA:1:::-:::scSE::::::23::0:\nfpr:::::::::{other}:\n"

    def keys(text):
        result = subprocess.run(
            ["awk", "-F:", program], input=text, capture_output=True, text=True, check=True
        )
        return result.stdout.strip()

    assert keys(listing) == docker
    assert keys(listing + extra) == f"{docker}\n{other}"  # Fails the equality test.


def test_packaged_guest_recipe_installs_browsers_where_the_controller_links_them():
    from firm_sandbox import linux_vm_guest

    recipe = resources.files("firm_sandbox").joinpath("assets/linux-base.yaml").read_text()
    script = yaml.safe_load(recipe)["provision"][0]["script"]
    assert f"PLAYWRIGHT_BROWSERS_PATH={linux_vm_guest.SHARED_BROWSERS}" in script
    assert "test -s /opt/firm/playwright-version" in script
