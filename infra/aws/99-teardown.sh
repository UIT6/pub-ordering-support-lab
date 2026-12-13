#!/usr/bin/env bash
# Deletes everything 01-create.sh and 02-alarms.sh made, so the lab costs nothing
# afterwards. Keeps the budget (free) unless you pass --budget.
# Copy any evidence you want (logs, screenshots, backups) BEFORE running this.
. "$(dirname "$0")/config.sh"
set +e
read -r -p "Delete all pub-lab resources in $AWS_REGION? Type yes: " answer
[ "$answer" = "yes" ] || { echo "cancelled"; exit 1; }

if [ -n "${INSTANCE_ID:-}" ]; then
  say "terminating $INSTANCE_ID (its disk is deleted with it)"
  aws ec2 terminate-instances --instance-ids "$INSTANCE_ID" > /dev/null
  aws ec2 wait instance-terminated --instance-ids "$INSTANCE_ID"
fi
say "alarms, SNS topic and log groups"
aws cloudwatch delete-alarms --alarm-names "$TAG-disk-85" "$TAG-status-check"
[ -n "${TOPIC_ARN:-}" ] && aws sns delete-topic --topic-arn "$TOPIC_ARN"
for g in /pub-lab/app /pub-lab/backup /pub-lab/setup; do aws logs delete-log-group --log-group-name "$g"; done

say "network"
[ -n "${SG_ID:-}" ] && aws ec2 delete-security-group --group-id "$SG_ID"
[ -n "${RTB_ASSOC:-}" ] && aws ec2 disassociate-route-table --association-id "$RTB_ASSOC"
[ -n "${RTB_ID:-}" ] && aws ec2 delete-route-table --route-table-id "$RTB_ID"
[ -n "${SUBNET_ID:-}" ] && aws ec2 delete-subnet --subnet-id "$SUBNET_ID"
if [ -n "${IGW_ID:-}" ]; then
  aws ec2 detach-internet-gateway --internet-gateway-id "$IGW_ID" --vpc-id "$VPC_ID"
  aws ec2 delete-internet-gateway --internet-gateway-id "$IGW_ID"
fi
[ -n "${VPC_ID:-}" ] && aws ec2 delete-vpc --vpc-id "$VPC_ID"

say "IAM role and instance profile"
aws iam remove-role-from-instance-profile --instance-profile-name "$TAG-ec2" --role-name "$TAG-ec2"
aws iam delete-instance-profile --instance-profile-name "$TAG-ec2"
aws iam detach-role-policy --role-name "$TAG-ec2" --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
aws iam detach-role-policy --role-name "$TAG-ec2" --policy-arn arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy
aws iam delete-role --role-name "$TAG-ec2"

if [ "${1:-}" = "--budget" ]; then
  aws budgets delete-budget --account-id "$(aws sts get-caller-identity --query Account --output text)" --budget-name pub-lab-5usd
fi
mv "$STATE" "$STATE.deleted-$(date +%Y%m%d%H%M)"
say "done. Check the Billing console over the next day to confirm nothing is still running."
say "anything left with the Project=pub-lab tag:"
aws resourcegroupstaggingapi get-resources --tag-filters Key=Project,Values=$TAG \
  --query 'ResourceTagMappingList[].ResourceARN' --output text
