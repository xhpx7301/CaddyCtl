"""Linux regression tests; all files live in a temporary sandbox, no daemon is started.

Run as root: python3 -m unittest discover -s tests -v
"""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.name == "posix" and os.geteuid() == 0, "requires Linux root")
class CaddyPermissionsTest(unittest.TestCase):
    def setUp(self):
        self.sandbox = Path(tempfile.mkdtemp(prefix="caddyctl-permissions-"))
        self.sandbox.chmod(0o755)
        self.addCleanup(shutil.rmtree, self.sandbox)
        source = (Path(__file__).resolve().parents[1] / "caddyctl.sh").read_text()
        source = source.split('if [[ $# -eq 1 && ( "$1" == "--help"')[0]
        paths = {
            "CADDY_CONFIG_DIR": "etc",
            "CADDYFILE": "etc/Caddyfile",
            "SITES_DIR": "etc/sites",
            "CADDY_DATA_DIR": "data",
            "BACKUP_DIR": "backups",
            "MANAGER_DIR": "manager",
            "CADDY_L4_STATE_FILE": "etc/state.tsv",
            "CADDY_L4_SERVICE_DROPIN": "service/l4.conf",
            "CADDY_L4_BINARY": "caddy-l4",
            "CADDY_L4_CACHE_BINARY": "cache/caddy-l4",
            "REAL_CADDY": "check-runtime",
        }
        for name, relative in paths.items():
            source = re.sub(
                rf'^([ \t]*)readonly {name}=.*$',
                rf'\g<1>readonly {name}="{self.sandbox / relative}"',
                source,
                flags=re.MULTILINE,
            )
        self.library = self.sandbox / "library.sh"
        self.library.write_text(source)
        # A small executable probes actual OS permissions and the validation identity.
        # It deliberately does not emulate the Caddy configuration parser.
        runtime = self.sandbox / "check-runtime"
        runtime.write_text(
            '#!/bin/bash\nset -euo pipefail\n'
            '[[ "$(id -un)" == nobody && "$(id -gn)" == nogroup ]]\n'
            '[[ "$XDG_CONFIG_HOME" == "$HOME/.config" ]]\n'
            '[[ "$XDG_DATA_HOME" == "$HOME/.local/share" ]]\n'
            'cat "$3" >/dev/null\n'
            'for site in "$(dirname "$3")"/sites/*.caddy; do\n'
            '  [[ ! -f "$site" ]] || cat "$site" >/dev/null\n'
            'done\n'
            'touch "$HOME/validation-probe"\n'
        )
        runtime.chmod(0o755)

    def run_shell(self, body, timeout=30):
        harness = '''
set -euo pipefail
source "$1"
systemctl() {
  case "$*" in
    *--property=User*) echo nobody ;;
    *--property=Group*) echo nogroup ;;
    *) echo "$*" >>"$CADDY_CONFIG_DIR/../systemctl.log" ;;
  esac
}
'''
        result = subprocess.run(
            ["bash", "-c", harness + body, "test", str(self.library)],
            capture_output=True, text=True, timeout=timeout,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_repairs_reported_permissions_without_exposing_state_or_certificates(self):
        self.run_shell('''
install -d -m 0750 "$CADDY_CONFIG_DIR"
echo '# empty configuration' >"$CADDYFILE"
echo secret >"$CADDY_L4_STATE_FILE"
chmod 0600 "$CADDY_L4_STATE_FILE"
! runuser -u nobody -- test -r "$CADDYFILE"
validate_caddy_config "$REAL_CADDY"
[[ "$(stat -c '%U:%G:%a' "$CADDY_CONFIG_DIR")" == root:nogroup:750 ]]
[[ "$(stat -c '%U:%G:%a' "$CADDY_DATA_DIR")" == nobody:nogroup:750 ]]
! runuser -u nobody -- test -r "$CADDY_L4_STATE_FILE"
echo private >"$CADDY_DATA_DIR/certificate"
chmod 0600 "$CADDY_DATA_DIR/certificate"
prepare_caddy_permissions
[[ "$(stat -c '%U:%G:%a' "$CADDY_DATA_DIR/certificate")" == root:root:600 ]]
''')

    def test_initialization_with_restrictive_umask(self):
        self.run_shell('''
umask 077
initialize_caddyfile
validate_caddy_config "$REAL_CADDY"
runuser -u nobody -- test -r "$CADDYFILE"
''')

    def test_layer4_rewrite_and_removal_preserve_metadata(self):
        self.run_shell('''
initialize_caddyfile
chmod 0640 "$CADDYFILE"
cp -a "$CADDYFILE" "$CADDY_CONFIG_DIR/original"
printf 'R\\treality.example\\t127.0.0.1\\t15443\\n' >"$CADDY_L4_STATE_FILE"
write_caddy_l4_block panel.example 127.0.0.1:20534
[[ "$(stat -c '%U:%G:%a' "$CADDYFILE")" == root:nogroup:640 ]]
grep -Fq 'alpn http/1.1 http/1.0' "$CADDYFILE"
grep -Fq 'alpn http/1.1' "$CADDYFILE"
remove_caddy_l4_block
[[ "$(stat -c '%U:%G:%a' "$CADDYFILE")" == root:nogroup:640 ]]
! grep -q 'listener_wrappers' "$CADDYFILE"
validate_caddy_config "$REAL_CADDY"
''')

    def test_unreadable_site_blocks_reload(self):
        self.run_shell('''
initialize_caddyfile
echo 'private configuration' >"$SITES_DIR/private.caddy"
chmod 0600 "$SITES_DIR/private.caddy"
caddy_runtime_binary() { echo "$REAL_CADDY"; }
if reload_validated_config; then exit 1; fi
[[ ! -f "$CADDY_CONFIG_DIR/../systemctl.log" ]]
''')

    def test_resume_saved_configuration_and_rollback(self):
        for mode in ("saved_site", "legacy", "invalid", "conflict", "restart_failure"):
            with self.subTest(mode=mode):
                self.run_shell('''
initialize_caddyfile
printf 'P\\tpanel.example\\t127.0.0.1\\t20534\\nR\\treality.example\\t127.0.0.1\\t15443\\nR\\tsecond.example\\t127.0.0.1\\t25443\\n' >"$CADDY_L4_STATE_FILE"
chmod 0600 "$CADDY_L4_STATE_FILE"
cp -a "$CADDY_L4_STATE_FILE" "$CADDY_CONFIG_DIR/state.original"
cp -a "$CADDYFILE" "$CADDY_CONFIG_DIR/config.original"
confirm_action() { return 0; }
install_caddy_l4_binary() {
  printf '#!/bin/sh\\necho caddy.listeners.layer4\\n' >"$CADDY_L4_BINARY"
  chmod +x "$CADDY_L4_BINARY"
}
caddy_runtime_binary() { echo "$REAL_CADDY"; }
''' + ('''
cat >"$SITES_DIR/panel.example.caddy.caddyctl-disabled" <<'EOF'
# 由 CaddyCtl 管理：443 SNI 分流后的 3x-ui 面板入口。
panel.example {
    # custom settings retained
    reverse_proxy http://127.0.0.1:20534
}
EOF
''' if mode != "legacy" else "") + ('''
echo private >"$SITES_DIR/private.caddy"
chmod 0600 "$SITES_DIR/private.caddy"
''' if mode == "invalid" else "") + ('''
echo 'user site' >"$SITES_DIR/panel.example.caddy"
''' if mode == "conflict" else "") + ('''
eval "$(declare -f systemctl | sed '1s/systemctl/saved_systemctl/')"
systemctl() {
  if [[ "$*" == 'restart caddy' ]]; then return 1; fi
  saved_systemctl "$@"
}
''' if mode == "restart_failure" else "") + ('''
if enable_saved_caddy_l4; then exit 1; fi
! caddy_l4_enabled
cmp "$CADDYFILE" "$CADDY_CONFIG_DIR/config.original"
[[ -f "$SITES_DIR/panel.example.caddy.caddyctl-disabled" ]]
''' if mode in ("invalid", "conflict", "restart_failure") else '''
enable_saved_caddy_l4
caddy_l4_enabled
[[ -f "$SITES_DIR/panel.example.caddy" ]]
[[ ! -f "$SITES_DIR/panel.example.caddy.caddyctl-disabled" ]]
grep -q 'second.example' "$CADDYFILE"
''') + '''
cmp "$CADDY_L4_STATE_FILE" "$CADDY_CONFIG_DIR/state.original"
[[ "$(stat -c '%a' "$CADDY_L4_STATE_FILE")" == 600 ]]
''')

    def test_disabled_menu_shows_saved_config_and_reenable_choice(self):
        self.run_shell('''
initialize_caddyfile
printf 'P\\tpanel.example\\t127.0.0.1\\t20534\\nR\\treality.example\\t127.0.0.1\\t15443\\n' >"$CADDY_L4_STATE_FILE"
chmod 0600 "$CADDY_L4_STATE_FILE"
service_value() { echo inactive; }
output="$(caddy_l4_menu <<<0)"
[[ "$output" == *'443 复用：未启用（配置已保存） | Caddy：未运行'* ]]
[[ "$output" == *'已保存配置（当前未使用）'* ]]
[[ "$output" == *'使用已保存配置重新启用'* ]]
[[ "$output" == *'https://panel.example -> http://127.0.0.1:20534'* ]]
''')

    def test_disable_and_failed_disable_rollback(self):
        for fail in (False, True):
            with self.subTest(failed_validation=fail):
                self.run_shell('''
initialize_caddyfile
chmod 0640 "$CADDYFILE"
printf 'R\\treality.example\\t127.0.0.1\\t15443\\n' >"$CADDY_L4_STATE_FILE"
write_caddy_l4_block panel.example 127.0.0.1:20534
cat >"$SITES_DIR/panel.example.caddy" <<'EOF'
# 由 CaddyCtl 管理：443 SNI 分流后的 3x-ui 面板入口。
panel.example {
    reverse_proxy http://127.0.0.1:20534
}
EOF
install -d "$(dirname "$CADDY_L4_SERVICE_DROPIN")"
echo "$CADDY_L4_BINARY run" >"$CADDY_L4_SERVICE_DROPIN"
cp -a "$CADDYFILE" "$CADDY_CONFIG_DIR/original"
confirm_action() { return 0; }
''' + ('''
echo private >"$SITES_DIR/private.caddy"
chmod 0600 "$SITES_DIR/private.caddy"
if disable_caddy_l4; then exit 1; fi
cmp "$CADDYFILE" "$CADDY_CONFIG_DIR/original"
[[ -f "$CADDY_L4_SERVICE_DROPIN" ]]
rm "$SITES_DIR/private.caddy"
''' if fail else '''
disable_caddy_l4
[[ ! -f "$CADDY_L4_SERVICE_DROPIN" ]]
! grep -q 'listener_wrappers' "$CADDYFILE"
[[ -f "$CADDY_L4_STATE_FILE" ]]
[[ -f "$SITES_DIR/panel.example.caddy.caddyctl-disabled" ]]
[[ ! -f "$SITES_DIR/panel.example.caddy" ]]
''') + '''
[[ "$(stat -c '%U:%G:%a' "$CADDYFILE")" == root:nogroup:640 ]]
''')


    def test_github_release_prebuilt_verifies_sha256_and_rejects_tampering(self):
        self.run_shell('''
mock_dir="$CADDY_CONFIG_DIR/../mock-release"
mkdir -p "$mock_dir"
cat >"$mock_dir/caddy-l4-linux-amd64" <<'EOF'
#!/bin/sh
if [ "$1" = "list-modules" ]; then
  echo "caddy.listeners.layer4"
  echo "dns.providers.cloudflare"
fi
if [ "$1" = "version" ]; then
  echo "v2.11.7"
fi
EOF
chmod 0755 "$mock_dir/caddy-l4-linux-amd64"
(cd "$mock_dir" && sha256sum caddy-l4-linux-amd64 > SHA256SUMS)

download_url_to_file() {
  local url="$1" dest="$2" name
  name="${url##*/}"
  cp -f "$mock_dir/$name" "$dest"
}

install_caddy_l4_github_release amd64 "$CADDY_CONFIG_DIR/.."
[[ -x "$CADDY_L4_BINARY" ]]
[[ -x "$CADDY_L4_CACHE_BINARY" ]]
caddy_l4_binary_has_listener_module "$CADDY_L4_BINARY"
caddy_l4_binary_has_cloudflare_dns "$CADDY_L4_BINARY"

# Tamper SHA256SUMS and confirm installer refuses tampered binary
echo "0000000000000000000000000000000000000000000000000000000000000000  caddy-l4-linux-amd64" >"$mock_dir/SHA256SUMS"
rm -f "$CADDY_L4_BINARY" "$CADDY_L4_CACHE_BINARY"
if install_caddy_l4_github_release amd64 "$CADDY_CONFIG_DIR/.."; then
  exit 1
fi
[[ ! -e "$CADDY_L4_BINARY" ]]
''')

    def test_apply_generic_systemd_listener_address_replaces_substring_without_loop(self):
        self.run_shell('''
cfg="$CADDY_CONFIG_DIR/demo.conf"
install -d -m 0755 "$CADDY_CONFIG_DIR"
cat >"$cfg" <<'EOF'
listen = ":8080"
pattern = "a\\b"
EOF
generic_listener_is_listening_on() { return 0; }
show_local_listener() { return 0; }

apply_generic_systemd_listener_address demo.service 8080 "$cfg" ":8080" "127.0.0.1"
expected=$'listen = "127.0.0.1:8080"\npattern = "a\\\\b"'
[[ "$(cat "$cfg")" == "$expected" ]]
''', timeout=10)

    def test_delete_proxy_refuses_l4_panel_site(self):
        self.run_shell('''
initialize_caddyfile
cat >"$SITES_DIR/panel.example.caddy" <<'EOF'
# 由 CaddyCtl 管理：443 SNI 分流后的 3x-ui 面板入口。
panel.example {
    reverse_proxy http://127.0.0.1:20534
}
EOF
output=""
if output="$(delete_proxy <<<$'1\ny\n' 2>&1)"; then
  exit 1
fi
[[ -f "$SITES_DIR/panel.example.caddy" ]]
[[ "$output" == *"15"* ]]

# Also refuse deleting a panel site matched via state file when L4 config is active.
rm -f "$SITES_DIR/panel.example.caddy"
printf 'P\\tstatepanel.example\\t127.0.0.1\\t20534\\n' >"$CADDY_L4_STATE_FILE"
write_caddy_l4_block statepanel.example 127.0.0.1:20534
install -d "$(dirname "$CADDY_L4_SERVICE_DROPIN")"
echo "$CADDY_L4_BINARY run" >"$CADDY_L4_SERVICE_DROPIN"
cat >"$SITES_DIR/statepanel.example.caddy" <<'EOF'
statepanel.example {
    reverse_proxy http://127.0.0.1:20534
}
EOF
if output="$(delete_proxy <<<$'1\ny\n' 2>&1)"; then
  exit 1
fi
[[ -f "$SITES_DIR/statepanel.example.caddy" ]]
[[ "$output" == *"15"* ]]
''')

    def test_github_raw_immutable_url_handles_large_multi_sha_json_under_pipefail(self):
        self.run_shell('''
curl() {
  printf '{\n  "sha": "0123456789abcdef0123456789abcdef01234567",\n  "files": [\n'
  local i
  for ((i = 0; i < 3000; i++)); do
    printf '    {"sha": "fedcba9876543210fedcba9876543210fedcba98", "pad": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"},\n'
  done
  printf '    {"sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}\n  ]\n}\n'
}
resolved="$(github_raw_immutable_url "https://raw.githubusercontent.com/xhpx7301/CaddyCtl/main/caddyctl.sh")"
[[ "$resolved" == "https://raw.githubusercontent.com/xhpx7301/CaddyCtl/0123456789abcdef0123456789abcdef01234567/caddyctl.sh" ]]
''')

    def test_is_valid_domain_accepts_punycode_tld(self):
        self.run_shell('''
is_valid_domain "example.xn--fiqs8s"
is_valid_domain "sub.example.XN--P1AI"
is_valid_domain "app.example.com"
! is_valid_domain "example.xn--"
! is_valid_domain "example.xn---abc"
! is_valid_domain "example.xn--abc-"
! is_valid_domain "example.123"
! is_valid_domain "localhost"
''')

    def test_caddy_l4_prebuilt_url_respects_empty_version_and_includes_cloudflare(self):
        self.run_shell('''
unpinned="$(caddy_l4_prebuilt_url amd64 "")"
[[ "$unpinned" == *"os=linux&arch=amd64&p=github.com/mholt/caddy-l4&p=github.com/caddy-dns/cloudflare" ]]
[[ "$unpinned" != *"%40"* ]]

pinned="$(caddy_l4_prebuilt_url amd64)"
[[ "$pinned" == *"p=github.com/mholt/caddy-l4%40${CADDY_L4_PLUGIN_VERSION}&p=github.com/caddy-dns/cloudflare" ]]
''')

    def test_write_caddy_l4_block_rejects_indented_or_commented_global_options(self):
        self.run_shell('''
install -d -m 0755 "$CADDY_CONFIG_DIR"
cat >"$CADDYFILE" <<'EOF'
# user comment
  { # existing global options
    email admin@example.com
}
EOF
printf 'R\\treality.example\\t127.0.0.1\\t15443\\n' >"$CADDY_L4_STATE_FILE"
if write_caddy_l4_block "" ""; then
  exit 1
fi
! grep -Fq "$CADDY_L4_MARKER_BEGIN" "$CADDYFILE"
''')

    def test_listener_parsers_support_ss_and_netstat(self):
        self.run_shell('''
ss_line='LISTEN 0 4096 127.0.0.1:41515 0.0.0.0:* users:(("kopia",pid=4242,fd=7))'
netstat_line='tcp        0      0 127.0.0.1:41515         0.0.0.0:*               LISTEN      5151/kopia'
[[ "$(printf '%s\\n' "$ss_line" | listener_pid_from_details)" == "4242" ]]
[[ "$(printf '%s\\n' "$ss_line" | listener_process_from_details)" == "kopia" ]]
[[ "$(printf '%s\\n' "$netstat_line" | listener_pid_from_details)" == "5151" ]]
[[ "$(printf '%s\\n' "$netstat_line" | listener_process_from_details)" == "kopia" ]]
''')


if __name__ == "__main__":
    unittest.main()
