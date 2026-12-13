#!/usr/bin/env bash
# Start the instance again. The public IP changes after every stop/start.
# If your laptop's IP changed too, pass NEW_MY_IP=... to update the security group.
. "$(dirname "$0")/config.sh"
if [ -n "${NEW_MY_IP:-}" ] && [ "$NEW_MY_IP" != "$MY_IP" ]; then
  for port in 8104 8101; do
    aws ec2 revoke-security-group-ingress --group-id "$SG_ID" --protocol tcp --port "$port" --cidr "$MY_IP/32" 2>/dev/null || true
    aws ec2 authorize-security-group-ingress --group-id "$SG_ID" --protocol tcp --port "$port" --cidr "$NEW_MY_IP/32" > /dev/null
  done
  save MY_IP "$NEW_MY_IP"
fi
aws ec2 start-instances --instance-ids "$INSTANCE_ID" > /dev/null
aws ec2 wait instance-running --instance-ids "$INSTANCE_ID"
IP=$(aws ec2 describe-instances --instance-ids "$INSTANCE_ID" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
say "running at $IP (containers restart on their own in about a minute)"
