# Settings shared by the AWS lab scripts. Run them in AWS CloudShell: they use CloudShell's
# current region (AWS_REGION). Some new accounts only allow certain regions; the first
# lab run used eu-north-1 (Stockholm) because eu-west-1 was blocked for that account.
set -euo pipefail
export AWS_REGION="${AWS_REGION:-eu-west-1}"
export AWS_DEFAULT_REGION="$AWS_REGION"
export AWS_PAGER=""
TAG=pub-lab
STATE="$HOME/pub-lab.state"          # resource IDs, kept in the CloudShell home folder
REPO_URL="${REPO_URL:-https://github.com/UIT6/pub-ordering-support-lab}"
INSTANCE_TYPE="${INSTANCE_TYPE:-t4g.small}"   # 2 vCPU (ARM), 2 GB RAM
[ -f "$STATE" ] && . "$STATE"
save() { echo "$1=$2" >> "$STATE"; export "$1=$2"; }
say() { printf '[%s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
tags() { echo "ResourceType=$1,Tags=[{Key=Project,Value=$TAG},{Key=Name,Value=$TAG-$2}]"; }
