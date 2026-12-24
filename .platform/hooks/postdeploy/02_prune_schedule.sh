#!/bin/bash
set -e

# Installs the daily PreKey retention job on every instance (server library 1.3.1, audit S2 hygiene). The job runs
# `prune_pre_keys_job`, which takes a PostgreSQL advisory lock, so when the environment has more than one instance
# exactly one of them prunes and the others find the lock taken; an instance the Auto Scaling group replaces gets
# the job again from this hook. The job runs `prune_pre_keys` in dry-run mode and writes its report to
# /var/log/stick-prune.log; nothing is deleted until PRUNE_PRE_KEYS_APPLY=1 is set in the environment, which turns
# the same job into an applying one.

cat > /usr/local/bin/stick-prune-prekeys <<'EOS'
#!/bin/bash
set -a
source /opt/elasticbeanstalk/deployment/env
set +a
source /var/app/venv/*/bin/activate
APPLY=""
if [ "$PRUNE_PRE_KEYS_APPLY" = "1" ]; then APPLY="--apply"; fi
cd /var/app/current
python3 src/manage.py prune_pre_keys_job --days "${PRUNE_PRE_KEYS_DAYS:-7}" $APPLY >> /var/log/stick-prune.log 2>&1
EOS
chmod 755 /usr/local/bin/stick-prune-prekeys

# Minute offsets differ per instance so that one instance usually finds the lock free and the others find it taken
# rather than all three racing it; any order is correct, the lock only has to be tried.
OFFSET=$(( $(hostname | cksum | cut -d' ' -f1) % 5 ))
cat > /etc/cron.d/stick-prune-prekeys <<EOS
# Daily PreKey retention report (applies only with PRUNE_PRE_KEYS_APPLY=1).
$((17 + OFFSET)) 3 * * * root /usr/local/bin/stick-prune-prekeys
EOS
chmod 644 /etc/cron.d/stick-prune-prekeys
echo "Retention job installed."
