#!/bin/bash
set -e

# Installs the daily PreKey retention job on the leader instance only (server library 1.3.1, audit S2 hygiene).
# The job runs `prune_pre_keys` in dry-run mode and writes its report to /var/log/stick-prune.log; nothing is deleted
# until PRUNE_PRE_KEYS_APPLY=1 is set in the environment, which turns the same job into an applying one.
if [ "$EB_IS_COMMAND_LEADER" != "true" ]; then
  rm -f /etc/cron.d/stick-prune-prekeys
  echo "This instance is not the leader. No retention job here."
  exit 0
fi

cat > /usr/local/bin/stick-prune-prekeys <<'EOS'
#!/bin/bash
set -a
source /opt/elasticbeanstalk/deployment/env
set +a
source /var/app/venv/*/bin/activate
APPLY=""
if [ "$PRUNE_PRE_KEYS_APPLY" = "1" ]; then APPLY="--apply"; fi
cd /var/app/current
python3 src/manage.py prune_pre_keys --days "${PRUNE_PRE_KEYS_DAYS:-7}" $APPLY >> /var/log/stick-prune.log 2>&1
EOS
chmod 755 /usr/local/bin/stick-prune-prekeys

cat > /etc/cron.d/stick-prune-prekeys <<'EOS'
# Daily PreKey retention report (applies only with PRUNE_PRE_KEYS_APPLY=1).
17 3 * * * root /usr/local/bin/stick-prune-prekeys
EOS
chmod 644 /etc/cron.d/stick-prune-prekeys
echo "Retention job installed."
