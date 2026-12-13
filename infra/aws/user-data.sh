#!/bin/bash
# EC2 first-boot script (Amazon Linux 2023, ARM). Installs Docker, starts the lab
# stack, schedules hourly database backups and starts the CloudWatch agent.
set -euxo pipefail
exec > >(tee /var/log/lab-setup.log) 2>&1

dnf install -y docker git cronie amazon-cloudwatch-agent
systemctl enable --now docker crond

# Docker Compose v2 plugin (not packaged for AL2023).
mkdir -p /usr/local/lib/docker/cli-plugins
curl -fsSL "https://github.com/docker/compose/releases/download/v2.29.7/docker-compose-linux-$(uname -m)" \
  -o /usr/local/lib/docker/cli-plugins/docker-compose
chmod +x /usr/local/lib/docker/cli-plugins/docker-compose

# 1 GB swap: a safety margin for the 2 GB instance during image builds.
fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile

git clone __REPO_URL__ /opt/lab
cd /opt/lab
# Random passwords for this instance only; never committed.
cat > .env <<ENV
AWS_REGION=__REGION__
POSTGRES_USER=pub
POSTGRES_PASSWORD=$(openssl rand -hex 16)
RABBITMQ_USER=pub
RABBITMQ_PASS=$(openssl rand -hex 16)
TABS_DB_PASSWORD=$(openssl rand -hex 16)
PROVIDER_WEBHOOK_SECRET=$(openssl rand -hex 24)
ENV
chmod 600 .env
mkdir -p backups
chown -R ec2-user:ec2-user /opt/lab
usermod -aG docker ec2-user
echo 'COMPOSE_FILE=docker-compose.yml:docker-compose.aws.yml' >> .env
docker compose up -d --build

# Hourly backup of the tabs database.
echo '0 * * * * ec2-user cd /opt/lab && scripts/backup_db.sh >> backups/backup.log 2>&1' > /etc/cron.d/lab-backup

# CloudWatch agent: disk and memory use, rolled up per instance so alarms are simple.
cat > /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json <<'CW'
{
  "metrics": {
    "namespace": "PubLab",
    "append_dimensions": { "InstanceId": "${aws:InstanceId}" },
    "aggregation_dimensions": [["InstanceId"]],
    "metrics_collected": {
      "disk": { "resources": ["/"], "measurement": ["used_percent"], "metrics_collection_interval": 60 },
      "mem": { "measurement": ["used_percent"], "metrics_collection_interval": 60 }
    }
  },
  "logs": {
    "logs_collected": { "files": { "collect_list": [
      { "file_path": "/opt/lab/backups/backup.log", "log_group_name": "/pub-lab/backup", "log_stream_name": "{instance_id}" },
      { "file_path": "/var/log/lab-setup.log", "log_group_name": "/pub-lab/setup", "log_stream_name": "{instance_id}" }
    ] } }
  }
}
CW
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s \
  -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json
echo "lab setup finished"
