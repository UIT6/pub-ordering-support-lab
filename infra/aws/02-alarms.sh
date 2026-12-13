#!/usr/bin/env bash
# CloudWatch alarms for the lab instance, emailed through an SNS topic:
#   - root disk above 85% (CloudWatch agent metric PubLab/disk_used_percent)
#   - EC2 status check failed
# Usage: ALERT_EMAIL=you@example.com ./02-alarms.sh   (confirm the SNS email it sends you)
. "$(dirname "$0")/config.sh"
: "${ALERT_EMAIL:?set ALERT_EMAIL}"
: "${INSTANCE_ID:?run 01-create.sh first}"

save TOPIC_ARN "$(aws sns create-topic --name "$TAG-alerts" --query TopicArn --output text)"
aws sns subscribe --topic-arn "$TOPIC_ARN" --protocol email --notification-endpoint "$ALERT_EMAIL" > /dev/null
say "check $ALERT_EMAIL and confirm the SNS subscription"

aws cloudwatch put-metric-alarm --alarm-name "$TAG-disk-85" \
  --alarm-description "Root disk above 85% on the pub-lab instance" \
  --namespace PubLab --metric-name disk_used_percent --dimensions Name=InstanceId,Value="$INSTANCE_ID" \
  --statistic Maximum --period 60 --evaluation-periods 2 --threshold 85 \
  --comparison-operator GreaterThanThreshold --treat-missing-data missing \
  --alarm-actions "$TOPIC_ARN" --ok-actions "$TOPIC_ARN"

aws cloudwatch put-metric-alarm --alarm-name "$TAG-status-check" \
  --alarm-description "EC2 status check failed on the pub-lab instance" \
  --namespace AWS/EC2 --metric-name StatusCheckFailed --dimensions Name=InstanceId,Value="$INSTANCE_ID" \
  --statistic Maximum --period 60 --evaluation-periods 2 --threshold 0 \
  --comparison-operator GreaterThanThreshold --alarm-actions "$TOPIC_ARN"
say "alarms created: $TAG-disk-85, $TAG-status-check"
