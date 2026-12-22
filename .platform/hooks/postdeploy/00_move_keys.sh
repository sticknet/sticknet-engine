#!/usr/bin/bash
# Secrets are downloaded by .ebextensions/03_keys.config into /etc/pki/tls/certs (root, 0400) and must
# end up readable in /var/app/current, which Elastic Beanstalk recreates on every deployment.
# Copy (not move) so the originals survive, and run on configuration deployments too (see
# .platform/confighooks/postdeploy, which runs this same script): a plain option-settings change
# re-stages the app without running .platform/hooks, which once left the app unable to boot.
set -e
for f in cloudfront-key.pem firebase-admin.json iap-android.json; do
  if [ -f "/etc/pki/tls/certs/$f" ]; then
    sudo cp "/etc/pki/tls/certs/$f" "/var/app/current/$f"
    sudo chmod 755 "/var/app/current/$f"
  elif [ ! -f "/var/app/current/$f" ]; then
    echo "missing secret file: $f" >&2
    exit 1
  fi
done
